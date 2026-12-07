# 展柜灯条复检诊断服务（FastAPI + SQLite + Docker Compose）

展柜里「灯条插上不亮」，布展员需要判断：**该换灯条，还是把测试台的低压插口送修**。
本服务把每次「实际试过的一对灯条 + 插口 + 亮灭结果」登记为检测记录，
用约束枚举 + 故障件数上限做综合推理，把每个部件判为
**确定好 / 确定坏 / 待查**；矛盾记录当场退回，误报可撤回并自动重判，
并在有待查件时推荐下一对最值得换插的组合，分别预览亮、灭两种结果
能确认哪些部件。

> **v1.1 并发一致性修复**：每次诊断都在一个**只读快照事务**内一次性取齐
> 同一时点已入账的部件、故障上限与试验记录，回包内的判定、推荐与有效记录
> 清单必然彼此自洽，并带 `state_version`（每笔已入账写操作 +1）标明对应时点；
> 上报/撤回成功时回包给出**本笔刚入账时点**的完整诊断。诊断（含推荐）计算
> 移到写锁之外，计算期间另一笔合法上报/撤回仍可先入账；写请求遇到推荐计算
> 异常时，错误体 `details.posted` 明确本笔是否已入账。

## 1. 业务规则与推理模型

- 登记 **1..12 条灯条** 与 **1..12 个低压插口**；两类各设一个故障件数上限，
  取值 `0..2`（题目要求最多各 2 件，默认 2/2）。
- 每条有效记录对应一次真实换插：
  - `result = "on"`（灯亮）⇒ 该灯条与该插口**都完好**；
  - `result = "off"`（灯灭）⇒ 该灯条故障 **或** 该插口故障（至少一件坏）。
- 枚举所有满足「全部有效记录 + 两类故障上限」的故障组合
  （12 件、上限 2 时每类至多 1+12+66=79 种故障集合，总计 ≤ 6241 个组合，
  纯标准库毫秒级完成）：
  - 某部件在**所有**可行组合中都完好 → `good`（确定好）；
  - 在**所有**可行组合中都故障 → `bad`（确定坏）；
  - 两种状态都存在 → `pending`（待查），并在 `basis` 中给出组合计数依据。
- **矛盾退回**：新记录加入后可行组合为空 → 返回 `409 CONTRADICTORY_RECORD`，
  并用删除法求一个极小冲突核心 `conflict_core`（指出与哪几条历史记录冲突）；
  该次上报以 `rejected` 状态留痕但**不参与推理**。
  同一对已有 `active` 记录时重复上报返回 `409 DUPLICATE_ACTIVE_RECORD`，
  需先撤回原记录。
- **撤回重判**：`POST /api/records/{id}/withdraw` 把有效记录置为 `withdrawn`
  （保留审计与撤回原因），诊断立即基于剩余有效记录重新枚举、重新判定。
- **下一对推荐**：候选 = 所有尚无 `active` 记录的「灯条×插口」对。
  对每对把当前可行组合拆成 `if_on`（两件都好）与 `if_off`（至少一件坏）两个分支，
  只保留**两个分支都非空**的对——即亮、灭都能排除一部分故障组合、
  结果不是被现有信息唯一预判的试法。排序取
  「两种结果下新确认部件数较小值」最大 → 新确认总数最大 → 两端待查优先 →
  id 字典序（完全确定性）。响应中分别给出两个分支：
  - `eliminated_combinations / remaining_combinations`（排除/剩余组合数）；
  - `confirmed[]`：该结果下被强制为好/坏的全部部件，`newly_confirmed`
    标记相对当前判定新落定的部件。
- **没有可推荐试法时**返回 `recommendation: null` 与 `recommendation_code`：
  - `ALL_DETERMINED`：所有部件都已判定；
  - `ALL_PAIRS_TESTED`：所有组合都已有有效记录（可撤回误报后重试）；
  - `NO_INFORMATIVE_PAIR`：存在未试组合，但每个候选的结果都被唯一预判
    （例如所有插口都已确定坏，任何组合必然灭），`recommendation_reason`
    会说明结构性原因与建议（更换/引入确认完好的部件等）。

### 1.1 同一时点快照与并发语义（v1.1 修复）

旧实现的诊断由多次独立 `SELECT` 拼接，查询期间若赶上另一笔撤回/换批提交，
会出现**跨时点错位**：判定仍按已撤回的记录推理，附的有效记录清单却少了一条；
换批重建后还可能用旧上限判新部件。此外写事务把推荐计算也包在写锁里，
一笔请求算推荐期间，其它合法上报/撤回只能排队。

修复后的约定：

