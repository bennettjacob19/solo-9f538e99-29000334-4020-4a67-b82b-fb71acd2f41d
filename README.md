# 单 VLAN 环网断链改道 + L12 聚合口并行线演练台（Flask）

机房试断一条上联、观察首帧能否改道、备用线会多转多少泛洪帧；
本次在原演练台基础上，给 **L12（S1↔S2）增加一条并行成员线，两条线组成一个
聚合口（LAG / EtherChannel 式）**：值班员可在原演练页分别拔插成员、选主机发帧，
从逐帧路径与成员计数看流量分到了哪条线。

本项目用 Flask 做了一个可交互的单 VLAN 演练：

- 内置 **3 台交换机成环**（S1–S2–S3），每台接 **2 台主机**（共 6 台）；
- **固定根桥 S1**，按链路成本（均为 1）做 STP 式选举得到转发树：
  初始树 `{L12, L13}`，`L23` 在 S3 端阻塞（备用线，不转数据）；
- **L12 是聚合口**：逻辑口 id 仍为 `L12`（生成树把它当一个端口、MAC 表项也记
  `L12`），下挂两条可独立拔插、独立计数的并行成员线 **`L12a` / `L12b`**；
- 两成员都在线时，内核按 **(源 MAC, 目的 MAC) 的稳定 FNV-1a 哈希**把不同主机对
  分到两条成员（内置 8 对 S1↔S2 主机对确定性 4/4 分流）；**同一源、目的 MAC
  组合在成员状态不变时固定走同一条成员**；
- **泛洪经过聚合口也只发一份**：聚合口是一个逻辑出口，每帧只选一个成员承载，
  不会两条成员各发一份；
- 拔下任意一条成员，聚合口仍在线、树与 MAC 表不变，经过 L12 的帧全部走剩下的
  成员；**两条成员全断才把 L12 判为断开**，树重算为 `{L13, L23}`；
- 接回成员支持两种策略（页面 LAG 卡片可切、API 可设）：
  - **重分已有流（rebalance，默认）**：接回后按当前在线成员对全部已有流重新哈希，
    旧流可改走接回的成员（也可点“立即重分”手动触发）；
  - **旧流留原成员（sticky）**：每条流固定在首次分配的主成员，断线期临时走存活
    成员但不改主成员记录，原成员接回后旧流回到原成员；两种策略下接回的成员都
    会参与**新流**分配；
- 页面可**拔插任意逻辑链路或聚合成员**（SVG 点线/徽标、链路表、链路控制卡、
  LAG 卡片四处入口）、选择源/目的主机发帧；
- 交换机**按入端口学习源 MAC**（从聚合成员口进入也记到聚合口 `L12`）；目的命中
  **有效**表项则**单播**，未命中或表项随换树而过期则**只沿当前转发树泛洪**；
- 每个主机对同一帧**最多收一次**（树无环 + 副本去重守卫）；
- 换树后发往仍连通主机的**首帧一定送达**——即使旧表项所指端口仍是转发端口
  （内核把“端口仍在树上但已不是通往目的的首跳”的表项判为失效，按未命中泛洪
  改道，随后由源 MAC 学习重建）；
- 可**清空全部 MAC 表**，也可**只删失效项**；
- 页面逐帧展示**转发路径（含实际成员 `L12a/L12b` 芯片）、逐跳决策轨迹（含
  “聚合选成员”事件）、各主机收帧结果**，以及**每条逻辑链路与每个聚合成员的
  泛洪/单播帧数**和**流→成员固定表**；
- 计数恒等式实时可见：**`L12 合计 = L12a + L12b`**（泛洪/单播分量同样相等）；
- 提供 `docker-compose.yml` 一键启动。

> 核对记录与实测数据见 [`REPORT.md`](./REPORT.md)；
> L12 聚合口端到端核对脚本 [`scripts/verify_lag.py`](./scripts/verify_lag.py)
> （188 项断言），原环网叙事脚本 [`scripts/verify_drill.py`](./scripts/verify_drill.py)
> （54 项断言）；最近一次实测证据在 [`verification/`](./verification/)。

## 拓扑

```
                 H1 (…0001)        H2 (…0002)
                    \               /
                     \             /
                      +---- S1 ----+      固定根桥 (Bridge ID …04:01)
                     /      |      \
                 L12 聚合口  |       \L13
              （L12a+L12b 并行）      \
                   /         |         \
          H3 -- S2 ---------+--------- S3 -- H5
          H4      \   L23(环回备用)   /      H6
                   \_________________/
```

