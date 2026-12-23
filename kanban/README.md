# kanban - 履约盒子运行面板（CLI + Web）

> 按 [beebox-design.md §4.2] 实现的运行面板（PoC 4 CLI 版 + PoC 5 Web 版）。
> 设计定位：**只读 + 运维操作**（启动/停止/切流），不编辑设计层对象。

## 与 workshop 的区别

| 面板 | 角色 | 对象 | 何时用 |
|---|---|---|---|
| **workshop** | owner / 管理员 | 声明、作业路线、体检结论 | 只读检查盒子声明时 |
| **kanban**（本包）| 运维 / 观察者 | 运行时（task run / 异常 / 指标）| 想看盒子情况时 |

## 模块

```
kanban/
  __init__.py
  cli.py        # CLI 看板（读取 PostgreSQL 五张表，需 BEEOS_DATABASE_URL）
  web.py        # HTTP 服务、JSON API 和静态文件托管
  read_model.py # 看板只读视图：五张表记录聚合成 /api/data 载荷
  dist/         # Vite 构建产物，不入库
  trigger.py    # 投料入口与盒子登记（register_box）
frontend/       # React + TypeScript 四区控制台与只读体检台，盒子目录（Topology）使用 Three.js
runtime/
  persistence/
    read_model.py  # 五张表的看板只读查询层（履约记录 / 任务总览 / 盒子产出）
```

> **可见性**。控制台只展示已注册的盒子。取消注册后，历史记录仍保存在 PostgreSQL 中。

