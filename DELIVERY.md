# 交付说明：码头水尺复核 Flask 网页

- 交付日期：2026-12-03（并发一致性修复）
- 工作目录：`/workspace`（git 仓库，全部交付物为工作区文件，未代为提交）
- 技术栈：Python 3.11（开发自测）/ Python 3.12（Docker 镜像）、Flask 3.1.3、Gunicorn 27.0.1、SQLite（标准库 `sqlite3`）、原生 Jinja 模板 + 少量 CSS（无前端 CDN 依赖，离线可用）、Docker Compose

---

## 一、需求逐条落实

| # | 需求（原话要点） | 落实情况 | 主要位置 |
|---|---|---|---|
| 1 | 给码头计量员做 Flask 网页，复核同一艘船各航次卸货量 | 完整 Web 应用：仪表盘、航次登记/详情、列表筛选、交接回查、表版管理、换表流程、单舷查数共 11 个页面 + 只读 JSON API；样例以同一艘“海澜轮”4 个航次贯穿 | `app/routes.py`、`app/templates/` |
| 2 | 上传船方吃水（米）与排水量（吨）对照 CSV | 上传接口 + 健壮解析：中英文表头（吃水/draft/draught、排水量/displacement/disp）、UTF-8 BOM/GBK/GB18030、表头前说明行、坏行中文报错、排序去重、SHA-256 留痕 | `app/core.py:parse_table_csv`、`/tables/upload` |
| 3 | 标定水密度 1.025 t/m³ | 上传表单与全部计算默认 `1.025`；每个表版登记 `density_cal`（样例三份表均为 1.025），导航栏常驻标定值 | `app/core.py:CAL_DENSITY_DEFAULT`、`templates/base.html` |
| 4 | 逐航次录入卸前/卸后已校正吃水、实测水密度、非货物总重 | 新航次表单两组各 3 项；详情页可修正重算；`readings` 表 `pre/post` 两行 | `voyage_form.html`、`voyage_detail.html`、`core.create_voyage/update_readings` |
| 5 | 表内线性插值 → 实测/标定密度比换算 → 各扣非货 → 卸前减卸后 | 严格按口径实现，保留 D₀、密度比、D、货物净重全部中间量并在页面/快照展示 | `core.interpolate_displacement/compute_reading` |
| 6 | 吃水超出表界就拒算 | 端点含容差判定、**不外推**；越界舷置 `out_of_range`，航次显示“拒算”、禁止交接，并会在换表批量校验中阻断换表；单舷查数同样拒算（HTTP 400） | `core.DraftOutOfRange`、`calc_voyage`、`lookup_reading` |
| 7 | 用 SQLite 保存底数 | 单文件库（`METRO_DB`，默认 `data/metrology.db`），6 张表 + 索引 + 外键 + WAL + busy_timeout；启动自动建表；随 Compose 挂载 `./data` | `app/db.py`、`docker-compose.yml` |
| 8 | 交接按当时生效表办理，之后回查表版号、两次排水量、卸货量 | 交接时以**当前 active 表**重算并写 `handovers` 快照（冗余 `version_no`、两舷 D₀/D/各输入、`detail_json`）；交接后航次只读；列表可按表版筛选，详情页展示两次换算排水量 | `core.handover_voyage`、`handovers.html`、`handover_detail.html` |
| 9 | 准备换表时照常登记航次、查数和交接 | 上传新表只建 `prepared` 事件、新表 `pending` 不参与出数；登记/查数/交接一律取 active 原表（有专门测试覆盖“待生效期间交接仍用 V1”） | `core.create_table_version`、`tests/test_core.py::test_handover_during_pending_uses_old_table` |
| 10 | 换表生效时所有未交接航次一起按新表出数 | `effect_switch` 先对全部 `open` 航次用新表纯试算，通过后在同一事务内逐趟重算落库、更新 `voyages.table_id`，新表 active、旧表 superseded，事件记录每趟新旧卸货量 | `core.effect_switch` |
| 11 | 有一趟无法换算就退回换表，继续用原表 | 试算发现任一失败即：事件置 `rolled_back` 并记录阻断航次/原因/逐趟校验，新表置 `rolled_back`，**不改动任何航次数据**，active 仍是原表；页面红色提示阻断航次与越界信息 | 同上；`switches.html` 历史明细 |
| 12 | Docker Compose 启动网页，附能试跑换表和交接的样例 | `Dockerfile`（python:3.12-slim + gunicorn）、`docker-compose.yml`（端口 8000、健康检查、数据/样例挂载）、3 份样例 CSV、`scripts/seed_demo.py`、`scripts/selftest_http.py`、`scripts/demo.sh` | 仓库根目录 |
| 13 | 交付前核对改动并自测，写明实现、实测结果、未完成项 | 见本文件；25 个 unittest + 37 项 HTTP E2E + 114 项并发提交演示全部通过，关键输出摘录于第四节 | `tests/`、`scripts/selftest_http.py`、`scripts/concurrency_demo.py`、`DELIVERY.md` |
| 14 | 修复换表与航次操作同时提交时的出数问题：以当时已保存的航次状态和读数为准；任一趟拒算退回整次换表并保留已保存操作；成功后所有未交接航次一起切新表；交接先办成保留交接时表版/读数/出数；换表先办成后续操作按新表；冲突可等候或提示重试，网页如实反馈 | 新增 `core.exclusive_work`：换表准备/生效/撤回、登记、修正、交接共用同一把可重入写锁与同一个 `BEGIN IMMEDIATE` 写事务；试算、重算、切表一次提交，失败整事务回滚；GET 页面使用同一只读快照；并发拿不到锁时返回 409/flash“未办理，请稍后重试”；新增 6 个确定性并发用例 + 4 个网页冲突用例 + 并发 HTTP 演示脚本 | `app/core.py`、`app/routes.py`、`app/db.py`、`tests/test_concurrency.py`、`tests/test_web.py`、`scripts/concurrency_demo.py` |

