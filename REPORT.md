# L12 聚合口（双成员并行线）· 交付核对报告

- 日期：2026-12-05
- 任务：在原“单 VLAN 环网断链改道演练台”上给 **L12 加一条并行线，两条线组成一个聚合口**；值班员可在原演练页分别拔插成员、选主机发帧，从逐帧路径和成员计数看流量分到哪条线；两线在线时不同主机对分到两条线；同一源/目的 MAC 组合在成员状态不变时固定走一条；泛洪经过聚合口只发一份；拔一条后过 L12 的帧全走剩余成员；生成树和 MAC 表仍按同一个聚合口工作；两条全断才判 L12 断开；接回后可选“重分已有流”或“旧流留原成员”，两种做法都让接回成员参与新流分配；成员帧数之和与 L12 汇总一致；用 Docker Compose 启动；交付前核对并试发不同主机对，验证单线断开、接回、双线全断；写明做成了什么、实测结果、待补事项。
- 结论：**需求全部做成，五层自动化核对共 811 项断言/检查全部通过**（内核 533 + Flask API 36 + LAG HTTP 端到端 188 + 原环网 HTTP 回归 54 + 真实 Chromium/jsdom 页面交互冒烟 0 错误）；规定的“不同主机对分流 → 同流固定 → 泛洪一份 → 拔单线 → 两种接回策略 → 双线全断改道 → 接回恢复”序列已实测跑通，证据落盘 `verification/`。**唯一未在本沙箱执行的是 `docker compose up`**（环境无 Docker 守护进程、非 root、无 rootless 条件）；已用 Compose v2.32.4 CLI 校验编排文件、用 Dockerfile 同款 gunicorn 命令在本机跑完全部 HTTP 核对，并用真实 Chromium 截图做了目视核对（见待补第 1 条）。

---

## 一、做成的事项（需求逐条对照）

