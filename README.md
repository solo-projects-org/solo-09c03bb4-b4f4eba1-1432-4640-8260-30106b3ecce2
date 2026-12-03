# 码头水尺复核系统（Flask + SQLite + Docker Compose）

给码头计量员用的网页：针对**同一艘船的各航次**，用船方“吃水（米）—排水量（吨）”对照表，
按水尺计重口径复核每趟**卸货量**；支持表版管理、换表批量重算、失败自动退回、交接快照永久回查。

## 计算口径（与现场水尺计重一致）

1. 上传船方 CSV：两列分别为吃水 `d`（米）与标定密度下的排水量 `D₀`（吨），标定水密度 **ρ₀ = 1.025 t/m³**（上传时可按表登记，默认 1.025）。
2. 逐航次录入**卸前、卸后**两组已校正吃水 `d`、实测水密度 `ρm`、非货物总重 `W`（船体常数、燃油、淡水、物料、压载等）。
3. 表内**线性插值**得到 `D₀`；按密度比换算：`D = D₀ × ρm / ρ₀`。
4. 每舷货物净重 `C = D − W`；**卸货量 = C_卸前 − C_卸后**。
5. 吃水超出表界 `[dmin, dmax]`（含端点，不做外推）一律**拒算**：航次保存为“拒算”，不能交接；换表生效时会阻断整次换表。

## 工作流与换表规则

- **首表**：系统中没有生效表时，上传的第一份 CSV 直接成为生效底数。
- **准备换表**：已有生效表时，上传新 CSV 即建立一条“待生效”换表事件，新表暂不参与出数。
  准备期间**照常登记航次、单舷查数、办理交接**，全部使用当前原表。
- **换表生效**：点击“校验并生效”，系统对**所有未交接航次**用新表逐趟试算：
  - 全部可换算 → 新表生效，所有未交接航次**一起按新表重新出数**并更新表版引用；
  - 只要有一趟无法换算（越界/录入无效）→ **整次换表自动退回**，新表作废，**继续使用原表**，航次数据不变，事件记录写明阻断航次与原因。
  - 也可人工“退回/撤回”待生效准备。
- **交接**：按交接当时的生效表重新出数并固化快照（表版号、卸前/卸后吃水、实测密度、
  表插排水量、密度换算排水量、非货物重、货物净重、卸货量、JSON 留痕）。
  交接后航次只读；之后任何换表都不改变已交接记录，可在“交接记录”按表版筛选回查。

## 并发办理（换表与航次操作同时提交）

码头可能有多位计量员同时操作。系统把**换表准备/生效/撤回、航次登记、读数修正、交接**
全部放进同一把业务写锁和同一个数据库写事务（`core.exclusive_work`，SQLite `BEGIN IMMEDIATE`）：

- 换表生效时，以**该事务调入时已保存的航次状态与读数**为准：试算、批量重算、切换表版一次提交。
  - 换表先办成 → 随后登记、修正、交接一律按新表处理；
  - 登记/修正先办成 → 它们的已保存读数被纳入换表批量校验；换表成功时一起切到新表；
  - 交接先办成 → 该航次已锁定，换表不再改动它，快照保留交接时的表版、读数与出数；
  - 任一未交接航次用新表拒算 → 整次换表退回、沿用原表，已保存的航次操作原样保留。
- 页面渲染用同一个只读快照（WAL 读事务），航次详情、快照与列表不会显示“半新半旧”的表版。
- 真的撞上并发时，页面会如实反馈“未办理 / 请稍后重新提交”（HTTP 409 或 flash），不会假装成功；
  等对方提交完即可重试。重复点击已生效的换表也会明确提示“不能执行生效”。
- 演示脚本 `scripts/concurrency_demo.py` 会并发提交换表与登记/修正/交接，并用 `/api/state`
  核对“未交接航次表版 = 生效表”、快照与航次详情表版一致等不变量。

## 快速开始（Docker Compose，推荐）

```bash
# 在项目根目录（本 README 所在目录）
docker compose up -d --build
# 浏览器打开
open http://localhost:8000        # Linux: xdg-open http://localhost:8000
```

