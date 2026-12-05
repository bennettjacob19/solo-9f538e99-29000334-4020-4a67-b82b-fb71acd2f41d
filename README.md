# 单 VLAN 环网断链改道演练台（Flask）

机房试断一条上联，观察首帧能否改道、备用线会多转多少泛洪帧。
本项目用 Flask 做了一个可交互的单 VLAN 演练：

- 内置 **3 台交换机成环**（S1–S2–S3），每台接 **2 台主机**（共 6 台）；
- **固定根桥 S1**，按链路成本（均为 1）做 STP 式选举得到转发树：
  初始树 `{L12, L13}`，`L23` 在 S3 端阻塞（备用线，不转数据）；
- 网页可**拔插任意一条互联线**、选择源/目的主机发帧；
- 交换机**按入端口学习源 MAC**；目的命中**有效**表项则**单播**，
  未命中或表项随换树而过期则**只沿当前转发树泛洪**；
- 每个主机对同一帧**最多收一次**（树无环 + 副本去重守卫）；
- 换树后发往仍连通主机的**首帧一定送达**——即使旧表项所指端口
  仍是转发端口（内核把“端口仍在树上但已不是通往目的的首跳”的表项
  判为失效，按未命中泛洪改道，随后由源 MAC 学习重建）；
- 可**清空全部 MAC 表**，也可**只删失效项**；
- 页面逐帧展示**转发路径、逐跳决策轨迹、各主机收帧结果**，
  以及**每条互联线的泛洪/单播帧数**；
- 提供 `docker-compose.yml` 一键启动。

> 核对记录与实测数据见 [`REPORT.md`](./REPORT.md)；
> 自动化端到端核对脚本见 [`scripts/verify_drill.py`](./scripts/verify_drill.py)，
> 最近一次实测证据在 [`verification/drill_transcript.md`](./verification/drill_transcript.md)。

## 拓扑

```
                 H1 (…0001)        H2 (…0002)
                    \               /
                     \             /
                      +---- S1 ----+      固定根桥 (Bridge ID …04:01)
                     /      |      \
                  L12/       |       \L13
                   /         |         \
          H3 -- S2 ---------+--------- S3 -- H5
          H4      \   L23(环回备用)   /      H6
                   \_________________/
```

| 链路 | 端点 | 成本 | 初始角色 | 初始是否在转发树 |
|---|---|---:|---|---|
| L12 | S1↔S2 | 1 | S1 指定 / S2 根端口 | 是 |
| L13 | S1↔S3 | 1 | S1 指定 / S3 根端口 | 是 |
| L23 | S2↔S3 | 1 | S2 指定 / **S3 阻塞** | 否（备用） |

拔下 L12 后树重算为 `{L13, L23}`：S2 经 L23→S3→L13 回根，
L23 由阻塞转为树边。拔下 L13 对称；拔下 L23（本就阻塞）树不变。

## 快速启动（Docker Compose）

```bash
docker compose up --build
# 打开 http://localhost:8000 （端口可用 DRILL_PORT=8080 docker compose up 覆盖）
```

容器内用 gunicorn 单 worker + 4 线程运行（演练状态在进程内存单例中），
带 `/healthz` 健康检查。停止：`docker compose down`。

## 本地直接运行（无 Docker 时）

```bash
python3 -m pip install -r requirements.txt
python3 server.py            # 监听 0.0.0.0:8000
# 或：python3 -m gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 4 server:app
```

打开 <http://127.0.0.1:8000>。

## 推荐核对顺序（页面“引导”区同样列出）

1. **先学地址**：依次发 `H1→H3`、`H3→H1`、`H3→H5`、`H5→H3`。
   注意 S3 会经旧树路径 L13 学到 H3（表项 `H3 → L13`）。
2. **断线**：拔下 `L12`，确认树变 `{L13,L23}`，MAC 面板中
   `S3 的 H3→L13` 标记为**失效**，原因写明“L13 仍可转发但新首跳为 L23”。
3. **路径未变**：发 `H1→H5` —— 仍走 L13 单播，L23 泛洪计数不增。
4. **需要改道**：发 `H5→H3`（关键首帧）—— 旧表项指向仍转发的 L13，
   内核判失效后沿新树泛洪，经 **L23** 送达 H3（目标只收 1 次）；
   再发 `H1→H3`（经 L13+L23 泛洪）、`H3→H5`（重新学习后经 L23 单播）。
   两次改道首帧让备用线 **L23 多转 2 个泛洪帧**。