- **查询即快照**：`GET /api/diagnosis` 整体运行在一个 `BEGIN DEFERRED`
  只读快照事务内（SQLite WAL，读不阻塞写、写不阻塞读），在同一连接的
  同一事务时点读齐登记部件、两类上限、全部记录与状态版本，冻结为不可变
  `StateSnapshot`；判定、推荐与 `active_records` 清单全部由该快照计算，
  绝不可能半新半旧。回包新增 `state_version` 字段标明时点。
- **写回包=本笔入账时点**：上报（`POST /api/tests`）与撤回
  （`POST /api/records/{id}/withdraw`）在写锁内只做校验、入账、
  `state_version + 1` 与同点快照采集，**事务提交后才在锁外**计算诊断；
  成功回包里的 `diagnosis` 精确对应“本笔刚入账”的那个时点。
- **入账前核对**：上报在写事务内按“当前已入账的有效试验 + 故障上限”
  做可行性枚举，矛盾则照常退回并以 `rejected` 留痕（不参与推理），
  冲突核心的枚举也移到锁外，缩短写锁占用。
- **计算不挡写入**：另一笔合法上报/撤回在某笔的推荐计算期间仍可先拿到
  写锁入账，各笔按各自提交时点返回诊断，互不串扰。
- **异常的入账说明**：写请求的诊断/推荐计算若抛异常，返回 HTTP 500，
  错误体 `error.details.posted` 标明本笔状态：
  - `posted: true`（`DIAGNOSIS_COMPUTE_FAILED`）：本笔已通过校验并提交，
    数据已保留，提示重新 `GET /api/diagnosis`；
  - `posted: false`（`DIAGNOSIS_SNAPSHOT_FAILED`）：异常发生在提交前的
    快照采集阶段，事务已回滚，不留本笔任何改动。

## 2. 快速开始（Docker Compose，推荐交付方式）

```bash
# 在项目根目录（本 README 所在目录）
docker compose up --build
# 服务启动后：
#   交互式接口文档  http://localhost:8000/docs
#   ReDoc          http://localhost:8000/redoc
#   首页诊断看板    http://localhost:8000/
#   健康检查        http://localhost:8000/api/health
```

- SQLite 数据库位于容器内 `/data/inspection.db`，通过绑定挂载持久化到
  宿主机 `./data/inspection.db`（已在 `.gitignore` 忽略 `data/*.db*`）。
- 端口映射 `8000:8000`；带 Docker 健康检查。
- 停止：`docker compose down`（数据保留在 `./data`；加 `-v` 且使用命名卷时才删卷，
  本 Compose 用的是绑定挂载，删除 `./data/*.db*` 即可清空）。

> 本仓库的开发/自测环境没有安装 Docker CLI 与容器运行时，因此镜像未在该环境
> 实际构建；Dockerfile 基于 `python:3.11-slim`，依赖版本与下方本地自测环境
> 完全一致（Python 3.11 + fastapi 0.165.2 + uvicorn 0.55.0）。

## 3. 本地开发与自测（不用 Docker）

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt   # 含 pytest、httpx
.venv/bin/uvicorn app.main:app --reload --port 8000

# 另开终端跑测试（10 个用例，覆盖完整叙事与边界）
.venv/bin/python -m pytest -q

