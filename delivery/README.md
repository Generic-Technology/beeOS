# iBuild 系统交付

在工作台点「提交需求」，选择「系统构建与迭代」。填写系统名称、模板和业务需求，预览步骤后确认。需要下载工程时选择「验证并生成本地发布包」。完成后在右侧「发布包巡检」记录中下载源码 ZIP，或复制工程编号用于下一次迭代。

## 交付范围

| 目标 | 操作 | 交付物 |
|---|---|---|
| `generate` | 规划、生成 | 服务端工程与编号，未运行构建 |
| `verify` | 在源码副本执行构建与验收 | 工程、编号和验收记录 |
| `release` | 验收通过后打包并逐文件巡检 | 前述交付物和可下载的源码 ZIP |

基础系统模板 `basic_system` 执行前后端构建、临时 PostgreSQL 和浏览器端到端验收。`crm` 和 `wms` 执行后端架构及契约测试与静态前端构建。结果中的 `scope` 分别为 `basic_e2e` 和 `template_build`。这些检查覆盖模板已有的测试用例，不能保证任意新增业务规则都已实现。默认按模板生成，业务需求会随任务记录，开启定制后才交给 Coding Agent 修改源码。

本地发布只生成源码包，巡检核对文件名、内容摘要和压缩包完整性。包内没有构建缓存。流程不执行 Git 推送、远程部署或线上服务探测。

## 本地配置

按[快速启动](../README.md)准备 BeeOS 和开发数据库。在启动 API 或工作台前配置服务进程环境。

- 将独立的 SystemScaffold 安装在与 BeeOS 仓库同级的目录，或将 `BEEOS_SCAFFOLD_ROOT` 指向可信安装的绝对路径。安装 wheel 时请显式配置此路径。保持模板及脚本只读，使用固定版本。已验证 0.2.0 和本地 0.3.0 模板。
- 按对应版本的 SystemScaffold 说明安装依赖。完整验收需要 Python、JDK 21、Maven 3.9.1+、Node.js 22.12+、npm、PostgreSQL 服务端工具和 Playwright Chromium。用非 root 账号运行。首次构建须可获取 Maven 和 npm 依赖或备好缓存。
- `BEEOS_DELIVERY_ROOT` 默认为 `~/.local/share/beeos/deliveries`。用服务账号专属的持久化目录，放在代码和静态资源目录之外。结构为 `<身份摘要>/<工程编号>/source`，发布包为同级的 `release.zip`。多进程须共享该目录。备份与清理需同时考虑数据库、工程和压缩包。删除文件后历史报告依然存在，下载或再次迭代将失败。
- 企业账号需要授权整条计划涉及的盒子。基础生成需要 `requirement_box` 和 `system_scaffold_box`，验收增加 `verification_box`，发布再增加 `deployment_box` 和 `inspection_box`。定制需要 `development_box`。基于已有工程的定制用 `system_analysis_box` 代替生成步骤。
- 预检会核对授权、模板、Node 和脚本路径，以及定制配置和已有工程。实际工具链能否完成构建，以执行结果为准。提交默认同步执行，构建可能持续几分钟。生成限时 60 秒，每轮验证限时 900 秒。使用代理时相应设置超时，连接中断后用原请求和幂等键核对进度。

## 计划与交接

每个盒子在装配时登记固定且有版本号的 Beeline。[规划器](plan.py)在受理时按模板、目标、是否定制和已有工程编号选择步骤，形成有前置依赖和产物交接的任务图。前序阶段验收失败时停止后续交付。客户端不能提交内部步骤、路径、命令或自行标注验收成功。

新工程由 SystemScaffold 的 `generate-system.mjs` 生成。已有工程只接受本人在当前组织下的同模板工程编号。系统核对来源和文件摘要后复制出新的开发目录，保留原工程、清单和包名。仅生成的工程和独立验收通过的工程可以作为后续迭代的起点。服务端用 32 位十六进制编号区分迭代版本，工程目录拒绝链接和特殊文件，最多 8192 个条目、128 MiB。

### 可选的 Coding Agent

默认关闭。定制会执行生成的代码，只在已隔离的专用构建环境配置信任的适配程序。部署方须提供操作系统级进程、凭据、网络与文件系统隔离，限制 Agent 只能访问本次暂存目录，并隔离 Maven、npm、测试服务及其依赖缓存。`BEEOS_CODING_ISOLATED=1` 是对已有环境的声明，设置变量本身不会提供沙箱。没有这种环境时保持关闭。

- `BEEOS_CODING_AGENT` 为受信任的可执行程序绝对路径。适配程序自行配置模型。BeeOS 仅传递 PATH、LANG、TMPDIR，工作目录是独立的源码副本。
- 程序从标准输入读取 UTF-8 JSON，包含 `requirement`、`attempt`、`max_attempts` 和 `feedback`。修改源码后以 0 退出，每次编辑限时 300 秒。`BEEOS_CODING_ATTEMPTS` 可设 1 至 3，默认 2。上轮自检未通过时传入摘要供下一轮修正。
- 允许新增或修改指定的前端源码、前端入口和后端业务 Java 文件。禁止删除文件和改写测试、脚本、依赖或系统清单。详见[编辑范围](coding.py)。开发自检和独立验收分别从干净副本运行 `verify-system.mjs`。没有通过独立验收的定制工程不能发布。

## API

先向 `POST /api/v1/tasks/check` 发送以下请求，核对返回的步骤及版本。再向 `POST /api/v1/tasks` 发送相同请求并使用唯一的 `Idempotency-Key`。每次新需求另取业务编号。凭证和角色说明见[统一接入](../access/README.md)。

```json
{
  "biz_type": "system_delivery",
  "biz_id": "delivery-demo-001",
  "task_type": "system_delivery",
  "task_name": "订单管理",
  "task_content": "生成基础系统并验证数据持久化",
  "box_id": "requirement_box",
  "box_task": "plan_system",
  "payload": {
    "name": "订单管理",
    "requirement": "生成基础系统并验证数据持久化",
    "template": "basic_system",
    "goal": "release",
    "customize": false
  }
}
```

开启定制时将 `customize` 设为 `true`，选择 `verify` 或 `release`，可在 `payload` 中传入已有工程编号 `base_id`。按返回的任务子项和履约单编号查询 `GET /api/v1/orders/{order_id}/report`。巡检单报告的 `can_download_package` 为真时，可使用 `GET /api/v1/orders/{order_id}/package` 核对文件名、长度和 SHA-256，追加 `?download=1` 下载。下载时再次核验提交人及文件摘要。
