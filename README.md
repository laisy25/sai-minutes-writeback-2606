# 会员空间平台 · 拜访纪要一键写回 CRM（执行 / 幂等 / 24 小时撤销）

本单（S5-SAI-030）实现纪要预览到 CRM 的写回链路。数据库统一 **PostgreSQL 16**，
后端 Python 3.11+ / FastAPI / SQLAlchemy 2 / Alembic；CRM 侧是一组可独立启动、
可注入单项失败的接口桩（S2-CRM 的替身），复核队列用同库表桩住（S5-GW 的替身）。

```
POST /api/sai/visits/{visit_id}/minutes/{task_id}/writeback          执行写回
POST /api/sai/visits/{visit_id}/minutes/{task_id}/writeback/retry    失败项单独重试
POST /api/sai/visits/{visit_id}/minutes/{task_id}/writeback/undo     24 小时内撤销
GET  /api/sai/visits/{visit_id}/minutes/{task_id}/writeback/logs     逐项日志（审计用）
POST /api/sai/previews/{preview_id}/confirm                          复核队列审批（L1 本人确认）
```

## 验收对照

| # | 验收 | 实现 | 用例 |
| --- | --- | --- | --- |
| 1 | 同一 `preview_id` 提交 2 次，CRM 桩只收到 1 组请求，待办不重复 | `sai_writeback_runs.preview_id` 唯一索引 + 回放首次 `response`；执行段加 advisory lock 挡并发；`crm_tasks.dedupe_key` 唯一 | `tests/test_writeback_idempotency.py` |
| 2 | 第 3 项失败 → `partially_written`，前 2 项成功且有日志，失败项单独重试后成功 | 逐项 commit 后再发下一项；批量入口逐项 SAVEPOINT；`/retry` 只重发失败项 | `tests/test_partial_failure_retry.py` |
| 3 | 24 小时内撤销恢复旧值、新建待办软删除；超过 24 小时 409 | 照 `sai_writeback_logs` 反向执行；窗口 = `completed_at + 24h` | `tests/test_undo.py` |
| 4 | 未完成复核确认直接写回 → 409 `REVIEW_REQUIRED` | `ensure_approved()` 在任何 CRM 调用之前读审批表 | `tests/test_review_gate.py` |

## 跑起来

数据库只有一种：PostgreSQL 16。下面用 Docker 起一个（也可以用客户自己的 16 实例）：

```bash
docker compose up -d                 # postgres:16，端口 5432
export SAI_DATABASE_URL=postgresql+psycopg://postgres:postgres@127.0.0.1:5432/sai

python -m pip install -r requirements.txt
python -m alembic upgrade head       # 建 11 张表（生产也走这条）
uvicorn app.main:app --port 8080
```

信任认证的本地实例可以省掉口令：`postgresql+psycopg://postgres@127.0.0.1:5432/sai`。

演示数据（虚构企业，不含任何真实信息）：

```bash
python scripts/seed_demo.py --out var/seed.json            # 一组（demo 用）
python scripts/seed_demo.py --count 3 --out var/seed.json  # 三组（冒烟用：AC1 / AC2 / AC3 各一组）
uvicorn app.main:app --port 8123 &
python scripts/smoke_live.py --base-url http://127.0.0.1:8123 --seed var/seed.json
```

## 测试

行为用例和迁移用例都跑在真实 PostgreSQL 16 上，**不用 SQLite**。两个库要分开：
迁移用例会 `downgrade base`，行为用例每个用例 `drop_all/create_all`。

```bash
# 一次性建好两个库（库名随意，下面按这个名字写）
psql -h 127.0.0.1 -U postgres -c "create database sai_behave"
psql -h 127.0.0.1 -U postgres -c "create database sai_migrate"

export SAI_TEST_DATABASE_URL=postgresql+psycopg://postgres@127.0.0.1:5432/sai_behave
export SAI_TEST_PG_DSN=postgresql+psycopg://postgres@127.0.0.1:5432/sai_migrate
python -m pytest                 # 45 passed，退出码 0
```

