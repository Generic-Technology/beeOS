# Access · 统一接入

[动作清单](contract.py)定义 HTTP、命令行和 MCP 的操作名与权限。[AccessService](service.py)在调用 Runtime 前检查身份权限和任务范围。任务受理、履约、验收和存储由 [Runtime](../runtime/README.md) 负责。独立 API 不导入看板或体检台。

## 启动与配置

安装项目后，选择一个服务入口运行。两个入口默认监听 127.0.0.1 的 8765 端口。

- 独立服务使用 `beeos-api` 或 `python -m access.http`。
- 同时提供看板与体检台时，先构建前端，再运行 `python -m kanban.web`。页面使用同一套 API，另有授权后的看板和体检台视图。
- 命令行 `beeos` 和可选的 `beeos-mcp` 通过 HTTP 访问服务。客户端只配置 `BEEOS_API_URL` 和 `BEEOS_ACCESS_TOKEN`。远程服务需使用 HTTPS，令牌通过 Authorization 请求头发送。

服务端使用单组织配置。将组织标识存入 `BEEOS_ORGANIZATION`，默认值为 `default`。将以下 JSON 数组格式的配置放入服务环境变量 `BEEOS_ACCESS_PRINCIPALS`。示例中的摘要需要替换。每个主体使用独立的随机令牌，服务端保存其 SHA-256 小写十六进制摘要。

```json
[
  {
    "subject": "archive-agent",
    "source": "agent",
    "token_sha256": "<替换为64位摘要>",
    "permissions": ["discover", "check", "read", "submit"],
    "boxes": ["project_archive_box"],
    "all_tasks": false,
    "historical": false
  }
]
```

- `source` 可取 human、agent 或 system。服务端确定业务来源、审批人、取消人和版本确认人。v1 拒绝客户端指定这些字段，旧接口忽略它们。
- 默认只允许访问本人名下且全部子项都在授权盒子范围内的任务。空盒子清单不授予任何盒子，通配清单 `["*"]` 覆盖全部。设置 `all_tasks` 会将已授权操作扩展至同组织其他人的任务。访问缺少归属的历史任务还要启用 `historical`。历史核对账号建议只授予读取和发现权限。不要把此配置用于共享数据库的多租户隔离。
- 浏览器仅在内存中保存令牌。看板需要 discover、read，体检台另需 inspect。每个 Agent 或 SaaS 接入方单独授权，避免共用操作员身份。
- 缺少凭证时接口默认拒绝访问。单机开发可显式设置 `BEEOS_TRUSTED_LOCAL=1`，仅适用于未配置凭证的隔离开发环境，授予完整本机权限。HTTP 需环回监听、环回访问和本机 Host。生产、反向代理和共享主机禁止开启。生产应在可信 HTTPS 代理后运行，保留 Authorization 和 Idempotency-Key 请求头。
- 数据库与对象存储只配置在服务端。已有环境升级前备份数据库，调用 `Database.from_env().apply_migrations()` 应用增量迁移。发布脚本会检查令牌、备份并迁移。详见[持久化说明](../docs/runtime-persistence-model.md)。

## API v1

下表展示完整路径。路径中的 id 对应操作针对的盒子、任务、履约单或任务子项。旧版通用路径沿用 `/api` 前缀，鉴权和范围检查相同。可读旧版提交响应保留原有详情结构。

| 操作 | 方法和路径 | 权限 |
|---|---|---|
| list_boxes | GET /api/v1/boxes | discover |
| box_manifest | GET /api/v1/boxes/{id} | discover |
| catalog_health | GET /api/v1/boxes/health | inspect |
| box_health | GET /api/v1/boxes/{id}/health | inspect |
| box_metrics | GET /api/v1/boxes/{id}/metrics | inspect |
| list_artifacts | GET /api/v1/boxes/{id}/artifacts | read |
| check_intake | POST /api/v1/tasks/check | check |
| submit_task | POST /api/v1/tasks | submit，默认执行还需 execute |
| get_task | GET /api/v1/tasks/{id} | read |
| advance_task | POST /api/v1/tasks/{id}/advance | advance |
| cancel_task | POST /api/v1/tasks/{id}/cancel | cancel |
| get_order | GET /api/v1/orders/{id} | read |
| get_order_report | GET /api/v1/orders/{id}/report | read |
| execute_order | POST /api/v1/orders/{id}/execute | execute |
| submit_decision | POST /api/v1/orders/{id}/decision | decide |
| confirm_order_version | POST /api/v1/orders/{id}/confirm-version | confirm_version |
| open_refill_order | POST /api/v1/items/{id}/refill | refill |

预检只验证投料。提交默认同步执行，只有 submit 权限时必须传 `execute=false`。所有 POST 请求使用 JSON 对象，体积上限 32 MiB。产物列表支持 `accepted_only=1`，默认最多返回 20 条，单次上限 200 条。查询、报告、产物、指标和页面使用同一任务范围。

响应头 `X-Request-ID` 可关联服务端的结构化审计日志。日志记录组织、主体、操作、请求编号、状态码和适用的目标编号，不记录请求体和令牌。错误响应包含 code、error、request_id。400 表示请求或投料无效，401 表示未认证，403 表示操作未授权，404 表示资源不可见或不存在，409 表示状态或幂等冲突，503 表示服务暂不可用。客户端超时后按原键核对任务，避免换号后产生重复写入。

[Agent 接入与履约示例](../docs/agent-integration.md)