| # | 需求 | 实现 | 位置 |
|---|---|---|---|
| 1 | L12 加并行线、两条组成聚合口 | 拓扑模型改为“逻辑链路 + 物理成员”：`L12` 为 `kind="aggregate"` 聚合口（成员 `("L12a","L12b")`），新增两条 `MEMBER_LINKS`（同名端点 S1↔S2）；`LINK_BY_ID` 同时含逻辑/成员，`MEMBERS_OF_AGG`/`AGG_OF_MEMBER` 建索引 | `sim/topology.py` |
| 2 | 原演练页分别拔插成员、选主机发帧 | SVG 中 L12 画成对角线两侧两条独立可点的并行青绿色线（`data-link="L12a/L12b"`，各带计数徽章），紫色 `L12 聚合口` 徽标可整体拔插；右侧新增“L12 聚合口·成员与流分配”卡片（每成员状态/计数/拔插按钮、策略切换、立即重分、流固定表、守恒行）；链路控制卡 L12 卡内含两个成员按钮；右侧链路表保留 L12 汇总行 | `templates/index.html`、`static/app.js`（`renderSvgLinks/renderLinkControls/renderLagCard`）、`static/styles.css` |
| 3 | 从逐帧路径和成员计数看分到哪条线 | 帧路径链在聚合口处追加**实际成员 id**（如 `…→S1→L12a→S2→…`）；帧卡有“聚合成员 L12a·泛洪/单播 1 份”芯片；轨迹新增 `lag_select`“聚合选成员”事件（含哈希/pinned/failover 原因）；SVG 成员徽章、LAG 卡片、链路表均有成员 `flood/unicast/total` 计数 | `sim/engine.py`（`cross_link`/事件）、`static/app.js`（`eventTag/eventText/routeChips/renderFrameList`） |
| 4 | 两线在线时不同主机对分到两条线 | 确定性 FNV-1a 流哈希 `hash(agg|srcMAC|dstMAC) % 在线成员数`；内置 8 对 S1↔S2 主机对实测 **4/4 分流**，另 8 对 S2↔S3 新流也是 4/4；流固定表（pin）在快照 `lag.aggregates[].pins` 实时可见 | `sim/engine.py`（`flow_member_hash/pick_lag_member`）、`scripts/verify_lag.py` |
| 5 | 同一源、目的 MAC 组合状态不变固定走一条 | 每条 `(L12,srcMAC,dstMAC)` 首次选路后记入 `lag_pins`（主成员），之后命中 pin 恒走同一成员；核对脚本对 8 对各发两遍逐帧比对成员一致（16/16） | 同上；`verify_lag.py` A1 |
| 6 | 泛洪经过聚合口只发一份 | 聚合口是树/泛洪的**一个逻辑出口**，`cross_link("L12",…)` 内只 `pick_lag_member` 选一个成员、只计一次；空表泛洪 `H2→H4` 实测逻辑副本 `{L12:1,L13:1}`、成员副本 `{L12a:1}`，无任何帧同时走两成员 | `sim/engine.py`；`verify_lag.py` A2（188 项中含“恰好 1 个成员副本”逐帧断言） |
| 7 | 拔一条后过 L12 的帧全走剩下成员 | 成员 down 后 `active_members` 只剩存活者；sticky 下主成员离线按哈希选存活成员（本拓扑即唯一剩余线）并记 `failover` 事件、**不改 home pin**；实测拔 `L12a` 后 8 对主机对全部走 `L12b`、4 条原 L12a 流产生 failover 事件、`L12a` 帧数冻结 | `sim/engine.py`；`verify_lag.py` A3、`tests/test_engine.py` `test_lag_aggregate_sticky` |
| 8 | 生成树和 MAC 表仍按同一个聚合口工作 | `compute_tree` 只吃逻辑链路（L12 一条边、一个 ROOT/DESIGNATED 角色）；MAC 学习把成员入端口经 `topo.logical_port()` 归一化为 `L12`，MAC 表项端口永不出现 `L12a/L12b`；单线态 L12 表项全部 fresh，树保持 `{L12,L13}` | `sim/tree.py`（未改选举）、`sim/engine.py` `learn()/entry_staleness()`；A3 断言 |
| 9 | 两条全断才把 L12 判为断开 | 聚合口 `up = 任一成员在线`；两成员全断后 `link_up["L12"]=False` → 树重算 `{L13,L23}`、L12 行 `up=false/in_tree=false`、L12 MAC 项标 stale，原因“聚合口 L12 的全部成员（L12a, L12b）均已拔下”；`H1→H3` 改道 `L13→L23` 送达一次 | `sim/engine.py` `toggle_link/link_is_up/entry_staleness`；A5 |
| 10 | 接回可重分已有流，也可留原成员；两者都让接回成员参与新流 | 新增 `POST /api/lag/policy`（`rebalance`/`sticky`）与页面分段开关；成员接回时：rebalance 立即 `rebalance_lag()` 按两成员重哈希全部 pin（实测确定性迁移 **4 条旧流 L12b→L12a**），sticky 不动 home pin（实测 8/8 旧流回到原成员）；另有 `POST /api/lag/rebalance`“立即重分”按钮。两种策略下新流都按哈希分配，实测接回的 L12a 都承担了新流（EXTRA 8 对 4/4） | `server.py`、`sim/engine.py`（`set_lag_policy/rebalance_lag`）、`static/app.js`（`setLagPolicy/rebalanceLag/renderLagCard`）；A4/B |
| 11 | 成员帧数之和与原 L12 汇总一致 | 计数双账：每次过聚合口逻辑口 `L12` 与实际成员各 `flood/unicast/total +1`；全局概览只汇总逻辑链路防双计；LAG 卡片实时显示守恒行（✓）；核对脚本在每个阶段断言 `L12.* == L12a.*+L12b.*` 及 `lag_member_frames_total` | `sim/engine.py`（`reset/snapshot/cross_link`）、`static/app.js` `renderLagCard`；`check_invariant()` 共 10 个检查点 |
| 12 | Docker Compose 启动演练页 | `Dockerfile`/`docker-compose.yml` 无需改动即覆盖新代码（COPY `server.py sim templates static`，新逻辑全在 `sim/` 与 `static/` 内）；compose 仍为 `vlan-ring-drill` 服务、`${DRILL_PORT:-8000}:8000`、gunicorn 单 worker/4 线程、healthcheck | `Dockerfile`、`docker-compose.yml` |
| 13 | 交付前核对、试发不同主机对、验证三种故障态、写明报告 | 新增 `scripts/verify_lag.py`（612 行，188 断言，产出 `verification/lag_result.json`/`lag_transcript.md`/`lag_run_console.log`）；扩充 `tests/test_engine.py`（+278 断言）与 `tests/test_api.py`（+13）；jsdom + 真实 Chromium 冒烟/截图；本报告 | `scripts/`、`tests/`、`verification/`、`REPORT.md` |

