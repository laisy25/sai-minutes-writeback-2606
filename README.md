# 会员空间平台 · 拜访纪要一键写回 CRM（执行 / 幂等 / 24 小时撤销）

本单（S5-SAI-030）实现纪要预览到 CRM 的写回链路：

```
POST /api/sai/visits/{visit_id}/minutes/{task_id}/writeback          执行写回
POST /api/sai/visits/{visit_id}/minutes/{task_id}/writeback/retry    失败项单独重试
POST /api/sai/visits/{visit_id}/minutes/{task_id}/writeback/undo     24 小时内撤销
GET  /api/sai/visits/{visit_id}/minutes/{task_id}/writeback/logs     逐项日志（审计用）
POST /api/sai/previews/{preview_id}/confirm                          复核队列审批（L1 本人确认）
```

CRM 侧是一组可独立启动、可注入单项失败的接口桩：`/api/crm/visits`、`/api/crm/requirements/{id}`、
`/api/crm/tasks`、`/api/crm/contacts/{id}` 与批量入口 `/api/crm/batch`。

## 跑起来

```bash
python -m pip install -r requirements.txt

# 数据库：默认 SQLite 便于本机演示；生产用 PostgreSQL 16
export SAI_DATABASE_URL=postgresql+psycopg://postgres@127.0.0.1:5432/sai
python -m alembic upgrade head          # 建 11 张表
uvicorn app.main:app --port 8080
```

SQLite 演示（不需要 PG）：

```bash
export SAI_DATABASE_URL=sqlite:///$PWD/var/sai.db
python scripts/seed_demo.py --out var/seed.json     # 造一套虚构数据
uvicorn app.main:app --port 8123 &
python scripts/smoke_live.py --base-url http://127.0.0.1:8123 --seed var/seed.json
```

## 测试

```bash
python -m pytest                 # 38 passed，退出码 0
```

- 行为用例跑在 SQLite 上（每个用例一套干净库）；
- `tests/test_migration.py` 在真实 PostgreSQL 上跑 `alembic upgrade head` / `downgrade base`，
  并验证 `preview_id` 唯一索引确实存在、重复插入被数据库挡下。
  没有 `SAI_TEST_PG_DSN` 时这三个用例自动跳过：
  `export SAI_TEST_PG_DSN=postgresql+psycopg://postgres@127.0.0.1:5432/sai`。

