"""演练内核：学习型交换机 + 单 VLAN 树上泛洪/单播。

转发规则（严格按演练约定）：
* 帧从某端口进入交换机 -> 按入端口学习“源 MAC -> 端口”；
* 目的 MAC 在本机表中且表项对【当前转发树】仍有效 -> 仅从该端口单播；
* 未命中，或命中但表项已过期（端口断开/已被阻塞，或该端口不再是当前树上
  通往目的主机所在交换机的首跳）-> 沿当前转发树泛洪（除入端口外的所有
  转发端口，含主机接入端口）；
* 转发树无环，且每个主机对同一帧最多收一次（代码另有 receipts 去重守卫）。

换树后的“首帧改道”保证：拔线重算树后，旧表项不被物理删除，而是按新树
判定为 stale；即使旧表项所指端口仍是转发端口（典型：S3 旧表 H3->L13，
断 L12 后 L13 仍在树上，但 S3 去 S2 的新首跳是 L23），该表项也不会被
用于错误单播，首帧按未命中沿新树泛洪并送达，随后由源 MAC 学习重建表项。
页面上可用“只删失效项”手动清除这些 stale 表项，或“清空 MAC 表”全清。
"""

from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field, asdict
from typing import Any, Deque, Dict, List, Optional, Set, Tuple

from . import topology as topo
from .tree import TreePlan, compute_tree, ROLE_ROOT, ROLE_DESIGNATED, ROLE_BLOCKING

# 聚合口接回成员后的两种流分配策略：
#   rebalance：接回后按当前在线成员对【全部已有流】重新哈希（允许旧流改走新成员）
#   sticky   ：已有流固定在首次分配的“主成员”，成员故障时临时切到存活成员，
#              原成员接回后旧流回到原成员；接回的成员只参与新流分配
LAG_POLICY_REBALANCE = "rebalance"
LAG_POLICY_STICKY = "sticky"
LAG_POLICIES = (LAG_POLICY_REBALANCE, LAG_POLICY_STICKY)

LAG_REASON_CN = {
    "pinned": "命中流固定成员（状态未变）",
    "new-hash": "新流按源/目的 MAC 哈希分配",
    "failover": "原固定成员离线，临时切换到存活成员（不改变主成员记录）",
    "failover-repin": "重分模式下原成员离线，该流已重钉到存活成员",
    "rebalanced": "接回/手动重分后按哈希重新分配",
}


def flow_member_hash(agg_id: str, src_mac: str, dst_mac: str) -> int:
    """稳定的 32 位 FNV-1a 哈希：同一 (聚合口, 源 MAC, 目的 MAC) 永远同值。

    不依赖 Python 进程的哈希随机化（PYTHONHASHSEED 不影响本函数），
    因此核对脚本与页面看到的分流结果可复现。
    """
    data = f"{agg_id}|{src_mac.upper()}|{dst_mac.upper()}".encode("utf-8")
    h = 0x811C9DC5
    for b in data:
        h ^= b
        h = (h * 0x01000193) & 0xFFFFFFFF
    return h

# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass
class MacEntry:
    mac: str
    port: str                # 交换机内端口 id（主机 id 或链路 id）
    learned_frame: int       # 首次学习时的帧序号
    last_frame: int          # 最近一次刷新的帧序号
    hits: int = 0            # 该表项被用于单播命中的次数
    learn_count: int = 1     # 因该源 MAC 入帧而刷新的次数

    def to_dict(self, sw_id: str, stale: bool, stale_reason: Optional[str]) -> Dict[str, Any]:
        if self.port in topo.HOST_BY_ID:
            kind = "access"
            host = topo.HOST_BY_ID[self.port]
            port_label = f"{host.name} 接入端口"
            target_switch = host.switch_id
        else:
            link = topo.LINK_BY_ID[self.port]
            kind = "uplink"
            port_label = f"{link.id}（{link.name}）"
            target_switch = topo.other_end(link, sw_id)
        return {
            "mac": self.mac,
            "port": self.port,
            "port_label": port_label,
            "port_kind": kind,
            "target_switch": target_switch,
            "status": "stale" if stale else "fresh",
            "stale_reason": stale_reason,
            "learned_frame": self.learned_frame,
            "last_frame": self.last_frame,
            "hits": self.hits,
            "learn_count": self.learn_count,
        }


@dataclass
class Receipt:
    host_id: str
    host_name: str
    mac: str
    received_copy: bool      # 该主机端口是否收到帧副本
    accepted: bool           # 目的 MAC 是否为本机（真正收帧）
    route: List[str]         # 该副本经过的可读节点链
    duplicate_blocked: bool = False


