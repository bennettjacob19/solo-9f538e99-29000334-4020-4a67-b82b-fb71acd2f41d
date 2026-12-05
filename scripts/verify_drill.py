#!/usr/bin/env python3
"""端到端核对脚本：通过 HTTP 驱动正在运行的 Flask 演练台。

严格按任务要求的顺序：
  0. 重置 + 核对初始树
  1. 先学地址（4 帧建立三台交换机 MAC 表）
  2. 拔下 L12，核对树重算与“仍可转发但已过时”的旧表项
  3. 断线后先试路径未变的主机（H1→H5，仍走 L13）
  4. 再试需要改道的主机（H5→H3 陷阱帧 / H1→H3 / H3→H5 重学单播）
  5. 核对“只删失效项”“清空 MAC 表”
  6. 接回 L12，核对树恢复与恢复后的首帧/再学帧
  7. 输出每链路泛洪计数与 JSON/Markdown 证据

仅用标准库，可用 `python3 -I scripts/verify_drill.py` 运行。
默认访问 http://127.0.0.1:8000，可用 --base 或 DRILL_BASE_URL 覆盖。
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

MAC_H3 = "AA:BB:CC:00:00:03"
MAC_H2 = "AA:BB:CC:00:00:02"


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

    def prune(self) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        data = self.call("POST", "/api/mac/prune", {})
        return data["action"], data["state"]

    def clear_mac(self) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        data = self.call("POST", "/api/mac/clear", {})
        return data["action"], data["state"]

    def reset(self) -> Dict[str, Any]:
        return self.call("POST", "/api/reset", {})["state"]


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
        entry = {
            "tag": tag,
            "seq": f["seq"],
            "id": f["id"],
            "src": f["src_host"],
            "dst": f["dst_host"],
            "delivered": f["delivered"],
            "accept_count": f["accept_count"],
            "flood": f["flood_link_copies"],
            "unicast": f["unicast_link_copies"],
            "route": (f["routes"][0]["chain_text"] if f["routes"] else ""),
        }
        self.frames_log.append(entry)
        print(f"  帧#{f['seq']} {f['src_host']}->{f['dst_host']} "
              f"送达={f['delivered']} 收={f['accept_count']} "
              f"泛洪={f['flood_link_copies']} 单播={f['unicast_link_copies']}")
        if entry["route"]:
            print(f"         路径: {entry['route']}")


def link_stat(state: Dict[str, Any], lid: str, key: str = "flood") -> int:
    l = next(x for x in state["links"] if x["id"] == lid)
    return l["stats"][key]


def mac_entry(state: Dict[str, Any], sw: str, mac: str) -> Optional[Dict[str, Any]]:
    s = next(x for x in state["switches"] if x["id"] == sw)
    return next((e for e in s["mac_entries"] if e["mac"].upper() == mac.upper()), None)


def event_has(f: Dict[str, Any], **kwargs) -> bool:
    for ev in f["events"]:
        if all(ev.get(k) == v for k, v in kwargs.items()):
            return True
    return False


def run(base: str) -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    c = Client(base)
    r = Recorder()

    # 0. 健康 + 重置 -------------------------------------------------------
    r.phase("阶段 0：服务健康与初始拓扑")
    health = c.call("GET", "/healthz")
    r.check("/healthz 正常", health.get("ok") is True, str(health))
    s0 = c.reset()
    r.check("内置 3 台交换机", len(s0["switches"]) == 3, str([x["id"] for x in s0["switches"]]))
    r.check("内置 6 台主机", len(s0["hosts"]) == 6, str(len(s0["hosts"])))
    r.check("内置 3 条互联线成环", len(s0["links"]) == 3, str([x["id"] for x in s0["links"]]))
    r.check("固定根桥为 SW1", s0["root"] == "SW1", s0["root"])
    r.check("初始转发树 = {L12,L13}", s0["tree_links"] == ["L12", "L13"], str(s0["tree_links"]))
    l23 = next(x for x in s0["links"] if x["id"] == "L23")
    r.check("L23 在 SW3 端阻塞（备用线初始不转数据）",
            l23["roles"]["SW3"] == "BLOCKING" and not l23["in_tree"], str(l23["roles"]))
    r.check("初始 L23 泛洪计数为 0", l23["stats"]["flood"] == 0, str(l23["stats"]))

    # 1. 先学地址 ---------------------------------------------------------
    r.phase("阶段 1：先学地址（4 帧建立 MAC 表）")
    learn_pairs = [("H1", "H3"), ("H3", "H1"), ("H3", "H5"), ("H5", "H3")]
    for src, dst in learn_pairs:
        f, _ = c.send(src, dst)
        r.log_frame("learn", f)
        r.check(f"学习帧 {src}->{dst} 送达且目标仅收 1 次",
                f["delivered"] and f["accept_count"] == 1,
                f"delivered={f['delivered']} accept={f['accept_count']} error={f.get('error')}")
    s_learn = c.state()
    e_s3_h3 = mac_entry(s_learn, "SW3", MAC_H3)
    r.check("学习后 S3 经 L13 学到 H3（绕根的旧树路径）",
            e_s3_h3 is not None and e_s3_h3["port"] == "L13" and e_s3_h3["status"] == "fresh",
            str(e_s3_h3))
    r.check("学习后三台交换机均有表项",
            all(sw["mac_count"] >= 3 for sw in s_learn["switches"]),
            str([(sw["id"], sw["mac_count"]) for sw in s_learn["switches"]]))
    base_flood = {l["id"]: l["stats"]["flood"] for l in s_learn["links"]}
    print(f"  学习后各线累计泛洪计数: {base_flood}")

    # 2. 拔下 L12 ----------------------------------------------------------
    r.phase("阶段 2：拔下 L12（S1↔S2），观察转发树重算")
    action, s_cut = c.toggle("L12", False)
    r.check("toggle 返回 up=False", action["up"] is False, str(action))
    r.check("转发树变为 {L13,L23}", s_cut["tree_links"] == ["L13", "L23"],
            str(s_cut["tree_links"]))
    r.check("tree_changed=True", action["tree_changed"] is True, str(action))
    e = mac_entry(s_cut, "SW3", MAC_H3)
    r.check("关键要求：S3 的旧表项 H3→L13 被判定失效",
            e is not None and e["status"] == "stale", str(e))
    r.check("失效原因点明 L13 端口仍可转发、新首跳为 L23",
            bool(e and "L23" in (e.get("stale_reason") or "") and "仍可转发" in (e.get("stale_reason") or "")),
            e and e.get("stale_reason"))
    l13 = next(x for x in s_cut["links"] if x["id"] == "L13")
    r.check("L13 此刻仍在线且在转发树上（旧端口确实仍可转发）",
            l13["up"] and l13["in_tree"] and l13["roles"]["SW3"] == "ROOT", str(l13["roles"]))
    cut_flood = {l["id"]: l["stats"]["flood"] for l in s_cut["links"]}
    stale_after_cut = s_cut["stats"]["stale_entries"]
    r.check("断线后保留旧表项并标记失效（未自动删除）", stale_after_cut >= 4,
            f"stale={stale_after_cut}")

    # 3. 路径未变 ----------------------------------------------------------
    r.phase("阶段 3：断线后先发路径未变的主机（H1→H5 仍走 L13）")
    f_u1, s_u1 = c.send("H1", "H5")
    r.log_frame("unchanged", f_u1)
    r.check("H1→H5 送达且仅收 1 次", f_u1["delivered"] and f_u1["accept_count"] == 1,
            f"error={f_u1.get('error')}")
    r.check("H1→H5 命中有效表项、纯单播且只经 L13",
            f_u1["flood_link_copies"] == {} and f_u1["unicast_link_copies"] == {"L13": 1},
            f"flood={f_u1['flood_link_copies']} uni={f_u1['unicast_link_copies']}")
    route_u1 = f_u1["routes"][0]["chain_text"] if f_u1["routes"] else ""
    r.check("H1→H5 路径含 L13 且不含 L23", "L13" in route_u1 and "L23" not in route_u1, route_u1)
    r.check("未变路径测试不增加备用线 L23 泛洪",
            link_stat(s_u1, "L23") - cut_flood["L23"] == 0,
            f"delta={link_stat(s_u1, 'L23') - cut_flood['L23']}")

    f_u2, s_u2 = c.send("H5", "H1")
    r.log_frame("unchanged-rev", f_u2)
    r.check("反向未变 H5→H1 同样经 L13 单播送达",
            f_u2["delivered"] and f_u2["accept_count"] == 1
            and f_u2["unicast_link_copies"] == {"L13": 1},
            f"flood={f_u2['flood_link_copies']} uni={f_u2['unicast_link_copies']}")

    # 4. 需要改道 ----------------------------------------------------------
    r.phase("阶段 4：再发需要改道的主机（首帧改道 + 备用线泛洪计数）")
    f_r1, s_r1 = c.send("H5", "H3")  # 陷阱帧：S3 旧项 H3->L13 仍转发但过时
    r.log_frame("reroute-trap", f_r1)
    r.check("★ 改道首帧 H5→H3 送达且目标仅收一次（旧端口仍可转发也不卡）",
            f_r1["delivered"] and f_r1["accept_count"] == 1,
            f"delivered={f_r1['delivered']} accept={f_r1['accept_count']} error={f_r1.get('error')}")
    route_r1 = f_r1["routes"][0]["chain_text"] if f_r1["routes"] else ""
    r.check("H5→H3 实际改道经备用线 L23 到达 S2→H3",
            "L23" in route_r1 and "S2" in route_r1, route_r1)
    r.check("R1 在 L23 产生 1 个泛洪副本", f_r1["flood_link_copies"].get("L23") == 1,
            str(f_r1["flood_link_copies"]))
    r.check("R1 在 S3 出现 stale-hit→泛洪决策事件",
            event_has(f_r1, type="lookup", lookup_status="stale-hit", switch="SW3"),
            "未找到 SW3 stale-hit 事件")
    r.check("R1 同时沿树泛洪到 L13（整树泛洪扇出）",
            f_r1["flood_link_copies"].get("L13") == 1, str(f_r1["flood_link_copies"]))
    l23_delta_r1 = link_stat(s_r1, "L23") - cut_flood["L23"]
    r.check("R1 后 L23 累计泛洪增量 = 1", l23_delta_r1 == 1, f"delta={l23_delta_r1}")

    f_r2, s_r2 = c.send("H1", "H3")  # 根侧改道：S1 旧项 L12 已断
    r.log_frame("reroute-root", f_r2)
    r.check("H1→H3 改道送达且仅收一次",
            f_r2["delivered"] and f_r2["accept_count"] == 1, f"error={f_r2.get('error')}")
    route_r2 = f_r2["routes"][0]["chain_text"] if f_r2["routes"] else ""
    r.check("H1→H3 路径为 S1-L13-S3-L23-S2-H3",
            all(x in route_r2 for x in ["S1", "L13", "S3", "L23", "S2"]), route_r2)
    r.check("R2 在 L13、L23 各产生 1 个泛洪副本",
            f_r2["flood_link_copies"].get("L13") == 1 and f_r2["flood_link_copies"].get("L23") == 1,
            str(f_r2["flood_link_copies"]))
    l23_delta_r2 = link_stat(s_r2, "L23") - cut_flood["L23"]
    r.check("两帧改道后备用线 L23 共多转 2 个泛洪帧", l23_delta_r2 == 2,
            f"delta={l23_delta_r2}")

    f_r3, s_r3 = c.send("H3", "H5")  # 回源：重新学习后应走 L23 单播
    r.log_frame("relearn", f_r3)
    r.check("回源 H3→H5 送达且仅收一次",
            f_r3["delivered"] and f_r3["accept_count"] == 1, f"error={f_r3.get('error')}")
    r.check("重新学习后 H3→H5 经 L23 纯单播",
            f_r3["flood_link_copies"] == {} and f_r3["unicast_link_copies"] == {"L23": 1},
            f"flood={f_r3['flood_link_copies']} uni={f_r3['unicast_link_copies']}")
    e_s3_h3_new = mac_entry(s_r3, "SW3", MAC_H3)
    e_s2_h5 = mac_entry(s_r3, "SW2", "AA:BB:CC:00:00:05")
    r.check("S3 的 H3 表项已被入端口学习刷新为 L23（有效）",
            e_s3_h3_new and e_s3_h3_new["port"] == "L23" and e_s3_h3_new["status"] == "fresh",
            str(e_s3_h3_new))
    r.check("S2 的 H5 表项为 L23（有效）",
            e_s2_h5 and e_s2_h5["port"] == "L23" and e_s2_h5["status"] == "fresh", str(e_s2_h5))
    r.check("单播回源不增加 L23 泛洪计数（仍为 2）",
            link_stat(s_r3, "L23") - cut_flood["L23"] == 2,
            str(link_stat(s_r3, "L23")))

    # 5. MAC 维护 ----------------------------------------------------------
    r.phase("阶段 5：MAC 表维护（只删失效项 / 清空）")
    pruned, s_prune = c.prune()
    print(f"  prune 删除: {pruned['removed_count']} 条")
    for rm in pruned["removed"]:
        print(f"    - {rm['switch']} {rm['mac']} -> {rm['port']}")
    r.check("只删失效项删除至少 1 条（SW1 的 H3→L12）",
            pruned["removed_count"] >= 1
            and any(x["switch"] == "SW1" and x["mac"].upper() == MAC_H3 and x["port"] == "L12"
                    for x in pruned["removed"]),
            str(pruned["removed"]))
    r.check("剪枝后失效表项归零", s_prune["stats"]["stale_entries"] == 0,
            str(s_prune["stats"]["stale_entries"]))
    total_before_clear = s_prune["stats"]["mac_entries_total"]
    cleared, s_clear = c.clear_mac()
    r.check("清空 MAC 表删除全部表项", cleared["removed"] == total_before_clear and total_before_clear > 0,
            f"cleared={cleared['removed']} before={total_before_clear}")
    r.check("清空后三台交换机表为空", s_clear["stats"]["mac_entries_total"] == 0,
            str(s_clear["stats"]["mac_entries_total"]))
    f_m, s_m = c.send("H2", "H6")
    r.log_frame("after-clear", f_m)
    r.check("清空后首帧 H2→H6 沿新树泛洪送达",
            f_m["delivered"] and f_m["accept_count"] == 1
            and f_m["flood_link_copies"].get("L13") == 1
            and f_m["flood_link_copies"].get("L23") == 1,
            f"flood={f_m['flood_link_copies']}")
    r.check("泛洪过程中 MAC 表重新学习（≥3 条）",
            s_m["stats"]["mac_entries_total"] >= 3, str(s_m["stats"]["mac_entries_total"]))

    # 6. 接回 --------------------------------------------------------------
    r.phase("阶段 6：接回 L12，核对树恢复与恢复后通信")
    action_b, s_back = c.toggle("L12", True)
    r.check("L12 恢复在线", action_b["up"] is True, str(action_b))
    r.check("转发树恢复为 {L12,L13}", s_back["tree_links"] == ["L12", "L13"],
            str(s_back["tree_links"]))
    e_sw2_h2 = mac_entry(s_back, "SW2", MAC_H2)
    r.check("接回后 SW2 的 H2→L23 按恢复树标记失效（L23 本端仍为指定转发口）",
            e_sw2_h2 and e_sw2_h2["port"] == "L23" and e_sw2_h2["status"] == "stale",
            str(e_sw2_h2))
    f_p1, s_p1 = c.send("H3", "H5")
    r.log_frame("reconnect-first", f_p1)
    r.check("接回后首帧 H3→H5 沿恢复树泛洪送达一次",
            f_p1["delivered"] and f_p1["accept_count"] == 1, f"error={f_p1.get('error')}")
    r.check("恢复树泛洪经过 L12 与 L13（不再经 L23 树边）",
            f_p1["flood_link_copies"].get("L12") == 1 and f_p1["flood_link_copies"].get("L13") == 1
            and "L23" not in f_p1["flood_link_copies"],
            str(f_p1["flood_link_copies"]))
    f_p2, s_p2 = c.send("H5", "H3")
    r.log_frame("reconnect-relearn", f_p2)
    r.check("再接续 H5→H3 经 L13+L12 单播送达（路径恢复）",
            f_p2["delivered"] and f_p2["accept_count"] == 1
            and f_p2["unicast_link_copies"] == {"L13": 1, "L12": 1}
            and f_p2["flood_link_copies"] == {},
            f"flood={f_p2['flood_link_copies']} uni={f_p2['unicast_link_copies']}")
    f_p3, s_p3 = c.send("H1", "H3")
    r.log_frame("reconnect-unicast", f_p3)
    r.check("恢复后 H1→H3 经 L12 直接单播",
            f_p3["delivered"] and f_p3["unicast_link_copies"] == {"L12": 1},
            f"flood={f_p3['flood_link_copies']} uni={f_p3['unicast_link_copies']}")

    # 7. 汇总 --------------------------------------------------------------
    r.phase("阶段 7：最终计数与证据落盘")
    s_final = c.state()
    print("  各互联线最终计数：")
    link_table = []
    for l in s_final["links"]:
        row = {"id": l["id"], "name": l["name"], "up": l["up"], "in_tree": l["in_tree"],
               "roles": l["roles"], **l["stats"]}
        link_table.append(row)
        print(f"    {l['id']} up={l['up']} tree={l['in_tree']} "
              f"flood={l['stats']['flood']} unicast={l['stats']['unicast']} total={l['stats']['total']}")

    total_pass = sum(1 for x in r.checks if x["ok"])
    total_fail = len(r.checks) - total_pass
    result = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "base_url": base,
        "summary": {"checks_total": len(r.checks), "passed": total_pass, "failed": total_fail},
        "checks": r.checks,
        "frames": r.frames_log,
        "link_final": link_table,
        "final_stats": s_final["stats"],
        "final_tree": s_final["tree_links"],
    }
    (OUT_DIR / "drill_result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    (OUT_DIR / "drill_transcript.md").write_text(render_markdown(result), encoding="utf-8")
    print(f"\n核对完成：{total_pass} 通过 / {total_fail} 失败")
    print(f"证据已写入: {OUT_DIR / 'drill_result.json'}")
    print(f"           {OUT_DIR / 'drill_transcript.md'}")
    return 1 if total_fail else 0


def render_markdown(result: Dict[str, Any]) -> str:
    lines: List[str] = []
    lines.append("# 环网断链改道 · 端到端核对实测记录\n")
    lines.append(f"- 生成时间：{result['generated_at']}")
    lines.append(f"- 服务地址：`{result['base_url']}`")
    lines.append(f"- 结果：**{result['summary']['passed']} 通过 / {result['summary']['failed']} 失败**\n")
    cur = ""
    for chk in result["checks"]:
        if chk["phase"] != cur:
            cur = chk["phase"]
            lines.append(f"\n## {cur}\n")
        mark = "✅" if chk["ok"] else "❌"
        lines.append(f"- {mark} {chk['name']}" + (f"（{chk['detail']}）" if (not chk["ok"] and chk["detail"]) else ""))
    lines.append("\n## 帧记录摘要\n")
    lines.append("| # | 序列 | 方向 | 送达 | 目标收次 | 泛洪副本 | 单播副本 | 路径 |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for fr in result["frames"]:
        lines.append(
            f"| {fr['seq']} | {fr['id']} | {fr['src']}→{fr['dst']} | "
            f"{'是' if fr['delivered'] else '否'} | {fr['accept_count']} | "
            f"{json.dumps(fr['flood'], ensure_ascii=False)} | "
            f"{json.dumps(fr['unicast'], ensure_ascii=False)} | {fr['route'] or '—'} |"
        )
    lines.append("\n## 各互联线最终计数\n")
    lines.append("| 链路 | 名称 | 在线 | 在树 | 端口角色 | 泛洪帧 | 单播帧 | 总帧 |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for l in result["link_final"]:
        roles = "/".join(f"{k}:{v}" for k, v in l["roles"].items())
        lines.append(f"| {l['id']} | {l['name']} | {'是' if l['up'] else '否'} | "
                     f"{'是' if l['in_tree'] else '否'} | {roles} | {l['flood']} | "
                     f"{l['unicast']} | {l['total']} |")
    lines.append(f"\n最终树：`{result['final_tree']}`；概览：`{json.dumps(result['final_stats'], ensure_ascii=False)}`\n")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="环网断链改道演练端到端核对")
    ap.add_argument("--base", default=os.environ.get("DRILL_BASE_URL", "http://127.0.0.1:8000"))
    args = ap.parse_args()
    try:
        return run(args.base)
    except RuntimeError as e:
        print(f"\n[ERROR] {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
