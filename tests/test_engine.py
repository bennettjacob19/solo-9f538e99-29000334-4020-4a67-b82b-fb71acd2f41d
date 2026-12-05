"""内核不变量测试：不依赖 Flask，直接跑 sim.engine。

运行：python3 tests/test_engine.py
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sim.engine import Network, flow_member_hash  # noqa: E402
from sim.tree import ROLE_BLOCKING  # noqa: E402
from sim import topology as topo  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


def frame(net: Network, src: str, dst: str):
    return net.send_frame(src, dst)


DIRECT_PAIRS = [
    ("H1", "H3"), ("H1", "H4"), ("H2", "H3"), ("H2", "H4"),
    ("H3", "H1"), ("H3", "H2"), ("H4", "H1"), ("H4", "H2"),
]
EXTRA_PAIRS = [
    ("H3", "H5"), ("H3", "H6"), ("H4", "H5"), ("H4", "H6"),
    ("H5", "H3"), ("H6", "H3"), ("H5", "H4"), ("H6", "H4"),
]
CANONICAL_HOME = {
    ("H1", "H3"): "L12a", ("H1", "H4"): "L12b",
    ("H2", "H3"): "L12b", ("H2", "H4"): "L12a",
    ("H3", "H1"): "L12a", ("H3", "H2"): "L12b",
    ("H4", "H1"): "L12b", ("H4", "H2"): "L12a",
}


def l12_members(r) -> list:
    return [t["link"] for t in r.traversed_links if t.get("aggregate") == "L12"]


def assert_invariant(net: Network, tag: str) -> None:
    l12 = net.link_stats["L12"]
    a = net.link_stats["L12a"]
    b = net.link_stats["L12b"]
    check(f"[{tag}] L12.total == L12a+L12b", l12["total"] == a["total"] + b["total"],
          f"L12={l12} A={a} B={b}")
    check(f"[{tag}] L12 flood/unicast 分量守恒",
          l12["flood"] == a["flood"] + b["flood"] and l12["unicast"] == a["unicast"] + b["unicast"],
          f"L12={l12} A={a} B={b}")


def test_initial_tree() -> None:
    print("[1] 初始转发树（固定根 SW1，成本均 1）")
    net = Network()
    snap = net.snapshot()
    check("树边为 L12+L13", set(snap["tree_links"]) == {"L12", "L13"}, snap["tree_links"])
    l23 = next(l for l in snap["links"] if l["id"] == "L23")
    check("L23 在 SW3 端阻塞", l23["roles"]["SW3"] == ROLE_BLOCKING, l23["roles"])
    check("L23 初始泛洪计数为 0", l23["stats"]["flood"] == 0)
    l12 = next(l for l in snap["links"] if l["id"] == "L12")
    check("SW2 在 L12 上是根端口", l12["roles"]["SW2"] == "ROOT", l12["roles"])
    l13 = next(l for l in snap["links"] if l["id"] == "L13")
    check("SW3 在 L13 上是根端口", l13["roles"]["SW3"] == "ROOT", l13["roles"])


def test_learning_sequence_and_cut() -> None:
    print("[2] 先学地址 → 断 L12 → 未变/改道序列")
    net = Network()
    for s, d in [("H1", "H3"), ("H3", "H1"), ("H3", "H5"), ("H5", "H3")]:
        r = frame(net, s, d)
        check(f"学习帧 {s}->{d} 送达且仅一次", r.delivered and r.accept_count == 1,
              f"delivered={r.delivered} accept={r.accept_count}")

    tables = net.snapshot()["switches"]
    s3 = next(s for s in tables if s["id"] == "SW3")
    h3_entry = next(e for e in s3["mac_entries"] if e["mac"] == "AA:BB:CC:00:00:03")
    check("学习阶段 S3 学到 H3 走 L13（绕根）", h3_entry["port"] == "L13", h3_entry)

    info = net.toggle_link("L12", False)
    check("断线后树变为 L13+L23", set(info["tree_links"]) == {"L13", "L23"}, info)

    snap = net.snapshot()
    s3 = next(s for s in snap["switches"] if s["id"] == "SW3")
    h3_stale = next(e for e in s3["mac_entries"] if e["mac"] == "AA:BB:CC:00:00:03")
    check("关键陷阱：S3 的 H3->L13 被判失效", h3_stale["status"] == "stale", h3_stale)
    check("失效原因点明 L13 端口仍可转发但首跳变 L23",
          "L23" in (h3_stale["stale_reason"] or "") and "仍可转发" in (h3_stale["stale_reason"] or ""),
          h3_stale.get("stale_reason"))
    l13 = next(l for l in snap["links"] if l["id"] == "L13")
    check("L13 断线后仍在树上（端口确实仍可转发）", l13["in_tree"] and l13["up"])

    # 路径未变：H1->H5 仍走 L13 单播
    u1 = frame(net, "H1", "H5")
    check("未变路径 H1->H5 送达一次", u1.delivered and u1.accept_count == 1)
    check("H1->H5 为纯单播且只走 L13",
          u1.flood_link_copies == {} and u1.unicast_link_copies == {"L13": 1},
          (u1.flood_link_copies, u1.unicast_link_copies))
    check("未变测试不增加 L23 泛洪", net.link_stats["L23"]["flood"] == 0)

    # 需要改道的首帧：H5->H3（旧表项指向仍转发的 L13）
    r1 = frame(net, "H5", "H3")
    check("改道首帧 H5->H3 仍送达且目标只收一次", r1.delivered and r1.accept_count == 1,
          f"accept={r1.accept_count} err={r1.error}")
    route_h3 = next(r for r in r1.routes if r["host"] == "H3")
    check("改道路径经过备用线 L23", "L23" in route_h3["chain"], route_h3["chain_text"])
    check("R1 在 L23 产生 1 个泛洪副本", r1.flood_link_copies.get("L23") == 1,
          r1.flood_link_copies)
    stale_events = [e for e in r1.events if e["type"] == "lookup" and e.get("stale")]
    check("轨迹中存在 stale-hit 改泛洪决策", len(stale_events) >= 1)

    # 第二改道帧 H1->H3：S1 旧表 L12 已断，同样泛洪改道
    r2 = frame(net, "H1", "H3")
    check("H1->H3 改道送达一次", r2.delivered and r2.accept_count == 1)
    check("R2 经 L13 与 L23 泛洪",
          r2.flood_link_copies.get("L13") == 1 and r2.flood_link_copies.get("L23") == 1,
          r2.flood_link_copies)
    check("两帧改道后备用线 L23 累计泛洪 2 帧", net.link_stats["L23"]["flood"] == 2,
          net.link_stats["L23"])

    # 回源帧 H3->H5：学习刷新后应走 L23 单播
    r3 = frame(net, "H3", "H5")
    check("回源 H3->H5 送达一次", r3.delivered and r3.accept_count == 1)
    check("重新学习后 H3->H5 经 L23 单播",
          r3.unicast_link_copies == {"L23": 1} and r3.flood_link_copies == {},
          (r3.flood_link_copies, r3.unicast_link_copies))
    check("L23 泛洪计数不随后续单播增加", net.link_stats["L23"]["flood"] == 2)


def test_mac_ops_and_reconnect() -> None:
    print("[3] MAC 维护 + 接回")
    net = Network()
    for s, d in [("H1", "H3"), ("H3", "H1"), ("H3", "H5"), ("H5", "H3")]:
        frame(net, s, d)
    net.toggle_link("L12", False)
    frame(net, "H1", "H5")
    frame(net, "H5", "H3")
    frame(net, "H1", "H3")
    frame(net, "H3", "H5")

    pruned = net.prune_stale()
    check("只删失效项至少删掉 SW1 的 H3->L12", pruned["removed_count"] >= 1, pruned["removed"])
    remaining_stale = net.snapshot()["stats"]["stale_entries"]
    check("剪枝后无失效项", remaining_stale == 0, remaining_stale)

    cleared = net.clear_mac()
    check("清空返回删除条数 > 0", cleared["removed"] > 0)
    check("清空后所有 MAC 表为空",
          all(len(t) == 0 for t in net.mac_tables.values()))

    r = frame(net, "H2", "H6")
    check("清空后首帧 H2->H6 泛洪送达", r.delivered and r.accept_count == 1)
    check("清空后学习重建表项", net.snapshot()["stats"]["mac_entries_total"] >= 3)

    info = net.toggle_link("L12", True)
    check("接回后树恢复 L12+L13", set(info["tree_links"]) == {"L12", "L13"}, info)
    snap = net.snapshot()
    sw2 = next(s for s in snap["switches"] if s["id"] == "SW2")
    h2 = next(e for e in sw2["mac_entries"] if e["mac"] == "AA:BB:CC:00:00:02")
    check("接回后 SW2 的 H2->L23 成为新失效项（L23 端口仍转发）",
          h2["status"] == "stale" and h2["port"] == "L23", h2)

    r1 = frame(net, "H3", "H5")
    check("接回后首帧 H3->H5 送达一次（沿恢复树泛洪）",
          r1.delivered and r1.accept_count == 1, f"err={r1.error}")
    r2 = frame(net, "H5", "H3")
    check("接回再学后 H5->H3 单播经 L13+L12",
          r2.delivered and r2.unicast_link_copies == {"L13": 1, "L12": 1},
          (r2.flood_link_copies, r2.unicast_link_copies))


def test_every_host_at_most_once() -> None:
    print("[4] 每帧每个主机最多收一次（随机序列压测）")
    import random
    net = Network()
    hosts = ["H1", "H2", "H3", "H4", "H5", "H6"]
    rng = random.Random(42)
    links = ["L12", "L13", "L23"]
    for i in range(120):
        if i % 17 == 0:
            lid = rng.choice(links)
            cur = net.link_up[lid]
            net.toggle_link(lid, not cur)
        s, d = rng.sample(hosts, 2)
        r = frame(net, s, d)
        counts: dict = {}
        for rc in r.receipts:
            if rc["received_copy"]:
                counts[rc["host_id"]] = counts.get(rc["host_id"], 0) + 1
        dup = [h for h, c in counts.items() if c > 1]
        check(f"帧 #{r.seq} {s}->{d} 无主机重复收帧", not dup, f"dups={dup}")
        dst = topo_host = None
        # 目的主机若在可达分量中必须恰好接受一次
        dst_recv = [rc for rc in r.receipts if rc["host_id"] == d]
        if dst_recv and any(rc["accepted"] for rc in dst_recv):
            check(f"帧 #{r.seq} 目的 {d} 接受恰好一次", r.accept_count == 1,
                  f"accept={r.accept_count}")
        if FAIL:
            break


def test_partition_unreachable() -> None:
    print("[5] 双线上拔导致分区时不误送达")
    net = Network()
    net.toggle_link("L12", False)
    net.toggle_link("L13", False)  # SW1 被孤立；SW2-SW3 仍经 L23 成树
    r = frame(net, "H1", "H3")
    check("分区帧 H1->H3 未送达", not r.delivered)
    check("H1 仍在本机被... 源不会收到自己；H2 应有副本",
          any(rc["host_id"] == "H2" and rc["received_copy"] for rc in r.receipts))
    r2 = frame(net, "H3", "H5")
    check("同分量内 H3->H5 经 L23 仍送达", r2.delivered and r2.accept_count == 1)


def test_lag_aggregate_sticky() -> None:
    print("[6] L12 聚合口：分流/固定/泛洪一份/单线断/sticky 接回/双线全断")
    net = Network()
    snap = net.snapshot()
    check("快照含两条成员线 L12a/L12b",
          [m["id"] for m in snap["member_links"]] == ["L12a", "L12b"])
    agg = snap["lag"]["aggregates"][0]
    check("L12 聚合口初始两成员 active", agg["active_members"] == ["L12a", "L12b"], agg)
    l12row = next(l for l in snap["links"] if l["id"] == "L12")
    check("L12 逻辑行标记 aggregate 且在树", l12row["kind"] == "aggregate" and l12row["in_tree"])
    assert_invariant(net, "初始")

    net.set_lag_policy("sticky")
    used_first = {}
    for s, d in DIRECT_PAIRS:
        r1 = frame(net, s, d)
        check(f"LAG 分流 {s}->{d} 送达一次", r1.delivered and r1.accept_count == 1,
              f"err={r1.error}")
        m1 = l12_members(r1)
        check(f"LAG {s}->{d} 过聚合口恰一个成员副本", len(m1) == 1 and sum(r1.member_link_copies.values()) == 1,
              str(m1))
        used_first[(s, d)] = m1[0]
        r2 = frame(net, s, d)
        m2 = l12_members(r2)
        check(f"★ 同 MAC 流重复发送固定成员 {used_first[(s,d)]}",
              len(m2) == 1 and m2[0] == used_first[(s, d)], f"first={m1} second={m2}")
    check("★ 8 对主机对分流到两条成员且映射为确定性 4/4",
          set(used_first.values()) == {"L12a", "L12b"} and used_first == CANONICAL_HOME,
          str(used_first))
    assert_invariant(net, "分流后")

    # 清空 MAC 后泛洪经过聚合口仍只发一份
    net.clear_mac()
    rf = frame(net, "H2", "H4")
    check("空表泛洪 H2->H4 送达一次", rf.delivered and rf.accept_count == 1)
    check("泛洪在 L12/L13 各一逻辑副本",
          rf.flood_link_copies.get("L12") == 1 and rf.flood_link_copies.get("L13") == 1,
          rf.flood_link_copies)
    mf = l12_members(rf)
    check("★ 泛洪过聚合口只选一个成员且为固定成员 L12a",
          len(mf) == 1 and mf[0] == "L12a" and rf.member_link_copies == {"L12a": 1},
          f"{mf} {rf.member_link_copies}")

    # 拔 L12a：聚合口仍在、树不变、全部走 L12b、L12a 计数冻结
    info = net.toggle_link("L12a", False)
    check("成员拔插返回 member/aggregate", info["kind"] == "member" and info["aggregate"] == "L12"
          and info["up"] is False and info["aggregate_up"] is True and info["tree_changed"] is False, info)
    check("单线后树仍为 L12+L13", set(net.tree.tree_links) == {"L12", "L13"})
    a_frozen = net.link_stats["L12a"]["total"]
    failover = 0
    for s, d in DIRECT_PAIRS:
        r = frame(net, s, d)
        m = l12_members(r)
        check(f"单线态 {s}->{d} 全走 L12b 且送达",
              r.delivered and r.accept_count == 1 and len(m) == 1 and m[0] == "L12b",
              f"{m} err={r.error}")
        failover += sum(1 for ev in r.events if ev.get("type") == "lag_select"
                        and ev.get("reason") == "failover")
    check("4 条原 L12a 流产生 failover 事件", failover >= 4, f"failover={failover}")
    check("L12a 计数冻结", net.link_stats["L12a"]["total"] == a_frozen,
          f"{a_frozen} -> {net.link_stats['L12a']['total']}")
    snap = net.snapshot()
    check("MAC 表端口从不出现成员 id",
          all(e["port"] not in ("L12a", "L12b") for sw in snap["switches"] for e in sw["mac_entries"]))
    l12_entries = [e for sw in snap["switches"] for e in sw["mac_entries"] if e["port"] == "L12"]
    check("单线期间 L12 聚合表项均有效", len(l12_entries) >= 3 and all(e["status"] == "fresh" for e in l12_entries),
          str([(e["mac"][-4:], e["status"]) for e in l12_entries]))
    assert_invariant(net, "单线")

    # sticky 接回：旧流回 home；新流可使用接回成员
    back = net.toggle_link("L12a", True)
    check("sticky 接回不重分", back["lag_rebalanced"] == [] and back["up"] is True, back)
    for s, d in DIRECT_PAIRS:
        r = frame(net, s, d)
        m = l12_members(r)
        check(f"★ sticky 接回旧流 {s}->{d} 回原成员 {used_first[(s,d)]}",
              len(m) == 1 and m[0] == used_first[(s, d)], f"home={used_first[(s,d)]} used={m}")
    new_used = set()
    for s, d in EXTRA_PAIRS:
        r = frame(net, s, d)
        m = l12_members(r)
        check(f"新流 {s}->{d} 送达且过 L12 一个成员",
              r.delivered and r.accept_count == 1 and len(m) == 1, f"{m} err={r.error}")
        new_used.update(m)
    check("★ 接回的 L12a 参与新流分配，且新流两成员都用到",
          "L12a" in new_used and new_used == {"L12a", "L12b"}, str(new_used))
    assert_invariant(net, "sticky 接回")

    # 双线全断：L12 才断开，树变 {L13,L23}，改道送达
    net.toggle_link("L12a", False)
    d2 = net.toggle_link("L12b", False)
    check("第二条成员拔下后聚合口 down 且树变化",
          d2["aggregate_up"] is False and d2["tree_changed"] is True, d2)
    check("双线全断后树为 L13+L23", set(net.tree.tree_links) == {"L13", "L23"})
    r = frame(net, "H1", "H3")
    check("全断后 H1->H3 经 L13+L23 送达一次",
          r.delivered and r.accept_count == 1 and r.flood_link_copies.get("L13") == 1
          and r.flood_link_copies.get("L23") == 1 and r.member_link_copies == {},
          f"flood={r.flood_link_copies} members={r.member_link_copies} err={r.error}")
    route = r.routes[0]["chain_text"] if r.routes else ""
    check("改道路径含 L13/L23 不含 L12", "L13" in route and "L23" in route and "L12" not in route.replace("L12a", "").replace("L12b", ""), route)
    stale_l12 = [e for sw in net.snapshot()["switches"] for e in sw["mac_entries"] if e["port"] == "L12"]
    check("L12 表项标失效且原因含全部成员",
          len(stale_l12) >= 1 and all(e["status"] == "stale" and "全部成员" in (e["stale_reason"] or "")
                                       for e in stale_l12),
          str([(e["mac"][-4:], e["stale_reason"]) for e in stale_l12]))
    assert_invariant(net, "双线全断")

    # 聚合口整体接回
    rec = net.toggle_link("L12", True)
    check("整体接回 L12 两成员均在线、树恢复",
          net.link_up["L12"] is True and all(net.member_up[m] for m in ("L12a", "L12b"))
          and set(net.tree.tree_links) == {"L12", "L13"}, rec)
    r = frame(net, "H1", "H3")
    m = l12_members(r)
    check("恢复后 H1->H3 经聚合口 L12a（sticky home）送达",
          r.delivered and len(m) == 1 and m[0] == "L12a", f"{m}")
    assert_invariant(net, "恢复")


def test_lag_rebalance_and_stress() -> None:
    print("[7] L12 rebalance 接回重分 + 成员随机拔插守恒压测")
    net = Network()  # 默认 rebalance
    net.set_lag_policy("rebalance")
    for s, d in DIRECT_PAIRS:
        frame(net, s, d)

    def pin_of(pair):
        s, d = pair
        return net.lag_pins[("L12", topo.HOST_BY_ID[s].mac.upper(), topo.HOST_BY_ID[d].mac.upper())]

    home = {p: pin_of(p) for p in DIRECT_PAIRS}
    check("rebalance 初始映射 4/4 与哈希一致", home == CANONICAL_HOME, str(home))

    net.toggle_link("L12a", False)
    for s, d in DIRECT_PAIRS:
        r = frame(net, s, d)
        m = l12_members(r)
        check(f"rebalance 断线期 {s}->{d} 走 L12b", r.delivered and m == ["L12b"], str(m))
    during = {p: pin_of(p) for p in DIRECT_PAIRS}
    check("rebalance 断线期流重钉到 L12b", all(v == "L12b" for v in during.values()), str(during))

    act = net.toggle_link("L12a", True)
    changed = act["lag_rebalanced"]
    check("★ 接回重分：4 条旧流 L12b->L12a",
          len(changed) == 4
          and all(ch["old_member"] == "L12b" and ch["new_member"] == "L12a" for ch in changed),
          str(changed))
    for s, d in DIRECT_PAIRS:
        r = frame(net, s, d)
        m = l12_members(r)
        pin = net.lag_pins[("L12", topo.HOST_BY_ID[s].mac.upper(), topo.HOST_BY_ID[d].mac.upper())]
        check(f"重分后 {s}->{d} 实际成员与固定表一致 {pin}", m == [pin] and r.delivered, f"used={m} pin={pin}")
    manual = net.rebalance_lag("L12")
    check("已均衡时手动重分 0 迁移", manual == [], str(manual))

    # 随机成员拔插 + 随机主机对压测：每帧每主机至多一次、计数恒等式始终成立
    import random
    rng = random.Random(7)
    hosts = ["H1", "H2", "H3", "H4", "H5", "H6"]
    members = ["L12a", "L12b"]
    for i in range(80):
        if i % 5 == 0:
            mid = rng.choice(members)
            net.toggle_link(mid, not net.member_up[mid])
        if i % 11 == 0:
            net.toggle_link("L13", not net.link_up["L13"])
        s, d = rng.sample(hosts, 2)
        r = frame(net, s, d)
        counts: dict = {}
        for rc in r.receipts:
            if rc["received_copy"]:
                counts[rc["host_id"]] = counts.get(rc["host_id"], 0) + 1
        dup = [h for h, c in counts.items() if c > 1]
        check(f"LAG 压测帧 #{r.seq} {s}->{d} 无重复收帧", not dup, f"dups={dup}")
        # 每帧经过 L12 的成员副本总数必须等于逻辑 L12 副本总数（0 或 1 个穿越）
        l12_logical = r.flood_link_copies.get("L12", 0) + r.unicast_link_copies.get("L12", 0)
        l12_physical = sum(r.member_link_copies.values())
        check(f"LAG 压测帧 #{r.seq} 逻辑/成员副本数一致", l12_logical == l12_physical,
              f"logical={l12_logical} physical={l12_physical}")
        if i % 10 == 9:
            assert_invariant(net, f"压测#{i}")
        if FAIL:
            break


def main() -> int:
    test_initial_tree()
    test_learning_sequence_and_cut()
    test_mac_ops_and_reconnect()
    test_every_host_at_most_once()
    test_partition_unreachable()
    test_lag_aggregate_sticky()
    test_lag_rebalance_and_stress()
    print(f"\n结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