- 网页：http://localhost:8000
- 健康检查：http://localhost:8000/healthz
- 只读状态 JSON（供集成/自检）：http://localhost:8000/api/state
- SQLite 底数文件在宿主 `./data/metrology.db`（容器内 `/app/data/metrology.db`，已挂载卷），
  可用 `sqlite3 data/metrology.db` 直接回查。
- 停止：`docker compose down`（数据保留在 `./data`）；清除演示库：删除 `./data/metrology.db*` 后重启。

### 一键试跑换表、交接与并发提交（样例）

```bash
./scripts/demo.sh          # 构建启动 → 等待健康 → 播种 → 37 项 HTTP 自测 → 并发演示，容器保持运行
./scripts/demo.sh --down   # 停止并移除容器
```

也可以分步执行（容器已启动时）：

```bash
docker compose exec -T web python scripts/seed_demo.py --reset   # 灌入完整样例链路
docker compose exec -T web python scripts/selftest_http.py     # 对网页做 37 项黑盒自测
docker compose exec -T web python scripts/concurrency_demo.py  # 并发提交（换表 + 登记/修正/交接）
```

并发演示会观察并报告每轮实际发生的提交顺序（换表先 / 登记先 / 交接先），并断言：
换表与航次操作无论谁先提交，未交接航次的表版和出数都与生效表一致；换表退回时原表与已保存的
航次操作原样保留；交接快照与航次详情表版一致。可在网页上继续手工操作验证。

样例数据（`samples/`）：

| 文件 | 表界 | 用途 |
|---|---|---|
| `table_v1_base.csv` | 2.00–12.00 m，21 点 | 首版底数 V1-2026-BASE |
| `table_v2_revised.csv` | 2.00–12.00 m，21 点 | 修订新表 V2-2026-REV，可成功换表，航次 002 卸货量 12,240.00 → 12,420.00 t |
| `table_v3_narrow_bad.csv` | 4.00–11.00 m，8 点 | 窄表 V3-2026-NARROW，航次 003 卸前 11.20 m 越界，演示自动退回 |

`seed_demo.py` 演示的完整链路：

1. V1 首表生效；
2. `DEMO-2026-001`（卸前 11.50 m/ρ1.025/W9200，卸后 6.50 m/ρ1.020/W9200）按 V1 交接，卸货 **14,268.68 t**，锁定 V1 快照；
3. 上传 V2 进入待生效；
4. 准备期间登记 `DEMO-2026-002`（10.25 / 5.75 m，ρ 均 1.025，W 均 9350），按 V1 为 **12,240.00 t**；
5. V2 生效，002 批量重算为 **12,420.00 t**；001 交接快照仍为 V1；
6. 上传窄表 V3，登记 `DEMO-2026-003`（卸前 11.20 m），其在 V2 下为 **16,704.00 t**；
7. V3 生效校验发现 003 越界 → 自动退回，当前表仍为 V2；
8. 再登记 `DEMO-2026-004-OOR`（卸前 13.20 m）演示页面“拒算”。

播种后即可在网页上继续手工操作：例如打开“换表流程”再走一遍生效/退回，或在“航次”里修正越界吃水后交接。

## 本地裸跑（不用 Docker）

要求 Python 3.10+（用到 `list[tuple...]` 等类型语法；3.11 已实测）：

```bash
python3 -m pip install -r requirements.txt
export METRO_DB="$PWD/data/metrology.db"   # 不设则默认 <项目根>/data/metrology.db
python3 -m gunicorn -b 0.0.0.0:8000 -w 1 --threads 8 app.wsgi:app
# 或开发模式（自动重载可选 --debug）：
python3 -m flask --app app.wsgi:app run --host 0.0.0.0 --port 8000
# 或直接：python3 -m app.wsgi
```

播种与自测（另开终端，服务在 8000）：

```bash
python3 scripts/seed_demo.py --reset
python3 scripts/selftest_http.py
# 自定义地址：METRO_BASE_URL=http://127.0.0.1:8000 python3 scripts/selftest_http.py
```

## 自动化测试

```bash
python3 -m unittest discover -s tests -v
```

- `tests/test_core.py`：CSV 解析（中英文表头、GBK、坏行）、插值/边界、密度换算、
  完整换表成功/退回/撤回、交接锁定、待生效期间交接仍用原表、越界阻断等 8 个用例；