## 二、交付物结构

```
/workspace
├── Dockerfile                  # 镜像：装依赖 → 复制 app/scripts/samples → gunicorn 启动
├── docker-compose.yml         # web 服务：8000 端口、METRO_DB、./data 与 ./samples 挂载、healthcheck
├── docker-entrypoint.sh       # 容器入口：确保 /app/data 存在后 exec CMD
├── requirements.txt           # Flask==3.1.3 / gunicorn==27.0.1（实测版本）
├── README.md                  # 操作手册（启动、试跑、口径、页面、CSV 格式、模型、运维）
├── DELIVERY.md                 # 本文件
├── .dockerignore / .gitignore
├── app/
│   ├── __init__.py            # 应用工厂、配置（METRO_DB/SECRET_KEY）、数字格式化过滤器
│   ├── wsgi.py                # gunicorn 入口 app.wsgi:app
│   ├── db.py                  # SQLite 连接、PRAGMA、SCHEMA（6 表 + 部分唯一索引）
│   ├── core.py                # CSV 解析、插值/换算、表版/航次/交接/换表全部业务逻辑（无 Flask 依赖）
│   ├── routes.py              # 11 个页面路由 + /healthz + /api/state
│   ├── templates/             # base/index/tables/table_detail/switches/voyages(_form/detail)/handovers/handover_detail/lookup
│   └── static/style.css       # 自研中文海事风 UI，无外部资源
├── samples/
│   ├── table_v1_base.csv       # V1 底数 2.00–12.00 m / 21 点
│   ├── table_v2_revised.csv    # V2 修订表（同表界，数值上调）→ 成功换表
│   └── table_v3_narrow_bad.csv# V3 窄表 4.00–11.00 m / 8 点 → 触发退回
├── scripts/
│   ├── demo.sh                # 一键：compose up --build → 等健康 → seed --reset → selftest_http → concurrency_demo
│   ├── seed_demo.py           # 灌入完整样例链路（带断言，失败非零退出）
│   ├── selftest_http.py       # 标准库黑盒 E2E（multipart 上传、cookie、37 项断言）
│   └── concurrency_demo.py    # 并发提交演示：换表 + 登记/修正/交接（114 项断言）
├── tests/
│   ├── test_core.py           # 8 个服务层用例
│   ├── test_web.py            # 11 个 Flask test_client 路由/并发冲突用例
│   └── test_concurrency.py    # 6 个真实线程并发时序用例
└── data/
    └── metrology.db           # 已用 seed 灌入“干净演示态”（V2 生效、V3 退回、001 已交接）；*.db 已 gitignore
```