5. **表项维护**：点“只删失效项”（删掉 SW1 的 `H3→L12` 等），
   再“清空 MAC 表”，发 `H2→H6` 观察空表泛洪与重新学习。
6. **接回**：恢复 L12，树回到 `{L12,L13}`；发 `H3→H5`（恢复树泛洪）、
   `H5→H3`（恢复后 L13+L12 单播）。

也可以一条命令自动完成上述核对（需要先启动服务）：

```bash
python3 -I scripts/verify_drill.py            # 默认 http://127.0.0.1:8000
# DRILL_BASE_URL=http://127.0.0.1:8000 python3 -I scripts/verify_drill.py
```

脚本输出 54 项断言的通过情况，并把证据写到
`verification/drill_result.json` 与 `verification/drill_transcript.md`。

## HTTP API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 演练台页面 |
| GET | `/healthz` | 健康检查 |
| GET | `/api/state` | 完整快照：拓扑/链路角色与计数/各交换机 MAC 表/最近帧/概览 |
| POST | `/api/links/<lid>/toggle` | 拔插链路；body 可选 `{"up": false}` 显式指定 |
| POST | `/api/frames` | 发帧 `{"src":"H1","dst":"H3"}`，返回帧明细 + 最新快照 |
| POST | `/api/mac/clear` | 清空 MAC 表；body 可选 `{"switch":"SW1"}` 只清一台 |
| POST | `/api/mac/prune` | 只删除当前失效表项，返回被删清单 |
| POST | `/api/reset` | 重置：链路全在线、表/计数/历史清空 |

帧记录关键字段：`events`（逐跳事件）、`receipts`（每个主机的副本/接受结果）、
`routes`（被目的接受的路径链）、`traversed_links`（经过的链路与 flood/unicast 类型）、
`flood_link_copies` / `unicast_link_copies`（按链路的副本计数）、
`delivered` / `accept_count`。

## 内核语义说明（与真实网络的对应）

- 树计算是 STP 的教学化实现：固定根 + Dijkstra 根路径成本 + 根端口/指定端口
  选举（成本平手比 Bridge ID），阻塞端口不收转数据帧，泛洪只走树边。
- MAC 学习与交换机一致：任何数据帧从哪个端口进入，就把源 MAC 记到该端口
  （刷新覆盖、计数）。
- **失效判定**：表项端口断开/被阻塞/不在当前树上，或该端口不再是当前树中
  到目的主机所在交换机的第一跳，即标记 `stale`。这模拟了 STP 拓扑变化后
  MAC 老化/TC 刷新所要解决的问题；本演练选择**保留旧表项并显式标失效**，
  让“首帧改道”在页面上可观察，同时提供手动剪枝/清空。
- 泛洪出口 = 本机所有转发端口（含主机接入端口）除入端口；树无环，
  内核另设 `(交换机,入端口)` 去重与主机收帧集合守卫，保证每帧每主机至多一次。
- 极端操作（同时拔两条线造成分区）下，跨分量主机判为不可达，
  分量内部仍成树泛洪，不会误送达。

## 测试

```bash
python3 -I tests/test_engine.py   # 内核不变量：树选举/陷阱序列/255 项断言/120 帧随机压测/分区
python3 tests/test_api.py         # Flask 路由与错误处理（需安装 Flask）
```

## 目录结构

```
server.py               # Flask 应用与 JSON API（gunicorn 入口 server:app）
sim/
  topology.py           # 交换机/主机/链路/成本等内置拓扑
  tree.py               # 固定根 + 成本的转发树（STP 式选举）
  engine.py             # 网络状态、MAC 学习、逐跳转发、帧记录、计数
templates/index.html    # 单页演练台结构（含 SVG 拓扑）
static/styles.css       # 样式
static/app.js           # 前端渲染与交互（原生 JS，无构建/无 CDN 依赖）
scripts/verify_drill.py # HTTP 端到端核对脚本，产出 verification/ 证据
tests/                  # 内核测试与 API 测试
Dockerfile / docker-compose.yml / requirements.txt
REPORT.md               # 做成 / 实测 / 待补 核对报告
verification/           # 最近一次自动核对的 JSON + Markdown 证据
```