L12 聚合口的两条成员在 SVG 中画成 S1↔S2 对角线两侧的两条并行青绿色线
（`L12a`、`L12b`，各自带计数徽章、可单独点击拔插），中间的紫色 `L12 聚合口`
徽标是 STP/MAC 眼中的同一个逻辑端口（点击可整体拔插两条成员）。

| 链路/端口 | 端点 | 成本 | 角色 | 初始状态 |
|---|---|---:|---|---|
| **L12（聚合口逻辑端口）** | S1↔S2 | 1 | S1 指定 / S2 根端口 | 转发树边，`kind=aggregate` |
| ├ `L12a`（成员 A） | S1↔S2 | — | LAG 成员（不参与 STP 选举） | 在线承载，可独立拔插/计数 |
| └ `L12b`（成员 B） | S1↔S2 | — | LAG 成员（不参与 STP 选举） | 在线承载，可独立拔插/计数 |
| L13 | S1↔S3 | 1 | S1 指定 / S3 根端口 | 转发树边 |
| L23 | S2↔S3 | 1 | S2 指定 / **S3 阻塞** | 否（备用） |

聚合口通断判定：`L12.up = L12a.up OR L12b.up`。拔一条成员树不变；两条全断后
树重算为 `{L13, L23}`（与原来拔下整条 L12 的环网改道叙事完全一致）。
拔下 L13 对称；拔下 L23（本就阻塞）树不变。

## 快速启动（Docker Compose）

```bash
docker compose up --build
# 打开 http://localhost:8000 （端口可用 DRILL_PORT=8080 docker compose up 覆盖）
```

容器内用 gunicorn 单 worker + 4 线程运行（演练状态在进程内存单例中），
带 `/healthz` 健康检查。停止：`docker compose down`。

> 本沙箱无 Docker 守护进程且无 root，未能实际 `docker compose up`；
> 已用 Compose v2.32.4 CLI `docker compose config` 校验编排文件（含端口覆盖），
> 并用 Dockerfile 中同款 gunicorn 命令在本机完成全部 HTTP 核对。详见 REPORT 待补。

## 本地直接运行（无 Docker 时）

```bash
python3 -m pip install -r requirements.txt
python3 server.py            # 监听 0.0.0.0:8000
# 或与容器同款入口：
python3 -m gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 4 --timeout 30 server:app
```

打开 <http://127.0.0.1:8000>。

## 推荐核对顺序（页面“引导”区同样列出）

1. **双成员分流**：L12a/L12b 都在线时依次发 `H1→H3、H1→H4、H2→H3、H2→H4`
   （各发两遍）。逐帧路径里的 `L12a/L12b`、帧卡片“聚合成员”芯片、右侧
   “流 → 成员固定表”和成员计数会显示：四对主机对确定性地 4/4 分到两条线，
   同一对重复发送走同一成员。
2. **泛洪只发一份**：点“清空 MAC 表”后发 `H2→H4`，帧经 L12 只在一个成员上
   产生 1 个副本（帧卡片只有一条聚合成员芯片），目标仍只收 1 次。
3. **拔一条成员**：在 SVG 点 `L12a`（或 LAG 卡片/链路控制卡按钮）。
   顶部徽标变“仅 L12b 在线（单线承载）”，聚合徽章变“单线承载（L12b）”，
   树仍是 `{L12,L13}`、MAC 表仍记 `L12`；再发上述主机对，全部走 `L12b`，
   `L12a` 计数冻结，LAG 卡片守恒行始终为 `L12 合计 = L12a + L12b`。
4. **接回·两种策略**：先在 LAG 卡片选策略再点“接回” `L12a`：
   - 选“**旧流留原成员**”：8 条旧流逐对回到各自原成员（页面/脚本逐帧核对），
     接回的 L12a 只承担新流；
   - 选“**重分已有流**”（或接回后点“立即重分”）：已有流按哈希重新均衡，
     本拓扑确定性地有 4 条原属 L12a、断线期重钉到 L12b 的旧流改回 L12a，
     新流同样在两成员间分配。