## 三、实现要点

**计算（`app/core.py`）**

- 插值：按吃水排序后定位相邻点 `D = D1 + (d−d1)(D2−D1)/(d2−d1)`；边界用 1e-9 m 浮点容差，端点取端值，越界抛 `DraftOutOfRange`。
- 换算与扣重严格按需求公式；密度、非货重做正数/非负校验。
- 每个航次两舷结果含 `ok/error` 与全部中间量；批量换表用“纯试算 → 单事务落库”两段式，保证失败时零改动。
- 换表并发/重复准备由服务层检查 + SQLite 部分唯一索引
  `CREATE UNIQUE INDEX ... ON switch_events(status) WHERE status='prepared'` 双重约束。

**并发一致性（2026-12-03 修复）**

- 所有写操作（换表准备/生效/撤回、航次登记、修正、交接）统一经 `core.exclusive_work`：
  进程内 `RLock`（默认最多等 5 秒）+ 数据库 `BEGIN IMMEDIATE` 写事务；业务函数不再自行 `commit/rollback`，
  由上下文统一提交或回滚。换表生效的“读取未交接航次 → 逐趟试算 → 批量重算 → 切换表版 → 写事件”
  因此发生在同一事务快照内，决定成败的依据就是**当时已保存的航次状态和读数**。
- 顺序语义：换表先提交 → 后续登记/修正/交接按新表；登记/修正先提交 → 被纳入换表校验并在成功时一起切新表；
  交接先提交 → 快照锁定交接时表版，换表不再改动；任一未交接航次新表拒算 → 整次退回、原表继续、已保存操作保留。
- GET 页面用同一只读快照（`BEGIN` 延迟读事务），避免页面多次查询之间夹入换表提交而显示半新半旧。
- 真冲突时下载请求等待；逾时则抛 `ConcurrentOperationError`，路由如实 flash“未办理/请稍后重新提交”，
  登记页返回 409；重复办理已生效换表返回“不能执行生效（可能已被其他计量员办理）”。
- 页面同时显示“当前出数表版”与两舷读数实际表版（`/api/state` 增加 `pre_table_id/post_table_id`），便于核对快照一致。

**可追溯**

- `handovers` 冗余保存表版号与两舷 9 个数值列 + `detail_json`（含公式、密度比、时间、经办人）。
- `switch_events.detail_json` 保存每次换表的逐趟校验结果，以及成功时每趟“旧卸货量→新卸货量”。
- `table_versions.sha256` 记录上传 CSV 指纹；表详情页列出全部表行与引用计数。

**界面**：中文界面、flash 反馈、状态徽章、卸货量高亮、公式条、确认对话框；
所有 POST 走 PRG（表单校验失败回显输入并返回 400）；无外部 CDN/字体依赖。

## 四、实测结果（以下均为本环境真实执行输出）

### 4.1 环境与静态检查

- `Python 3.11.2`；用户态安装 `Flask 3.1.3`、`gunicorn 27.0.1`（与 `requirements.txt` 钉版一致）。
- `python3 -m compileall app scripts tests` → **python compile OK**。
- `bash -n scripts/demo.sh docker-entrypoint.sh` → **shell syntax OK**。
- PyYAML 解析 `docker-compose.yml` → `compose YAML OK`，服务 `web`、端口 `['8000:8000']`、
  `METRO_DB=/app/data/metrology.db`、两个挂载与 healthcheck 均在。
- 本环境**没有 docker / docker-compose 可执行文件与守护进程**（`which docker` 为空），
  因此未能在本机实际 `docker compose build/up`（见第六节未完成项第 1 条）；
  改用与镜像 CMD 完全相同的 gunicorn 命令（`gunicorn -b 127.0.0.1:8000 -w 1 --threads 8 app.wsgi:app`）直跑验证。

