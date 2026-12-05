"""单 VLAN 环网演练：内置拓扑定义。

三台交换机成环（SW1-SW2-SW3），每台接两台主机，共 6 台主机。
根桥固定为 SW1；互联链路带成本，转发树由 STP 式选举（根路径成本 +
桥 ID  Tie-break）算出。

所有 MAC 均为内置演练地址，页面上不可改拓扑，只可拔插互联线。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List

VLAN_ID = 1
ROOT_SWITCH_ID = "SW1"

# 端口命名约定：
#   主机接入端口 id == 主机 id（如 "H1"），在所属交换机的端口表里即 "H1"
#   互联端口 id == 互联链路 id（如 "L12"），链路两端交换机各自用同一个链路 id
# 这样 MAC 表项里的 port 在“本机交换机”上下文内唯一。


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

LINKS: List[LinkSpec] = [
    LinkSpec("L12", "S1↔S2 互联线", "SW1", "SW2", cost=1),
    LinkSpec("L13", "S1↔S3 互联线", "SW1", "SW3", cost=1),
    LinkSpec("L23", "S2↔S3 环回备用线", "SW2", "SW3", cost=1),
]

SWITCH_BY_ID: Dict[str, SwitchSpec] = {s.id: s for s in SWITCHES}
HOST_BY_ID: Dict[str, HostSpec] = {h.id: h for h in HOSTS}
HOST_BY_MAC: Dict[str, HostSpec] = {h.mac.upper(): h for h in HOSTS}
LINK_BY_ID: Dict[str, LinkSpec] = {l.id: l for l in LINKS}

# 每台交换机上的接入主机
HOSTS_ON_SWITCH: Dict[str, List[HostSpec]] = {}
for _h in HOSTS:
    HOSTS_ON_SWITCH.setdefault(_h.switch_id, []).append(_h)

# 每台交换机 incident 的互联链路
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


def port_label(switch_id: str, port_id: str) -> str:
    """把交换机内端口 id 渲染成可读标签。"""
    if port_id in HOST_BY_ID:
        h = HOST_BY_ID[port_id]
        return f"{SWITCH_BY_ID[switch_id].name}·{h.name}端口"
    if port_id in LINK_BY_ID:
        return f"{SWITCH_BY_ID[switch_id].name}·{LINK_BY_ID[port_id].id} 口"
    return f"{SWITCH_BY_ID[switch_id].name}·{port_id}"