### 关键设计：为什么“同流固定”和“泛洪一份”能同时成立

真实 LAG 中交换机把聚合口当作一个逻辑端口：STP 看到的是 L12 这一条边，
MAC 表学到的是 `L12`；只有在**帧从聚合口发出的那一刻**，LAG 驱动才按流哈希
选一个物理成员。本内核把这一层显式建模为 `pick_lag_member(agg, src_mac, dst_mac)`：
转发树泛洪在 `arrive()` 里对每个树端口只生成一个出口，`cross_link("L12",…)`
内部完成“逻辑口 → 唯一成员”的解析，所以泛洪扇出到聚合口时天然只有一个成员副本；
而中央单例里的 `lag_pins` 让同一 MAC 流在成员集合不变时恒选同一成员，
既满足逐流分担，又保证页面上“逐帧路径 + 成员计数”可复现地解释流量走向。

两种接回语义的差别用 home pin 实现：**sticky** 的 pin 是“主成员”，故障切换
不改写它（接回即回家）；**rebalance** 在故障切换时把流重钉到存活成员，
接回时对全部 pin 重新哈希（本拓扑哈希恰好让 4 条流从 L12b 迁回 L12a）。

---

## 二、实测了什么（全部为本次实际执行）

### 2.1 环境

- 沙箱：Debian 12 (bookworm) 容器，Linux 7.0，x86_64，用户 `node`(uid 1000)，
  **无 sudo/root、无 Docker 守护进程、无 `/var/run/docker.sock`、无 newuidmap/rootlesskit**。
- Python 3.11.2（无 pip，已用 get-pip 引导到 user site），安装
  `Flask==3.1.3`、`gunicorn==23.0.0`（与 `requirements.txt` 一致）。
- Node v22.23.4；scratch 目录安装 `jsdom@24` 做 DOM 冒烟、`puppeteer@23`
  下载 Chromium 131 并从 Debian 源下载 20 个依赖 `.deb` 本地解包
  （`LD_LIBRARY_PATH`）+ 文泉驿正黑字体，完成真实浏览器截图。
- 下载独立 `docker` CLI 27.5.1 静态二进制与 Compose v2.32.4 插件用于编排校验。

### 2.2 五层核对结果

| 层 | 命令（本次实际执行） | 结果 | 证据 |
|---|---|---|---|
| 内核不变量 | `python3 -I tests/test_engine.py` | **533 通过 / 0 失败**（原 255 + LAG 专项与 80 帧成员随机拔插压测） | `verification/test_engine_console.log` |
| Flask 路由 | `python3 tests/test_api.py` | **36 通过 / 0 失败**（原 23 + LAG API 13） | `verification/test_api_console.log` |
| LAG 端到端 | gunicorn（Dockerfile 同款 CMD）:8000 上 `python3 -I scripts/verify_lag.py` | **188 通过 / 0 失败，退出码 0**；75 个脚本驱动帧全部送达 | `verification/lag_result.json`、`lag_transcript.md`、`lag_run_console.log` |
| 原环网回归 | 同一服务 `python3 -I scripts/verify_drill.py` | **54 通过 / 0 失败**（新后端下原叙事不变；路径文本已显示实际成员 `L12a`，逻辑口计数断言仍全过） | `verification/drill_result.json`、`drill_transcript.md`、`run_console.log` |
| 真实前端 | jsdom 加载 :8000 页面并驱动策略切换/UI 发帧/成员拔插/SVG 点击/重分；Chromium 截图目视 | jsdom **UI_SMOKE_OK，pageerror=0、console error=0**；Chromium 控制台 0 错误（加 favicon 后） | `verification/ui_smoke_console.log`、`ui_topo_lag.png`、`ui_lag_card.png`、`ui_page_top.png` |
| Compose 校验 | `docker compose config`（Compose v2.32.4） | 编排渲染通过；`DRILL_PORT=8088` 端口覆盖生效；Dockerfile 全部 COPY 源文件存在；gunicorn CMD 本地实测 `/healthz` 200、发帧正常 | 本报告 2.4 |