### 4.2 自动化单元/路由/并发测试：25/25 通过

命令：`python3 -m unittest discover -s tests`

```
.........................
----------------------------------------------------------------------
Ran 25 tests in 11.947s
OK
```

覆盖：样例 CSV 解析（21/21/8 行、表界）、英文表头与 GBK 编码、坏表头/坏行/单行拒绝、
插值中点（10.25→24450）与端点/越界、密度比换算、完整“首表→交接→准备 V2→生效重算→
窄表退回→人工撤回→重复版号拒绝”、越界航次阻断交接与换表、待生效期间交接仍用原表（X-HAND=12,700.00 t）、
全部页面 200、multipart 上传首表生效、交接快照与已交接只读、HTTP 层换表成功/退回、查数 400；
以及本次修复的并发时序（`tests/test_concurrency.py`，真实线程 + 独立连接 + 关键点挂起事务）：

- 换表先提交：并发登记等换表事务提交后才落库，且按新表出数；换表只覆盖提交时已保存的未交接航次；
- 登记先提交：换表把这条已保存航次纳入批量校验（affected=2），一起切到新表（12,240→12,420）；
- 换表退回：并发登记先提交的 E-OOR（11.2 m）用窄表拒算 → 整次退回，生效表仍 V1，航次保留 V1 出数 16,464.00；
- 交接先提交：快照锁 V1 12700.00，换表 affected=0，航次两舷读数 table_id 仍是 V1；
- 换表先提交：随后交接快照即 V2 12890.00，两舷读数 table_id 为 V2；
- 写锁被占：登记明确抛“请稍候重试”，库中无该航次；释放后同一请求成功（12,240.00）。

网页层 4 个冲突用例：锁被占时登记/修正/交接/换表生效分别显示“航次未登记 / 修正未保存 /
交接未办理 / 换表未办理 + 请稍后重新提交”，且航次、读数、交接、待生效事件均零改动；重复点击生效
如实提示“不能执行生效”。

### 4.3 样例播种：断言全部通过（`scripts/seed_demo.py --reset`，退出码 0）

```
[1] 首表生效：V1-2026-BASE，表界 2.00~12.00 m，21 点
[2] 航次 DEMO-2026-001 已交接：卸货量 14,268.68 t，锁定表版 V1-2026-BASE
[3] 已准备换表：V2-2026-REV（事件 #1，待生效；原表仍为 V1）
[4] 航次 DEMO-2026-002 登记并按 V1 查数：卸货量 12,240.00 t（预期 12,240.00）
[5] V2 生效：影响 1 个未交接航次；DEMO-2026-002 12,240.00 → 12,420.00 t（预期 12,420.00）
    已交接 DEMO-2026-001 保持 V1-2026-BASE 快照 14,268.68 t 不变
[6] 已准备窄表 V3-2026-NARROW（表界 4.00~11.00 m，事件 #2）
[7] 航次 DEMO-2026-003 按当前 V2 查数：卸货量 16,704.00 t（预期 16,704.00）
[8] V3 生效校验失败并自动退回：阻断航次 DEMO-2026-003
    原因：吃水 11.20 m 超出水尺表界 [4.00, 11.00] m，按规定拒算
[9] 退回后当前生效表仍为 V2-2026-REV；航次数据未被新表改动
[10] 航次 DEMO-2026-004-OOR 登记后被拒算：吃水 13.20 m 超出水尺表界 [2.00, 12.00] m，按规定拒算
```

关键数值均与独立手算一致（如 002 在 V1：10.25 m 插值 24,450、5.75 m 插值 12,210，
(24450−9350)−(12210−9350)=12,240；V2 对应 24,760/12,340 → 12,420）。

### 4.4 HTTP 端到端自测：37/37 通过（对真实 gunicorn 服务）

命令：`METRO_BASE_URL=http://127.0.0.1:8002 python3 scripts/selftest_http.py`
（另在 8000 端口对同一份最终代码跑过一次，同样 37/37）

```
== 结果：37 通过，0 失败
HTTP 端到端自测全部通过 ✅
```

