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
            self.link_up: Dict[str, bool] = {l.id: True for l in topo.LINKS}
            self.mac_tables: Dict[str, Dict[str, MacEntry]] = {
                s.id: {} for s in topo.SWITCHES
            }
            self.link_stats: Dict[str, Dict[str, int]] = {
                l.id: {"flood": 0, "unicast": 0, "total": 0} for l in topo.LINKS
            }
            self.frames: Deque[FrameRecord] = deque(maxlen=200)
            self.frame_seq = 0
            self.tree: TreePlan = compute_tree(self.link_up)
            self.total_sent = 0
            self.total_delivered = 0
            self.last_event: Optional[str] = "初始拓扑已加载：三台交换机成环，根桥 SW1"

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

        # 互联端口
        if port not in topo.LINK_BY_ID:
            return True, f"未知端口 {port}"
        link = topo.LINK_BY_ID[port]
        if not self.link_up.get(port, False):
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
            if link_id not in topo.LINK_BY_ID:
                raise KeyError(link_id)
            old_tree = set(self.tree.tree_links)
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
            )
            return {
                "link_id": link_id,
                "up": self.link_up[link_id],
                "tree_changed": changed,
                "tree_links": sorted(new_tree.tree_links),
                "stale_count": len(stale),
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
                e = table.get(mac)
                if e is None:
                    e = MacEntry(mac=mac, port=ingress_port, learned_frame=seq, last_frame=seq)
                    table[mac] = e
                    log({
                        "type": "learn",
                        "switch": sw_id,
                        "switch_name": topo.SWITCH_BY_ID[sw_id].name,
                        "ingress_port": ingress_port,
                        "ingress_label": topo.port_label(sw_id, ingress_port),
                        "mac": mac,
                        "action": f"学习源 MAC {mac} → 端口 {ingress_port}",
                    })
                else:
                    changed = e.port != ingress_port
                    e.port = ingress_port
                    e.last_frame = seq
                    e.learn_count += 1
                    log({
                        "type": "learn",
                        "switch": sw_id,
                        "switch_name": topo.SWITCH_BY_ID[sw_id].name,
                        "ingress_port": ingress_port,
                        "ingress_label": topo.port_label(sw_id, ingress_port),
                        "mac": mac,
                        "action": (
                            f"刷新源 MAC {mac} → 端口 {ingress_port}"
                            + ("（端口已更新，旧表项被覆盖）" if changed else "")
                        ),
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

            def cross_link(lid: str, from_sw: str, kind: str, chain: List[str]) -> None:
                """chain 末尾为当前（发出）交换机的可读名；本函数把链路与
                对端交换机追加进副本路径后继续投递。"""
                link = topo.LINK_BY_ID[lid]
                to_sw = topo.other_end(link, from_sw)
                if not self.link_up.get(lid, False):
                    log({
                        "type": "link_skip", "link": lid, "from": from_sw,
                        "reason": "链路断开，无法发送",
                    })
                    return
                stats = self.link_stats[lid]
                stats[kind] += 1
                stats["total"] += 1
                if kind == "flood":
                    rec.flood_link_copies[lid] = rec.flood_link_copies.get(lid, 0) + 1
                else:
                    rec.unicast_link_copies[lid] = rec.unicast_link_copies.get(lid, 0) + 1
                rec.traversed_links.append({
                    "link": lid,
                    "link_name": link.name,
                    "from_switch": from_sw,
                    "to_switch": to_sw,
                    "kind": kind,
                    "frame_seq": seq,
                })
                log({
                    "type": "egress_link",
                    "link": lid,
                    "link_name": link.name,
                    "from_switch": from_sw,
                    "to_switch": to_sw,
                    "kind": kind,
                    "counter_after": dict(stats),
                    "detail": (
                        f"{'泛洪' if kind == 'flood' else '单播'}帧从 "
                        f"{topo.SWITCH_BY_ID[from_sw].name} 经 {lid} 发往 "
                        f"{topo.SWITCH_BY_ID[to_sw].name}；{lid} 泛洪计数 +1"
                        if kind == "flood"
                        else f"单播帧从 {topo.SWITCH_BY_ID[from_sw].name} 经 {lid} 发往 {topo.SWITCH_BY_ID[to_sw].name}"
                    ),
                })
                next_chain = chain + [lid, topo.SWITCH_BY_ID[to_sw].name]
                arrive(to_sw, lid, next_chain, kind)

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

                # 泛洪出口：本机所有转发端口，除入端口
                egress_ports: List[Tuple[str, str]] = []  # (port, kind-dest)
                for h in topo.HOSTS_ON_SWITCH[sw_id]:
                    if h.port == ingress_port:
                        continue
                    egress_ports.append((h.port, "host"))
                for lid in self.tree.tree_ports_of(sw_id):
                    if lid == ingress_port:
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
                links_out.append({
                    "id": l.id,
                    "name": l.name,
                    "a": l.a,
                    "b": l.b,
                    "a_name": topo.SWITCH_BY_ID[l.a].name,
                    "b_name": topo.SWITCH_BY_ID[l.b].name,
                    "cost": l.cost,
                    "up": self.link_up[l.id],
                    "in_tree": l.id in tree.tree_links,
                    "roles": roles,
                    "stats": dict(self.link_stats[l.id]),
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
                "switches": switches_out,
                "hosts": hosts_out,
                "frames": frames,
                "stats": {
                    "frames_sent": self.total_sent,
                    "frames_delivered": self.total_delivered,
                    "frames_undelivered": self.total_sent - self.total_delivered,
                    "link_flood_total": sum(s["flood"] for s in self.link_stats.values()),
                    "link_unicast_total": sum(s["unicast"] for s in self.link_stats.values()),
                    "stale_entries": len(self.stale_entries()),
                    "mac_entries_total": sum(len(t) for t in self.mac_tables.values()),
                },
                "last_event": self.last_event,
                "server_time": time.time(),
            }