前端目视/冒烟还实际抓到并修复了 **1 个真实缺陷**：新增 LAG 策略按钮复用了
`.mode-btn` 类，而原 `renderHostSelection()` 与主机点选按钮绑定用
`$$(".mode-btn")` 全量选择，会在每次渲染时把 LAG 策略按钮的 `active` 高亮
清掉、并在点击策略按钮时把 `state.pickMode` 污染成 `undefined`
（Chromium 截图中“旧流留原成员”未高亮，而提示文案已是 sticky）。
已把两处选择器收窄为 `.mode-btn[data-pick]`，修复后截图确认正确高亮，
jsdom 冒烟与全部 HTTP 核对复跑全绿。另修复了帧轨迹中 `egress_link`
明细被通用渲染与专用渲染各输出一次的重复显示问题，并加了 favicon 消除 404、
给交换机角色小字加描边光晕避免压在 L23 虚线上。

### 2.3 规定场景的实测数据（取自最近一次 188 项核对，2026-12-05 18:08）

**双成员分流映射（FNV-1a 确定性哈希，8 对直连 S1↔S2 主机对，各发两遍）：**

| 主机对 | 成员 | 主机对 | 成员 |
|---|---|---|---|
| H1→H3 | **L12a** | H3→H1 | **L12a** |
| H1→H4 | **L12b** | H3→H2 | **L12b** |
| H2→H3 | **L12b** | H4→H1 | **L12b** |
| H2→H4 | **L12a** | H4→H2 | **L12a** |

8 对首遍/重复遍成员完全一致（同流固定）；另 8 对经 L12 的新流
（H3/H4↔H5/H6）同样 4/4 分布（H3→H5、H4→H6、H5→H3、H6→H4 落 L12a；
H3→H6、H4→H5、H5→H4、H6→H3 落 L12b）。

**阶段 A（sticky）关键结果：**

- A2 清空 MAC 后 `H2→H4` 空表泛洪：`flood_link_copies={L12:1,L13:1}`，
  `member_link_copies={L12a:1}`（该流固定成员正是 L12a），目标收 1 次。
- A3 拔 `L12a`：toggle 返回 `kind=member, aggregate=L12, up=false,
  aggregate_up=true, tree_changed=false`；树保持 `[L12,L13]`；8 对主机对
  帧的 L12 穿越成员全部为 `L12b`；≥4 条原 L12a 流出现
  `lag_select reason=failover`；`L12a` 累计帧数在拔线前后冻结；
  所有 MAC 表项端口 ∈ {H1..H6,L12,L13,L23}，L12 表项全 fresh。
- A4 sticky 接回 `L12a`：`lag_rebalanced=[]`；8 条旧流逐对回到 A1 的
  home 成员（0 迁移）；8 条新流在两成员均出现，接回的 L12a 被新流使用。
  页面守恒行实测示例：`✓ 计数守恒：L12 合计 8 = L12a 4 + L12b 4
  （泛洪 4=2+2，单播 4=2+2）`。
- A5 双线全断（先 L12a 后 L12b）：第二次 toggle `aggregate_up=false,
  tree_changed=true`；树变 `[L13,L23]`；`H1→H3` 送达 1 次，路径
  `主机 H1 → S1 根桥 → L13 → S3 → L23 → S2 → 主机 H3`，
  `member_link_copies={}`；L12 的 MAC 表项全部 stale，原因含
  “聚合口 L12 的全部成员（L12a, L12b）均已拔下”。
- A6 接回两成员：树恢复 `[L12,L13]`；`H1→H3` 经 sticky home `L12a` 送达。
  API 校验：未知成员 `L12z` → 404；非法策略 `bogus` → 400。

**阶段 B（rebalance）关键结果（reset 后干净环境）：**

- 建流 8 对后 pin 映射与上表一致（4/4）；拔 L12a 并发送 8 对期间，
  rebalance 模式把 4 条原 L12a 流重钉到 L12b，断线期 8 条 pin 全为 L12b、
  帧全部经 L12b。