在 `trigger.py` 中导入业务包后，调用一次 `register_box(project_archive)` 即可登记项目档案盒。
接入层读取包导出的 `BOX` 和 `COMPUTERS`，构造执行器并登记定义、路线、度量和插件上下文。
新增盒子的步骤见 [BeeBox 开发规范](../docs/beebox-design.md#362-盒子目录布局)。

## CLI 入口

```bash
# CLI 看板（读取 PostgreSQL 五张表，需要 BEEOS_DATABASE_URL）
BEEOS_DATABASE_URL=postgresql://... .venv/bin/python -m kanban.cli

# 只看项目档案盒
BEEOS_DATABASE_URL=postgresql://... .venv/bin/python -m kanban.cli --box project_archive_box
```

## 四区控制台

所有 Web 页面、样式和交互都在 `frontend/` 中维护。控制台入口为 `src/main.tsx`，
体检台入口为 `src/Workshop.tsx`。两者通过 JSON API 与 Python 服务通信。

从仓库根目录运行，使用已激活的 Python 开发环境和 Node.js 22.12+。

```bash
npm --prefix frontend ci
npm --prefix frontend run build
python -m kanban.web
```

Vite 一次构建两个入口，在 `kanban/` 下生成 `dist/`。Python 服务从中读取 `index.html`（控制台）
和 `workshop.html`（体检台）。缺少入口文件时，对应页面返回 HTTP 503 并提示构建，
JSON API 仍可单独使用。制作包含前端的 wheel 前也要先执行前端构建。

前端开发时另开终端运行 `npm --prefix frontend run dev`。在 Vite 地址下访问
`/` 或 `/workshop`，API 请求默认转到本机 8765 端口。
其他端口可设置 `BEEOS_BACKEND` 为对应服务地址。

任务管理、履约区、评测和 Agent Access 通过 URL 共享当前选择。履约单展示现有接口可读取的近期运行，
选中任务后资产限定在该任务已知的履约记录内。没有独立子项数据时保留空状态。
Agent Access 默认展开，展示运行记录中的实际调用来源，未接入在线会话管理。

浏览器测试使用独立的 18765 端口和测试记录。构建后运行 `npm --prefix frontend test`。
可在 `frontend` 下运行 `npx playwright install chromium`，或用环境变量 `BEEOS_TEST_BROWSER=chrome` 选择已安装的 Chrome。
只读接口读 PostgreSQL：浏览器测试可用 `BEEOS_DATABASE_URL`（或 `BEEOS_TEST_DATABASE_URL`）指向测试库；
未配置时体检台的实接口用例会跳过。

### 访问与操作

默认服务地址为 [履约控制台](http://localhost:8765/) 和 [体检台](http://localhost:8765/workshop)。
可用 `python -m kanban.web --port 9876` 指定端口（`--store` 已废弃，仅为兼容旧部署单元保留为空操作参数；数据源固定为 PostgreSQL 五张表）。

- 任务管理支持搜索和筛选。提交任务时，候选项来自已注册的全部盒子。
- 任务履约区以平铺布局展示 BeeBox，可选择盒子或历史资产，当前选择可通过链接分享。
- 任务履约评测提供评测结果、操作记录和异常记录。记录中缺少插件轨迹时，界面会提示未记录。
- Agent Access 可折叠，点击调用记录可以定位对应的履约单。
- 控制台每 15 秒刷新数据，也可以手动刷新。体检台在打开页面或手动刷新时读取体检结果。

### Web API

`GET /api/data`、`GET /api/runs/{run_id}`、`GET /api/boxes/{id}/artifacts` 与
`GET /api/workshop` 的读数来自 PostgreSQL 五张表（`BEEOS_DATABASE_URL`）；
未配置数据库时这些接口返回 HTTP 503。控制台提交任务走 `POST /api/tasks`
（受理后按返回的 `order_id` 回读 `GET /api/runs/{order_id}`），人工判定走
`POST /api/orders/{order_id}/decision`。旧 JSONL 路径接口 `POST /api/trigger`、
`POST /api/structure` 与 `POST /api/runs/{run_id}/decision` 已删除（POST 返回 404）。

| 端点 | 用途 |
|---|---|
| `GET /` | 履约控制台 |
| `GET /workshop` | 只读体检台，支持 `?box=<box_id>` |
| `GET /api/workshop` | 体检目录、判据、例外、指标与作业路线 |
| `GET /api/boxes/health`、`GET /api/boxes/{id}/health` | 所有盒子或单只盒子的体检结论 |
| `GET /api/data` | JSON 全量 dashboard 数据 |
| `GET /api/data?box=xxx` | JSON 单 box 数据 |
| `GET /api/boxes` | 盒子目录 + 各自 API 面 |
| `GET /api/runs/{run_id}` | 单次履约的完整记录（含产出本体，`task_run_id` 即履约单号）|
| `GET /api/boxes/{id}` | 单只盒子的定义（它是什么）|
| `GET /api/boxes/{id}/artifacts` | 单只盒子产出过的产物（形状由 result_schema 定）|
| `POST /api/tasks` | 受理并执行：单盒直投（`box_id` + `box_task` + `payload`）或 `items` 拆解 |
| `GET /api/tasks/{id}` | 任务 + 子项 + 履约单明细 |
| `POST /api/tasks/{id}/advance` | 把就绪子项开单 |
| `GET /api/orders/{order_id}` | 履约单当前状态（含过程/结果记录） |
| `POST /api/orders/{order_id}/execute` | 执行/接管该履约单 |
| `POST /api/orders/{order_id}/decision` | 对等待外部判定的履约单给出决定（`approve` / `reject`） |
| `POST /api/tasks/{id}/cancel` | 取消非终态任务 |

## 数据落盘

履约与任务数据落在 PostgreSQL 五张表（`beeos_task`、`beeos_task_item`、
`beeos_task_fulfillment_order`、`beeos_task_fulfillment_order_process_record`、
`beeos_task_fulfillment_order_result_record`），由 `runtime/service.py` 写入、
`runtime/persistence/read_model.py` 读回。连接串来自 `BEEOS_DATABASE_URL`，
超过内联阈值的内容进 `BEEOS_ARTIFACT_DIR` 指向的内容寻址对象存储。

投料入口是 `kanban/trigger.py` 的 `trigger_task_direct`（单盒直投）与
`trigger_task_plan`（`items` 拆解受理）；两者都经 `RuntimeService`
（`intake_direct` / `intake_task`）受理后执行。示例：

```python
from kanban.trigger import trigger_task_direct

trigger_task_direct(
    biz_source="human",
    biz_type="sample_batch",
    biz_id="DEMO-1",
    task_type="sample_job",
    task_name="演示任务",
    task_content="演示一次履约",
    box_id="sample_box",
    box_task="handle_sample_request",
    payload={"sample_id": "s_001", "kind": "generic"},
)
```

> 示例里的 `sample_box` 是测试夹具盒（`tests/fixtures/sample_box/`），不是产品盒子。

## 只读查询接口

| 方法 | 用途 |
|---|---|
| `RuntimeReadModel.list_run_records(box_id=, limit=, accepted_only=)` | 最近履约记录（倒序，可按盒 / 任务过滤）|
| `RuntimeReadModel.get_run_record(order_id)` | 单次履约的完整记录（含产出）|
| `RuntimeReadModel.list_artifacts(box_id, limit)` | 某只盒子的产出列表 |
| `RuntimeReadModel.list_tasks()` | 任务 + 子项 + 履约单总览 |
| `kanban.read_model.build_dashboard(read_model, box_filter=)` | 聚合成 `/api/data` 载荷 |

## 限制

- 写入统一走 `runtime/service.py`；旧的 JSONL 追加（`runtime/store.py`）已删除
- 触发是**同步执行**（设计盒 7 op 毫秒级，POST 直接返回终态）；
  真实 worker 接入后应异步化（POST 只落盘 triggered 状态）
- 没有 instance / runtime 视图（设计稿有，还没做）
- Web 看板无认证（线上部署也是裸的——这是个已知缺口，不是设计选择）|
