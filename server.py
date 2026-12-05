"""Flask 单 VLAN 环网断链改道 + L12 聚合口演练台。

启动：
    python3 server.py                # 本地直跑（默认 0.0.0.0:8000）
    docker compose up --build        # 容器方式（见 docker-compose.yml）

API：
    GET  /api/state                 完整快照（拓扑/聚合成员/流分配/树/MAC 表/帧记录/计数）
    POST /api/links/<lid>/toggle    拔插链路；lid 可为 L12（聚合口整体）、
                                    L12a/L12b（聚合成员）、L13、L23；
                                    body 可选 {"up": true|false}
    POST /api/frames                发帧 {"src": "H1", "dst": "H3"}
    POST /api/lag/policy            设置聚合口接回策略 {"policy": "rebalance"|"sticky"}
    POST /api/lag/rebalance         立即按当前在线成员重分已有流（可选 {"aggregate":"L12"}）
    POST /api/mac/clear             清空 MAC 表，body 可选 {"switch": "SW1"}
    POST /api/mac/prune             只删除失效表项
    POST /api/reset                 重置整个演练
    GET  /healthz                   健康检查
"""

from __future__ import annotations

import os
from typing import Any, Dict

from flask import Flask, jsonify, render_template, request

from sim.engine import Network

# 单进程单例：gunicorn 以 1 worker + 多线程运行，保证演练状态一致。
network = Network()


def create_app() -> Flask:
    app = Flask(
        __name__,
        template_folder="templates",
        static_folder="static",
    )
    # Flask 3：JSON 直接输出中文（不转 \uXXXX）
    app.json.ensure_ascii = False

    @app.get("/")
    def index() -> str:
        return render_template("index.html")

    @app.get("/healthz")
    def healthz():
        return jsonify({"ok": True, "service": "vlan-ring-drill", "status": "running"})

    @app.get("/api/state")
    def api_state():
        return jsonify(network.snapshot())

    @app.post("/api/links/<link_id>/toggle")
    def api_toggle_link(link_id: str):
        body: Dict[str, Any] = request.get_json(silent=True) or {}
        up = body.get("up")
        try:
            result = network.toggle_link(link_id, up)
        except KeyError:
            return jsonify({"error": f"未知互联线 {link_id}"}), 404
        return jsonify({"ok": True, "action": result, "state": network.snapshot()})

    @app.post("/api/lag/policy")
    def api_lag_policy():
        body = request.get_json(silent=True) or {}
        policy = body.get("policy")
        try:
            result = network.set_lag_policy(str(policy))
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        return jsonify({"ok": True, "action": result, "state": network.snapshot()})

    @app.post("/api/lag/rebalance")
    def api_lag_rebalance():
        body = request.get_json(silent=True) or {}
        agg = body.get("aggregate")
        changed = network.rebalance_lag(str(agg) if agg else None)
        network.last_event = (
            f"已按当前在线成员立即重分聚合流：{len(changed)} 条已有流改走成员"
        )
        return jsonify({
            "ok": True,
            "action": {"rebalanced_count": len(changed), "rebalanced": changed,
                       "event": network.last_event},
            "state": network.snapshot(),
        })

    @app.post("/api/frames")
    def api_send_frame():
        body = request.get_json(silent=True) or {}
        src = body.get("src")
        dst = body.get("dst")
        if not src or not dst:
            return jsonify({"error": "需要提供 src 与 dst 主机 id"}), 400
        try:
            rec = network.send_frame(str(src), str(dst))
        except KeyError as e:
            return jsonify({"error": f"未知主机 {e.args[0]}"}), 404
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        return jsonify({"ok": True, "frame": rec.to_dict(), "state": network.snapshot()})

    @app.post("/api/mac/clear")
    def api_mac_clear():
        body = request.get_json(silent=True) or {}
        switch = body.get("switch")
        try:
            result = network.clear_mac(str(switch) if switch else None)
        except KeyError:
            return jsonify({"error": f"未知交换机 {switch}"}), 404
        return jsonify({"ok": True, "action": result, "state": network.snapshot()})

    @app.post("/api/mac/prune")
    def api_mac_prune():
        result = network.prune_stale()
        return jsonify({"ok": True, "action": result, "state": network.snapshot()})

    @app.post("/api/reset")
    def api_reset():
        network.reset()
        return jsonify({"ok": True, "state": network.snapshot()})

    return app


app = create_app()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    app.run(host="0.0.0.0", port=port, threaded=True, debug=False)
