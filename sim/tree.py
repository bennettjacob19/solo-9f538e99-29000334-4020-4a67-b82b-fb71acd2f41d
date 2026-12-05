"""转发树计算：固定根桥 + 链路成本，STP 式端口角色选举。

对当前“插着”的互联线求无环转发树：
1. 以固定根桥 SW1 为根，按链路成本做 Dijkstra，得到各交换机根路径成本；
2. 非根交换机选根端口（到根成本最小的邻接链路，平手比邻桥 Bridge ID）；
3. 每条链路选指定端口段（根路径成本小的一端，平手比本桥 Bridge ID）；
4. 既不是根端口也不是指定端口的一端为阻塞端口（BLOCKING，不收转数据帧）；
5. 两端都转发的链路构成转发树边。

若拔线导致出现不含根桥的连通分量（极端操作），该分量以 Bridge ID 最小者
为临时根做同样选举，保证分量内部仍然无环可泛洪；跨分量主机不可达。
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from . import topology as topo

ROLE_ROOT = "ROOT"                # 根端口：转发
ROLE_DESIGNATED = "DESIGNATED"    # 指定端口：转发
ROLE_BLOCKING = "BLOCKING"        # 阻塞端口：不转发数据帧
ROLE_ACCESS = "ACCESS"             # 主机接入端口：始终转发


@dataclass
class TreePlan:
    up_links: Set[str]
    tree_links: Set[str]                       # 转发树边（链路 id，两端均转发）
    roles: Dict[Tuple[str, str], str]         # (switch_id, link_id) -> 角色
    root_path_cost: Dict[str, int]            # 交换机 -> 到分量根的成本
    component_root: Dict[str, str]            # 交换机 -> 所在分量的根
    root_component: Set[str]                  # 含固定根 SW1 的分量

    def role_of(self, switch_id: str, link_id: str) -> str:
        return self.roles.get((switch_id, link_id), ROLE_BLOCKING)

    def is_tree_link(self, link_id: str) -> bool:
        return link_id in self.tree_links

    def tree_ports_of(self, switch_id: str) -> List[str]:
        """该交换机当前在转发树上的互联端口（= 树边链路 id）。"""
        return [
            l.id for l in topo.LINKS_AT_SWITCH[switch_id]
            if l.id in self.tree_links
        ]

    def next_hop_link(self, src_switch: str, dst_switch: str) -> Optional[str]:
        """转发树上 src_switch -> dst_switch 的第一跳链路 id；同机返回 None；
        不连通返回 None（用 -1 区分？这里用 None 表示无需跨链路/不可达，
        调用方先用 reachable 判断）。"""
        if src_switch == dst_switch:
            return None
        if dst_switch not in self.root_component and src_switch in self.root_component:
            return None
        # BFS 树
        prev: Dict[str, Optional[Tuple[str, str]]] = {src_switch: None}
        queue = [src_switch]
        while queue:
            cur = queue.pop(0)
            if cur == dst_switch:
                break
            for l in topo.LINKS_AT_SWITCH[cur]:
                if l.id not in self.tree_links:
                    continue
                nxt = topo.other_end(l, cur)
                if nxt not in prev:
                    prev[nxt] = (cur, l.id)
                    queue.append(nxt)
        if dst_switch not in prev:
            return None
        # 回溯到第一跳
        cur = dst_switch
        first_link: Optional[str] = None
        while prev[cur] is not None:
            parent, link_id = prev[cur]  # type: ignore[misc]
            first_link = link_id
            if parent == src_switch:
                return first_link
            cur = parent
        return first_link


def _components(up: Set[str]) -> List[Set[str]]:
    seen: Set[str] = set()
    comps: List[Set[str]] = []
    for sw in topo.SWITCHES:
        if sw.id in seen:
            continue
        comp: Set[str] = set()
        stack = [sw.id]
        while stack:
            cur = stack.pop()
            if cur in comp:
                continue
            comp.add(cur)
            seen.add(cur)
            for l in topo.LINKS_AT_SWITCH[cur]:
                if l.id in up:
                    stack.append(topo.other_end(l, cur))
        comps.append(comp)
    return comps


def _elect_component(comp: Set[str], comp_root_id: str, up: Set[str]):
    """在一个连通分量内做 STP 选举，返回 (rp_cost, roles, tree_links)。"""
    # Dijkstra：根到各交换机的最小成本（成本均为正）
    rp: Dict[str, int] = {s: 10**9 for s in comp}
    rp[comp_root_id] = 0
    pq = [(0, comp_root_id)]
    while pq:
        cost, cur = heapq.heappop(pq)
        if cost != rp[cur]:
            continue
        for l in topo.LINKS_AT_SWITCH[cur]:
            if l.id not in up:
                continue
            nxt = topo.other_end(l, cur)
            if nxt not in comp:
                continue
            nc = cost + l.cost
            if nc < rp[nxt]:
                rp[nxt] = nc
                heapq.heappush(pq, (nc, nxt))

    roles: Dict[Tuple[str, str], str] = {}
    root_port: Dict[str, str] = {}  # switch -> link id
    for sid in comp:
        if sid == comp_root_id:
            continue
        best_link: Optional[str] = None
        best_key: Optional[Tuple[int, str]] = None
        for l in topo.LINKS_AT_SWITCH[sid]:
            if l.id not in up:
                continue
            nb = topo.other_end(l, sid)
            if nb not in comp:
                continue
            key = (rp[nb] + l.cost, topo.SWITCH_BY_ID[nb].bridge_id)
            if best_key is None or key < best_key:
                best_key = key
                best_link = l.id
        if best_link is not None:
            root_port[sid] = best_link
            roles[(sid, best_link)] = ROLE_ROOT

    # 每条在分量内的 up 链路选指定端
    for l in topo.LINKS:
        if l.id not in up:
            continue
        a, b = l.a, l.b
        if a not in comp or b not in comp:
            continue
        # 指定端：根路径成本小；平手 Bridge ID 小
        ka = (rp[a], topo.SWITCH_BY_ID[a].bridge_id)
        kb = (rp[b], topo.SWITCH_BY_ID[b].bridge_id)
        designated = a if ka <= kb else b
        non_designated = b if designated == a else a
        roles[(designated, l.id)] = ROLE_DESIGNATED
        # 非指定端：若是根端口则已标 ROOT，否则 BLOCKING
        if (non_designated, l.id) not in roles:
            roles[(non_designated, l.id)] = ROLE_BLOCKING

    tree_links: Set[str] = set()
    for l in topo.LINKS:
        if l.id not in up:
            continue
        ra = roles.get((l.a, l.id))
        rb = roles.get((l.b, l.id))
        if ra in (ROLE_ROOT, ROLE_DESIGNATED) and rb in (ROLE_ROOT, ROLE_DESIGNATED):
            tree_links.add(l.id)
    return rp, roles, tree_links


def compute_tree(link_up: Optional[Dict[str, bool]] = None) -> TreePlan:
    """根据链路通断状态计算当前转发树。link_up 缺省全部在线。"""
    if link_up is None:
        link_up = {l.id: True for l in topo.LINKS}
    up = {lid for lid, ok in link_up.items() if ok}

    comps = _components(up)
    roles: Dict[Tuple[str, str], str] = {}
    rp_all: Dict[str, int] = {}
    comp_root_of: Dict[str, str] = {}
    tree_links: Set[str] = set()
    root_component: Set[str] = set()

    for comp in comps:
        if topo.ROOT_SWITCH_ID in comp:
            cr = topo.ROOT_SWITCH_ID
            root_component = set(comp)
        else:
            cr = min(comp, key=lambda s: topo.SWITCH_BY_ID[s].bridge_id)
        rp, r, tl = _elect_component(comp, cr, up)
        roles.update(r)
        rp_all.update(rp)
        tree_links |= tl
        for s in comp:
            comp_root_of[s] = cr

    # 接入端口角色补齐（仅用于展示）
    for h in topo.HOSTS:
        roles[(h.switch_id, h.port)] = ROLE_ACCESS

    return TreePlan(
        up_links=up,
        tree_links=tree_links,
        roles=roles,
        root_path_cost=rp_all,
        component_root=comp_root_of,
        root_component=root_component,
    )
