# Access · 统一接入

[动作清单](contract.py)定义 HTTP、命令行和 MCP 的操作名与权限。[AccessService](service.py)在调用 Runtime 前检查身份权限和任务范围。任务受理、履约、验收和存储由 [Runtime](../runtime/README.md) 负责。独立 API 不导入看板或体检台。

## 启动与配置

安装项目后，选择一个服务入口运行。两个入口默认监听 127.0.0.1 的 8765 端口。

- 独立服务使用 `beeos-api` 或 `python -m access.http`。
- 同时提供看板与体检台时，先构建前端，再运行 `python -m kanban.web`。页面使用同一套 API，另有授权后的看板和体检台视图。
- 命令行 `beeos` 和可选的 `beeos-mcp` 通过 HTTP 访问服务。客户端只配置 `BEEOS_API_URL` 和 `BEEOS_ACCESS_TOKEN`。远程服务需使用 HTTPS，令牌通过 Authorization 请求头发送。

## 浏览器登录与组织权限

首次升级请先备份、应用 003 和 004 迁移，按[开通指南](../docs/account-provision.md)创建账号。历史任务需逐条核实 ID、业务编号和盒子清单。未归属任务不向普通企业开放。

| 角色 | 权限 |
|---|---|
| 平台管理员 | 跨企业查看与操作、体检台、管理组织与用户、分配盒子 |
| 企业管理员 | 企业内授权盒子的任务、执行与验收、管理本企业业务员 |
| 业务员 | 企业内授权盒子的任务、提交、推进和执行。可另授予人工验收 |
| 机器身份 | 由 API 密钥限定盒子和动作，只能查询自己的任务，不可管理账号、体检或人工验收 |

登录使用账号和密码。服务端仅保存带盐的 scrypt 密码摘要和会话摘要，连续 5 次失败锁定 15 分钟。浏览器通过 HttpOnly Cookie 保持 8 小时会话，正式环境需要 HTTPS。首次使用初始密码须先改密。退出登录撤销当前会话，密码变化或停用会撤销相应的全部会话。

- POST /api/v1/session/login 接受 username、password。GET /api/v1/session 返回当前身份与 csrf_token。两者均不返回会话凭证本身。
- 已登录的浏览器写操作需带 X-CSRF-Token 请求头，并使用 application/json。POST /api/v1/session/password 接受 current_password 和 new_password。POST /api/v1/session/logout 接受空对象。
- GET 或 POST /api/v1/users 用于查询或新建用户。POST /api/v1/users/{user_id} 可改变启用状态、授予验收或重置密码。企业管理员只管理本企业业务员。
- GET 或 POST /api/v1/organizations 用于查询或新增企业。POST /api/v1/organizations/{organization_id} 管理名称、启用状态和盒子范围。只能由平台管理员操作。
- 生产配置 `BEEOS_PUBLIC_ORIGIN`，使用空格分隔的 HTTPS 站点地址。代理应传递原始 Host、Origin、Cookie、X-CSRF-Token 与 X-Forwarded-Proto。盒子专用的外部凭证只允许所属企业使用。通过 `BEEOS_BOX_ORGANIZATIONS` 设置从盒子 ID 到企业 ID 的 JSON 映射。平台管理员提交新任务时默认归入其所属企业。
- 机器密钥通过服务端命令签发与撤销。为部署检查保留 `BEEOS_ACCESS_PRINCIPALS` 兼容配置，建议只配置 source 为 system、permissions 为 ["discover"]、boxes 为 ["*"] 的自检主体，token_sha256 保存服务令牌摘要，客户端使用 `BEEOS_ACCESS_TOKEN`。旧环境凭证没有企业账号管理权限，升级时请移除旧人员令牌。
- 缺少凭证时接口默认拒绝访问。单机开发可显式设置 `BEEOS_TRUSTED_LOCAL=1`，仅适用于未配置凭证的隔离开发环境，授予完整本机权限。HTTP 需环回监听、环回访问和本机 Host。生产、反向代理和共享主机禁止开启。生产应在可信 HTTPS 代理后运行，保留 Authorization 和 Idempotency-Key 请求头。
- 数据库与对象存储只配置在服务端。已有环境升级前备份数据库，调用 `Database.from_env().apply_migrations()` 应用增量迁移。发布脚本会检查令牌、备份并迁移。详见[持久化说明](../docs/runtime-persistence-model.md)。

## API v1

下表展示完整路径。路径中的 id 对应操作针对的盒子、任务、履约单或任务子项。旧版通用路径沿用 `/api` 前缀，鉴权和范围检查相同。可读旧版提交响应保留原有详情结构。

| 操作 | 方法和路径 | 权限 |
|---|---|---|
| list_boxes | GET /api/v1/boxes | discover |
| list_assets | GET /api/v1/assets | read |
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
| get_order_package | GET /api/v1/orders/{id}/package | read，限工程本人 |
| execute_order | POST /api/v1/orders/{id}/execute | execute |
| submit_decision | POST /api/v1/orders/{id}/decision | decide |
| confirm_order_version | POST /api/v1/orders/{id}/confirm-version | confirm_version |
| open_refill_order | POST /api/v1/items/{id}/refill | refill |

[系统交付](../delivery/README.md)预检会校验计划中的所有盒子、工具配置和已有工程。巡检成功后，提交人可用巡检单编号查询源码包文件名、大小和 SHA-256，HTTP 追加 `?download=1` 下载 ZIP。

预检不执行任务。提交默认同步执行，只有 submit 权限时必须传 `execute=false`。所有 POST 请求使用 JSON 对象，体积上限 32 MiB。产物列表支持 `accepted_only=1`，默认最多返回 20 条，单次上限 200 条。查询、报告、产物、资产、指标和页面使用同一任务范围。资产接口首期从验收通过的履约结果生成只读投影，支持 `type`、`task_id`、`task_item_id`、`box_id`、`order_id` 和 `status` 筛选；没有稳定资产引用的历史产物会返回 `asset_ref: null`。

响应头 `X-Request-ID` 可关联服务端的结构化审计日志。日志记录组织、主体、操作、请求编号、状态码和适用的目标编号，不记录请求体和令牌。错误响应包含 code、error、request_id。400 表示请求或投料无效，401 表示未认证，403 表示操作未授权，404 表示资源不可见或不存在，409 表示状态或幂等冲突，503 表示服务暂不可用。客户端超时后按原键核对任务，避免换号后产生重复写入。

[Agent 接入与履约示例](../docs/agent-integration.md)