`python scripts/record_tests.py` 会把完整输出（含退出码与 PostgreSQL DSN 是否设置）
写进 `evidence/tests.txt`，本机最近一次是 `38 passed, 8 warnings`、退出码 0。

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
python scripts/oracle_loop.py                        # 12 组，退出码 0
python scripts/oracle_loop.py --cases 24 --seed 20261206   # 24/24 matched
```

最近一次：`24/24 cases matched the oracle (seed=20261206)` 与
`16/16 cases matched the oracle (seed=7)`，两次退出码 0（`evidence/oracle_loop.txt`）。

证据在 `evidence/`：

| 文件 | 内容 |
| --- | --- |
| `tests.txt` | `python -m pytest` 完整输出（38 passed，含退出码） |
| `scenario.json` | 四条验收的请求/响应对照、CRM 桩收单记录、逐项日志 |
| `oracle_loop.txt` | 24+16 组随机输入的标准答案复算结果 |
| `live_smoke.txt` | 真起 uvicorn 后的 HTTP 冒烟（幂等、409 闸门） |
| `migration.log` | PostgreSQL 16 上 upgrade/downgrade 输出与迁移后索引 |
| `environment.txt` | Python/依赖/PostgreSQL 主版本 |

## 数据表

| 表 | 作用 |
| --- | --- |
| `sai_visits` / `sai_minutes_tasks` | 拜访与纪要任务（任务状态：previewed → written_back / partially_written → undone） |
| `sai_minutes_previews` | 写回预览快照，`items` 是带 `item_key` 的条目数组 |
| `sai_review_approvals` | 复核队列审批记录（L1 本人确认 / L2 主管），`(preview_id, level)` 唯一 |
| `sai_writeback_runs` | 一次执行，`preview_id` 唯一索引 —— 幂等的落点 |
| `sai_writeback_logs` | 逐项日志：`before` / `after` / `status` / `attempt` / `undo_outcome` |
| `crm_visits` / `crm_requirements` / `crm_tasks` / `crm_contacts` | CRM 核心对象桩，带 `version` + `updated_by` |
| `crm_request_logs` | 桩侧收单记录（批量/逐项、条数、成功失败数） |

业务表统一带 `id`(UUID) / `org_id` / `site_id` / `created_at` / `created_by` / `updated_at` / `deleted_at`；
金额一律以「分」存整数。

## 四个关键设计

**一、幂等落在数据库，不落在内存。** `sai_writeback_runs.preview_id` 是唯一索引：首次提交插入执行记录，
重复提交先查记录直接回放 `response`（响应头 `X-Idempotent-Replay: true`）；并发下两个请求同时插入，
唯一索引把后者挡住，捕获 `IntegrityError` 后按重放返回。待办另有 `crm_tasks.dedupe_key`（`sai:{preview_id}:{item_key}`）唯一，
即使批量接口重发也只会有一条待办。

**二、部分失败不回滚。** 每一项写完立刻落一条日志并 commit，再发下一次 CRM 调用。批量入口在 CRM 侧逐项开
SAVEPOINT：第 3 项失败只回滚第 3 项，前 2 项已经落库。整体状态置 `partially_written`，响应带
`failed: [{item_key, code, message}]`，失败项可单独重试（`attempt` 递增，历史日志保留）。

**三、撤销照日志反向执行。** 新建对象（拜访、待办）软删除；更新对象（需求、联系人角色）恢复 `before` 快照。
update 前先比 `after.version` 与当前 `version`：不一致说明写回之后有人改过，跳过该项并在响应 `skipped` 里点名，
不覆盖别人的改动。窗口 24 小时由 `completed_at + SAI_UNDO_WINDOW_HOURS` 判定，超出返回 409 `UNDO_WINDOW_EXPIRED`。

**四、复核闸门在写回之前。** `ensure_approved()` 只读审批表：L1 要求 `(preview_id, L1)` 记录为 approved
且审批人就是预览发起人；不满足返回 409 `REVIEW_REQUIRED`，一次 CRM 请求都不会发出去。
L2 需要主管审批，本单只判断不实现 UI。

## 环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `SAI_DATABASE_URL` | `sqlite:///./var/sai.db` | 数据库连接串（PostgreSQL 用 `postgresql+psycopg://`） |
| `SAI_CRM_BASE_URL` | 空 | 设了就走真 HTTP 调 CRM；空则走进程内桩（同一份实现） |
| `SAI_CRM_BATCH_ENABLED` | `1` | CRM 是否有批量事务接口；置 `0` 走逐项提交 |
| `SAI_CRM_TIMEOUT_SECONDS` | `10` | CRM 调用超时 |
| `SAI_UNDO_WINDOW_HOURS` | `24` | 撤销窗口 |
| `SAI_REVIEW_LEVEL` | `L1` | 复核层级 |

密钥与配置只从环境变量读，代码里不落任何默认凭证。

## 对接点

| 依赖 | 状态 | 对接方式 |
| --- | --- | --- |
| S2-CRM 核心对象 | 接口桩 | `app/api/crm.py` 的服务端契约与真实 CRM 一致；换真实 CRM 只需设 `SAI_CRM_BASE_URL`，并确认 `OP_PATHS` 里的路径 |
| S5-GW 复核队列 | 表桩 | `sai_review_approvals` 由复核队列写入；本单提供 `POST /api/sai/previews/{id}/confirm` 作为 L1 确认入口，接真网关时替换该路由即可 |
| 纪要抽取 | 上游 | 预览条目由 `sai_minutes_previews.items` 提供，本单只消费，不产出 |
| 前端工作台 | React + TDesign | 调 confirm → writeback；失败项展示 `failed[]` 并提供重试入口；撤销按钮在 `undo_deadline` 之后置灰 |

## 边界

- 不实现纪要抽取、复核审批 UI、CRM 读模型同步、微信通知；
- 撤销后同一 `preview_id` 不能再次写回（需重新生成预览），`guard_writeback_allowed()` 留了这个判断；
- 批量接口的「事务」是按项 SAVEPOINT，不是整组一个长事务 —— 这正是本单要求的部分成功语义。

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
tests/                38 条用例，四个 AC 各成一组
scripts/              seed_demo / smoke_live / collect_evidence / record_tests / oracle_loop
```
