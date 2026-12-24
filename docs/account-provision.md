# 首次开通企业、归属历史任务与机器凭证

以下命令仅供具有平台维护权限的人员在服务端执行。运行前请备份数据库，确认已应用 003、004 迁移，并使用与服务一致的 `BEEOS_DATABASE_URL` 和 `BEEOS_BOX_ORGANIZATIONS`。例如，外部系统仅属于示例企业时，将绑定配置为 `{"project_archive_box":"example"}`。不要将同一套外部业务凭证分配给多家企业。

三个命令都从标准输入读取一份 JSON。成功返回 JSON，校验失败退出码为 2。由凭证管理器或受保护的管道提供密码，不要把含有密码或令牌的输入输出提交到仓库或写入构建日志。

## 初始化企业及管理账号

运行 `python -m access.provision init`。下方使用示例组织、占位密码和虚构任务，运行前需替换。没有历史记录时可省略 tasks。

```json
{
  "organization_id": "example",
  "name": "示例企业",
  "boxes": ["project_archive_box"],
  "users": [
    {"username": "example-platform", "password": "<平台随机初始密码>", "role": "platform_admin"},
    {"username": "example-admin", "password": "<企业随机初始密码>", "role": "org_admin"}
  ],
  "tasks": [
    {"task_id": "00000000-0000-4000-8000-000000000001", "biz_id": "example-001"}
  ]
}
```

- 平台管理员能跨组织访问，账号由平台方保管。企业管理员负责本企业人员，业务员角色为 `member`。账号全局唯一，使用 3 至 64 个英文字母、数字、点、下划线或连字符，存储时统一小写。每名用户应使用独立的 12 至 128 字符随机初始密码，首次登录需修改密码。
- 请先核实任务的 UUID 和业务号。命令逐笔核对这两个字段和所属盒子，只给明确列出且符合条件的历史任务补录组织，按原始来源记录创建者类型，未知创建人留空。不会创建新履约单、重放操作或访问客户系统。
- 初始化使用单笔数据库事务。组织名称或盒子冲突、账号角色或归属冲突、目标已停用、任务不匹配等错误都会回滚。相同清单可重复运行，既有同组织同角色账号保持原有密码和授权。成功输出中的 created_users 和 assigned_tasks 只列出本次新增用户和新归属任务。

## 发放机器凭证

运行 `python -m access.provision issue-key`。示例仅授权发现盒子和查询。

```json
{
  "organization_id": "example",
  "name": "archive-reader",
  "source": "agent",
  "boxes": ["project_archive_box"],
  "permissions": ["discover", "read"]
}
```

来源允许 agent 或 system。盒子必须逐个指定且在企业授权清单中。按[动作清单](../access/contract.py)授予所需权限，机器凭证不能获得 inspect 和 decide。凭证名称在企业内唯一。

返回的 key_id 用于撤销。token 仅在创建时输出一次，数据库仅保留摘要。通过安全渠道将 token 配置为调用方的 `BEEOS_ACCESS_TOKEN`，参见 [Agent 接入指南](agent-integration.md)。

## 撤销机器凭证

运行 `python -m access.provision revoke-key`，输入所属企业与创建时返回的凭证编号。

```json
{"organization_id":"example","key_id":"00000000-0000-4000-8000-000000000002"}
```

撤销立即禁止使用该凭证发起新请求。轮换时可用新名称签发凭证，确认调用方已经切换，再撤销旧凭证。