- `tests/test_web.py`：Flask test_client 覆盖全部页面、上传、登记、拒算、交接、
  已交接只读、换表批量与退回、重复版号，以及并发冲突时“未办理/可重试”与数据零改动等 11 个用例。
- `tests/test_concurrency.py`：真实线程 + 独立连接，在关键计算点挂起事务，确定性地覆盖
  换表先/登记先、换表退回保留修正、交接先/换表先等 6 个并发时序用例（合计 25 个）。
- `scripts/selftest_http.py`：对运行中服务的 37 项黑盒检查（含 multipart 上传、
  cookie 会话、重定向后 flash、JSON 状态断言）。
- `scripts/concurrency_demo.py`：对运行中服务的并发提交演示（换表 + 登记/修正/交接），
  用 `/api/state` 断言提交顺序无关的数据一致性。

## 页面一览

| 路径 | 功能 |
|---|---|
| `/` | 仪表盘：生效表版、统计、待办换表、最近航次/交接/事件、试跑指引 |
| `/tables` | 上传 CSV、表版列表（状态/表界/引用次数） |
| `/tables/<id>` | 表版元数据、全部表行、引用与相关换表事件、用此表查数 |
| `/switches` | 待生效换表办理（生效校验 / 撤回）、事件历史与逐趟校验/重算明细 |
| `/voyages` | 航次列表（全部/未交接/已交接筛选、卸货量、拒算标记） |
| `/voyages/new` | 逐航次录入卸前/卸后吃水、实测密度、非货物总重 |
| `/voyages/<id>` | 计算明细、卸货量、修正重算、办理交接、交接锁定提示 |
| `/handovers` | 交接记录列表，可按表版筛选 |
| `/handovers/<id>` | 交接快照：表版号、两次排水量、全部中间量与 JSON 留痕 |
| `/lookup` | 单舷查数工具（可选任意表版，越界即拒算） |
| `/api/state` | 只读 JSON 全量状态 |

## CSV 格式要求

- 编码：UTF-8（含 BOM）或 GBK/GB18030 自动识别；
- 表头需同时包含吃水列（关键词 `吃水` / `draft` / `draught`）与排水量列
  （关键词 `排水量` / `排水` / `displacement` / `disp`），表头前允许最多 15 行说明；
- 每行两个数值，吃水 ≥ 0、排水量 > 0；允许千分位逗号；重复吃水点需排水量一致；
- 至少 2 个有效点；系统按吃水升序排序后插值。

## 数据模型（SQLite）

- `table_versions`：表版号（唯一）、标定密度、表界、点数、SHA-256、状态
  `active/pending/superseded/rolled_back/discarded`；
- `table_rows`：表版下的 `(seq, draft, displacement)`；
- `voyages`：航次号（唯一）、船名、状态 `open/handed_over`、当前出数表版；
- `readings`：每航次 `pre/post` 两行原始录入与计算中间量、`calc_status`；
- 写操作统一由 `core.exclusive_work` 串行化（可重入锁 + `BEGIN IMMEDIATE`），业务函数内部不再自行提交；
- `handovers`：交接快照（表版号冗余 + 两舷全部数值 + `detail_json`）；
- `switch_events`：换表事件 `prepared/effective/rolled_back/cancelled`，
  记录阻断航次/原因与逐趟校验、重算前后卸货量明细（`detail_json`）；
- 部分唯一索引保证全局至多一个 `prepared` 换表。

## 运维备注

- 生产建议把 `SECRET_KEY` 环境变量设为随机值（用于 Flask 会话 flash）；
- 当前为内网单班组工具，未做登录鉴权与 CSRF 令牌（表单均为服务端校验 + 确认对话框）；
- Gunicorn 单 worker + 8 线程 + SQLite WAL + busy_timeout，适配码头少量计量员并发；
  如需多 worker，请保持 SQLite 备份策略并评估写并发。并发安全依赖“所有写操作都走
  `core.exclusive_work`”，新增业务写接口时请沿用同一入口（多进程下由 `BEGIN IMMEDIATE` 兜底）。
