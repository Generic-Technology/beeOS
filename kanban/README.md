# Kanban 履约控制台

控制台用于提交任务、跟踪履约单和处理待判定事项。[体检台](../workshop/README.md)用于检查 BeeBox 声明、作业路线和指标。两个页面共用 [Access](../access/README.md) 的身份、权限和可见范围。

## 模块

| 文件 | 职责 |
|---|---|
| [web.py](web.py) | 托管静态文件，提供两个页面视图，通用 HTTP 请求交给 Access |
| [read_model.py](read_model.py) | 把当前用户可见的任务、履约单、盒子和指标整理为看板数据 |
| [cli.py](cli.py) | 在终端渲染同一份只读看板 |
| [frontend/src/api.ts](../frontend/src/api.ts) | 控制台和体检台共用的 HTTP 客户端 |
| [frontend/src/main.tsx](../frontend/src/main.tsx) | 控制台页面、任务定位和履约单选择 |
| [frontend/src/Workshop.tsx](../frontend/src/Workshop.tsx) | 只读体检台 |

[启动模块](../bootstrap.py)按照[启用清单](../boxes/enabled.py)加载业务包。Runtime 维护注册表、盒子目录、执行和度量。看板只显示当前身份可见且已注册的盒子。取消注册后，已有履约数据仍保留在 PostgreSQL 中。

## 四区控制台

在仓库根目录激活 Python 开发环境，使用 Node.js 22.12+，将 `BEEOS_DATABASE_URL` 指向已迁移的 PostgreSQL 库。按 [Access 配置](../access/README.md) 设置 `BEEOS_ACCESS_PRINCIPALS`。

```bash
npm --prefix frontend ci
npm --prefix frontend run build
python -m kanban.web
```

打开[履约控制台](http://127.0.0.1:8765/)或[体检台](http://127.0.0.1:8765/workshop)。服务返回 HTTP 401 时，页面会要求输入访问令牌。令牌仅保存在当前页面内存中，通过同源 API 的 Bearer 请求头发送。点击页头的“清除令牌”可以退出。重新加载或切换页面后需要再次输入。

仅在本机开发环境中，未配置访问凭证时，可用 `BEEOS_TRUSTED_LOCAL=1 python -m kanban.web` 允许直接访问环回地址。线上部署使用认证。看板需要 `discover` 和 `read` 权限，体检台额外需要 `inspect`。

### 使用与分享

- **任务管理**可按名称、业务编号或任务 ID 搜索，按履约中、等待处理、已完成、已失败和已取消筛选。选择任务会生成 `?task_id=<UUID>` 链接。
- **任务履约**展示相关盒子与历史资产。旧链接中的 `task` 和 `kind` 按业务编号和类型定位。若出现多条匹配且无法通过履约单确定任务，页面会列出候选任务供选择。
- **履约评测**展示服务端返回的判据汇总、步骤与异常。`?order=<order_id>` 可定位到一次履约。旧链接的 `run` 参数自动升级为 `order`。
- **Agent Access** 展示最近履约记录的来源，点击可定位到对应履约单。

控制台每 15 秒刷新一次，也可以手动刷新。体检台在打开页面和手动刷新时读取数据。

### 提交与处理

控制台根据 `GET /api/data` 返回的 `allowed_actions` 显示提交入口。只有提交权限时，请求包含 `execute: false`，履约单等待后续执行。同时具备执行权限时，提交后即请求执行。业务来源和操作人由 Access 确定。

1. 提交表单调用 `POST /api/v1/tasks`。同一表单内，内容未变时重试会复用 `Idempotency-Key` 和业务编号。更改投料或重新打开表单后提交会生成新标识。
2. 控制台读取响应的 `task_id` 和 `orders[0].order_id`，刷新看板并调用 `GET /api/v1/orders/{order_id}/report`。
3. 报告中的 `waiting_reason` 区分人工判定与版本确认。`allowed_actions` 决定当前可用的执行、放行、拒绝或版本确认按钮。评测通过率使用 `acceptance_summary` 的通过数与适用数。

### HTTP 接口

| 入口 | 用途 |
|---|---|
| `GET /api/data` | 看板视图，支持 `box`、`task_id` 以及旧版 `task` 和 `kind` 参数 |
| `GET /api/workshop` | 体检视图，包含盒子声明、体检结果、指标与作业路线 |
| `GET /api/v1/boxes/{box_id}` | 查询盒子定义及产物预览方式 |
| `GET /api/v1/boxes/{box_id}/artifacts` | 查看盒子历史产物 |
| `POST /api/v1/orders/{order_id}/execute` | 执行履约单 |
| `POST /api/v1/orders/{order_id}/decision` | 提交人工判定与意见 |
| `POST /api/v1/orders/{order_id}/confirm-version` | 确认履约版本，可附说明 |

完整动作与权限见 [Access 接口定义](../access/contract.py)。任务、子项、履约单及过程和结果记录由 Runtime 持久化。大体积产物使用 `BEEOS_ARTIFACT_DIR` 指定的内容寻址存储。

## CLI 入口

配置同一数据库和访问凭证后，用 `BEEOS_ACCESS_TOKEN` 提供调用方令牌。

```bash
python -m kanban.cli
python -m kanban.cli --box project_archive_box
```

## 前端开发与验证

Vite 将两个页面构建到 `kanban/dist/`。缺少构建产物时，页面返回 HTTP 503，JSON API 仍可单独使用。制作包含前端的 wheel 前需要先构建前端。

另开终端运行 `npm --prefix frontend run dev` 可用 Vite 开发服务器。默认将 API 请求代理到本机 8765 端口。可用 `BEEOS_BACKEND` 指定受信任的后端，开发代理会转发访问令牌。

Playwright 会在本机 18765 端口启动测试服务。使用 `BEEOS_TEST_DATABASE_URL` 指向独立、已迁移的测试库。测试服务不沿用日常的 `BEEOS_DATABASE_URL`。未配置测试库时，依赖真实数据库的体检台测试会跳过。

```bash
npm --prefix frontend run build
BEEOS_TEST_BROWSER=chrome npm --prefix frontend test
```

若使用 Playwright 自带的 Chromium，在 `frontend` 目录运行 `npx playwright install chromium`，然后运行 `npm test`。