# 命令行完整演示（先启动服务；脚本会自动等待健康检查）
PYTHON=python3 bash scripts/demo.sh http://localhost:8000
# 或直接使用仓库自带 venv：
PY=/workspace/.venv/bin/python bash scripts/demo.sh
```

数据库路径由环境变量 `INSPECTION_DB` 控制，默认 `./data/inspection.db`
（相对项目根目录）。测试使用 `tmp_path` 下的临时库，互不污染。

## 4. 在 /docs 里演示「换插 + 撤回」（推荐脚本）

打开 <http://localhost:8000/docs>，所有写接口都带中文示例，可直接
**Try it out**。也可以按下面顺序手点（演示场景：4 灯条 L1–L4、4 插口 S1–S4，
上限各 2；服务只按上报记录推理，不预设物理真相）：

1. `POST /api/demo/seed` —— 一键载入 4×4 演示登记（清空旧数据）。
   或 `POST /api/registry` 用自带示例 `demo-4x4` 登记。
2. `POST /api/tests` 依次上报换插：
   - `{"light_id":"L1","socket_id":"S3","result":"off"}`（最初不亮）
   - `{"light_id":"L1","socket_id":"S1","result":"on"}`（换测试台插口亮
     → L1、S1 确定好；连带 S3 确定坏）
   - `{"light_id":"L2","socket_id":"S1","result":"off"}`
     （S1 已确认好 → L2 确定坏）
3. `GET /api/diagnosis` —— 查看每件判定、`basis`、可行组合数与
   `recommendation`（含 `if_on/if_off` 两张确认清单）。
4. **误报与撤回**：
   - `POST /api/tests` 提交 `{"light_id":"L4","socket_id":"S1","result":"off"}`
     （S1 好 → L4 被误判坏，且灯上限联动使 L3 被误判好）；
   - 从响应或 `GET /api/records?status=active` 拿到该记录 `id`；
   - `POST /api/records/{id}/withdraw`，body 如
     `{"reason":"现场核对为误记"}` → 响应里的 `diagnosis` 立即回到
     L4/L3 待查。
5. **矛盾退回**：继续上报
   `L3+S2=off`、`L4+S2=off`（上限联动锁定 S2 坏、S4 好），
   再提交 `{"light_id":"L1","socket_id":"S2","result":"on"}`
   → 返回 **409 `CONTRADICTORY_RECORD`**，`details.conflicting_record_ids`
   为 `[2,3,5,6]`，`conflict_core` 给出完整极小冲突核心；该次上报在
   `GET /api/records?status=rejected` 可查，但不影响诊断。
6. 重复提交 `L1+S1=on` → **409 `DUPLICATE_ACTIVE_RECORD`**，提示先撤回。
7. 再看 `GET /api/diagnosis`：推荐变为 `L3 + S1`，预览为
   - 若亮：新确认 `L3=好`；
   - 若灭：新确认 `L3=坏`、`L4=好`（灯故障名额被 L2/L3 占满，L4 必好）。

`scripts/demo.sh` 把以上 10 步全部自动化并打印中文摘要；
`GET /api/demo/script` 返回同样的叙述说明。首页 `/` 是一个实时诊断看板
（原生 JS，无外部依赖），会展示当前判定与推荐双结果。

## 5. API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 中文首页与实时诊断看板 |
| GET | `/docs` / `/redoc` | Swagger / ReDoc 文档 |
| GET | `/api/health` | 健康检查 |
| POST | `/api/registry` | 登记灯条(1–12)、插口(1–12)与两类上限(0–2)；已登记则 409 |
| POST | `/api/registry/reset` | 清空记录并重新登记（复测用） |
| POST | `/api/demo/seed` | 一键载入 4×4 演示场景 |
| GET | `/api/demo/script` | 演示叙述与示例数据（只读） |
| POST | `/api/tests` | 上报一次换插结果；成功 201 返回 `{record, diagnosis}`（diagnosis 为本笔刚入账时点，带 `state_version`）；矛盾 409 |
| GET | `/api/records` | 记录列表，过滤 `status/light_id/socket_id`，`limit` |
| GET | `/api/records/{id}` | 单条记录 |
| POST | `/api/records/{id}/withdraw` | 撤回 active 记录（body 可选 `reason`，/docs 带中文示例），返回撤回后时点的新诊断 |
| DELETE | `/api/records/{id}?reason=...` | 撤回的 REST 别名 |
| GET | `/api/diagnosis` | 完整判定 + 推荐 + 双结果预览 + 有效记录清单（同一时点快照，带 `state_version`） |

错误响应统一为：

```json
{ "error": { "code": "CONTRADICTORY_RECORD", "message": "…中文说明…",
              "details": { …冲突核心等… } } }