- 接回 L12a 的 toggle 返回 4 条迁移，全部 `L12b → L12a`：
  `H1→H3 (…0001→…0003)`、`H2→H4 (…0002→…0004)`、
  `H3→H1 (…0003→…0001)`、`H4→H2 (…0004→…0002)`；
  重分后 8 对重发帧的实际成员与新 pin 完全一致，4 条被迁移的旧流确实由
  接回的 L12a 承载；8 对新流在两成员分流；均衡后手动 `POST /api/lag/rebalance`
  返回迁移数 0。

**最终计数守恒（阶段 B 结束时，32 帧全部送达）：**

| 对象 | 泛洪 | 单播 | 合计 |
|---|---:|---:|---:|
| **L12 聚合口（逻辑汇总）** | 8 | 24 | **32** |
| ├ L12a 成员 | 4 | 8 | **12** |
| └ L12b 成员 | 4 | 16 | **20** |
| 守恒核对 | 8 = 4+4 ✅ | 24 = 8+16 ✅ | **32 = 12+20 ✅** |
| L13（普通线） | 8 | 4 | 12 |
| L23（阻塞备用，本场景未用） | 0 | 0 | 0 |

全局快照 `stats.lag_member_frames_total=32` 与成员合计一致；
`link_flood_total=16` 只汇总逻辑链路（L12 8 + L13 8），无双倍计数。

**原环网回归（verify_drill 54 项，结束计数）：** L12 汇总
泛洪 3/单播 4/合计 7；L13 泛洪 6/单播 4/合计 10；L23 泛洪 3/单播 1/合计 4；
13 个叙事帧全部 `delivered=true, accept_count=1`。该脚本的精确断言
（如接回后 `H5→H3` 单播 `{"L13":1,"L12":1}`、`H1→H3` 单播 `{"L12":1}`）
仍按**逻辑口计数**通过；逐帧路径文本中 L12 段显示实际成员（本次序列哈希
集中在 L12a，属逐流哈希的正常现象——分流能力由 verify_lag 的成对主机对覆盖）。

**真实浏览器目视（Chromium 131 + 本地解包依赖 + 中文字体）：**
`verification/ui_topo_lag.png` 显示两条青绿色并行成员线、三个错位不重叠的
L12 徽章（L12b 成员 B / L12a 成员 A / 紫色 L12 聚合口）、计数与中文正常；
`ui_lag_card.png` 显示策略分段（sticky 正确高亮）、成员行、绿色守恒行与
流固定表（L12a/L12b 彩色成员芯片）；`ui_page_top.png` 显示顶栏
“L12 聚合：2/2 成员在线”徽标、概览统计与整体布局；最终一次 Chromium
运行控制台 0 错误。jsdom 冒烟日志 `ui_smoke_console.log` 记录了
“拔 L12a → 徽标仅 L12b / 守恒行 8=8+0 → 单线发帧 toast 指明 L12b →
接回 → 重分 → SVG 点 L12b 拔插”的完整交互。

### 2.4 Docker Compose 核对

- `docker compose -f docker-compose.yml config`（Docker Compose v2.32.4）
  正常渲染服务 `vlan-ring-drill`：build context `/workspace`、
  `ports 8000:8000`、`environment PORT=8000`、healthcheck、
  `restart: unless-stopped`；`DRILL_PORT=8088` 时 published 端口变为 8088。
- `Dockerfile` 基于 `python:3.12-slim`，`COPY server.py sim templates static`
  的源均存在；新功能不引入新依赖（仍仅 Flask/gunicorn）；
  `.dockerignore` 排除 `tests/scripts/verification` 不影响运行镜像。
- 用与 Dockerfile CMD 完全相同的命令
  `python3 -m gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 4 --timeout 30 server:app`
  在本机（Python 3.11）启动，`/healthz` 200，上述 188+54 项 HTTP 核对与
  jsdom/Chromium 冒烟全部打在该 gunicorn 实例上通过。

复现：

