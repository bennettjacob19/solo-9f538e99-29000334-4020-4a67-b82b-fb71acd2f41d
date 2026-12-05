#!/usr/bin/env python3
"""L12 聚合口（双成员 L12a/L12b）端到端核对脚本：通过 HTTP 驱动演练台。

覆盖任务要求：
  0. 初始结构：L12 是聚合口，L12a/L12b 两成员在线，树仍为 {L12,L13}
  A. sticky（旧流留原成员）场景：
       - 不同主机对分流到两条成员；同一 (源,目的 MAC) 组合重复发送固定同一成员
       - 清空 MAC 后泛洪经过聚合口只发一份（只选一个成员）
       - 拔下 L12a：树/MAC 仍按聚合口 L12 工作，过 L12 的帧全走 L12b，L12a 计数冻结
       - 接回 L12a：旧流逐对回到原成员；接回成员参与新流分配
       - 两条全断：L12 才判断开，树变 {L13,L23}，H1→H3 经 L13+L23 改道送达
       - 接回两成员：树恢复 {L12,L13}，流重新经聚合口
  B. rebalance（接回重分已有流）场景：
       - 断线期间流重钉到存活成员；接回后按哈希重分，4 条旧流从 L12b 改回 L12a
       - 重分后旧流与新流都使用接回成员，且帧实际成员与流固定表一致
  C. 全程不变量：L12 聚合 flood/unicast/total == L12a + L12b；每帧过 L12 恰一个成员副本
  另含 API 错误处理（未知成员 404、非法策略 400）。

仅用标准库，可用 `python3 -I scripts/verify_lag.py` 运行。
默认 http://127.0.0.1:8000，可用 --base 或 DRILL_BASE_URL 覆盖。
证据写入 verification/lag_result.json 与 verification/lag_transcript.md。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "verification"

# 8 对直连 SW1↔SW2 的主机对（必然经过聚合口 L12；FNV 哈希下 4 对落 L12a、4 对落 L12b）
DIRECT_PAIRS: List[Tuple[str, str]] = [
    ("H1", "H3"), ("H1", "H4"), ("H2", "H3"), ("H2", "H4"),
    ("H3", "H1"), ("H3", "H2"), ("H4", "H1"), ("H4", "H2"),
]
# 8 对 SW2↔SW3 / SW1? 实为挂 SW2 与挂 SW3 的主机对：初始树中 SW2↔SW3 经 L12+L13，
# 因此这些【新流】也经过 L12；哈希同样 4/4 分布。
EXTRA_PAIRS: List[Tuple[str, str]] = [
    ("H3", "H5"), ("H3", "H6"), ("H4", "H5"), ("H4", "H6"),
    ("H5", "H3"), ("H6", "H3"), ("H5", "H4"), ("H6", "H4"),
]

CANONICAL_HOME: Dict[Tuple[str, str], str] = {
    ("H1", "H3"): "L12a", ("H1", "H4"): "L12b",
    ("H2", "H3"): "L12b", ("H2", "H4"): "L12a",
    ("H3", "H1"): "L12a", ("H3", "H2"): "L12b",
    ("H4", "H1"): "L12b", ("H4", "H2"): "L12a",
}


class Client:
    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")

    def call(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Any:
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")
            raise RuntimeError(f"{method} {path} -> HTTP {e.code}: {detail}") from None
        except urllib.error.URLError as e:
            raise RuntimeError(
                f"无法连接 {self.base}：{e.reason}。请先启动服务（python3 server.py 或 docker compose up）。"
            ) from None

    def state(self) -> Dict[str, Any]:
        return self.call("GET", "/api/state")

    def send(self, src: str, dst: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        data = self.call("POST", "/api/frames", {"src": src, "dst": dst})
        return data["frame"], data["state"]

    def toggle(self, lid: str, up: Optional[bool] = None) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        body = {} if up is None else {"up": up}
        data = self.call("POST", f"/api/links/{lid}/toggle", body)
        return data["action"], data["state"]

    def policy(self, p: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        data = self.call("POST", "/api/lag/policy", {"policy": p})
        return data["action"], data["state"]

    def rebalance(self) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        data = self.call("POST", "/api/lag/rebalance", {})
        return data["action"], data["state"]

    def clear_mac(self) -> None:
        self.call("POST", "/api/mac/clear", {})

    def reset(self) -> Dict[str, Any]:
        return self.call("POST", "/api/reset", {})["state"]

    def expect_http_error(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> int:
        try:
            self.call(method, path, body)
        except RuntimeError as e:
            # 形如 "... -> HTTP 404: ..."
            token = str(e).split("-> HTTP ", 1)[-1].split(":", 1)[0]
            return int(token)
        raise AssertionError(f"预期 {method} {path} 返回错误，但请求成功")


class Recorder:
    def __init__(self) -> None:
        self.checks: List[Dict[str, Any]] = []
        self.frames_log: List[Dict[str, Any]] = []
        self.phases: List[Dict[str, Any]] = []
        self.current_phase: Optional[str] = None

    def phase(self, name: str) -> None:
        self.current_phase = name
        self.phases.append({"name": name, "checks": []})
        print(f"\n===== {name} =====")

    def check(self, name: str, cond: bool, detail: str = "") -> bool:
        rec = {"phase": self.current_phase or "", "name": name, "ok": bool(cond), "detail": detail}
        self.checks.append(rec)
        if self.phases:
            self.phases[-1]["checks"].append(rec)
        mark = "PASS" if cond else "FAIL"
        print(f"  [{mark}] {name}" + (f" — {detail}" if detail and not cond else ""))
        if not cond and detail:
            print(f"         详情: {detail}")
        return bool(cond)

    def log_frame(self, tag: str, f: Dict[str, Any]) -> None:
        agg_members = [t["link"] for t in f["traversed_links"] if t.get("aggregate") == "L12"]
        entry = {
            "tag": tag, "seq": f["seq"], "id": f["id"],
            "src": f["src_host"], "dst": f["dst_host"],
            "delivered": f["delivered"], "accept_count": f["accept_count"],
            "flood": f["flood_link_copies"], "unicast": f["unicast_link_copies"],
            "member_copies": f.get("member_link_copies", {}),
            "l12_members": agg_members,
            "route": (f["routes"][0]["chain_text"] if f["routes"] else ""),
        }
        self.frames_log.append(entry)
        print(f"  帧#{f['seq']} {f['src_host']}->{f['dst_host']} 送达={f['delivered']} "
              f"收={f['accept_count']} L12成员={agg_members} "
              f"泛洪={f['flood_link_copies']} 单播={f['unicast_link_copies']}")
        if entry["route"]:
            print(f"         路径: {entry['route']}")


# ---------------- 快照/帧辅助 ----------------

def lag_agg(s: Dict[str, Any]) -> Dict[str, Any]:
    return s["lag"]["aggregates"][0]


def member_stat(s: Dict[str, Any], mid: str) -> Dict[str, int]:
    return next(x for x in s["member_links"] if x["id"] == mid)["stats"]


def logical_stat(s: Dict[str, Any], lid: str) -> Dict[str, int]:
    return next(x for x in s["links"] if x["id"] == lid)["stats"]


def pin_map(s: Dict[str, Any]) -> Dict[Tuple[str, str], str]:
    return {(p["src_host"], p["dst_host"]): p["member"] for p in lag_agg(s)["pins"]
            if p["src_host"] and p["dst_host"]}


def l12_traversal(f: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [t for t in f["traversed_links"] if t.get("aggregate") == "L12"]


def check_invariant(r: Recorder, s: Dict[str, Any], tag: str) -> None:
    l12 = logical_stat(s, "L12")
    a = member_stat(s, "L12a")
    b = member_stat(s, "L12b")
    r.check(
        f"[{tag}] 计数守恒 L12.total={l12['total']} == L12a+L12b={a['total'] + b['total']}",
        l12["total"] == a["total"] + b["total"],
        f"L12={l12} A={a} B={b}",
    )
    r.check(
        f"[{tag}] 泛洪/单播分量守恒",
        l12["flood"] == a["flood"] + b["flood"] and l12["unicast"] == a["unicast"] + b["unicast"],
        f"L12={l12} A={a} B={b}",
    )
    r.check(
        f"[{tag}] 全局成员帧总数统计一致",
        s["stats"]["lag_member_frames_total"] == a["total"] + b["total"],
        str(s["stats"]),
    )


def send_pair(r: Recorder, c: Client, pair: Tuple[str, str], tag: str):
    f, s = c.send(*pair)
    r.log_frame(tag, f)
    return f, s


def run(base: str) -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    c = Client(base)
    r = Recorder()

    # 阶段 0：健康 + 初始结构 ------------------------------------------------
    r.phase("阶段 0：服务健康与 L12 聚合口初始结构")
    health = c.call("GET", "/healthz")
    r.check("/healthz 正常", health.get("ok") is True, str(health))
    s0 = c.reset()
    r.check("快照含 member_links 与 lag",
            "member_links" in s0 and "lag" in s0 and "aggregates" in s0["lag"], str(s0.keys()))
    r.check("逻辑链路仍为 3 条（L12 聚合口 + L13 + L23）",
            [l["id"] for l in s0["links"]] == ["L12", "L13", "L23"],
            str([l["id"] for l in s0["links"]]))
    r.check("成员线为 L12a/L12b 两条并行线",
            [m["id"] for m in s0["member_links"]] == ["L12a", "L12b"],
            str([m["id"] for m in s0["member_links"]]))
    l12row = next(l for l in s0["links"] if l["id"] == "L12")
    r.check("L12 标记为聚合口且携带成员明细",
            l12row.get("kind") == "aggregate" and l12row.get("is_aggregate") is True
            and [m["id"] for m in l12row["members"]] == ["L12a", "L12b"], str(l12row)[:300])
    r.check("初始转发树仍为 {L12,L13}（STP 按聚合口一个端口工作）",
            s0["tree_links"] == ["L12", "L13"], str(s0["tree_links"]))
    agg0 = lag_agg(s0)
    r.check("两成员初始均在线、active=[L12a,L12b]",
            agg0["up"] is True and agg0["active_members"] == ["L12a", "L12b"], str(agg0))
    r.check("reset 后默认策略为 rebalance", s0["lag"]["policy"] == "rebalance", s0["lag"]["policy"])
    check_invariant(r, s0, "初始")

    # ===== 场景 A：sticky（旧流留原成员）====================================
    r.phase("阶段 A1：sticky 策略下双成员分流 + 同流固定")
    _, sa = c.policy("sticky")
    r.check("策略切换为 sticky 并回显", sa["lag"]["policy"] == "sticky", sa["lag"]["policy"])

    used_first: Dict[Tuple[str, str], str] = {}
    for pair in DIRECT_PAIRS:
        f1, _ = send_pair(r, c, pair, "A1-首遍")
        r.check(f"{pair[0]}→{pair[1]} 首帧送达且目标仅收 1 次",
                f1["delivered"] and f1["accept_count"] == 1 and not f1.get("error"),
                f"delivered={f1['delivered']} accept={f1['accept_count']} err={f1.get('error')}")
        ts1 = l12_traversal(f1)
        r.check(f"{pair[0]}→{pair[1]} 经 L12 恰好 1 个成员副本（泛洪也只一份）",
                len(ts1) == 1 and sum(f1.get("member_link_copies", {}).values()) == 1,
                f"traversed={[(t['link'], t['kind']) for t in ts1]} members={f1.get('member_link_copies')}")
        used_first[pair] = ts1[0]["link"] if ts1 else None

        f2, _ = send_pair(r, c, pair, "A1-重复")
        r.check(f"{pair[0]}→{pair[1]} 重复帧送达且仅收 1 次",
                f2["delivered"] and f2["accept_count"] == 1)
        ts2 = l12_traversal(f2)
        r.check(f"★ 同一源/目的 MAC 组合重复发送固定走同一成员（{used_first[pair]}）",
                len(ts2) == 1 and ts2[0]["link"] == used_first[pair],
                f"first={used_first[pair]} second={[t['link'] for t in ts2]}")

    s_a1 = c.state()
    pm_a1 = pin_map(s_a1)
    direct_pins = {p: pm_a1[p] for p in DIRECT_PAIRS if p in pm_a1}
    r.check("8 对不同主机对全部建立流固定表", len(direct_pins) == 8, str(direct_pins))
    r.check("★ 两条成员都承载了不同主机对的流量（分流成立）",
            set(direct_pins.values()) == {"L12a", "L12b"}, str(direct_pins))
    r.check("实测分流映射与稳定哈希预期一致（4/4）",
            direct_pins == CANONICAL_HOME, f"实测={direct_pins} 预期={CANONICAL_HOME}")
    r.check("两成员累计帧数均 > 0",
            member_stat(s_a1, "L12a")["total"] > 0 and member_stat(s_a1, "L12b")["total"] > 0,
            f"A={member_stat(s_a1,'L12a')} B={member_stat(s_a1,'L12b')}")
    check_invariant(r, s_a1, "A1 分流后")
    print("  主机对 -> 成员映射：")
    for p in DIRECT_PAIRS:
        print(f"    {p[0]}->{p[1]} : {direct_pins.get(p)}")

    r.phase("阶段 A2：清空 MAC 后泛洪经过聚合口只发一份")
    c.clear_mac()
    f_flood, s_flood = send_pair(r, c, ("H2", "H4"), "A2-空表泛洪")
    r.check("空表首帧 H2→H4 送达且仅收 1 次",
            f_flood["delivered"] and f_flood["accept_count"] == 1, f_flood.get("error"))
    r.check("H2→H4 在逻辑口 L12、L13 各 1 个泛洪副本",
            f_flood["flood_link_copies"].get("L12") == 1
            and f_flood["flood_link_copies"].get("L13") == 1,
            str(f_flood["flood_link_copies"]))
    tsf = l12_traversal(f_flood)
    r.check("★ 泛洪过聚合口只选一个成员（无两成员各发一份）",
            len(tsf) == 1 and f_flood.get("member_link_copies") == {tsf[0]["link"]: 1},
            f"traversed={[(t['link'], t['kind']) for t in tsf]} member_copies={f_flood.get('member_link_copies')}")
    r.check("sticky 下该泛洪流仍走 A1 固定成员 H2→H4=L12a",
            tsf and tsf[0]["link"] == CANONICAL_HOME[("H2", "H4")] == "L12a",
            str([(t["link"], t.get("member_select_reason")) for t in tsf]))
    check_invariant(r, s_flood, "A2 泛洪后")

    r.phase("阶段 A3：拔下成员 L12a —— 聚合口仍在线，全部流量走 L12b")
    act_cut, s_cut = c.toggle("L12a", False)
    r.check("成员 toggle 返回 kind=member/aggregate=L12/up=False",
            act_cut.get("kind") == "member" and act_cut.get("aggregate") == "L12"
            and act_cut["up"] is False, str(act_cut))
    r.check("拔一条成员后聚合口仍 up、tree_changed=False",
            act_cut.get("aggregate_up") is True and act_cut.get("tree_changed") is False, str(act_cut))
    r.check("生成树保持 {L12,L13}（仍按同一个聚合口）",
            s_cut["tree_links"] == ["L12", "L13"], str(s_cut["tree_links"]))
    l12_cut = next(l for l in s_cut["links"] if l["id"] == "L12")
    r.check("快照中 L12 聚合行 up+in_tree；L12a down、L12b up；active=[L12b]",
            l12_cut["up"] is True and l12_cut["in_tree"] is True
            and next(m for m in l12_cut["members"] if m["id"] == "L12a")["up"] is False
            and next(m for m in l12_cut["members"] if m["id"] == "L12b")["up"] is True
            and lag_agg(s_cut)["active_members"] == ["L12b"], str(l12_cut)[:300])
    a_frozen = member_stat(s_cut, "L12a")["total"]

    failover_events = 0
    for pair in DIRECT_PAIRS:
        f, _ = send_pair(r, c, pair, "A3-单线下")
        r.check(f"单线态 {pair[0]}→{pair[1]} 送达且仅收 1 次",
                f["delivered"] and f["accept_count"] == 1, f.get("error"))
        ts = l12_traversal(f)
        r.check(f"★ 拔 L12a 后 {pair[0]}→{pair[1]} 经 L12 的帧全部走剩余成员 L12b",
                len(ts) == 1 and ts[0]["link"] == "L12b",
                str([(t["link"], t.get("member_select_reason")) for t in ts]))
        failover_events += sum(1 for ev in f["events"]
                               if ev.get("type") == "lag_select" and ev.get("reason") == "failover")
    s_a3 = c.state()
    r.check("至少 4 条原主成员为 L12a 的流记录 failover 选路事件（sticky 临时切换）",
            failover_events >= 4, f"failover_events={failover_events}")
    r.check("★ 拔线后 L12a 帧数冻结（不再有帧走它）",
            member_stat(s_a3, "L12a")["total"] == a_frozen,
            f"before={a_frozen} after={member_stat(s_a3,'L12a')['total']}")
    r.check("MAC 表端口只可能是聚合口 L12，绝不出现成员 id L12a/L12b",
            all(e["port"] not in ("L12a", "L12b")
                for sw in s_a3["switches"] for e in sw["mac_entries"]),
            str([(sw["id"], e["port"]) for sw in s_a3["switches"] for e in sw["mac_entries"]]))
    l12_entries = [e for sw in s_a3["switches"] for e in sw["mac_entries"] if e["port"] == "L12"]
    r.check("单线期间学到的 L12 聚合表项全部 fresh（STP/MAC 仍按同一聚合口）",
            len(l12_entries) >= 3 and all(e["status"] == "fresh" for e in l12_entries),
            str([(e["mac"][-4:], e["status"], e.get("stale_reason")) for e in l12_entries]))
    check_invariant(r, s_a3, "A3 单线")

    r.phase("阶段 A4：sticky 接回 L12a —— 旧流回原成员，接回成员参与新流")
    act_back, s_back = c.toggle("L12a", True)
    r.check("接回成员返回 up=True、聚合 active 恢复两成员",
            act_back["up"] is True and act_back.get("aggregate_up") is True
            and lag_agg(s_back)["active_members"] == ["L12a", "L12b"], str(act_back))
    r.check("sticky 策略接回不触发重分（lag_rebalanced 为空）",
            act_back.get("lag_rebalanced") == [], str(act_back.get("lag_rebalanced")))
    r.check("接回后树仍为 {L12,L13}", s_back["tree_links"] == ["L12", "L13"], str(s_back["tree_links"]))

    mismatches = []
    for pair in DIRECT_PAIRS:
        f, _ = send_pair(r, c, pair, "A4-sticky接回")
        ts = l12_traversal(f)
        home = used_first[pair]
        ok = len(ts) == 1 and ts[0]["link"] == home and f["delivered"]
        if not ok:
            mismatches.append((pair, home, [t["link"] for t in ts]))
        r.check(f"★ sticky 接回后旧流 {pair[0]}→{pair[1]} 回到原成员 {home}",
                ok, f"home={home} used={[t['link'] for t in ts]} err={f.get('error')}")
    r.check("8 条已有流在 sticky 接回后全部留在原成员（0 迁移）", not mismatches, str(mismatches))

    new_used: set = set()
    for pair in EXTRA_PAIRS:
        f, _ = send_pair(r, c, pair, "A4-新流")
        r.check(f"新流 {pair[0]}→{pair[1]} 送达且仅收 1 次",
                f["delivered"] and f["accept_count"] == 1, f.get("error"))
        ts = l12_traversal(f)
        r.check(f"新流 {pair[0]}→{pair[1]} 经 L12 恰好一个成员",
                len(ts) == 1, str([t["link"] for t in ts]))
        for t in ts:
            new_used.add(t["link"])
    s_a4 = c.state()
    new_pins = {p: pin_map(s_a4)[p] for p in EXTRA_PAIRS if p in pin_map(s_a4)}
    r.check("★ 接回的 L12a 参与新流分配（新流中出现 L12a）",
            "L12a" in new_used and "L12a" in set(new_pins.values()),
            f"used={new_used} pins={new_pins}")
    r.check("新流在两条成员上均有分布（哈希分流对新流同样生效）",
            set(new_pins.values()) == {"L12a", "L12b"}, str(new_pins))
    check_invariant(r, s_a4, "A4 接回后")

    r.phase("阶段 A5：L12a/L12b 双线全断 —— L12 才判断开，树重算改道")
    act_d1, s_d1 = c.toggle("L12a", False)
    r.check("拔第一条时聚合口仍在线（靠 L12b）", act_d1.get("aggregate_up") is True, str(act_d1))
    act_d2, s_d2 = c.toggle("L12b", False)
    r.check("★ 两条全断时 toggle 返回 aggregate_up=False、tree_changed=True",
            act_d2.get("aggregate_up") is False and act_d2.get("tree_changed") is True, str(act_d2))
    r.check("★ 双线全断后转发树重算为 {L13,L23}", s_d2["tree_links"] == ["L13", "L23"],
            str(s_d2["tree_links"]))
    l12_down = next(l for l in s_d2["links"] if l["id"] == "L12")
    r.check("快照中 L12 行 up=False/in_tree=False；lag active=[]",
            l12_down["up"] is False and l12_down["in_tree"] is False
            and lag_agg(s_d2)["active_members"] == [], str(l12_down)[:200])

    f_route, s_route = send_pair(r, c, ("H1", "H3"), "A5-全断改道")
    r.check("双线全断后 H1→H3 经 L13+L23 改道送达且仅收 1 次",
            f_route["delivered"] and f_route["accept_count"] == 1,
            f"delivered={f_route['delivered']} accept={f_route['accept_count']} err={f_route.get('error')}")
    route_text = f_route["routes"][0]["chain_text"] if f_route["routes"] else ""
    r.check("改道路径含 L13、L23，不含聚合口 L12/成员",
            all(x in route_text for x in ["L13", "L23"]) and "L12" not in route_text.replace("L12a", "").replace("L12b", ""),
            route_text)
    r.check("改道帧不产生任何成员线副本", f_route.get("member_link_copies") == {},
            str(f_route.get("member_link_copies")))
    r.check("改道帧在逻辑口 L13/L23 上有副本且目标路径经过 S3/S2",
            f_route["flood_link_copies"].get("L13") == 1
            and f_route["flood_link_copies"].get("L23") == 1
            and all(x in route_text for x in ["S3", "S2"]),
            f"flood={f_route['flood_link_copies']} route={route_text}")
    s_a5 = c.state()
    l12_stale = [e for sw in s_a5["switches"] for e in sw["mac_entries"] if e["port"] == "L12"]
    r.check("MAC 表中 L12 表项全部标失效，原因点明两成员全断",
            len(l12_stale) >= 1 and all(e["status"] == "stale" and "全部成员" in (e.get("stale_reason") or "")
                                         for e in l12_stale),
            str([(e["mac"][-4:], e["status"], e.get("stale_reason")) for e in l12_stale]))
    check_invariant(r, s_a5, "A5 全断")

    r.phase("阶段 A6：接回两成员恢复 + API 错误处理")
    c.toggle("L12a", True)
    act_rb, s_rec = c.toggle("L12b", True)
    r.check("两成员接回后树恢复 {L12,L13}、聚合 active 两成员",
            s_rec["tree_links"] == ["L12", "L13"]
            and lag_agg(s_rec)["active_members"] == ["L12a", "L12b"]
            and act_rb["up"] is True, str(s_rec["tree_links"]))
    f_rec, _ = send_pair(r, c, ("H1", "H3"), "A6-恢复")
    ts_rec = l12_traversal(f_rec)
    r.check("恢复后 H1→H3 重新经聚合口（sticky 主成员 L12a）送达",
            f_rec["delivered"] and f_rec["accept_count"] == 1 and len(ts_rec) == 1
            and ts_rec[0]["link"] == "L12a",
            f"members={[t['link'] for t in ts_rec]} delivered={f_rec['delivered']}")
    check_invariant(r, c.state(), "A6 恢复")

    code_404 = c.expect_http_error("POST", "/api/links/L12z/toggle", {})
    r.check("未知链路/成员 id 返回 404", code_404 == 404, f"status={code_404}")
    code_400 = c.expect_http_error("POST", "/api/lag/policy", {"policy": "bogus"})
    r.check("非法聚合策略返回 400", code_400 == 400, f"status={code_400}")
    h2 = c.call("GET", "/healthz")
    r.check("健康检查仍正常", h2.get("ok") is True, str(h2))

    # ===== 场景 B：rebalance（接回重分已有流）================================
    r.phase("阶段 B：rebalance 策略下接回后重分已有流，接回成员参与新旧流")
    s_r0 = c.reset()
    r.check("reset 后策略回到默认 rebalance、计数清空",
            s_r0["lag"]["policy"] == "rebalance" and s_r0["stats"]["frames_sent"] == 0,
            f"policy={s_r0['lag']['policy']} sent={s_r0['stats']['frames_sent']}")
    _, s_pb = c.policy("rebalance")
    r.check("显式设置 rebalance", s_pb["lag"]["policy"] == "rebalance")

    for pair in DIRECT_PAIRS:
        f, _ = send_pair(r, c, pair, "B-建流")
        r.check(f"B 建流 {pair[0]}→{pair[1]} 送达一次",
                f["delivered"] and f["accept_count"] == 1)
    pm_home = pin_map(c.state())
    r.check("B 初始分流 4/4", set(pm_home[p] for p in DIRECT_PAIRS) == {"L12a", "L12b"}
            and pm_home == CANONICAL_HOME, str({p: pm_home[p] for p in DIRECT_PAIRS}))

    c.toggle("L12a", False)
    for pair in DIRECT_PAIRS:
        f, _ = send_pair(r, c, pair, "B-断线期")
        ts = l12_traversal(f)
        r.check(f"B 断线期 {pair[0]}→{pair[1]} 全走 L12b 且送达",
                f["delivered"] and len(ts) == 1 and ts[0]["link"] == "L12b",
                str([t["link"] for t in ts]))
    pm_during = pin_map(c.state())
    r.check("rebalance 下断线期 8 条流的固定表均已重钉到存活成员 L12b",
            all(pm_during[p] == "L12b" for p in DIRECT_PAIRS),
            str({p: pm_during[p] for p in DIRECT_PAIRS}))

    act_rb, s_rb = c.toggle("L12a", True)
    changed = act_rb.get("lag_rebalanced", [])
    r.check("★ rebalance 接回动作返回重分清单且至少 1 条旧流迁移",
            act_rb.get("lag_policy") == "rebalance" and len(changed) >= 1,
            f"changed={changed}")
    expected_changes = [
        {"src": p[0], "dst": p[1], "old": "L12b", "new": "L12a"}
        for p, m in CANONICAL_HOME.items() if m == "L12a"
    ]
    got_changes = [(ch["src_mac"][-4:], ch["dst_mac"][-4:], ch["old_member"], ch["new_member"])
                   for ch in changed]
    r.check("★ 确定性结果：4 条原哈希属 L12a 的旧流从 L12b 重分回接回的 L12a",
            len(changed) == 4
            and all(ch["old_member"] == "L12b" and ch["new_member"] == "L12a" for ch in changed),
            f"got={got_changes} expected_pairs={[(e['src'], e['dst']) for e in expected_changes]}")
    pm_after = pin_map(s_rb)
    r.check("重分后流固定表回到哈希均衡映射（4/4）",
            all(pm_after[p] == CANONICAL_HOME[p] for p in DIRECT_PAIRS),
            str({p: pm_after[p] for p in DIRECT_PAIRS}))

    moved_old_to_a = []
    for pair in DIRECT_PAIRS:
        f, _ = send_pair(r, c, pair, "B-重分后旧流")
        ts = l12_traversal(f)
        used = ts[0]["link"] if ts else None
        r.check(f"B 重分后旧流 {pair[0]}→{pair[1]} 实际成员与新固定表一致（{pm_after[pair]}）",
                f["delivered"] and len(ts) == 1 and used == pm_after[pair],
                f"used={used} pin={pm_after[pair]}")
        if pm_after[pair] == "L12a" and pm_during[pair] == "L12b":
            moved_old_to_a.append(pair)
    r.check("★ 接回的 L12a 确实承载了被重分的已有流（4 条）",
            len(moved_old_to_a) == 4, str(moved_old_to_a))

    b_new_used = set()
    for pair in EXTRA_PAIRS:
        f, _ = send_pair(r, c, pair, "B-新流")
        ts = l12_traversal(f)
        r.check(f"B 新流 {pair[0]}→{pair[1]} 送达且经 L12 一个成员",
                f["delivered"] and f["accept_count"] == 1 and len(ts) == 1,
                f"members={[t['link'] for t in ts]}")
        for t in ts:
            b_new_used.add(t["link"])
    r.check("rebalance 下新流同样在两条成员间分流", b_new_used == {"L12a", "L12b"}, str(b_new_used))

    act_manual, _ = c.rebalance()
    r.check("均衡状态下手动「立即重分」迁移数为 0（接口可用）",
            act_manual["rebalanced_count"] == 0, str(act_manual.get("rebalanced_count")))
    check_invariant(r, c.state(), "B 重分场景")

    # 阶段 C：最终汇总与证据 ---------------------------------------------------
    r.phase("阶段 C：最终计数、守恒与证据落盘")
    s_final = c.state()
    print("  各逻辑链路 / 聚合成员最终计数：")
    link_table: List[Dict[str, Any]] = []
    for l in s_final["links"]:
        row = {"id": l["id"], "name": l["name"], "kind": l.get("kind", "single"),
               "up": l["up"], "in_tree": l["in_tree"], "roles": l["roles"], **l["stats"]}
        link_table.append(row)
        print(f"    [逻辑] {l['id']} up={l['up']} tree={l['in_tree']} "
              f"flood={l['stats']['flood']} uni={l['stats']['unicast']} total={l['stats']['total']}")
        if l.get("is_aggregate"):
            for m in l["members"]:
                link_table.append({"id": m["id"], "name": m["name"], "kind": "member",
                                   "aggregate": l["id"], "up": m["up"], **m["stats"]})
                print(f"      [成员] {m['id']} up={m['up']} "
                      f"flood={m['stats']['flood']} uni={m['stats']['unicast']} total={m['stats']['total']}")
    check_invariant(r, s_final, "最终")
    r.check("最终树为 {L12,L13}（B 场景结束时成员均在线）",
            s_final["tree_links"] == ["L12", "L13"], str(s_final["tree_links"]))
    r.check("全程无帧记录错误（每帧目标恰好一次由内核守卫）",
            all(not f.get("error") for f in s_final["frames"]),
            str([(f["seq"], f.get("error")) for f in s_final["frames"] if f.get("error")]))

    total_pass = sum(1 for x in r.checks if x["ok"])
    total_fail = len(r.checks) - total_pass
    result = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "base_url": base,
        "feature": "L12 LAG aggregate with L12a/L12b members, flow pinning, reconnect policies",
        "summary": {"checks_total": len(r.checks), "passed": total_pass, "failed": total_fail},
        "checks": r.checks,
        "frames": r.frames_log,
        "link_final": link_table,
        "lag_final": s_final["lag"],
        "final_stats": s_final["stats"],
        "final_tree": s_final["tree_links"],
    }
    (OUT_DIR / "lag_result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    (OUT_DIR / "lag_transcript.md").write_text(render_markdown(result), encoding="utf-8")
    print(f"\nLAG 核对完成：{total_pass} 通过 / {total_fail} 失败")
    print(f"证据已写入: {OUT_DIR / 'lag_result.json'}")
    print(f"           {OUT_DIR / 'lag_transcript.md'}")
    return 1 if total_fail else 0


def render_markdown(result: Dict[str, Any]) -> str:
    lines: List[str] = []
    lines.append("# L12 聚合口（L12a+L12b）· 端到端核对实测记录\n")
    lines.append(f"- 生成时间：{result['generated_at']}")
    lines.append(f"- 服务地址：`{result['base_url']}`")
    lines.append(f"- 特性：{result['feature']}")
    lines.append(f"- 结果：**{result['summary']['passed']} 通过 / {result['summary']['failed']} 失败**\n")
    cur = ""
    for chk in result["checks"]:
        if chk["phase"] != cur:
            cur = chk["phase"]
            lines.append(f"\n## {cur}\n")
        mark = "✅" if chk["ok"] else "❌"
        lines.append(f"- {mark} {chk['name']}" + (f"（{chk['detail']}）" if (not chk["ok"] and chk["detail"]) else ""))
    lines.append("\n## 帧记录摘要\n")
    lines.append("| # | 方向 | 送达 | 收次 | L12 成员 | 逻辑泛洪 | 逻辑单播 | 成员副本 | 路径 |")
    lines.append("|---|---|---|---|---|---|---|---|---|")
    for fr in result["frames"]:
        lines.append(
            f"| {fr['seq']} | {fr['src']}→{fr['dst']} | {'是' if fr['delivered'] else '否'} | "
            f"{fr['accept_count']} | {','.join(fr['l12_members']) or '—'} | "
            f"{json.dumps(fr['flood'], ensure_ascii=False)} | {json.dumps(fr['unicast'], ensure_ascii=False)} | "
            f"{json.dumps(fr['member_copies'], ensure_ascii=False)} | {fr['route'] or '—'} |"
        )
    lines.append("\n## 最终链路 / 成员计数\n")
    lines.append("| id | 类型 | 在线 | 在树 | 泛洪 | 单播 | 合计 |")
    lines.append("|---|---|---|---|---:|---:|---:|")
    for l in result["link_final"]:
        lines.append(f"| {l['id']} | {l['kind']} | {'是' if l['up'] else '否'} | "
                     f"{'是' if l.get('in_tree') else '—'} | {l['flood']} | {l['unicast']} | {l['total']} |")
    lines.append(f"\n最终树：`{result['final_tree']}`；概览：`{json.dumps(result['final_stats'], ensure_ascii=False)}`\n")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="L12 聚合口双成员端到端核对")
    ap.add_argument("--base", default=os.environ.get("DRILL_BASE_URL", "http://127.0.0.1:8000"))
    args = ap.parse_args()
    try:
        return run(args.base)
    except RuntimeError as e:
        print(f"\n[ERROR] {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