5. **双线全断**：分别拔下 `L12a`、`L12b`（或点紫色 L12 徽标整体拔下）。
   L12 才判为断开，树变 `{L13,L23}`，MAC 表 `L12` 项标失效（原因写明
   “全部成员均已拔下”）；发 `H1→H3` 改走 `S1-L13-S3-L23-S2-H3` 送达一次。
6. **接回恢复**：接回两成员（或点 L12 整体接回），树恢复 `{L12,L13}`，
   帧重新经聚合口；守恒恒等式继续成立。
7. 原环网叙事（拔 L12 整体/L13/L23、stale 首帧改道、剪枝/清空）仍可按页面旧引导
   与 `scripts/verify_drill.py` 验证。

也可以一条命令自动完成 LAG 核对（需要先启动服务）：

```bash
python3 -I scripts/verify_lag.py            # 默认 http://127.0.0.1:8000
# DRILL_BASE_URL=http://127.0.0.1:8000 python3 -I scripts/verify_lag.py
```

脚本输出 188 项断言的通过情况，并把证据写到
`verification/lag_result.json` 与 `verification/lag_transcript.md`
（控制台日志 `verification/lag_run_console.log`）。
原环网脚本 `python3 -I scripts/verify_drill.py` 仍为 54 项断言全过，
证据在 `verification/drill_result.json` / `drill_transcript.md` / `run_console.log`。

## HTTP API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 演练台页面 |
| GET | `/healthz` | 健康检查 |
| GET | `/api/state` | 完整快照：拓扑/逻辑链路与**成员链路**/LAG 策略与流固定表/链路角色与计数/各交换机 MAC 表/最近帧/概览 |
| POST | `/api/links/<lid>/toggle` | 拔插；`lid` 可为 `L12`（聚合口整体：两成员同置）、`L12a`/`L12b`（单成员）、`L13`、`L23`；body 可选 `{"up": false}` 显式指定 |
| POST | `/api/frames` | 发帧 `{"src":"H1","dst":"H3"}`，返回帧明细 + 最新快照 |
| POST | `/api/lag/policy` | 设置接回策略 `{"policy":"rebalance"|"sticky"}`；切到 rebalance 会立即对现有流重分 |
| POST | `/api/lag/rebalance` | 立即按当前在线成员重分已有流（body 可选 `{"aggregate":"L12"}`），返回迁移清单 |
| POST | `/api/mac/clear` | 清空 MAC 表；body 可选 `{"switch":"SW1"}` 只清一台 |
| POST | `/api/mac/prune` | 只删除当前失效表项，返回被删清单 |
| POST | `/api/reset` | 重置：链路/成员全在线、策略回 rebalance、表/计数/历史清空 |

帧记录关键字段：`events`（逐跳事件，含 `lag_select` 聚合选成员）、
`receipts`（每个主机的副本/接受结果）、`routes`（被目的接受的路径链，
聚合口处的链节点是实际成员 id 如 `L12a`）、`traversed_links`
（每条经过链路；聚合交叉项含 `link`=实际成员、`logical_link`=`L12`、
`aggregate`、`is_aggregate_member`、`member_select_reason`）、
`flood_link_copies` / `unicast_link_copies`（**按逻辑口**计数，L12 仍为 1）、
`member_link_copies`（**按物理成员**计数，如 `{"L12a":1}`）、
`delivered` / `accept_count`。

快照中 LAG 部分示例结构：

```json
"lag": {
  "policy": "sticky",
  "aggregates": [{
    "id": "L12", "up": true,
    "members": ["L12a", "L12b"], "active_members": ["L12a", "L12b"],
    "stats": {"flood": 8, "unicast": 24, "total": 32},
    "member_stats": {
      "L12a": {"flood": 4, "unicast": 8, "total": 12},
      "L12b": {"flood": 4, "unicast": 16, "total": 20}
    },
    "pins": [{"src_host": "H1", "dst_host": "H3", "member": "L12a", "frames": 3}]
  }]
}
```

## 内核语义说明（与真实网络的对应）

- **聚合口是一个逻辑端口**：STP 树只在逻辑链路（L12/L13/L23）上选举，
  `TreePlan` 中 L12 只有一个端口角色（ROOT/DESIGNATED）；MAC 学习把
  成员入端口归一化到聚合口（`topo.logical_port()`），所以 MAC 表项永远是
  `Hx → L12`，与真实交换机把帧学习到 Aggregate Port 一致。