覆盖：`/healthz`；7 个页面 + 表/航次/交接详情页 200 且含关键文案；
HTTP 登记 `HTTP-HAND-*` 并交接（V2 下 12,890.00 t，快照显示两次排水量 21,060.00 / 8,170.00）；
multipart 上传宽表 → 待生效 → 生效成功（新表切换、未交接航次重算 10,000.00、
样例 002→9,000.00、原拒算的 004 在覆盖表下恢复为 14,400.00、已交接记录仍锁 V2/V1）；
上传窄表生效被拒并自动退回（提示含“换表已退回”与 `DEMO-2026-003`，active 仍为宽表、
无 pending、窄表 `rolled_back`、事件记录阻断航次）；单舷查数 9 m→20,000.00、越界 99 m→400 拒算。

### 4.5 并发提交演示：114/114 通过（对真实 gunicorn 服务）

命令：`METRO_BASE_URL=http://127.0.0.1:8014 python3 scripts/concurrency_demo.py`
（3 轮×3 场景；场景 A/C 用 0.35 s 错峰轮流让两方先发，场景 B 用 barrier 同时发出）

```
== 结果：114 通过，0 失败
并发提交演示全部通过 ✅
```

每轮实际观察到的顺序与断言：

| 场景 | 观察到的顺序 | 关键断言 |
|---|---|---|
| A 换表 + 登记（错峰轮流） | 换表先提交 / 登记先提交两种都出现 | 登记先提交时被纳入重算明细；换表先提交时登记按新表出 14,850.00；重算明细条数 = affected_count；所有未交接航次表版 = 生效表；无残留待生效 |
| B 窄表退回 + 修正（同时） | 两请求均 200 | 事件 rolled_back、阻断原因含“超出水尺表界”；生效表不变；修正后读数 11.5 已保存、按原表重出数；另一未修正航次也保留原表 |
| C 交接 + 换表（错峰轮流） | 交接先提交 / 换表先提交两种都出现 | 交接先：快照锁定原表且不在重算明细；换表先：快照即新表；两种情况航次当前表版、两舷读数 table_id、快照表版、卸货量均一致 |

### 4.6 页面与日志抽查

对 `/`、`/tables`、`/switches`、`/voyages`、`/handovers`、`/lookup`、
`/voyages/1..4`、`/handovers/1`、`/tables/2` 逐一请求：**全部 HTTP 200，页面无 Traceback/500 标记**；
gunicorn 日志无异常。另用不设 `METRO_DB` 的方式启动（验证默认路径 `<项目根>/data/metrology.db`），
`/api/state` 正确读到播种库（active=V2-2026-REV，4 航次）。

### 4.7 SQLite 底数直接核查（`data/metrology.db`，即 Compose 挂载库）

```
integrity_check: ok
table_versions:
  1 V1-2026-BASE   superseded     ρ=1.025 界 2.0~12.0 21 点
  2 V2-2026-REV    active         ρ=1.025 界 2.0~12.0 21 点
  3 V3-2026-NARROW rolled_back    ρ=1.025 界 4.0~11.0  8 点
voyages:
  DEMO-2026-001      handed_over  V1-2026-BASE  卸前货净 19080.00  卸后货净 4811.32  → 14268.68
  DEMO-2026-002      open         V2-2026-REV   15410.00 / 2990.00 → 12420.00
  DEMO-2026-003      open         V2-2026-REV   18292.00 / 1588.00 → 16704.00
  DEMO-2026-004-OOR  open         V2-2026-REV   卸前 NULL（拒算）/ 卸后 3460.00
handovers: #1 DEMO-2026-001 @ V1-2026-BASE discharge=14268.68 王交接
switch_events: #1 effective(影响1)  #2 rolled_back(fail=DEMO-2026-003, 开放2趟)
```

## 五、交付前核对与复现命令

改动均在 `/workspace` 工作区（`git status` 显示为新增未跟踪文件；`data/metrology.db`、
`__pycache__` 已被 `.gitignore` 忽略）。建议验收方按以下顺序复现：

