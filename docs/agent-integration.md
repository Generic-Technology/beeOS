# Agent 和 SaaS 接入 BeeOS

HTTP、命令行和 MCP 使用同一套[动作与权限](../access/README.md)。集成方只需服务地址和自己的令牌。数据库、对象存储及万鑫等目标系统的凭证由服务端保管。

## 发现能力并预检

设置客户端环境变量 `BEEOS_API_URL`、`BEEOS_ACCESS_TOKEN`。以下三个命令只查询或校验。第三条从标准输入接收一份 JSON 请求。

```bash
beeos list_boxes
beeos box_manifest --id project_archive_box
beeos check_intake --json -
```

先从清单读取 tasks、入口类型、必填字段、版本和产出声明。以下为项目档案盒的请求示例。请只用于预检，预检不会验证真实业务系统中的写入、图片可用性或发布结果。

```json
{
  "biz_type": "project_archive",
  "biz_id": "example-001",
  "task_type": "project_archive",
  "task_name": "项目档案预检",
  "task_content": "检查项目投料",
  "box_id": "project_archive_box",
  "box_task": "run_project_archive",
  "payload": {
    "code": "example-001",
    "name": "预检示例",
    "intro": "仅用于校验请求结构",
    "materials": "公司画册第 1 页，预检示例",
    "images": ["cases/example-001-1.jpg"],
    "slug": "example-001"
  },
  "execute": false
}
```

多子项投料用 items 数组替代顶层 box_id、box_task 和 payload。每个子项包含这三个字段及唯一的 item_key。pre_item 列出前置子项的键，handoff 将输入字段映射到已声明的前置子项。预检复用 Runtime 的校验规则，不建任务、开单、写入对象存储或调用外部业务操作。

## 正式受理与重试

确认允许写入后再调用 `submit_task`。命令行可用 `beeos submit_task --json - --idempotency-key <请求编号>`，HTTP 使用同名请求头 `Idempotency-Key`。键限定为 1 到 128 个可见 ASCII 字符。客户端应为一次业务提交生成并保留同一个键。

1. `execute=false` 仍会持久化任务、子项和首批就绪的履约单。省略该参数默认执行，需要 submit 和 execute 两项权限，项目档案盒可能写入内网并公开发布。
2. 响应中的 created 表示是否新建。保存 task_id、items 和 orders。重复请求返回已有任务，无论重试时是否指定执行都不会再次触发业务执行。需要继续一张待执行单时使用 execute_order。
3. 按组织、主体和动作划分请求键，同一业务来源、类型和业务号仍受数据库唯一约束。同一键用于不同投料或目标会返回 409。旧任务缺少可验证的归属或摘要时，使用已授权的编号查询，避免猜测匹配。
4. 调用超时后先核对原任务。外部系统已写入而本地未收到结果时，按业务号回读并人工核实，再决定如何恢复。请求去重无法保证外部系统只写一次。

## 查询与处理待办

- 用 `beeos get_task --id <task_id>` 查看任务图。advance_task 为所有前置通过的就绪子项开单。取消请求可在 body 中传 reason。失败子项可用 open_refill_order 另开履约单，原单保留。
- 用 `beeos get_order_report --id <order_id>` 取得执行状态、验收结论、判据、产出和待办。acceptance_summary 中的 passed 和 applicable 分别为通过数与适用数。业务成功需要核对验收结果，HTTP 200 仅代表接口请求成功。
- 只调用 allowed_actions 中当前允许的操作。等待 acceptance_decision 时，授权人可以提交 decision 为 approve 或 reject，并附 note。等待 version_check 时，先核对版本，再通过 confirm_order_version 确认。依据不足时保持只读。授权和状态在操作时重新检查。
- 通过 task_id 和 order_id 关联数据。同一个业务号可能对应多个任务。旧看板链接可附加业务类型，匹配多个候选时由使用者选择。

## MCP

安装 `python -m pip install '.[mcp]'` 后，让 Agent 以 stdio 启动 `beeos-mcp`。为该进程单独配置客户端地址和令牌。工具名与上表链接中的操作一致，路径编号参数为 key，请求对象为 body，提交请求还可传 idempotency_key。工具列表仅描述支持的操作，实际授权由服务端校验。

## 增加盒子

业务包按 [Core](../core/beebox.py) 的契约装配 BOX 并暴露 COMPUTERS，在 [启用清单](../boxes/enabled.py) 登记并加入打包清单。启动时 [bootstrap](../bootstrap.py) 统一构建注册表。通用路由和控制台按声明读取能力，新增标准盒子无需增加专属 API。
