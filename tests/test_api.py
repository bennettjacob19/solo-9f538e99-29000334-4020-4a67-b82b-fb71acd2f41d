"""Flask 路由层测试（用 test_client，不占端口）。

运行：python3 tests/test_api.py   （需要已安装 Flask）
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from server import create_app  # noqa: E402

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


def main():
    app = create_app()
    app.testing = True
    client = app.test_client()

    print("[A] 页面与健康检查")
    r = client.get("/healthz")
    check("/healthz 200", r.status_code == 200 and r.get_json()["ok"] is True, r.status_code)
    r = client.get("/")
    check("/ 返回 HTML", r.status_code == 200 and "单 VLAN" in r.data.decode("utf-8"), r.status_code)
    r = client.get("/static/app.js")
    check("静态 app.js 可访问", r.status_code == 200 and b"sendFrame" in r.data, r.status_code)
    r = client.get("/static/styles.css")
    check("静态 styles.css 可访问", r.status_code == 200 and b"link-line" in r.data, r.status_code)

    print("[B] 状态快照结构")
    s = client.get("/api/state").get_json()
    check("快照含 links/switches/hosts/frames/stats",
          all(k in s for k in ("links", "switches", "hosts", "frames", "stats")))
    check("初始树 L12+L13", s["tree_links"] == ["L12", "L13"], s["tree_links"])
    check("6 主机", len(s["hosts"]) == 6)

    print("[C] 发帧与校验")
    r = client.post("/api/frames", json={"src": "H1", "dst": "H3"})
    data = r.get_json()
    check("发帧 200 且返回 frame", r.status_code == 200 and data["frame"]["delivered"],
          r.data[:200])
    check("帧目标收 1 次", data["frame"]["accept_count"] == 1)
    r = client.post("/api/frames", json={"src": "H1", "dst": "H1"})
    check("源目相同返回 400", r.status_code == 400 and "不能相同" in r.get_json()["error"],
          r.status_code)
    r = client.post("/api/frames", json={"src": "H9", "dst": "H1"})
    check("未知主机返回 404", r.status_code == 404, r.status_code)
    r = client.post("/api/frames", json={"src": "H1"})
    check("缺 dst 返回 400", r.status_code == 400, r.status_code)

    print("[D] 拔插与树变化")
    r = client.post("/api/links/L12/toggle", json={"up": False})
    d = r.get_json()
    check("拔 L12 返回 200", r.status_code == 200 and d["action"]["up"] is False)
    check("树变 L13+L23", d["state"]["tree_links"] == ["L13", "L23"], d["state"]["tree_links"])
    r = client.post("/api/links/NOPE/toggle", json={})
    check("未知链路 404", r.status_code == 404, r.status_code)
    r = client.post("/api/links/L12/toggle", json={"up": True})
    check("接回树恢复", r.get_json()["state"]["tree_links"] == ["L12", "L13"])

    print("[E] MAC 维护")
    client.post("/api/frames", json={"src": "H3", "dst": "H5"})
    r = client.post("/api/mac/prune", json={})
    check("prune 返回 removed_count", r.status_code == 200 and "removed_count" in r.get_json()["action"])
    r = client.post("/api/mac/clear", json={})
    check("clear 200 且 removed>0", r.status_code == 200 and r.get_json()["action"]["removed"] > 0)
    s = client.get("/api/state").get_json()
    check("清空后表为空", s["stats"]["mac_entries_total"] == 0)
    r = client.post("/api/mac/clear", json={"switch": "SW1"})
    check("按交换机清空可调用", r.status_code == 200)
    r = client.post("/api/mac/clear", json={"switch": "SWX"})
    check("未知交换机 404", r.status_code == 404)

    print("[F] 重置")
    r = client.post("/api/reset", json={})
    s = r.get_json()["state"]
    check("重置后帧计数归零", s["stats"]["frames_sent"] == 0 and s["stats"]["mac_entries_total"] == 0)
    check("重置后链路全在线、树复原",
          all(l["up"] for l in s["links"]) and s["tree_links"] == ["L12", "L13"])

    print(f"\nAPI 测试结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