```bash
# 方式 A：Docker Compose（交付主路径）
./scripts/demo.sh                 # 构建+启动+播种+37 项 HTTP 自测+114 项并发演示；完成后访问 http://localhost:8000
./scripts/demo.sh --down         # 停止

# 方式 B：本地 Python（本交付环境即按此验证）
python3 -m pip install -r requirements.txt
python3 -m unittest discover -s tests          # 25/25 OK
python3 scripts/seed_demo.py --reset           # 样例链路（断言全过）
METRO_DB=$PWD/data/metrology.db \
  python3 -m gunicorn -b 0.0.0.0:8000 -w 1 --threads 8 app.wsgi:app &
python3 scripts/selftest_http.py               # 37/37 PASS
python3 scripts/concurrency_demo.py            # 114/114 PASS
```

## 六、未完成项 / 已知限制（如实说明）

1. **未在本环境实际构建/启动 Docker 镜像**：该环境无 docker CLI/守护进程（也无 sudo 安装），
   故 `docker compose up --build` 与 `demo.sh` 的容器段未在这里跑过；
   已完成的替代验证：compose YAML 结构校验、Dockerfile/entrypoint 语法与路径核对、
   用同一 gunicorn 入口在 Python 3.11 直跑并通过全部 HTTP 自测与并发演示（镜像基础为 python:3.12-slim，
   依赖均为纯 Python/有 wheel 的常用包）。请在装有 Docker 的交付环境首跑 `./scripts/demo.sh` 做最终确认。
2. **并发互斥的进程边界**：进程内 `RLock` 只覆盖单 worker；镜像/Compose 默认 `-w 1 --threads 8` 满足。
   若改为多 worker 或多容器，需依赖 SQLite `BEGIN IMMEDIATE` + busy_timeout 的跨进程串行化
   （已实现，但高并发下会出现“请稍后重试”提示）；更大规模建议换 PostgreSQL 并提供行级锁/乐观版本。
   当前锁为“整库单写锁”，同一时刻只允许一个换表/登记/修正/交接事务，符合少量计量员的内网场景。
3. **未做登录鉴权与多用户权限**：按“码头内网班组工具”定位未做账号体系/CSRF 令牌；
   Flask `SECRET_KEY` 支持环境变量覆盖（仅影响 session flash）。若要上生产，请加反向代理鉴权或扩展登录。
4. **未做浏览器视觉/截图回归**：UI 为服务端渲染 + 原生 CSS，已通过全部页面 HTTP 200 与关键文案/数值断言，
   但没有真实浏览器截图比对；不同浏览器下数字格式（千分位、2 位小数）表现一致（服务端格式化）。
5. **规模与分页**：航次列表与表行一次性渲染（样例 21 点/少量航次无压力）；
   若船方表有数百上千行或航次累积过万，建议后续加分页/虚拟滚动与列表筛选（数据层已留索引）。
6. **交接不可撤销**：按“可回查、防篡改”的计量要求，交接后航次只读、无冲销/删除功能；
   制度上的更正需另走冲销或新航次流程（如需要可再加“红冲交接”模块）。
7. **标定密度**：全局默认 1.025 且每张表版可单独登记 `density_cal`，但未做独立的“全局参数设置页”；
   当前需求固定 1.025，已满足。
8. **时间戳**使用运行主机本地时间字符串（容器已设 `TZ=Asia/Shanghai`）；未做 UTC 统一。
9. 测试中的 HTTP 自测与并发演示会向所连数据库追加 `HTTP-*` / `CONC-*` 数据并执行多次换表；
   `demo.sh` 每次用 `seed_demo.py --reset` 重建干净样例库，不受影响。

---

结论：需求中的计算口径、越界拒算、SQLite 底数、表版追溯、交接快照、换表准备/生效批量重算/失败自动退回、
Docker Compose 与可试跑样例均已实现并通过 25 个单元/路由/并发测试 + 37 项 HTTP E2E + 114 项并发提交演示
+ 样例全链路断言；本次并发修复保证换表与航次操作同时提交时，以已保存的航次状态和读数为准，
冲突时如实提示、可重试。唯一未在本环境执行的是 Docker 镜像的实际构建（环境缺 Docker），其余均为实测通过。