```bash
# 有 Docker 的环境（题目指定方式）
docker compose up --build
python3 -I scripts/verify_lag.py            # 另开终端，默认 http://127.0.0.1:8000
python3 -I scripts/verify_drill.py

# 本沙箱采用的等价本地方式
python3 -m pip install --user -r requirements.txt
python3 -m gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 4 --timeout 30 server:app
python3 -I tests/test_engine.py
python3 tests/test_api.py
python3 -I scripts/verify_lag.py
python3 -I scripts/verify_drill.py
```

---

## 三、待补 / 局限（如实列出）

1. **`docker compose up --build` 未在本沙箱实际运行**：环境中没有 docker
   二进制/守护进程（仅有 harness 容器自身的 172.17 网络），无 root/sudo、
   无 newuidmap/rootlesskit，无法启动 dockerd 或 rootless 容器。已完成：
   Compose CLI 真实解析编排（含端口覆盖）、Dockerfile/拷贝清单逐行核对、
   用 requirements 同款 gunicorn 与**完全相同的 CMD/worker/线程参数**在本机
   跑通全部 811 项核对与浏览器冒烟。待在带 Docker 的机器执行
   `docker compose up --build` 后跑两个 verify 脚本闭环（预期 188/54 全过；
   镜像内 Python 3.12 与本机 3.11 对所用标准库/Flask 3.1.3 无兼容性差异）。
2. **浏览器目视是在沙箱内自装 Chromium + 本地解包依赖完成的截图核对**
   （证据 PNG 在 `verification/`），但未做人工交互走查；建议在日常
   Chrome/Firefox 打开 <http://localhost:8000> 按页面“引导”区点一遍
   （动画、响应式窄屏布局未在真实窗口尺寸下逐档检查；CSS 已加 640px 适配）。
3. **LAG 是教学化模型**：成员为静态内置的两条手动拔插线，未模拟 LACP
   协商/BPDU、成员聚合协议状态、真实哈希算法（厂商可能含端口/IP 等字段）
   与成员数变化时的哈希再均衡策略；本实现用可复现的 FNV-1a + pin 表表达
   “逐流分担、同流固定、故障切换、两种接回策略”，语义与题目要求一一对应，
   但不宣称等价于某厂商 LAG 实现。
4. **收敛时序即时化**（沿用原演练）：树在拔线后立即重算，未建模 STP
   BPDU/Forward Delay 与 MAC 老化计时器；MAC 表无自动 aging，失效状态
   每次按当前拓扑实时计算，靠学习刷新与手动剪枝/清空管理。
5. **拓扑参数内置**：目前只有 L12 一个聚合口、固定两个成员；页面不支持
   增删成员、改哈希种子/算法或为 L12 改成本。`topology.py` 的
   `LinkSpec(members=...)` 与快照/API 已按多成员结构编写，后续可扩展。
6. **状态为进程内存单例**：Dockerfile/compose 固定 gunicorn
   `--workers 1 --threads 4` 保证一致；多实例水平扩展需外置状态。
7. **未做 git 提交**：按约定不主动 commit；本次改动包含
   `sim/topology.py`、`sim/engine.py`、`server.py`、
   `templates/index.html`、`static/app.js`、`static/styles.css`、
   `tests/test_engine.py`、`tests/test_api.py`、新增
   `scripts/verify_lag.py` 与 `verification/lag_*`、截图证据，并更新
   `README.md`/`REPORT.md`；需要时可再提交（提交信息可说明 L12 LAG 特性）。

## 四、当前现场

- 核对用 gunicorn 最终实例在本沙箱 `http://127.0.0.1:8000` 运行
  （PID 1887，日志 `/tmp/lag-probe/gunicorn_final.log`）；最后一次
  `verify_lag`/`verify_drill` 后服务状态为 verify_drill 结束现场；
  随后截图脚本用 reset+sticky+8 对重建了演示状态，供查看
  `verification/ui_*.png`。
- 页面“重置演练”或 `POST /api/reset` 可随时回到初始：两成员在线、
  策略默认 rebalance、表/计数/历史清空、树 `{L12,L13}`。
- 在具备 Docker 的机器上复核：`docker compose up --build` 后
  `python3 -I scripts/verify_lag.py --base http://localhost:8000`
  与 `python3 -I scripts/verify_drill.py --base http://localhost:8000`
  应分别得到 188/0 与 54/0。
