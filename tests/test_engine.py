"""内核不变量测试：不依赖 Flask，直接跑 sim.engine。

运行：python3 tests/test_engine.py
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sim.engine import Network  # noqa: E402
from sim.tree import ROLE_BLOCKING  # noqa: E402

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


def main() -> int:
    test_initial_tree()
    test_learning_sequence_and_cut()
    test_mac_ops_and_reconnect()
    test_every_host_at_most_once()
    test_partition_unreachable()
    print(f"\n结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