- **成员选路 = 按流哈希 + 固定表（pin）**：哈希输入为
  `(聚合口 id, 源 MAC, 目的 MAC)` 的 FNV-1a 32 位（不依赖 `PYTHONHASHSEED`，
  结果可复现），对当前在线成员数取模；首次遇到的流记录“主成员”。
  成员状态不变时 pin 命中，同一流恒走同一成员——对应 LAG 基于
  源/目的 MAC 的逐流负载分担与“同流同成员”。
- **故障切换与两种接回策略**：主成员离线时，sticky 临时选存活成员且不改
  home pin（接回即回原成员）；rebalance 把流重钉到存活成员，接回时
  `rebalance_lag()` 对全部流按在线成员重哈希。两种策略下新流都走当前
  哈希分配，接回成员必然参与。
- **泛洪单副本语义**：泛洪出口仍是“本机所有转发树端口（含聚合口逻辑口）
  除入端口”；对聚合口的一次 `cross_link` 只选一个成员、只计一次。
  入端口排除按逻辑端口归一化（从 `L12a` 进入不会又从聚合口 `L12` 泛洪回去）。
- **计数双账与守恒**：每次经聚合口转发，逻辑口 `L12` 与实际成员
  `L12a/L12b` 的 `flood/unicast/total` 各 +1；全局概览只汇总逻辑链路，
  不会因成员账双计。因此任意时刻 `L12.stats.* == L12a.stats.* + L12b.stats.*`。
- 树计算是 STP 的教学化实现：固定根 + Dijkstra 根路径成本 + 根端口/指定端口
  选举（成本平手比 Bridge ID），阻塞端口不收转数据帧，泛洪只走树边。
- MAC 学习与交换机一致：任何数据帧从哪个端口进入，就把源 MAC 记到该端口
  （聚合成员口归一化为聚合口；刷新覆盖、计数）。
- **失效判定**：表项端口断开/被阻塞/不在当前树上，或该端口不再是当前树中
  到目的主机所在交换机的第一跳，即标记 `stale`。聚合口全断时原因明确写出
  两个成员均已拔下；单成员断开不影响 L12 表项有效性。
- 极端操作（L12 两成员与 L13 都断等）造成分区时，跨分量主机判为不可达，
  分量内部仍成树泛洪，不会误送达。

## 测试

```bash
python3 -I tests/test_engine.py   # 内核不变量：树选举/原环网序列/255+ LAG 专项/80 帧成员随机拔插压测 —— 533 项断言
python3 tests/test_api.py        # Flask 路由与错误处理（含 LAG API）—— 36 项
python3 -I scripts/verify_lag.py # HTTP 端到端 LAG 核对 —— 188 项，产出 verification/lag_*
python3 -I scripts/verify_drill.py# HTTP 端到端原环网核对 —— 54 项，产出 verification/drill_*
```

另有用 jsdom 加载真实页面并驱动点击（策略切换/成员拔插/SVG 点击/发帧/重分）
的冒烟脚本（沙箱 `/tmp/ui-lag-smoke/smoke.mjs`，日志
`verification/ui_smoke_console.log`），浏览器侧 0 未捕获错误。

## 目录结构

```
server.py               # Flask 应用与 JSON API（gunicorn 入口 server:app；含 /api/lag/*）
sim/
  topology.py           # 交换机/主机/逻辑链路/聚合口 L12 与成员 L12a/L12b 定义
  tree.py               # 固定根 + 成本的转发树（STP 式选举，只认逻辑链路）
  engine.py             # 网络状态、LAG 哈希选路/pin/策略、MAC 学习、逐跳转发、计数、快照
templates/index.html    # 单页演练台结构（含双线并行 SVG 拓扑与 LAG 卡片）
static/styles.css       # 样式（含聚合成员/流表/徽标样式）
static/app.js           # 前端渲染与交互（原生 JS，无构建/无 CDN 依赖）
scripts/verify_drill.py # 原环网 HTTP 端到端核对，产出 verification/drill_*
scripts/verify_lag.py   # L12 聚合口 HTTP 端到端核对，产出 verification/lag_*
tests/                  # 内核测试与 API 测试
Dockerfile / docker-compose.yml / requirements.txt
REPORT.md               # 做成 / 实测 / 待补 核对报告
verification/            # 最近一次自动核对的 JSON + Markdown + 控制台证据
```