@dataclass
class FrameRecord:
    seq: int
    id: str
    src_host: str
    dst_host: str
    src_mac: str
    dst_mac: str
    started_at: float
    events: List[Dict[str, Any]] = field(default_factory=list)
    receipts: List[Dict[str, Any]] = field(default_factory=list)
    traversed_links: List[Dict[str, Any]] = field(default_factory=list)
    routes: List[Dict[str, Any]] = field(default_factory=list)
    delivered: bool = False
    accept_count: int = 0
    flood_link_copies: Dict[str, int] = field(default_factory=dict)
    unicast_link_copies: Dict[str, int] = field(default_factory=dict)
    # 按【物理成员链路】统计的副本（仅聚合口交叉处有值，如 {"L12a": 1}）；
    # 逻辑口计数 flood/unicast_link_copies 仍按聚合口 id "L12" 记一份。
    member_link_copies: Dict[str, int] = field(default_factory=dict)
    tree_links_at_send: List[str] = field(default_factory=list)
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "seq": self.seq,
            "id": self.id,
            "src_host": self.src_host,
            "dst_host": self.dst_host,
            "src_host_name": topo.HOST_BY_ID[self.src_host].name,
            "dst_host_name": topo.HOST_BY_ID[self.dst_host].name,
            "src_mac": self.src_mac,
            "dst_mac": self.dst_mac,
            "started_at": self.started_at,
            "events": self.events,
            "receipts": self.receipts,
            "traversed_links": self.traversed_links,
            "routes": self.routes,
            "delivered": self.delivered,
            "accept_count": self.accept_count,
            "flood_link_copies": self.flood_link_copies,
            "unicast_link_copies": self.unicast_link_copies,
            "member_link_copies": self.member_link_copies,
            "tree_links_at_send": self.tree_links_at_send,
            "error": self.error,
        }


# ---------------------------------------------------------------------------
# 网络状态
# ---------------------------------------------------------------------------


