# iBuild ｜ 系统构建与迭代工作台

> 业务人员在 iBuild 中提交需求、跟踪交付和核对验收结果。BeeOS 负责调度任务、执行流程和检查验收规则。

BeeOS 用明确的输入、业务结果、验收标准和例外规则，把一项业务责任组织成可运行、可核对的 **beeBox（业务履约盒子）**。
每次运行留下产物、执行轨迹与验收结论，供业务负责人和开发者检查交付是否成立。

**当前处于早期开发阶段**，适合本地体验、业务建模和集成验证。生产采用前请阅读[成熟度与限制](#成熟度与限制)。

[快速开始](#快速开始) · [运行示例](#运行示例) · [业务场景](#业务场景) · [文档](#文档导航) · [许可证](#许可证)

## 为什么使用 iBuild

当一项业务需求涉及模型、程序和人工决策时，团队需要明确输入条件、交付内容、验收标准和异常处理人。
开发者把这些约定写入盒子声明，BeeOS 在执行前后进行检查，业务人员可以在 iBuild 中查看结果。

| 业务问题 | 实现方式 |
|---|---|
| 什么输入可以开始处理？ | Schema 与输入契约校验 |
| 应该交付什么、怎么算合格？ | Result 与 Acceptance 验收规则 |
| 每次任务经过了哪些步骤？ | beeline 作业路线与 operation 执行轨迹 |
| 出错后拒绝、等待人工还是重试？ | 例外条款、Queen 决策与运行状态 |
| 上下游怎样交接？ | 任务的 `task_item` 图（`beebox_id` 指定承接盒子、`pre_item` 串起依赖）与产物引用校验 |
| 怎样检查声明和查看运行结果？ | BeeOS Workshop 体检台与 iBuild 工作台 |

业务实现放在盒子内，运行时负责执行与验收机制。适合希望把业务规则、AI 调用和交付证据放在同一套契约下维护的开发团队。

## 快速开始

需要 **Python 3.11+**、Git、PostgreSQL 和可访问依赖源的网络。构建 iBuild 工作台和体检台还需 Node.js 22.12+ 和 npm。以下为 macOS / Linux 的 Bash 命令，请在同一终端执行。

```bash
git clone https://github.com/Generic-Technology/beeOS.git
cd beeOS
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e '.[dev]'
npm --prefix frontend ci
npm --prefix frontend run build
# 已有本地 PostgreSQL 时，先创建开发专用的空库并初始化结构。
createdb beeos_dev
export BEEOS_DATABASE_URL=postgresql:///beeos_dev
python -c 'from runtime.persistence import Database; print(Database.from_env().apply_migrations())'
BEEOS_TRUSTED_LOCAL=1 python -m kanban.web
```

如使用更高版本 Python，请将 `python3.11` 替换为对应解释器命令。
`BEEOS_TRUSTED_LOCAL=1` 仅供本机回环地址上的独立开发服务使用。共享部署请使用企业账号登录。已有开发库时跳过 `createdb`，按实际连接串设置 `BEEOS_DATABASE_URL`。
打开 [iBuild 工作台](http://localhost:8765) 查看业务需求、交付流程和验收结果。默认启用[系统交付流程](delivery/README.md)，生成与验收需要单独安装 SystemScaffold。按[业务场景](#业务场景)接入其他盒子后，可在 [BeeOS Workshop 体检台](http://localhost:8765/workshop) 检查声明。
Python 服务直接托管两个页面的构建产物。缺少构建产物时，对应页面返回 HTTP 503 并提示构建，JSON API 仍可使用。开发与浏览器测试见[工作台说明](kanban/README.md)。
停止服务使用 `Ctrl+C`。端口被占用时可用 `python -m kanban.web --port 8766`。

启动页面和查看声明体检**不需要模型密钥**；真实调用自然语言抽取等能力需要 LLM，见[模型配置](#模型配置)。

## 运行示例

在另一个终端进入仓库并激活 `.venv`，运行守卫来自检框架与基础设施：

```bash
source .venv/bin/activate
BEEOS_DATABASE_URL= BEEOS_TEST_DATABASE_URL= python -m pytest tests/ -q
```

这个命令跳过需要数据库的测试。运行数据库测试时单独设置 `BEEOS_TEST_DATABASE_URL`，仅使用可清空的测试库。测试夹具会清理表数据。

### 独立运行接入服务

只调用 API 时，安装 Python 包即可。沿用上面的开发库配置，在本机另开端口运行 `BEEOS_TRUSTED_LOCAL=1 beeos-api --port 8766`。以下命令只查询当前身份可见的盒子。

```bash
curl --fail http://127.0.0.1:8766/api/v1/boxes
BEEOS_API_URL=http://127.0.0.1:8766 beeos list_boxes
```

清单为空时，先接入并授权盒子。使用清单中的 `box_id` 调用 `GET /api/v1/boxes/{box_id}` 查看契约。正式提交前用 `POST /api/v1/tasks/check` 检查参数和契约。`POST /api/v1/tasks` 受理任务，可能实际执行外部写入。使用 `GET /api/v1/tasks/{task_id}` 核对进度，使用 `GET /api/v1/orders/{order_id}/report` 查看单次评测。HTTP、命令行 `beeos` 和可选的 MCP 客户端 `beeos-mcp` 使用同一份[动作与权限清单](access/contract.py)。MCP 依赖用 `python -m pip install -e '.[mcp]'` 安装。

### 身份与部署

工作台使用账号密码登录，平台管理员管理企业和授权盒子，企业管理员管理本企业业务员。企业成员只能访问所属企业及已授权盒子范围内的任务。体检台限平台管理员使用。外部 Agent、SaaS 使用企业 API 密钥。见[开通指南](docs/account-provision.md)和[权限说明](access/README.md)。

`scripts/deploy.sh` 部署当前提交。服务器需要 PostgreSQL 客户端 `pg_dump`，以及 systemd 单元配置的 `BEEOS_DATABASE_URL` 和 `BEEOS_ACCESS_PRINCIPALS`。环境文件应置于同步目录之外。部署端设置 `BEEOS_ACCESS_TOKEN`，对应身份需要 `discover` 权限并能查看全部启用盒子。脚本先核对身份，在部署目录旁的 `.backups` 目录创建数据库备份，再按 `schema_version` 应用未执行的迁移，包括账号和任务归属迁移。首次升级后按开通指南创建账号，并明确指定历史任务归属。同步并重启后，通过 `GET /api/v1/boxes` 比对服务目录与提交清单。备份保留在服务器，失败时需根据日志决定恢复方式。

## 业务场景

围绕业务需求逐个接入盒子和 Agent。先确定需求的交付内容与验收标准，再按 [BeeBox 开发规范](docs/beebox-design.md#362-盒子目录布局)生成业务包、实现处理逻辑并验证。启动时，BeeOS 按[启用清单](boxes/enabled.py)装配盒子。声明成熟度见[仓库参考](#仓库参考)。

在 iBuild 左侧选择需求，中间展示对应的需求交付流程，右侧展示整条需求的验收结果。未选择需求时，右侧按左侧当前筛选范围汇总，每条需求只计一次。选择子任务或交付记录可查看单次交付明细。

## 架构概览

**任务描述要完成的工作，任务子项指定承接的 BeeBox，履约单记录一次履约。**
Runtime 为就绪的子项开单，执行时用 `ExecutionContext` 保存进程内状态。工作台将任务（`task`）展示为业务需求，将任务子项（`task_item`）展示为子任务，通过履约单编号（`order_id`）查询单次交付的验收结果。
每个盒子包含输入与结果定义、作业路线、处理实现、验收和例外规则；盒子在任务编排层面是原子履约单元，流转由任务的 `task_item` 图决定。

```mermaid
flowchart LR
    Client[看板、体检台、Agent、SaaS] --> Access[Access 身份和权限校验]
    Access --> Input[Runtime 受理任务]
    Input --> Items[检查子项依赖]
    Items --> Order[为就绪子项开履约单]
    Order --> Contract[输入契约校验]
    Contract --> Run[执行盒内 beeline]
    Run --> Result[业务产物]
    Result --> Acceptance[验收与例外决策]
    Acceptance --> Record[记录产物与履约结论]
    Record --> Read[Runtime 读模型]
    Read --> Access
    Record -->|通过后检查后续子项| Items
    Definition[beeBox 声明] --> Contract
    Definition --> Acceptance
    Definition --> Catalog[Runtime 盒子目录与体检]
    Catalog --> Access
```

| 位置 | 职责 |
|---|---|
| `core/` | 定义履约盒子（`BeeBox`）、契约（`Contract`）和作业路线（`Beeline`），提供装配入口 `assemble` |
| `boxes/` | 业务定义、处理实现、外部集成与指标算法 |
| `bootstrap.py` | 读取 `boxes/enabled.py`，将业务包登记到 `BoxRegistry` 并装配 `RuntimeService` |
| [`access/`](access/README.md) | 校验身份和权限，统一请求、响应、错误与审计 |
| [`runtime/`](runtime/README.md) | 任务管理、履约调度、盒内执行与验收，管理持久化与恢复 |
| `frontend/` | 工作台与体检台的 Web 界面，使用 React 和 TypeScript |
| `kanban/` / `workshop/` | 将已授权的运行事实组织成页面数据，托管工作台和体检台 |

## 成熟度与限制

当前 Python 项目版本为 `0.1.0`，接口与声明仍在演进。盒子声明中的 `live` 是项目内部的成熟度标记，不代表生产认证或 SLA 承诺。

- **可本地验证**的范围包括声明体检、投料预检、盒内执行与验收、人工等待与恢复、盒间交接、任务幂等和按权限读取报告。
- **接入边界**由组织、角色和盒子清单共同限定。使用专属外部系统凭证时须将盒子绑定到指定企业。共享环境应启用身份配置和 HTTPS，关闭 `BEEOS_TRUSTED_LOCAL`。真实提交可能同步执行，调用方应按约定重试并核对任务状态。
- **尚未完成**：补偿反向操作、独立发布与版本实体、第三方盒子安装与隔离、盒子市场及商业认证体系。
- **业务验证**需针对每个接入的盒子检查真实交付、验收和异常处理。框架自检只覆盖通用机制。

架构与设计文档见 `docs/`；实现状态以本页、对应代码和可复现的检查结果为准。

## 模型配置

调用模型前，在启动 BeeOS 的终端设置以下环境变量，再启动服务：

```bash
export BEEOS_LLM_API_KEY='<你的真实密钥>'
export BEEOS_LLM_BASE_URL='https://api.minimaxi.com/v1'
python -m kanban.web
```

当前调用默认使用 MiniMax 模型。端点、默认模型与协议细节以 [LLM 客户端](runtime/support/llm.py) 为准，替换服务时需核对兼容性。
模型调用会把相关业务文本或图片发送给配置的服务，并产生该服务的调用费用。

环境变量样板见 [`.env.example`](.env.example)。直接使用 `.env` 需要额外安装 `python-dotenv`；上面的 `export` 方式不依赖它。
样板还保留了部分早期规划配置，不代表相应基础设施已经实现。

## 文档导航

| 想了解什么 | 文档 |
|---|---|
| 概念、契约与内部组件 | [beeBox 设计](docs/beebox-design.md)（架构 / Definition Schema / beeline / 执行语义） |
| 作业路线与执行 | [beeBox 设计 §3–§5](docs/beebox-design.md)、[运行时说明](runtime/README.md) |
| 盒子装配与声明校验 | [beeBox 设计](docs/beebox-design.md) |
| 观察任务与检查声明 | [Kanban](kanban/README.md)、[Workshop](workshop/README.md) |
| 任务与履约的数据形状 | [Runtime 持久化模型（第一阶段已实现）](docs/runtime-persistence-model.md) |
| 外部 agent 怎么接进来 | [Agent 接入指南](docs/agent-integration.md) |

设计稿包含未来形态；实现状态以本页、对应代码和可复现的检查结果为准。

## 开发与参与

完成上面的开发依赖安装后，在仓库根目录运行：

```bash
BEEOS_DATABASE_URL= BEEOS_TEST_DATABASE_URL= python -m pytest tests/ -q
npm --prefix frontend test
BEEOS_TRUSTED_LOCAL=1 BEEOS_DATABASE_URL=postgresql:///beeos_dev python -m kanban.cli
python scripts/new_box.py --help
```

Python 测试验证服务与数据契约，Playwright 测试使用构建后的页面验证浏览器交互。首次运行浏览器测试请参阅[环境准备](kanban/README.md#启动工作台)。
测试中的 LLM 桩用于隔离外部服务，测试通过不等于真实模型与生产环境已经验证。
欢迎通过 [GitHub Issues](https://github.com/Generic-Technology/beeOS/issues) 报告问题、讨论场景和提出合作需求，通过 Pull Request 提交改进。
报告问题时请附复现步骤、Python 版本与必要的脱敏日志；不要公开密钥或业务隐私数据。

## 商业使用与合作

本仓库代码采用 MIT 许可证，可用于商业项目。行业盒子定制、系统集成或商业支持需求可先通过 [GitHub Issues](https://github.com/Generic-Technology/beeOS/issues) 联系维护者。
当前仓库没有公布付费套餐、托管服务或支持 SLA；交付范围与服务承诺需另行约定。

## 许可证

采用 [MIT License](LICENSE)。使用、修改与分发时请遵守许可证要求，保留版权与许可声明；软件按现状提供。
第三方依赖和随附资源还需遵守各自的许可，外部模型服务按其服务条款使用。

## 仓库参考

<details>
<summary>展开文件导航与盒子声明清单</summary>

以下为维护者导航。判据数量与成熟度来自盒子声明，实际运行质量需结合验收证据判断。

- **`docs/`** — 规格、设计稿与加固计划
  - `component-plugin-model.md` — **组件与插件**的定稿：概念、边界语义、递归组合与迁移批次
  - `agent-integration.md` — Agent 与 SaaS 的接入方式、预检、任务提交和待办处理
  - `account-provision.md` — 企业与用户初始化、历史任务归属和机器密钥管理
  - `runtime-persistence-model.md` — **Runtime 持久化模型**（第一阶段已实现）：任务、子项、履约单、过程与结果记录五张表的字段、关系与约束
  - `beebox-design.md` — **BeeBox 设计总稿**：架构与领域模型、Definition 数据形状、beeline 与内部组件、装配校验、执行语义与实现边界

- **`core/`** — 履约盒子、契约和作业路线的公共模型与装配机制
  - `__init__.py` — 公开 `BeeBox`、`Contract`、`Beeline` 和 `assemble`，兼容旧导入路径
  - `beebox.py` — 盒子声明 `BoxDeclaration`、定义 `BeeBoxDefinition`、Queen 配置和度量定义，以及装配入口、装配结果 `BeeBox`、报告和错误
  - `contract.py` — 字段、数据结构、任务、结果、验收和例外规则，提供 `Contract` 视图与类型兼容性检查
  - `beeline.py` — 作业组件、复合组件、`Bee`、`Operation` 与 `Beeline`，包含作业路线的图校验
  - `internal/__init__.py` — 内部实现包入口
  - `internal/assembly.py` — 将盒子声明与组件编译成盒子定义和作业路线
  - `internal/validation.py` — 装配器与体检台共用的声明校验
  - `internal/conditions.py` — 装配期与运行时共用的例外条件语法
  - `internal/plugins.py` — 插件协议及类型、扩展点、实现的注册与校验
  - `internal/metrics.py` — 指标计算契约

- **`boxes/`** — 业务履约盒子。每个包通过 `__init__.py` 导出装配好的 `BOX` 和度量计算表 `COMPUTERS`。

  - `beebox.py` — 定义履约单元，装配契约、路线、数据结构和处理函数
  - `contract.py` — 声明任务输入、交付结果、验收标准及例外规则
  - `beeline.py` — 编排作业步骤、顺序和数据依赖
  - `internal/` — 实现各步业务逻辑，定义数据结构和度量算法
  - `integrations/` — 按需封装与外部系统的交互

  | 目录 | box_id | 判据 | 例外 | 状态 |
  |---|---|---|---|---|
  | [`requirement/`](boxes/requirement/) | `requirement_box` | 1 | 1 | live |
  | [`system_analysis/`](boxes/system_analysis/) | `system_analysis_box` | 1 | 1 | live |
  | [`system_scaffold/`](boxes/system_scaffold/) | `system_scaffold_box` | 1 | 1 | live |
  | [`development/`](boxes/development/) | `development_box` | 1 | 1 | live |
  | [`verification/`](boxes/verification/) | `verification_box` | 1 | 1 | live |
  | [`deployment/`](boxes/deployment/) | `deployment_box` | 1 | 1 | live |
  | [`inspection/`](boxes/inspection/) | `inspection_box` | 1 | 1 | live |

  运行 `python scripts/new_box.py picking_box --apply` 可生成新盒子、写入 `boxes/enabled.py` 并更新上表和打包清单。需要外部集成时加 `--integrations`。

- **`runtime/`** — 通用运行时，业务实现由注册的 BeeBox 提供
  - `__init__.py` — 运行时公共接口
  - `service.py` — `RuntimeService` 统一提供任务与履约单操作
  - `registry.py` — 一次登记定义、作业路线、执行器、插件上下文与指标算法，按任务解析版本
  - `catalog.py` — 查询启用范围内的盒子声明、投料示例、体检与度量
  - `metrics.py` — 按履约历史窗口计算实测指标
  - `reporting.py` — 汇总履约指标并保留原始任务状态
  - `task/intake.py` — 受理单盒直投或多子项任务
  - `task/graph.py` — 校验子项依赖与就绪条件
  - `task/handoff.py` — 将上游产出接入下游投料
  - `task/lifecycle.py` — 任务状态管理与取消
  - `fulfillment/order.py` — 锁定并确认版本，处理重新开单
  - `fulfillment/scheduler.py` — 为就绪子项开单
  - `fulfillment/lifecycle.py` — 互斥执行履约单、恢复进度并核验产出
  - `fulfillment/outcome.py` — 按验收结论更新履约单、子项与任务状态
  - `fulfillment/recovery.py` — 接管中断的履约单
  - `fulfillment/decision.py` — 记录并应用人工判定
  - `execution/context.py` — `ExecutionContext`、执行状态与操作记录
  - `execution/executor.py` — 推进 Beeline，处理条件分支、递归与重试
  - `execution/observer.py` — 将每次操作尝试写入过程记录
  - `execution/runner.py` — 按 `op.type` 调用盒子提供的处理函数
  - `acceptance/finalize.py` — 校验产出结构并执行盒级核验
  - `acceptance/evaluator.py` — 按契约评估验收判据
  - `acceptance/exceptions.py` — 求值例外条件并分类失败原因
  - `plugins/engine.py` — 在扩展点调用插件
  - `plugins/queen.py` — 盒级升级决策
  - `plugins/watchdog.py` — 操作超时监控
  - `support/resources.py` — 共享盒子解析器、仓储与产物存储
  - `support/validation.py` — 校验实际投料是否符合契约
  - `support/box_health.py` — 盒子声明体检
  - `support/images.py` — 图片格式归一
  - `support/llm.py` — 模型调用与响应解析
  - `assets/projection.py` — 将履约结果投影为企业资产视图
  - `persistence/database.py` — PostgreSQL 连接、迁移、履约单执行互斥锁
  - `persistence/repository.py` — 任务、子项、履约单、过程、结果及重试键的读写与乐观锁更新
  - `persistence/read_model.py` — 任务总览、履约报告与盒子产出
  - `persistence/visibility.py` — 查询时按组织、任务归属和整张任务图限定可见范围
  - `persistence/waiting.py` — 从有效等待记录识别等待原因及可执行操作
  - `persistence/statuses.py` — 持久化状态与内置操作标识
  - `persistence/errors.py` — 持久化层异常类型
  - `persistence/cas.py` — 内容寻址对象存储
  - `README.md` — 运行时职责、履约流程与本地示例

- **`frontend/`** 是 Web 前端唯一的源码目录。工作台和体检台共用 React、TypeScript 和 Vite，浏览器测试位于 `frontend/tests/`。

- **`kanban/`** — 运行面板
  - `cli.py` — 本地终端看板
  - `web.py` — 托管前端页面，将 API 请求交给 Access
  - `read_model.py` — 将获准读取的履约记录组织成看板视图
  - `trigger.py` 和 `catalog.py` — 旧版 Python 接口，转发至默认的 Runtime 装配实例

- **`access/`** — 统一接入层
  - `__init__.py` — 包入口
  - `contract.py` 和 `models.py` — 版本化动作目录、权限和请求结构
  - `identity.py`、`accounts.py`、`sessions.py`、`browser.py` — 身份、企业管理和浏览器会话
  - `provision.py` — 初始化企业、归属历史任务、签发和撤销机器密钥
  - `service.py` — 授权、任务与履约操作、范围受限的查询
  - `http.py` — 独立 HTTP 服务、请求路由和审计
  - `client.py`、`cli.py` 和 `mcp.py` — HTTP 客户端、命令行和 MCP 接入
  - `README.md` — 使用方式与配置说明

- **`workshop/`** — BeeOS Workshop：做 BeeBox 的工作台（与 `kanban/` 平级，
  同一个服务、同一个端口，路径 `/workshop`）。第一版只做**体检台**：
  把一只盒子声明得对不对摊开给人看，只读。
  - `__init__.py` — 工作台包入口
  - `views.py` — 汇总体检 API 数据，判定由 `runtime/support/box_health.py` 提供
  - [Workshop.tsx](frontend/src/Workshop.tsx) — React + TypeScript 体检台页面
  - `README.md` — 工作台说明（它和看板的区别 / 三态 / 现在没有什么）

- **`scripts/`** — 部署与校验
  - `deploy.sh` — 权限预检、备份、增量迁移、同步、服务重启与授权自检
  - `new_box.py` — 造一只合规的新盒子（接入新盒子只写业务，不写样板）
  - `_sync_release.py` — 把**提交树**同步到服务器（不带工作区在途改动）
  - `verify_mermaid.py` — 文档里的 mermaid 块渲染校验
  - `standardization_audit.py` — 标准化审计

- **`tests/`** — 守卫（千条量级，以守卫为主）
  - 通用契约：`test_definition.py` / `test_beeline.py` / `test_runtime.py` /
    `test_runtime_reliability.py` / `test_execution_states.py` /
    `test_box_standard.py` / `test_box_refs.py` / `test_box_naming.py` /
    `test_layering.py` / `test_intake_contract.py` / `test_metrics.py` /
    `test_scaffold.py`（装配器协议的守卫）/
    `test_new_box_scaffold.py` / `test_subject_ref.py` /
    `test_work_item_attribution.py` /
    `test_trail_matches_beeline.py` /
    `test_queen_decision.py` / `test_stub_isolation.py` /
    `test_box_health.py` / `test_box_verify_plugin.py` /
    `test_contract_compatibility.py` /
    `test_kanban_composer.py` / `test_op_around_and_timeout.py` /
    `test_op_level_plugins.py` / `test_op_watchdog_plugin.py` /
    `test_packaged_application.py` / `test_plugin_execution_record.py` /
    `test_queen_escalation_plugin.py` / `test_recursive_composition.py` /
    `test_runtime_persistence.py` / `test_runtime_plugins.py` /
    `test_runtime_service.py` / `test_task_graph.py`
  - 看板：`test_kanban.py` / `test_web_kanban.py` /
    `test_read_model.py` / `test_workshop.py`
  - 部署与文档：`test_docs_match_code.py`（本文档引用的每个路径都真实存在）/
    `test_sync_release.py`

  > 这份清单是**导航**，不是契约——真实的条数以
  > `.venv/bin/python -m pytest tests/ -q` 报的为准。

</details>