- 45 条用例：四条验收各成一组，另有 CRM 桩契约、崩溃续写、并发抢跑、取消勾选、
  撤销后禁止重放、迁移往返、审计列/JSONB/PostgreSQL 16 版本核对；
- 用例顺序由 `pytest-randomly` 打乱，所以「全绿」不是依赖固定执行顺序；
- 环境变量缺失时直接报错，不会静默跳过（跳过会让「真跑过 PG」变成空话）。

`python scripts/record_tests.py` 把完整输出、两个库的 `server_version`、退出码写进
`evidence/tests.txt`。本机最近一次（本轮复跑，PostgreSQL 16.2）：`45 passed, 2 warnings`，
退出码 0，两个库都是 `PostgreSQL 16.2`（同一主版本，补丁号与本单行为无关）。

### 持续集成

仓库**没有配置 CI**（没有 `.github/workflows`、也没有接任何 SaaS CI）：所有测试与证据
都是本机临时 PostgreSQL 16 实例上跑出来的，结果在 `evidence/` 里，谁都能按上面两条命令复跑。
CI 需要一套托管 runner + PG service，属于集成阶段的决定，本单没有擅自加一个从未跑绿的流水线。

## 错误码

| 场景 | HTTP | code |
| --- | --- | --- |
| 未完成复核确认 | 409 | `REVIEW_REQUIRED` |
| 同一预览并发写回中 | 409 | `WRITEBACK_IN_PROGRESS` |
| 已撤销的预览再次写回 | 409 | `PREVIEW_ALREADY_UNDONE` |
| 撤销超过 24 小时窗口 | 409 | `UNDO_WINDOW_EXPIRED` |
| 重复撤销 | 409 | `ALREADY_UNDONE` |
| 没有可撤销的写回 / 没有失败项可重试 | 409 | `NOTHING_TO_UNDO` / `NOTHING_TO_RETRY` |
| 条目不在预览里 / 重试非失败项 | 422 | `VALIDATION_FAILED` |
| 预览或任务不存在 | 404 | `NOT_FOUND` |
| CRM 不可达 | 502 | `CRM_UNAVAILABLE` |

## 证据

| 文件 | 内容 |
| --- | --- |
| `tests.txt` | `python -m pytest` 完整输出（45 passed，含 PostgreSQL 16.2 版本与退出码） |
| `scenario.json` | 四条验收的请求/响应对照、CRM 桩收单记录、逐项日志 |
| `migration.log` | PostgreSQL 16 上 `alembic upgrade head` / `downgrade base` 输出与迁移后索引 |
| `oracle_loop.txt` | 24+16 组随机输入的标准答案复算结果 |
| `live_smoke.txt` | 真起 uvicorn 后的 HTTP 冒烟：AC4 闸门、AC1 幂等、AC2 部分写回 + 单条重试、AC3 撤销与撤销后禁写（超窗口 409 走不到，由用例覆盖） |
| `environment.txt` | Python/依赖/PostgreSQL 主版本 |
| `summary.txt` | 人读版结论摘要 |

## 验证：任意输入 → 标准答案可复算

固定用例只能证明「这五个条目」对。为了证明换成任意预览也对，`scripts/oracle_loop.py`
按输入规格生成随机场景，然后**先用输入与写回前快照独立算出标准答案**，再去核对实现：

| 随机维度 | 取值 |
| --- | --- |
| 条目 | 1–6 条，建拜访 / 建待办可重复，同一对象最多更新一次 |
| 取消勾选 | 0–2 条（按 item_key） |
| 故障注入 | 0–2 条，随机落在会写回的条目上 |
| CRM 批量能力 | `SAI_CRM_BATCH_ENABLED` 1 / 0 各半 |