class Network:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.reset()

    # ----- 生命周期 --------------------------------------------------------

    def reset(self) -> None:
        with self._lock:
            # 逻辑链路状态（L12 为聚合口，其 up 由成员状态派生并在拔插时同步）
            self.link_up: Dict[str, bool] = {l.id: True for l in topo.LINKS}
            # 聚合口成员物理线状态（仅 L12a/L12b）
            self.member_up: Dict[str, bool] = {m.id: True for m in topo.MEMBER_LINKS}
            self.mac_tables: Dict[str, Dict[str, MacEntry]] = {
                s.id: {} for s in topo.SWITCHES
            }
            # 计数同时覆盖逻辑链路（L12 聚合口）与成员线（L12a/L12b）：
            # 每次经聚合口转发，逻辑口与实际成员各 +1，故
            # L12.total == L12a.total + L12b.total 恒成立。
            self.link_stats: Dict[str, Dict[str, int]] = {
                l.id: {"flood": 0, "unicast": 0, "total": 0} for l in topo.ALL_LINKS
            }
            self.frames: Deque[FrameRecord] = deque(maxlen=200)
            self.frame_seq = 0
            self.tree: TreePlan = compute_tree(self.link_up)
            self.total_sent = 0
            self.total_delivered = 0
            # 聚合口流分配：(agg_id, src_mac, dst_mac) -> 主成员 id
            # sticky 模式下这是“home 成员”，故障切换不改写它；
            # rebalance 模式下故障切换/接回重分会改写它。
            self.lag_pins: Dict[Tuple[str, str, str], str] = {}
            # 每条流经过聚合口的帧数（用于页面流分配表）
            self.lag_flow_frames: Dict[Tuple[str, str, str], int] = {}
            # 接回成员时的流处理策略，可由页面/API 切换
            self.lag_policy: str = LAG_POLICY_REBALANCE
            self.last_event: Optional[str] = (
                "初始拓扑已加载：三台交换机成环，根桥 SW1；"
                "L12 为 L12a+L12b 双成员聚合口（默认接回即重分策略）"
            )

    # ----- 聚合口（LAG）选路 ------------------------------------------------

    def link_is_up(self, link_id: str) -> bool:
        """任意链路 id（逻辑口/聚合口/成员线/普通线）的在线状态。"""
        if link_id in topo.AGG_OF_MEMBER:
            return bool(self.member_up.get(link_id, False))
        if link_id in topo.MEMBERS_OF_AGG:
            return any(self.member_up.get(m.id, False) for m in topo.MEMBERS_OF_AGG[link_id])
        return bool(self.link_up.get(link_id, False))

    def active_members(self, agg_id: str) -> List[str]:
        return [m.id for m in topo.MEMBERS_OF_AGG.get(agg_id, [])
                if self.member_up.get(m.id, False)]

    def pick_lag_member(
        self, agg_id: str, src_mac: str, dst_mac: str
    ) -> Tuple[Optional[str], str]:
        """为一条经过聚合口的帧选择实际承载成员。

        返回 (成员 id 或 None[聚合口全断], 决策原因)。
        不变量：成员状态不变时，同一 (agg, src MAC, dst MAC) 恒选同一成员。
        """
        key = (agg_id, src_mac.upper(), dst_mac.upper())
        all_members = [m.id for m in topo.MEMBERS_OF_AGG.get(agg_id, [])]
        active = [m for m in all_members if self.member_up.get(m, False)]
        if not active:
            return None, "agg-down"

        pin = self.lag_pins.get(key)
        if pin is not None and pin in active:
            return pin, "pinned"

        idx = flow_member_hash(*key) % len(active)
        chosen = active[idx]
        if pin is None:
            # 新流：哈希分配并记录主成员
            self.lag_pins[key] = chosen
            return chosen, "new-hash"

        # 主成员已离线（本拓扑每个聚合口恰有 2 成员，此时 active 只剩一条）
        if self.lag_policy == LAG_POLICY_REBALANCE:
            # 重分模式：把该流重钉到存活成员，接回时再统一重哈希
            self.lag_pins[key] = chosen
            return chosen, "failover-repin"
        # sticky 模式：保留 home pin，本次临时走存活成员
        return chosen, "failover"

    def rebalance_lag(self, agg_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """按当前在线成员对已记录的流重新哈希，返回发生成员变更的流清单。"""
        aggs = [agg_id] if agg_id else list(topo.MEMBERS_OF_AGG.keys())
        changed: List[Dict[str, Any]] = []
        for aid in aggs:
            active = self.active_members(aid)
            if not active:
                continue
            for key, old_member in list(self.lag_pins.items()):
                if key[0] != aid:
                    continue
                new_member = active[flow_member_hash(*key) % len(active)]
                if new_member != old_member:
                    self.lag_pins[key] = new_member
                    changed.append({
                        "aggregate": aid,
                        "src_mac": key[1],
                        "dst_mac": key[2],
                        "old_member": old_member,
                        "new_member": new_member,
                    })
        return changed

    def set_lag_policy(self, policy: str) -> Dict[str, Any]:
        with self._lock:
            if policy not in LAG_POLICIES:
                raise ValueError(f"未知聚合策略 {policy!r}，可选：{LAG_POLICIES}")
            self.lag_policy = policy
            rebalanced: List[Dict[str, Any]] = []
            if policy == LAG_POLICY_REBALANCE:
                # 切到“重分”立即对现有流执行一次再均衡
                rebalanced = self.rebalance_lag()
            self.last_event = (
                f"L12 聚合口接回策略已切换为「{'重分已有流' if policy == LAG_POLICY_REBALANCE else '已有流留在原成员'}」"
                + (f"；立即重分使 {len(rebalanced)} 条流改走成员" if rebalanced else "")
            )
            return {"policy": policy, "rebalanced_count": len(rebalanced),
                    "rebalanced": rebalanced, "event": self.last_event}

    # ----- 树 / 表项有效性 -------------------------------------------------

    def recompute_tree(self) -> TreePlan:
        self.tree = compute_tree(self.link_up)
        return self.tree

    def entry_staleness(
        self, sw_id: str, entry: MacEntry
    ) -> Tuple[bool, Optional[str]]:
        """判断某 MAC 表项在当前转发树下是否仍可用于单播。

        返回 (is_stale, reason)。判定只依赖当前拓扑/树与表项端口，
        目的主机真实挂载位置是内置拓扑的已知事实（模拟内核视角）。
        """
        port = entry.port
        tree = self.tree

        # 主机接入端口表项：只可能是本机直连主机
        if port in topo.HOST_BY_ID:
            h = topo.HOST_BY_ID[port]
            if h.switch_id == sw_id:
                return False, None
            return True, f"接入端口 {port} 不属于交换机 {sw_id}"

        # 互联端口（MAC 表中只可能是逻辑链路 id：聚合口 L12 或普通线 L13/L23）
        if port not in topo.LINK_BY_ID:
            return True, f"未知端口 {port}"
        link = topo.LINK_BY_ID[port]
        if not self.link_is_up(port):
            if port in topo.MEMBERS_OF_AGG:
                down = [m.id for m in topo.MEMBERS_OF_AGG[port]
                        if not self.member_up.get(m.id, False)]
                return True, (
                    f"聚合口 {port} 的全部成员（{', '.join(down)}）均已拔下，"
                    f"聚合口 {port} 逻辑端口 down"
                )
            if port in topo.AGG_OF_MEMBER:
                return True, f"聚合成员线 {port} 已拔线（所属聚合口仍由其他成员承载）"
            return True, f"互联线 {port} 已拔线（端口 down）"
        role = tree.role_of(sw_id, port)
        if role == ROLE_BLOCKING:
            return True, f"端口 {port} 在当前树中为阻塞端口（BLOCKING）"
        if port not in tree.tree_links:
            return True, f"端口 {port} 不在当前转发树上"

        # 端口虽在树上，还要看它是否仍是“到目的主机所在交换机”的首跳
        dst_host = topo.HOST_BY_MAC.get(entry.mac.upper())
        if dst_host is not None:
            dst_sw = dst_host.switch_id
            if dst_sw == sw_id:
                # 目的主机其实直连本机，但表项却指向互联口 -> 不一致
                return True, f"{entry.mac} 实际直连本机，表项端口 {port} 无效"
            first = tree.next_hop_link(sw_id, dst_sw)
            if first != port:
                cur_path = self._path_text(sw_id, dst_sw)
                return (
                    True,
                    f"换树后到 {dst_host.name}（{dst_sw}）的首跳已变为 {first}，"
                    f"旧表项仍指向 {port}（该端口当前仍可转发，但方向已过时）；"
                    f"当前树路径：{cur_path}",
                )
        return False, None

    def _path_text(self, src_sw: str, dst_sw: str) -> str:
        """可读的树上路径，如 SW1-L13-SW3-L23-SW2。"""
        if src_sw == dst_sw:
            return src_sw
        tree = self.tree
        prev: Dict[str, Optional[Tuple[str, str]]] = {src_sw: None}
        q = [src_sw]
        while q:
            cur = q.pop(0)
            if cur == dst_sw:
                break
            for l in topo.LINKS_AT_SWITCH[cur]:
                if l.id not in tree.tree_links:
                    continue
                nxt = topo.other_end(l, cur)
                if nxt not in prev:
                    prev[nxt] = (cur, l.id)
                    q.append(nxt)
        if dst_sw not in prev:
            return f"{src_sw} → 不可达 {dst_sw}"
        parts: List[str] = [dst_sw]
        cur = dst_sw
        while prev[cur] is not None:
            parent, lid = prev[cur]  # type: ignore[misc]
            parts.append(lid)
            parts.append(parent)
            cur = parent
        return "-".join(reversed(parts))

    def stale_entries(self) -> List[Tuple[str, MacEntry, str]]:
        out: List[Tuple[str, MacEntry, str]] = []
        for sw_id, table in self.mac_tables.items():
            for mac, e in table.items():
                stale, reason = self.entry_staleness(sw_id, e)
                if stale:
                    out.append((sw_id, e, reason or "失效"))
        return out

    # ----- 操作 API --------------------------------------------------------

    def toggle_link(self, link_id: str, up: Optional[bool] = None) -> Dict[str, Any]:
        with self._lock:
            # ---- 聚合成员线（L12a / L12b）：独立拔插，不改变逻辑树结构 ----
            if link_id in topo.AGG_OF_MEMBER:
                agg_id = topo.AGG_OF_MEMBER[link_id]
                if up is None:
                    self.member_up[link_id] = not self.member_up[link_id]
                else:
                    self.member_up[link_id] = bool(up)
                member_on = self.member_up[link_id]
                agg_was_up = self.link_up[agg_id]
                self.link_up[agg_id] = any(
                    self.member_up[m.id] for m in topo.MEMBERS_OF_AGG[agg_id]
                )
                rebalanced: List[Dict[str, Any]] = []
                if member_on and self.lag_policy == LAG_POLICY_REBALANCE:
                    # 接回且策略为“重分”：立即按两成员重新哈希已有流
                    rebalanced = self.rebalance_lag(agg_id)
                old_tree = set(self.tree.tree_links)
                new_tree = self.recompute_tree()
                changed = old_tree != set(new_tree.tree_links)
                stale = self.stale_entries()
                if member_on:
                    event = (
                        f"聚合成员 {link_id} 已接回（聚合口 {agg_id} 现有 "
                        f"{len(self.active_members(agg_id))} 条在线成员）；"
                        + ("已按「重分」策略重新均衡已有流 "
                           f"{len(rebalanced)} 条，接回成员参与新流分配"
                           if self.lag_policy == LAG_POLICY_REBALANCE else
                           "按「留在原成员」策略，已有流保持原主成员，"
                           "接回成员仅参与新流分配")
                    )
                else:
                    survivors = self.active_members(agg_id)
                    if survivors:
                        event = (
                            f"聚合成员 {link_id} 已拔下；聚合口 {agg_id} 仍在线，"
                            f"经过 {agg_id} 的帧全部改走剩余成员 {survivors[0]}；"
                            f"生成树与 MAC 表仍按聚合口 {agg_id} 工作"
                        )
                    else:
                        event = (
                            f"聚合成员 {link_id} 已拔下，且另一成员也不在线；"
                            f"聚合口 {agg_id} 两条成员全断，判为断开，转发树重算"
                        )
                self.last_event = event
                return {
                    "link_id": link_id,
                    "kind": "member",
                    "aggregate": agg_id,
                    "up": member_on,
                    "aggregate_up": self.link_up[agg_id],
                    "aggregate_was_up": agg_was_up,
                    "tree_changed": changed,
                    "tree_links": sorted(new_tree.tree_links),
                    "stale_count": len(stale),
                    "lag_policy": self.lag_policy,
                    "lag_rebalanced": rebalanced,
                    "event": event,
                }

            # ---- 逻辑链路（L12 聚合口整体 / L13 / L23 普通线）----
            if link_id not in topo.LINK_BY_ID:
                raise KeyError(link_id)
            old_tree = set(self.tree.tree_links)
            rebalanced = []
            if link_id in topo.MEMBERS_OF_AGG:
                # 对聚合口整体拔插：等价于把其所有成员置为同一状态
                if up is None:
                    target = not self.link_up[link_id]
                else:
                    target = bool(up)
                for m in topo.MEMBERS_OF_AGG[link_id]:
                    self.member_up[m.id] = target
                self.link_up[link_id] = target
                if target and self.lag_policy == LAG_POLICY_REBALANCE:
                    rebalanced = self.rebalance_lag(link_id)
            else:
                if up is None:
                    self.link_up[link_id] = not self.link_up[link_id]
                else:
                    self.link_up[link_id] = bool(up)
            new_tree = self.recompute_tree()
            changed = old_tree != set(new_tree.tree_links)
            stale = self.stale_entries()
            self.last_event = (
                f"互联线 {link_id} 已{'接回' if self.link_up[link_id] else '拔下'}；"
                f"转发树{'发生变化' if changed else '保持不变'}，"
                f"当前失效 MAC 表项 {len(stale)} 条（保留未删）"
                + (f"；聚合口重分 {len(rebalanced)} 条流" if rebalanced else "")
            )
            return {
                "link_id": link_id,
                "kind": "aggregate" if link_id in topo.MEMBERS_OF_AGG else "single",
                "up": self.link_up[link_id],
                "tree_changed": changed,
                "tree_links": sorted(new_tree.tree_links),
                "stale_count": len(stale),
                "lag_rebalanced": rebalanced,
                "event": self.last_event,
            }

    def clear_mac(self, switch_id: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            if switch_id is None:
                removed = sum(len(t) for t in self.mac_tables.values())
                self.mac_tables = {s.id: {} for s in topo.SWITCHES}
                scope = "全部交换机"
            else:
                if switch_id not in self.mac_tables:
                    raise KeyError(switch_id)
                removed = len(self.mac_tables[switch_id])
                self.mac_tables[switch_id] = {}
                scope = switch_id
            self.last_event = f"已清空 {scope} 的 MAC 表（删除 {removed} 条）"
            return {"removed": removed, "scope": scope, "event": self.last_event}

    def prune_stale(self) -> Dict[str, Any]:
        with self._lock:
            removed: List[Dict[str, str]] = []
            for sw_id, table in self.mac_tables.items():
                for mac in list(table.keys()):
                    e = table[mac]
                    stale, reason = self.entry_staleness(sw_id, e)
                    if stale:
                        removed.append(
                            {"switch": sw_id, "mac": mac, "port": e.port, "reason": reason}
                        )
                        del table[mac]
            self.last_event = f"已只删除失效 MAC 表项 {len(removed)} 条"
            return {"removed_count": len(removed), "removed": removed, "event": self.last_event}

    # ----- 发帧模拟 --------------------------------------------------------

    def send_frame(self, src_id: str, dst_id: str) -> FrameRecord:
        with self._lock:
            if src_id not in topo.HOST_BY_ID:
                raise KeyError(src_id)
            if dst_id not in topo.HOST_BY_ID:
                raise KeyError(dst_id)
            if src_id == dst_id:
                raise ValueError("源主机与目的主机不能相同")

            self.frame_seq += 1
            seq = self.frame_seq
            src = topo.HOST_BY_ID[src_id]
            dst = topo.HOST_BY_ID[dst_id]
            rec = FrameRecord(
                seq=seq,
                id=f"F{seq:04d}-{uuid.uuid4().hex[:6]}",
                src_host=src_id,
                dst_host=dst_id,
                src_mac=src.mac.upper(),
                dst_mac=dst.mac.upper(),
                started_at=time.time(),
                tree_links_at_send=sorted(self.tree.tree_links),
            )
            self.total_sent += 1

            host_received: Set[str] = set()
            accepted_hosts: List[str] = []
            # 防止同一 (交换机, 入端口) 副本被重复处理
            processed: Set[Tuple[str, str]] = set()

            def log(ev: Dict[str, Any]) -> None:
                ev["n"] = len(rec.events) + 1
                rec.events.append(ev)

            def learn(sw_id: str, ingress_port: str) -> MacEntry:
                table = self.mac_tables[sw_id]
                mac = rec.src_mac
                # 从聚合成员口进入时，MAC 表按【聚合逻辑口】学习（与真实 LAG 一致）
                learn_port = topo.logical_port(ingress_port)
                via_member = ingress_port if learn_port != ingress_port else None
                e = table.get(mac)
                if e is None:
                    e = MacEntry(mac=mac, port=learn_port, learned_frame=seq, last_frame=seq)
                    table[mac] = e
                    action = f"学习源 MAC {mac} → 端口 {learn_port}"
                    if via_member:
                        action += f"（帧从聚合口 {learn_port} 的成员 {via_member} 进入，按聚合口记录）"
                    log({
                        "type": "learn",
                        "switch": sw_id,
                        "switch_name": topo.SWITCH_BY_ID[sw_id].name,
                        "ingress_port": ingress_port,
                        "learn_port": learn_port,
                        "via_member": via_member,
                        "ingress_label": topo.port_label(sw_id, ingress_port),
                        "mac": mac,
                        "action": action,
                    })
                else:
                    changed = e.port != learn_port
                    e.port = learn_port
                    e.last_frame = seq
                    e.learn_count += 1
                    action = f"刷新源 MAC {mac} → 端口 {learn_port}"
                    if via_member:
                        action += f"（本帧从成员 {via_member} 进入，仍记聚合口 {learn_port}）"
                    if changed:
                        action += "（端口已更新，旧表项被覆盖）"
                    log({
                        "type": "learn",
                        "switch": sw_id,
                        "switch_name": topo.SWITCH_BY_ID[sw_id].name,
                        "ingress_port": ingress_port,
                        "learn_port": learn_port,
                        "via_member": via_member,
                        "ingress_label": topo.port_label(sw_id, ingress_port),
                        "mac": mac,
                        "action": action,
                        "port_changed": changed,
                    })
                return e

            def deliver_host(host_id: str, chain: List[str]) -> None:
                h = topo.HOST_BY_ID[host_id]
                dup = host_id in host_received
                host_received.add(host_id)
                accepted = h.mac.upper() == rec.dst_mac
                if accepted:
                    accepted_hosts.append(host_id)
                    rec.accept_count += 1
                    rec.delivered = True
                    rec.routes.append({
                        "host": host_id,
                        "host_name": h.name,
                        "mac": h.mac,
                        "chain": list(chain),
                        "chain_text": " → ".join(chain),
                    })
                rec.receipts.append({
                    "host_id": host_id,
                    "host_name": h.name,
                    "mac": h.mac,
                    "received_copy": True,
                    "accepted": accepted,
                    "duplicate_blocked": dup,
                    "route": list(chain),
                    "route_text": " → ".join(chain),
                })
                log({
                    "type": "host_recv",
                    "host": host_id,
                    "host_name": h.name,
                    "mac": h.mac,
                    "accepted": accepted,
                    "duplicate_blocked": dup,
                    "route_text": " → ".join(chain),
                    "result": ("目的主机收帧" if accepted else "收到副本但目的 MAC 不符，网卡丢弃"),
                })

            def cross_link(logical_id: str, from_sw: str, kind: str, chain: List[str]) -> None:
                """经过一条【逻辑】互联端口转发。

                logical_id 可能是普通线（L13/L23）或聚合口（L12）。
                聚合口只作为一个逻辑出口：本函数按流选出唯一成员物理线，
                因此泛洪经过聚合口也只产生一个成员副本（不会两成员各发一份）。
                chain 末尾为当前（发出）交换机的可读名；本函数把实际承载
                链路与对端交换机追加进副本路径后继续投递。
                """
                logical = topo.LINK_BY_ID[logical_id]
                to_sw = topo.other_end(logical, from_sw)

                member_id: Optional[str] = None
                select_reason: Optional[str] = None
                if logical.kind == "aggregate":
                    member_id, select_reason = self.pick_lag_member(
                        logical_id, rec.src_mac, rec.dst_mac
                    )
                    if member_id is None:
                        log({
                            "type": "link_skip", "link": logical_id, "from": from_sw,
                            "reason": f"聚合口 {logical_id} 两个成员均已拔下，无法发送",
                        })
                        return
                    flow_key = (logical_id, rec.src_mac.upper(), rec.dst_mac.upper())
                    self.lag_flow_frames[flow_key] = self.lag_flow_frames.get(flow_key, 0) + 1
                    log({
                        "type": "lag_select",
                        "aggregate": logical_id,
                        "member": member_id,
                        "member_name": topo.LINK_BY_ID[member_id].name,
                        "from_switch": from_sw,
                        "src_mac": rec.src_mac,
                        "dst_mac": rec.dst_mac,
                        "flow": f"{src.name}→{dst.name}",
                        "reason": select_reason,
                        "reason_cn": LAG_REASON_CN.get(select_reason, select_reason or ""),
                        "action": (
                            f"聚合口 {logical_id} 按流 "
                            f"{rec.src_mac} → {rec.dst_mac} 选择成员 {member_id} "
                            f"承载本帧（{LAG_REASON_CN.get(select_reason, select_reason or '')}）"
                        ),
                    })
                    physical_id = member_id
                    physical_name = topo.LINK_BY_ID[member_id].name
                else:
                    if not self.link_is_up(logical_id):
                        log({
                            "type": "link_skip", "link": logical_id, "from": from_sw,
                            "reason": "链路断开，无法发送",
                        })
                        return
                    physical_id = logical_id
                    physical_name = logical.name

                # 计数：逻辑口（L12 聚合）与实际成员（L12a/L12b）各 +1，
                # 普通线两者相同。保证成员帧数之和 == 聚合口汇总。
                log_stats = self.link_stats[logical_id]
                log_stats[kind] += 1
                log_stats["total"] += 1
                if physical_id != logical_id:
                    mem_stats = self.link_stats[physical_id]
                    mem_stats[kind] += 1
                    mem_stats["total"] += 1

                if kind == "flood":
                    rec.flood_link_copies[logical_id] = rec.flood_link_copies.get(logical_id, 0) + 1
                else:
                    rec.unicast_link_copies[logical_id] = rec.unicast_link_copies.get(logical_id, 0) + 1
                if physical_id != logical_id:
                    rec.member_link_copies[physical_id] = (
                        rec.member_link_copies.get(physical_id, 0) + 1
                    )

                rec.traversed_links.append({
                    "link": physical_id,                 # 实际承载的物理/成员链路
                    "link_name": physical_name,
                    "logical_link": logical_id,         # 逻辑端口（聚合口或普通线）
                    "aggregate": logical_id if logical.kind == "aggregate" else None,
                    "is_aggregate_member": logical.kind == "aggregate",
                    "member_select_reason": select_reason,
                    "from_switch": from_sw,
                    "to_switch": to_sw,
                    "kind": kind,
                    "frame_seq": seq,
                })

                if logical.kind == "aggregate":
                    detail = (
                        f"{'泛洪' if kind == 'flood' else '单播'}帧从 "
                        f"{topo.SWITCH_BY_ID[from_sw].name} 经聚合口 {logical_id} "
                        f"的成员 {physical_id} 发往 {topo.SWITCH_BY_ID[to_sw].name}；"
                        f"聚合口 {logical_id} 与成员 {physical_id} 计数各 +1"
                    )
                elif kind == "flood":
                    detail = (
                        f"泛洪帧从 {topo.SWITCH_BY_ID[from_sw].name} 经 {logical_id} "
                        f"发往 {topo.SWITCH_BY_ID[to_sw].name}；{logical_id} 泛洪计数 +1"
                    )
                else:
                    detail = (
                        f"单播帧从 {topo.SWITCH_BY_ID[from_sw].name} 经 {logical_id} "
                        f"发往 {topo.SWITCH_BY_ID[to_sw].name}"
                    )
                log({
                    "type": "egress_link",
                    "link": logical_id,
                    "logical_link": logical_id,
                    "member": physical_id if physical_id != logical_id else None,
                    "link_name": logical.name,
                    "from_switch": from_sw,
                    "to_switch": to_sw,
                    "kind": kind,
                    "counter_after": dict(log_stats),
                    "member_counter_after": (
                        dict(self.link_stats[physical_id]) if physical_id != logical_id else None
                    ),
                    "detail": detail,
                })
                next_chain = chain + [physical_id, topo.SWITCH_BY_ID[to_sw].name]
                arrive(to_sw, physical_id, next_chain, kind)

            def arrive(sw_id: str, ingress_port: str, chain: List[str], _via_kind: str) -> None:
                guard_key = (sw_id, ingress_port)
                if guard_key in processed:
                    # 理论上树泛洪不会触发；触发说明出现环路，直接拦截并记录
                    log({
                        "type": "loop_guard",
                        "switch": sw_id,
                        "ingress_port": ingress_port,
                        "action": "同一 (交换机,入端口) 副本重复到达，环路守卫丢弃",
                    })
                    return
                processed.add(guard_key)

                sw = topo.SWITCH_BY_ID[sw_id]
                log({
                    "type": "switch_ingress",
                    "switch": sw_id,
                    "switch_name": sw.name,
                    "ingress_port": ingress_port,
                    "ingress_label": topo.port_label(sw_id, ingress_port),
                    "chain_text": " → ".join(chain),
                })

                # 1) 按入端口学习源 MAC
                learn(sw_id, ingress_port)

                # 2) 查目的 MAC
                entry = self.mac_tables[sw_id].get(rec.dst_mac)
                if entry is not None:
                    stale, reason = self.entry_staleness(sw_id, entry)
                else:
                    stale, reason = False, None

                if entry is not None and not stale:
                    # 命中且有效 -> 单播
                    entry.hits += 1
                    out_port = entry.port
                    log({
                        "type": "lookup",
                        "switch": sw_id,
                        "switch_name": sw.name,
                        "dst_mac": rec.dst_mac,
                        "hit": True,
                        "stale": False,
                        "egress_port": out_port,
                        "egress_label": topo.port_label(sw_id, out_port),
                        "decision": "命中有效表项 → 单播",
                    })
                    if out_port in topo.HOST_BY_ID:
                        h = topo.HOST_BY_ID[out_port]
                        if h.switch_id != sw_id:
                            # 不应发生：表项有效性检查已覆盖
                            log({"type": "error", "message": "单播出口主机不属于本机"})
                            return
                        deliver_host(out_port, chain + [h.name])
                    else:
                        cross_link(out_port, sw_id, "unicast", chain)
                    return

                # 未命中，或命中但过期 -> 沿当前树泛洪
                if entry is None:
                    decision = "未命中 → 沿当前转发树泛洪"
                    lookup_status = "miss"
                    detail = f"MAC 表无 {rec.dst_mac} 表项"
                else:
                    decision = "旧表项已失效 → 不按旧端口单播，改沿当前转发树泛洪"
                    lookup_status = "stale-hit"
                    detail = reason or "表项失效"
                log({
                    "type": "lookup",
                    "switch": sw_id,
                    "switch_name": sw.name,
                    "dst_mac": rec.dst_mac,
                    "hit": entry is not None,
                    "stale": entry is not None and stale,
                    "stale_reason": reason,
                    "entry_port": entry.port if entry else None,
                    "entry_port_label": (
                        topo.port_label(sw_id, entry.port) if entry else None
                    ),
                    "lookup_status": lookup_status,
                    "decision": decision,
                    "detail": detail,
                })

                # 泛洪出口：本机所有转发端口，除入端口。
                # 注意入端口可能是聚合成员物理口（L12a），而树端口是聚合逻辑口
                # （L12），需按逻辑端口归一化后排除，避免把副本从同一聚合口回发。
                ingress_logical = topo.logical_port(ingress_port)
                egress_ports: List[Tuple[str, str]] = []  # (port, kind-dest)
                for h in topo.HOSTS_ON_SWITCH[sw_id]:
                    if h.port == ingress_port or h.port == ingress_logical:
                        continue
                    egress_ports.append((h.port, "host"))
                for lid in self.tree.tree_ports_of(sw_id):
                    if lid == ingress_port or lid == ingress_logical:
                        continue
                    egress_ports.append((lid, "link"))

                log({
                    "type": "flood",
                    "switch": sw_id,
                    "switch_name": sw.name,
                    "egress_ports": [
                        {
                            "port": p,
                            "label": topo.port_label(sw_id, p),
                            "dest_kind": k,
                        }
                        for p, k in egress_ports
                    ],
                    "decision": f"泛洪副本数 {len(egress_ports)}（已排除入端口 {ingress_port}）",
                })

                for out_port, kind in egress_ports:
                    if kind == "host":
                        deliver_host(out_port, chain + [topo.HOST_BY_ID[out_port].name])
                    else:
                        cross_link(out_port, sw_id, "flood", chain)

            # 源主机把帧注入其接入交换机（入端口 = 源主机端口）
            src_sw = src.switch_id
            arrive(
                src_sw,
                src.port,
                [src.name, topo.SWITCH_BY_ID[src_sw].name],
                "inject",
            )

            # 汇总守卫：目的主机必须恰好收一次
            dst_receipts = [r for r in rec.receipts if r["host_id"] == dst_id]
            rec.accept_count = sum(1 for r in dst_receipts if r["accepted"])
            if rec.accept_count > 1:
                rec.error = f"目的主机 {dst_id} 收到 {rec.accept_count} 次，违反每帧最多一次"
                log({"type": "loop_guard", "message": rec.error})
            if rec.delivered:
                self.total_delivered += 1

            self.frames.append(rec)
            self.last_event = (
                f"帧 {rec.id}：{src.name} → {dst.name}，"
                f"{'已送达（目标收 1 次）' if rec.delivered else '未送达（可能不可达）'}；"
                f"互联线泛洪副本 "
                f"{sum(rec.flood_link_copies.values())} 个"
            )
            return rec

    # ----- 快照 ------------------------------------------------------------

    def snapshot(self, frame_limit: int = 60) -> Dict[str, Any]:
        with self._lock:
            tree = self.tree
            links_out = []
            for l in topo.LINKS:
                roles = {
                    l.a: tree.role_of(l.a, l.id),
                    l.b: tree.role_of(l.b, l.id),
                }
                row: Dict[str, Any] = {
                    "id": l.id,
                    "name": l.name,
                    "a": l.a,
                    "b": l.b,
                    "a_name": topo.SWITCH_BY_ID[l.a].name,
                    "b_name": topo.SWITCH_BY_ID[l.b].name,
                    "cost": l.cost,
                    "kind": l.kind,
                    "up": self.link_up[l.id],
                    "in_tree": l.id in tree.tree_links,
                    "roles": roles,
                    "stats": dict(self.link_stats[l.id]),
                }
                if l.kind == "aggregate":
                    row["is_aggregate"] = True
                    row["members"] = [
                        {
                            "id": m.id,
                            "name": m.name,
                            "up": self.member_up[m.id],
                            "stats": dict(self.link_stats[m.id]),
                        }
                        for m in topo.MEMBERS_OF_AGG[l.id]
                    ]
                links_out.append(row)

            member_links_out = [
                {
                    "id": m.id,
                    "name": m.name,
                    "aggregate": m.aggregate,
                    "a": m.a,
                    "b": m.b,
                    "cost": m.cost,
                    "up": self.member_up[m.id],
                    "stats": dict(self.link_stats[m.id]),
                }
                for m in topo.MEMBER_LINKS
            ]

            lag_aggregates_out = []
            for agg_id, members in topo.MEMBERS_OF_AGG.items():
                pins_out = []
                for (aid, src_mac, dst_mac), member in self.lag_pins.items():
                    if aid != agg_id:
                        continue
                    src_host = topo.HOST_BY_MAC.get(src_mac.upper())
                    dst_host = topo.HOST_BY_MAC.get(dst_mac.upper())
                    pins_out.append({
                        "aggregate": agg_id,
                        "src_mac": src_mac,
                        "dst_mac": dst_mac,
                        "src_host": src_host.id if src_host else None,
                        "dst_host": dst_host.id if dst_host else None,
                        "src_host_name": src_host.name if src_host else src_mac,
                        "dst_host_name": dst_host.name if dst_host else dst_mac,
                        "member": member,
                        "member_up": self.member_up.get(member, False),
                        "frames": self.lag_flow_frames.get((aid, src_mac.upper(), dst_mac.upper()), 0),
                    })
                pins_out.sort(key=lambda p: (p["src_host"] or "", p["dst_host"] or "", p["src_mac"]))
                lag_aggregates_out.append({
                    "id": agg_id,
                    "name": topo.LINK_BY_ID[agg_id].name,
                    "up": self.link_up[agg_id],
                    "members": [m.id for m in members],
                    "active_members": self.active_members(agg_id),
                    "stats": dict(self.link_stats[agg_id]),
                    "member_stats": {m.id: dict(self.link_stats[m.id]) for m in members},
                    "pins": pins_out,
                })

            switches_out = []
            for s in topo.SWITCHES:
                entries = []
                for e in self.mac_tables[s.id].values():
                    stale, reason = self.entry_staleness(s.id, e)
                    entries.append(e.to_dict(s.id, stale, reason))
                entries.sort(key=lambda x: (x["status"] != "stale", x["mac"]))
                switches_out.append({
                    "id": s.id,
                    "name": s.name,
                    "bridge_id": s.bridge_id,
                    "is_root": s.is_root,
                    "root_path_cost": tree.root_path_cost.get(s.id),
                    "component_root": tree.component_root.get(s.id),
                    "tree_ports": tree.tree_ports_of(s.id),
                    "mac_entries": entries,
                    "mac_count": len(entries),
                    "stale_count": sum(1 for e in entries if e["status"] == "stale"),
                })

            hosts_out = [
                {
                    "id": h.id,
                    "name": h.name,
                    "mac": h.mac,
                    "switch": h.switch_id,
                    "switch_name": topo.SWITCH_BY_ID[h.switch_id].name,
                    "port": h.port,
                }
                for h in topo.HOSTS
            ]

            frames = [f.to_dict() for f in list(self.frames)[-frame_limit:]]
            frames.reverse()  # 最新在前

            return {
                "vlan": topo.VLAN_ID,
                "root": topo.ROOT_SWITCH_ID,
                "root_name": topo.SWITCH_BY_ID[topo.ROOT_SWITCH_ID].name,
                "tree_links": sorted(tree.tree_links),
                "tree_path_text": self._path_text(topo.ROOT_SWITCH_ID, "SW2")
                + " / " + self._path_text(topo.ROOT_SWITCH_ID, "SW3"),
                "links": links_out,
                "member_links": member_links_out,
                "lag": {
                    "policy": self.lag_policy,
                    "policies": list(LAG_POLICIES),
                    "aggregates": lag_aggregates_out,
                },
                "switches": switches_out,
                "hosts": hosts_out,
                "frames": frames,
                "stats": {
                    "frames_sent": self.total_sent,
                    "frames_delivered": self.total_delivered,
                    "frames_undelivered": self.total_sent - self.total_delivered,
                    # 只汇总逻辑链路：L12 聚合口计数已等于两成员之和，
                    # 不能再把成员线加进来，否则会双倍计数。
                    "link_flood_total": sum(
                        self.link_stats[l.id]["flood"] for l in topo.LINKS
                    ),
                    "link_unicast_total": sum(
                        self.link_stats[l.id]["unicast"] for l in topo.LINKS
                    ),
                    "lag_member_frames_total": sum(
                        self.link_stats[m.id]["total"] for m in topo.MEMBER_LINKS
                    ),
                    "stale_entries": len(self.stale_entries()),
                    "mac_entries_total": sum(len(t) for t in self.mac_tables.values()),
                },
                "last_event": self.last_event,
                "server_time": time.time(),
            }