```

参数校验错误仍由 FastAPI/Pydantic 返回标准 422 `detail` 列表。

## 6. 代码结构

```
.
├── app/
│   ├── main.py        # FastAPI 工厂 create_app()、路由、错误处理、首页看板、/docs 示例
│   ├── engine.py      # 纯推理：故障组合枚举、三态判定、推荐与双分支预览、矛盾核心
│   ├── snapshot.py    # 同一时点快照 StateSnapshot：只读快照事务、锁外诊断计算与异常包装
│   ├── database.py    # SQLite schema（含 state_meta 版本表）、连接/只读快照事务、CRUD
│   ├── schemas.py     # Pydantic 请求/响应模型与校验（DiagnosisOut 带 state_version）
│   └── demo.py        # 4×4 演示场景与叙述数据
├── tests/
│   ├── test_flow.py        # 10 个端到端用例（TestClient + 临时 SQLite）
│   └── test_concurrency.py # 5 个并发交错/推荐异常/换批快照用例（真实 uvicorn 线程）
├── scripts/
│   ├── demo.sh        # 命令行全流程演示（换插/误报/撤回/矛盾）
│   └── demo_format.py # 演示脚本的中文 JSON 格式化器
├── data/              # SQLite 绑定挂载目录（*.db 已忽略）
├── Dockerfile         # python:3.11-slim + 健康检查
├── docker-compose.yml # 单服务、8000 端口、./data 持久化、healthcheck
├── requirements.txt   # 运行时依赖（已测版本）
├── requirements-dev.txt
├── pytest.ini
└── .dockerignore
```

## 7. 已验证（本次交付前自测）

- `pytest -q`：**15/15 通过**（原 10 个端到端用例 + 5 个并发/异常用例）。
  原有用例覆盖健康检查与 /docs/openapi、登记数量/上限/重复校验与 12 件边界、
  未知部件/未登记 404、完整演示叙事的每一步判定与推荐数值、
  误报→撤回重判、矛盾 409 与冲突 id 列表、rejected 留痕与过滤、
  重复对 409、撤回状态机与 404、cap 驱动矛盾核心、
  `ALL_DETERMINED` / `ALL_PAIRS_TESTED` / `NO_INFORMATIVE_PAIR` 三种无推荐原因、
  reset 清空、记录过滤。
- 新增 `tests/test_concurrency.py`（用真实 uvicorn 后台线程制造 HTTP 并发，
  非串行 TestClient）：
  - **读快照一致性**：GET 诊断的只读快照事务在“撤回提交进行中”打开时，
    回包仍对应旧时点（`state_version`、判定、有效记录清单完全自洽），
    撤回后再查即看到新版本，验证不会半新半旧；
  - **计算不挡写入**：一笔上报卡在锁外推荐计算时，另一笔合法上报在
    毫秒级完成入账（写锁空闲），两笔各按自己提交时点返回不同 `state_version`；
  - **推荐异常·已入账**：引擎层注入故障 → 500 `DIAGNOSIS_COMPUTE_FAILED`、
    `details.posted=true`，数据保留，恢复后重查可见本笔；
  - **快照异常·未入账**：提交前快照采集注入故障 → 500
    `DIAGNOSIS_SNAPSHOT_FAILED`、`details.posted=false`，记录数与版本号不变；
  - **换批快照**：reset 回包内的部件、上限、记录全部来自新批次，无旧 L/S 残留。
- 用真实 uvicorn 启动服务并运行 `scripts/demo.sh`：10 步全部符合预期，
  矛盾返回 409 且 `conflicting_record_ids=[2,3,5,6]`，撤回后判定恢复，
  最终推荐 `L3+S1` 及双结果确认清单与手工推演一致；并额外核对
  `state_version` 随每笔入账 +1、上报/撤退回包诊断与本笔时点一致、
  SQLite 中 active/withdrawn/rejected 分布与 `state_meta` 版本正确、
  绑定挂载目录生成 `inspection.db`（含 `-wal/-shm`）。
- `pyflakes app tests scripts` 无告警；所有 Python 文件 `py_compile` 通过；
  `bash -n scripts/demo.sh` 通过；`docker-compose.yml` 经 YAML 解析与结构核对。
- OpenAPI 3.1 中 `/api/tests`、`/api/registry`、`/api/records/{id}/withdraw`
  的请求体示例与 500 异常响应、`DiagnosisOut.state_version` 字段均已确认
  出现在 `/openapi.json` 与 Swagger UI。

## 8. 已知边界与待补

- 本环境**没有 Docker/Compose 运行时**（无 `docker`、`podman`、
  `/var/run/docker.sock`，且无 root/sudo），因此**未实际执行
  `docker compose build/up`**；Dockerfile/Compose 已按标准写法交付并做了
  静态校验，依赖版本与本地通过测试的环境一致（Python 3.11 +
  fastapi 0.165.2 + uvicorn 0.55.0，本地已用同版本 venv 实测）。
  在有 Docker 的机器上 `docker compose up --build` 即可验证。
- 服务为单进程、SQLite 单文件，面向单个布展工位/复检台的低频录入场景；
  写操作仍由进程内锁串行化“校验+入账”短事务，但诊断/推荐计算已移到锁外，
  计算不再阻塞其它写入。若将来多工位高并发或多实例部署，需要换用
  Postgres 等并把数据库路径/连接池外部化（快照思路可平移为
  `SERIALIZABLE`/快照隔离事务）。
- 故障上限被当作**硬约束**参与推理（题目设定的件数上限）；若现场希望把
  上限仅当作先验而非绝对约束，需要增加置信度/概率推理，当前未做。
- 未加认证/多用户与操作审计外发；撤回与退回留痕在同一 SQLite 中，
  如需权限与审计日志可后续补。
- 首页看板是轻量状态展示（已显示 `state_version`）；完整操作界面以
  `/docs`（Swagger）为准，未额外开发独立前端。