标准答案覆盖：响应里的 `status` / `written` / `failed` / `excluded` / `counts`；
CRM 收单组数与每组的 `item_keys`（批量 1 组，逐项则每条 1 组）；
CRM 库内实际状态（需求三字段与 version、联系人 role、待办标题与拜访条数）；
同一 `preview_id` 二次提交不新增请求且响应一致；失败项重试只发失败项；
撤销后 update 字段回到写回前快照、新建对象软删除、且不再打 CRM。

```bash
export SAI_ORACLE_DATABASE_URL=postgresql+psycopg://postgres@127.0.0.1:5432/sai_oracle
python scripts/oracle_loop.py                        # 12 组，退出码 0
python scripts/oracle_loop.py --cases 24 --seed 20261206   # 24/24 matched
```

最近一次：`24/24 cases matched the oracle (seed=20261206)` 与
`16/16 cases matched the oracle (seed=7)`，两次退出码 0（`evidence/oracle_loop.txt`）。

## 数据表

| 表 | 作用 |
| --- | --- |
| `sai_visits` / `sai_minutes_tasks` | 拜访与纪要任务（任务状态：previewed → written_back / partially_written → undone） |
| `sai_minutes_previews` | 写回预览快照，`items` 是 JSONB 的条目数组，带 `item_key` |
| `sai_review_approvals` | 复核队列审批记录（L1 本人确认 / L2 主管），`(preview_id, level)` 唯一 |
| `sai_writeback_runs` | 一次执行，`preview_id` 唯一索引 —— 幂等的落点 |
| `sai_writeback_logs` | 逐项日志：`before` / `after` / `status` / `attempt` / `undo_outcome` |
| `crm_visits` / `crm_requirements` / `crm_tasks` / `crm_contacts` | CRM 核心对象桩，带 `version` + `updated_by` |
| `crm_request_logs` | 桩侧收单记录（批量/逐项、条数、成功失败数） |

业务表统一带 `id`(UUID) / `org_id` / `site_id` / `created_at` / `created_by` / `updated_at` / `deleted_at`；
金额一律以「分」存整数。这两条由 `tests/test_pg_stack.py` 直接查 `information_schema` 钉住。

## 四个关键设计

**一、幂等落在数据库，不落在内存。** `sai_writeback_runs.preview_id` 是唯一索引：首次提交插入执行记录，
重复提交先查记录直接回放 `response`（响应头 `X-Idempotent-Replay: true`）；已经完成则按重放返回。
并发重复提交由执行段上的一把 PostgreSQL advisory lock 挡住：先到的请求持锁跑完，后到的直接
409 `WRITEBACK_IN_PROGRESS` —— 只靠唯一索引不够，因为「先到者已提交执行记录、正卡在 CRM 调用里」
这段时间里，后到者会把它当成崩溃续写，把同一组条目再写一遍。锁挂在独立连接上，进程崩溃即释放，
所以断点续写（进程挂了以后重进同一 `preview_id`）仍然拿得到锁。
待办另有 `crm_tasks.dedupe_key`（`sai:{preview_id}:{item_key}`）唯一，即使批量接口重发也只会有一条待办。

**二、部分失败不回滚。** 每一项写完立刻落一条日志并 commit，再发下一次 CRM 调用。批量入口在 CRM 侧逐项开
SAVEPOINT：第 3 项失败只回滚第 3 项，前 2 项已经落库。整体状态置 `partially_written`，响应带
`failed: [{item_key, code, message}]`，失败项可单独重试（`attempt` 递增，历史日志保留）。

**三、撤销照日志反向执行。** 新建对象（拜访、待办）软删除；更新对象（需求、联系人角色）恢复 `before` 快照。
update 前先比 `after.version` 与当前 `version`：不一致说明写回之后有人改过，跳过该项并在响应 `skipped` 里点名，
不覆盖别人的改动。窗口 24 小时由 `completed_at + SAI_UNDO_WINDOW_HOURS` 判定，超出返回 409 `UNDO_WINDOW_EXPIRED`。
撤销是终态：同一 `preview_id` 之后再提交写回会被 `guard_writeback_allowed()` 挡成 409 `PREVIEW_ALREADY_UNDONE`，
而不是回放一份已经失效的结果（撤销已把新建对象软删、把字段退回旧值）。

