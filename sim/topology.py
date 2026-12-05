"""单 VLAN 环网演练：内置拓扑定义。

三台交换机成环（SW1-SW2-SW3），每台接两台主机，共 6 台主机。
根桥固定为 SW1；互联链路带成本，转发树由 STP 式选举（根路径成本 +
桥 ID  Tie-break）算出。

所有 MAC 均为内置演练地址，页面上不可改拓扑，只可拔插互联线。

L12 是一个**聚合口（LAG/EtherChannel 式）**：逻辑聚合口 id 仍为
``L12``（生成树把它当作一个端口、MAC 表项也记 ``L12``），其下有两条
可独立拔插的并行成员线 ``L12a`` / ``L12b``。两成员在线时内核按
(源 MAC, 目的 MAC) 流哈希把不同主机对分到不同成员；同一流在成员状态
不变时固定走同一成员；聚合口泛洪只选一个成员发一份；任一成员在线则
聚合口在线，两条全断才判 L12 断开。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

VLAN_ID = 1
ROOT_SWITCH_ID = "SW1"

# 端口命名约定：
#   主机接入端口 id == 主机 id（如 "H1"），在所属交换机的端口表里即 "H1"
#   普通互联端口 id == 互联链路 id（如 "L13"），链路两端交换机各自用同一个链路 id
#   聚合口逻辑端口 id == 聚合链路 id（如 "L12"）：STP 树与 MAC 表只认这个逻辑口
#   聚合成员物理端口 id == 成员链路 id（如 "L12a"）：仅用于实际选路与成员计数
# 这样 MAC 表项里的 port 在“本机交换机”上下文内唯一，且永远指向聚合口。


@dataclass(frozen=True)
class SwitchSpec:
    id: str
    name: str
    bridge_id: str
    is_root: bool = False


@dataclass(frozen=True)
class HostSpec:
    id: str
    name: str
    mac: str
    switch_id: str
    port: str  # 接入端口 id（等于主机 id）


@dataclass(frozen=True)
class LinkSpec:
    id: str
    name: str
    a: str  # 一端交换机 id
    b: str  # 另一端交换机 id
    cost: int = 1
    # "single"：普通互联线；"aggregate"：聚合口逻辑链路（STP/MAC 用）；
    # "member"：聚合口下的物理成员线（可独立拔插、独立计数）
    kind: str = "single"
    aggregate: Optional[str] = None       # member 专用：所属聚合口 id
    members: Tuple[str, ...] = ()         # aggregate 专用：成员链路 id 列表


SWITCHES: List[SwitchSpec] = [
    SwitchSpec("SW1", "S1 根桥", "00:11:22:33:44:01", is_root=True),
    SwitchSpec("SW2", "S2", "00:11:22:33:44:02"),
    SwitchSpec("SW3", "S3", "00:11:22:33:44:03"),
]

HOSTS: List[HostSpec] = [
    HostSpec("H1", "主机 H1", "AA:BB:CC:00:00:01", "SW1", "H1"),
    HostSpec("H2", "主机 H2", "AA:BB:CC:00:00:02", "SW1", "H2"),
    HostSpec("H3", "主机 H3", "AA:BB:CC:00:00:03", "SW2", "H3"),
    HostSpec("H4", "主机 H4", "AA:BB:CC:00:00:04", "SW2", "H4"),
    HostSpec("H5", "主机 H5", "AA:BB:CC:00:00:05", "SW3", "H5"),
    HostSpec("H6", "主机 H6", "AA:BB:CC:00:00:06", "SW3", "H6"),
]

# 逻辑链路：转发树只在这些链路上选举。L12 是聚合口（逻辑上仍是一条边、
# 一个 STP 端口），其物理成员在 MEMBER_LINKS 中定义。
LINKS: List[LinkSpec] = [
    LinkSpec(
        "L12", "S1↔S2 聚合口（成员 L12a + L12b）", "SW1", "SW2", cost=1,
        kind="aggregate", members=("L12a", "L12b"),
    ),
    LinkSpec("L13", "S1↔S3 互联线", "SW1", "SW3", cost=1),
    LinkSpec("L23", "S2↔S3 环回备用线", "SW2", "SW3", cost=1),
]

# L12 的两条并行物理成员线：端点与 L12 相同，可分别拔插、分别计数。
MEMBER_LINKS: List[LinkSpec] = [
    LinkSpec("L12a", "L12 聚合成员 A（S1↔S2 并行线）", "SW1", "SW2", cost=1,
             kind="member", aggregate="L12"),
    LinkSpec("L12b", "L12 聚合成员 B（S1↔S2 并行线）", "SW1", "SW2", cost=1,
             kind="member", aggregate="L12"),
]

ALL_LINKS: List[LinkSpec] = list(LINKS) + list(MEMBER_LINKS)

SWITCH_BY_ID: Dict[str, SwitchSpec] = {s.id: s for s in SWITCHES}
HOST_BY_ID: Dict[str, HostSpec] = {h.id: h for h in HOSTS}
HOST_BY_MAC: Dict[str, HostSpec] = {h.mac.upper(): h for h in HOSTS}
LINK_BY_ID: Dict[str, LinkSpec] = {l.id: l for l in ALL_LINKS}
LOGICAL_LINK_BY_ID: Dict[str, LinkSpec] = {l.id: l for l in LINKS}
MEMBER_LINK_BY_ID: Dict[str, LinkSpec] = {l.id: l for l in MEMBER_LINKS}

# 聚合口 id -> 成员 LinkSpec（保持定义顺序 L12a, L12b）
MEMBERS_OF_AGG: Dict[str, List[LinkSpec]] = {}
# 成员 id -> 所属聚合口 id
AGG_OF_MEMBER: Dict[str, str] = {}
for _m in MEMBER_LINKS:
    assert _m.aggregate is not None
    MEMBERS_OF_AGG.setdefault(_m.aggregate, []).append(_m)
    AGG_OF_MEMBER[_m.id] = _m.aggregate

# 每台交换机上的接入主机
HOSTS_ON_SWITCH: Dict[str, List[HostSpec]] = {}
for _h in HOSTS:
    HOSTS_ON_SWITCH.setdefault(_h.switch_id, []).append(_h)

# 每台交换机 incident 的【逻辑】互联链路（STP 树/泛洪出口用；
# 聚合口只出现一次，成员线不参与树选举）
LINKS_AT_SWITCH: Dict[str, List[LinkSpec]] = {s.id: [] for s in SWITCHES}
for _l in LINKS:
    LINKS_AT_SWITCH[_l.a].append(_l)
    LINKS_AT_SWITCH[_l.b].append(_l)


def other_end(link: LinkSpec, switch_id: str) -> str:
    """返回链路 link 上相对于 switch_id 的对端交换机 id。"""
    if link.a == switch_id:
        return link.b
    if link.b == switch_id:
        return link.a
    raise ValueError(f"交换机 {switch_id} 不在链路 {link.id} 上")


def logical_port(port_id: str) -> str:
    """物理成员端口 id 归一化为所属聚合口逻辑 id；普通端口原样返回。

    MAC 学习与 MAC 表始终使用逻辑端口（聚合口），与真实 LAG 中
    “学习到聚合口、由聚合口选成员转发”的行为一致。
    """
    return AGG_OF_MEMBER.get(port_id, port_id)


def is_aggregate(link_id: str) -> bool:
    return link_id in MEMBERS_OF_AGG


def member_ids(agg_id: str) -> List[str]:
    return [m.id for m in MEMBERS_OF_AGG.get(agg_id, [])]


def port_label(switch_id: str, port_id: str) -> str:
    """把交换机内端口 id 渲染成可读标签。"""
    if port_id in HOST_BY_ID:
        h = HOST_BY_ID[port_id]
        return f"{SWITCH_BY_ID[switch_id].name}·{h.name}端口"
    if port_id in LINK_BY_ID:
        link = LINK_BY_ID[port_id]
        if link.kind == "member" and link.aggregate:
            return (
                f"{SWITCH_BY_ID[switch_id].name}·聚合口 {link.aggregate} "
                f"的成员 {link.id} 物理口"
            )
        if link.kind == "aggregate":
            return f"{SWITCH_BY_ID[switch_id].name}·聚合口 {link.id}（{link.name}）"
        return f"{SWITCH_BY_ID[switch_id].name}·{LINK_BY_ID[port_id].id} 口"
    return f"{SWITCH_BY_ID[switch_id].name}·{port_id}"