**四、复核闸门在写回之前。** `ensure_approved()` 只读审批表：L1 要求 `(preview_id, L1)` 记录为 approved
且审批人就是预览发起人；不满足返回 409 `REVIEW_REQUIRED`，一次 CRM 请求都不会发出去。
L2 需要主管审批，本单只判断不实现 UI。

## 环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `SAI_DATABASE_URL` | 无（必填） | PostgreSQL 16 连接串，如 `postgresql+psycopg://postgres@127.0.0.1:5432/sai` |
| `SAI_CRM_BASE_URL` | 空 | 设了就走真 HTTP 调 CRM；空则走进程内桩（同一份实现） |
| `SAI_CRM_BATCH_ENABLED` | `1` | CRM 是否有批量事务接口；置 `0` 走逐项提交 |
| `SAI_CRM_TIMEOUT_SECONDS` | `10` | CRM 调用超时 |
| `SAI_UNDO_WINDOW_HOURS` | `24` | 撤销窗口 |
| `SAI_REVIEW_LEVEL` | `L1` | 复核层级 |
| `SAI_TEST_DATABASE_URL` / `SAI_TEST_PG_DSN` | 无（跑测试必填） | 行为库 / 迁移库，两个不同的 PostgreSQL 16 库 |
| `SAI_ORACLE_DATABASE_URL` | 回落 `SAI_DATABASE_URL` | oracle 循环用的库（脚本会 drop/create，别指向有数据的库） |

密钥与配置只从环境变量读，代码里不落任何默认口令；数据库地址也没有写死，缺变量就启动失败。

## 对接点

| 依赖 | 状态 | 对接方式 |
| --- | --- | --- |
| S2-CRM 核心对象 | 接口桩 | `app/api/crm.py` 的服务端契约与真实 CRM 一致；换真实 CRM 只需设 `SAI_CRM_BASE_URL`，并确认 `OP_PATHS` 里的路径 |
| S5-GW 复核队列 | 表桩 | `sai_review_approvals` 由复核队列写入；本单提供 `POST /api/sai/previews/{id}/confirm` 作为 L1 确认入口，接真网关时替换该路由即可 |
| 纪要抽取 | 上游 | 预览条目由 `sai_minutes_previews.items` 提供，本单只消费，不产出 |
| 前端工作台 | React + TDesign | 调 confirm → writeback；失败项展示 `failed[]` 并提供重试入口；撤销按钮在 `undo_deadline` 之后置灰 |

## 边界

- 不实现纪要抽取、复核审批 UI、CRM 读模型同步、微信通知；
- 撤销后同一 `preview_id` 不能再次写回（409 `PREVIEW_ALREADY_UNDONE`，需重新生成预览），
  由 `app/services/writeback.py::guard_writeback_allowed()` 在执行器入口强制；
- 批量接口的「事务」是按项 SAVEPOINT，不是整组一个长事务 —— 这正是本单要求的部分成功语义；
- 只支持 PostgreSQL 16：本单技术约定指定的数据库，未提供 SQLite/MySQL 兼容分支。

## 目录

```
app/
  api/sai.py          写回 / 重试 / 撤销 / 日志 / 确认
  api/crm.py          CRM 桩（含批量入口与故障注入）
  services/writeback.py  执行器：闸门 → 逐项写 → 逐项日志 → 汇总
  services/undo.py       撤销：软删新建、回退更新、跳过冲突
  services/crm_client.py 批量/逐项两种传输
  services/crm_stub.py   桩实现（SAVEPOINT 逐项提交 + 收单记录）
  services/review.py     ensure_approved / 确认
alembic/versions/20261206_0001_sai_writeback.py
tests/                45 条用例，四条验收各成一组
scripts/              seed_demo / smoke_live / collect_evidence / record_tests / oracle_loop
docker-compose.yml    postgres:16
```
