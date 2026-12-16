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
  cli.py        # CLI 看板（python -m kanban.cli）
  web.py        # 看板 HTTP 服务、JSON API 和旧版页面回退
  dist/         # Vite 构建产物，不入库
  trigger.py    # task 投料口（BOX_REGISTRY + trigger_task：校验 → 执行 → 验收 → 落盘）
frontend/       # React + TypeScript 四区控制台与只读体检台，拓扑使用 Three.js
runtime/
  store.py      # TaskRunStore（JSONL 持久化 + 查询 + view 过滤）
```

> **可见性**：看板只展示 `BOX_REGISTRY`（trigger.py）里已注册的盒子；
> 未注册盒子的历史记录保留在 JSONL 审计日志里，只是不显示、不可触发。
> 当前已注册的盒子全部都已注册；仓库里不再有「代码保留但未注册」的盒子。

## CLI 入口

```bash
# CLI 看板（默认读 logs/task_runs.jsonl）
.venv/bin/python -m kanban.cli

# 只看业务设计盒
.venv/bin/python -m kanban.cli --box wms_design_box

# 自定义 store + recent 数量
.venv/bin/python -m kanban.cli --store path/to/store.jsonl --recent 20
```

## 四区控制台

从仓库根目录运行，使用已激活的 Python 开发环境和 Node.js 22.12+。

```bash
npm --prefix frontend ci
npm --prefix frontend run build
python -m kanban.web
```

Vite 一次构建两个入口。Python 服务从 `kanban/dist/` 读取 `index.html`（控制台）
和 `workshop.html`（体检台）。未构建时首页回退到旧版控制台，`/workshop`
返回 HTTP 503 并提示构建，JSON API 仍可单独使用。制作包含前端的 wheel 前也要先执行前端构建。

前端开发时另开终端运行 `npm --prefix frontend run dev`。在 Vite 地址下访问
`/` 或 `/workshop`，API 和 vendor 请求默认转到本机 8765 端口。
其他端口可设置 `BEEOS_BACKEND` 为对应服务地址。

任务管理、履约拓扑、评测和 Agent Access 通过 URL 共享当前选择。履约单展示现有接口可读取的近期运行，
选中任务后资产限定在该任务已知的履约记录内。没有独立子项数据时保留空状态。
Agent Access 默认展开，展示运行记录中的实际调用来源，未接入在线会话管理。

浏览器测试使用独立的 18765 端口和测试记录。构建后运行 `npm --prefix frontend test`。
可在 `frontend` 下运行 `npx playwright install chromium`，或用环境变量 `BEEOS_TEST_BROWSER=chrome` 选择已安装的 Chrome。

## 旧版 Web 入口

```bash
# 启动 Web 看板（默认 127.0.0.1:8765）
.venv/bin/python -m kanban.web

# 自定义端口 + store
.venv/bin/python -m kanban.web --port 9876 --store logs/task_runs.jsonl

# 外部可访问（不推荐，仅本地开发）
.venv/bin/python -m kanban.web --host 0.0.0.0 --port 8765
```

然后浏览器打开 `http://localhost:8765`

### Web 特性

- **boxes 过滤器**：顶部 chip 一键切换（全部 / 单 box）
- **固定头部**：滚动时头部不跟着走——它是「这是 BeeOS 看板 / 上次刷新是什么时候」
  这两句话唯一的位置，往下翻拓扑图时不该消失
- **总览页整页不滚**：宽屏下 body 锁成一屏，左（任务列表）/ 中（画面）/ 右（轨迹）
  **三栏各自内部滚**——读者想盯着某只盒子的 op 顺序看，一滚就没了。
  窄屏（≤760px）三栏叠成一行，这时恢复整页滚
- **三栏按 1 : 3 : 1 分**（两侧栏 = 中栏的 1/3）：
  两侧栏是**读数**（有哪些任务在飞 / 刚才跑了哪几步），中栏是**画面**。
  以前两侧栏是写死的 232 / 280px，视口一变它们跟中栏的比例就乱跳——
  宽屏上中栏越拉越宽，两侧栏纹丝不动，于是「一张大图旁边两堵窄墙」。
  按比例分，三栏在任何视口下都是同一个关系
- **中栏只有一段**：可滚画面。
  固定头（筛选条）和固定底（输入框）都没了——
  筛选条搬去**中栏左边缘的浮层抽屉**，输入框搬去左栏底部的浮钮
- **筛选条 = 中栏左边缘的浮层抽屉，默认收起**：
  筛选条（视图 / 范围）原来横在画面**上面**一整行（97px），
  而图是按可视高度卡满的（k = 可视高度 / 画布高度）——
  顶上一直占着那 97px，图就永远小一截。
  现在它是**浮层**：左边缘一条窄标签（竖着写 `beebox`——这一层是什么），
  点开滑出一整块芯片面板，**浮在画面上面、不推挤画面**
  （推挤 = 读者正看图的时候，图被挤走一截）；点别处或按 Esc 收起。
  当前选择（视图 · 范围）**不写在把手上**——它在**悬停提示**、地址栏和
  展开态的芯片里（范围名只在筛选条和地址栏里出现过，图上只有一只只盒子，
  所以收起时悬停一下就看得见）。
  **两个视图共用这一层**（它在 `#content` 里，不在某个视图的 HTML 里）——
  以前两个视图两个家（网格在固定头、拓扑在地图左边），
  读者得记「网格视图的筛选条在哪」；现在「筛选条在哪儿」只有一个答案
- **任务描述输入框在左栏底部，点开是浮窗**：
  投料口是**「我现在要干一件事」**，它属于**任务管理**，所以放左栏——
  原来放在中栏底部，语义上离「任务列表」更远
  （中栏是画面，不是任务）。
  放在**左栏底部**而不是顶上：顶上一个满宽的框看着像
  「一个空输入框占着栏头」，而栏头该回答的是「这一栏是什么」。
  左栏底部一枚圆钮（`＋ 提交任务`），点开是**浮窗**——
  盖在任务列表上，不推挤任何东西（推挤 = 读者写需求时
  列表少一屏，自己写的字也被挤没了）；点别处或按 Esc 收起。
  中栏因此腾出 105px，图又大一号（缩放 0.58 → 0.75）。
  写一句业务需求 →
  投给**当前范围里吃自然语言的那只盒**（按盒子自己声明的 `accepts_free_text` 找，
  不按 box_id 硬编码）。当前范围里没有这种盒子时框是**灰的**并写明原因——
  一个能写却不知道会投去哪的框更糟。投递走 `POST /api/structure`
- **环上的线只画三类**：相邻的**交接**（粗实线，主链，一圈清清楚楚）、
  **累积**（淡虚线辐条，产出并进档案）、**反馈**（点线，上一轮结论回到起点）。
  辐条退到背景——它真实但次要，抢眼时中心那一块就成了一团星芒
- **跨位的交接不画线，写在盒子上**（「也交给 WMS Testing Box」）：
  环上两条边的端点**交替**时它们的弦必然相交，画出来是**乱线**，
  读者分不出谁交给谁；写成一句话反而更准——它是**额外**的一条交接，
  不是替代主链。关系一条不少，图上却干净了
- **图例住在图下沿的一行小字，不横在图上面**：图的宽高接近 1，装它的容器是宽扁的，
  **竖向才是瓶颈**。图例占一整行 = 白吃掉一整行竖向空间，图就得缩一截才塞得下
  （缩小的图看不清接线，而「看不完的图」比「小图」更容易让人以为「就这些了」）。
  放在 **Scope 虚线框的正下方**（像论文的图注）：它解释的是这张图，
  而虚线框就是这张图的边界，紧挨着才说得清；
  又不跟读图入口（左边那条的筛选抽屉）抢位置。
  只留**三种线型**（交接 / 累积 / 反馈）——读图只需要知道线是什么；
  「环序 = 生命周期顺序」「跨位的交接写在盒子上」这两行删了：
  前者是**画面已经说清楚的事**（环就是环序），后者是**画法的说明**
  （图上那张写着「也交给 …」的角标，看得见）；
  星形布局那行「放射：这些盒子之间没有交接，各自直投汇点」也删了
  （星形布局一眼就看得出来）
- **图注的位置是量出来的，而且不占高度**：框的形状随协作范围变
  （环 / 星），框底在哪儿图注就在它下面 6px（JS 实测，不写死像素）；
  它是**绝对定位**的——在流里的话它就吃掉画面的高度，图得缩一截
  （0.753 → 0.730）。浮在框下面正好：框底下本来就是空带
- **抬头的名字分两层，别弄反**：抬头是**平台**名（BeeOS Fulfillment Center）——
  看板看的是「哪个协作范围有哪些盒子、谁交给谁、跑得怎么样」，层级在平台；
  图上那张是**盒子**名（BeeBox Map，盒子和它们的接线），
  工作台是 BeeOS Workshop（做盒子的地方）——它也是 BeeOS 的一个页面。
  两个面板都叫「BeeBox X」的话，
  读者分不清自己看的是盒子还是平台
- **虚线框角上写的是 Scope**：它标的是「**这个范围到哪儿为止**」——
  角标要答「这条虚线是谁的边界」，不是「这张图叫什么」。
  框角也不写范围名（WMS 仓储）：范围写在中栏的「范围」chip 和筛选摘要上
- **拓扑视图没有标题**：范围写在「范围」chip 和筛选摘要上，环和汇点画在图里
  （汇点那只卡片自己挂着「汇点」标签）——把已经看得见的再说一遍，
  是同一份信息出现两次
- **界面上两个产品名一样大写**（BeeOS / BeeBox）：同一个词两种写法
  （`BeeOS` 跟 `BeeBox Map` 并排）看着像两样东西——那不是风格，是**名字不一致**。
  文档和代码散文里的小写不算数：那里的「beeBox」说的是「一只盒子」这个概念
  （core.models - beeBox Definition 顶层数据结构），不是产品名。
  **例外**：中栏左边缘那条把手写的是小写 `beebox`——它是这一层的名字，
  不是抬头 / 图例 / 空状态里的产品名。
- **两栏都是 Tab 条，共用同一套机制**：左栏 = **任务管理**（`SIDE_TABS`，
  现在只有「任务列表」），右栏 = **操作管理**（`RAIL_TABS`：
  现在只有「操作记录」）。
  两栏长得一样不是巧合，是**同一段代码**渲出来的——样式（`.panel-tab*`）、
  切换逻辑、状态机各一份；两处各写一套 → 改一处忘一处，右栏就慢慢长得不一样了。
  以后加功能 = **在对应那张注册表里加一行**（id + 标签 + 渲染函数），
  骨架、样式、切换逻辑都不用动——不是往内容下面再堆一段标题（堆多了读者得滚到
  最下面才知道这栏还有什么）。Tab 条**固定在栏的顶上**，切 Tab 时那行不动：
  它回答「这一栏有哪些功能」，这个答案埋在内容下面就答不了了。
  点击用**事件委托**绑在栏的容器上：栏会被整体重建，绑在按钮上的监听器
  会跟着那个节点一起没了——于是「按下去没反应」，而且**不报错**
- **栏里的口径说明，只在别处没说过的时候才出现**：
  范围写在**中栏的「范围」chip** 上，左栏和右栏都不再重复它——
  再说一遍就是**同一份信息的第二遍**（两份事实迟早不一致，读者还要读两遍）。
  但**盒子页不一样**：页面上没有任何地方说明「这一栏被这只盒子过滤过」
  （中栏是这只盒子的详情，不是清单），所以那行必须留着，
  而且是**一句完整的话**（「只列这只盒子参与过的任务」）——
  它原来是段标题的副句，标题搬进 Tab 之后就成了没有主语的悬空定语。
  右栏那行只写「每只盒子最近一次履约的 op 执行顺序」，
  选中了任务时写「这件任务里……」——**任务那一半必须写**：
  它改的是「是哪一次运行」，不是「列哪些盒子」
- **右侧操作管理面板**：常驻一条，跟左侧任务列表并排——左边回答「有哪些任务在飞」，
  右边回答「谁对什么做了什么」。每只盒子一张卡：
  **主语**（盒子名 + 时间）+ **宾语**（这次动的是哪个业务对象）
  + **谓语**（op 执行顺序）
- **中栏两条边各有一个浮层**（默认收起、浮在画面上面）：
  左边是**筛选**（把手写 `beebox`，点开是视图 · 范围），右边是**资产**
  （每只盒子这次动的是哪个业务对象：类别 + 标识）。
  看图的时候这两样都在眼前，不必跑到右栏去找。
  右边那条的数据来自**同一份事实**（落盘记录里的 `subject_ref` / `subject_kind`）；
  没有归属对象的盒子（小票捕获、档案同步这类）**照实说没有**，不硬安一个
- **组件可以是复合的**（递归组合 M8）：盒子里能声明嵌套的复合组件
  （盒 → 复合组件 → 作业组件），插件能挂在**任意节点**上。
  复合组件在右栏那张卡里**缩进**显示（它是一层，不是一跳）；
  装配期按「作用域」递归校验（子链里的孤岛 / 环 / 形状对不上都在装配期被拒）
- **右栏那张卡是三层：盒子 → 组件 → 插件**：
  组件层读的是**盒子自己 beeline 声明的组件清单**（唯一真源）：
  组件名 + **接口契约**（吃什么 → 吐什么，两个 schema id）+ 插件徽标；
  插件层**默认收起**（点开看这一块上挂了哪些插件、跑成没跑成）。
  **声明面与执行面是两份事实**：清单说「配了哪些插件」，
  落盘的 `plugin_trace` 说「这次真的跑了哪些」——
  两份都在，才能对出「**配了但没跑**」（闸没跑是最危险的一种）。
  插件状态**三态**：`completed`（跑成了）/ `rejected`（闸说不行）/
  `failed`（闸自己坏了）——「机制在正常工作」和「机制坏了」不能合成一个。
- **右栏的「操作对象」曾经是第二个 Tab，现在并进那张卡**：
  两个 Tab 打的是**同一份列表**（每只盒子最近一次履约），只是各显示其中一部分——
  「操作轨迹」有主语 + 谓语、没有宾语；「操作对象」有主语 + 宾语、没有谓语。
  于是**主语出现两次**，读者为了读完整一句得来回切 Tab。
  合成一张卡：**一份事实**（同一次履约的记录），主谓宾一次读完。
  对象不新算：每条履约记录都带着 `subject_ref` / `subject_kind`，
  那是**盒子自己声明的**（`core/models.py` 的 `subject_ref_*`），
  归档和左栏的任务列表用的就是它 ✓。
  没有归属对象的盒子（小票捕获、档案同步这类）**照实说没有**，不硬安一个
- **自动刷新**：JS 每 2 秒 fetch `/api/data`，DOM 增量更新（无 full reload）
  ——**重画会把滚动位置弹回顶部**，所以中栏记下位置再放回去
- **状态着色**：
  - `completed` = 蓝 / `failed` = 红
  - `accepted` = 绿 / `rejected` = 红 / `pending` = 灰
- **响应式卡片**：status / acceptance / metrics 各为卡片网格
- **表格视图**：recent task runs + active exceptions

### Web API

| 端点 | 用途 |
|---|---|
| `GET /` | HTML 页面 |
| `GET /api/data` | JSON 全量 dashboard 数据 |
| `GET /api/data?box=xxx` | JSON 单 box 数据 |
| `GET /api/boxes` | 盒子目录 + 各自 API 面 |
| `GET /api/runs/{run_id}` | 单次履约的完整记录（含产出本体）|
| `GET /api/boxes/{id}` | 单只盒子的定义（它是什么）|
| `GET /api/boxes/{id}/artifacts` | 单只盒子产出过的产物（形状由 result_schema 定）|
| `POST /api/trigger` | 触发 1 次履约（`{box_id, task_type, payload}`），返回执行轨迹 `op_trace` + 验收结果 |
| `POST /api/structure` | 自然语言业务表述 → 结构化表达（走盒子的 task，不是影子函数）|

## 数据落盘

TaskRunStore 用 JSONL 追加写（每行一条 record）：

```json
{
  "task_run_id": "abc-123",
  "box_id": "wms_analysis_box",
  "beeline_id": "beeline_wms_analysis_v1",
  "beeline_version": 1,
  "intent": "handle_effect_analysis_request",
  "originator": "analysis.api",
  "status": "completed",
  "acceptance_status": "accepted",
  "started_at": "2026-09-23T23:00:00+00:00",
  "finished_at": "2026-09-23T23:00:00.123456+00:00",
  "created_at": "2026-09-23T23:00:00+00:00",
  "op_count": 3,
  "exception_count": 0,
  "duration_ms": 123
}
```

## 手动 record 示例

```python
from runtime.store import TaskRunStore
from runtime import create_task_run, BeelineExecutor, evaluate_acceptance
from boxes.wms_analysis import get_definition, get_beeline
from boxes.wms_analysis.runner import RUNNER

box = get_definition()
beeline = get_beeline()

# 跑 task run
tr = create_task_run(...)
tr = BeelineExecutor(RUNNER).execute(tr, beeline, input_data)
eval_result = evaluate_acceptance(tr, box.result)

# 落盘
store = TaskRunStore(path="logs/task_runs.jsonl")
store.append(tr, box_id=box.id, acceptance_status=eval_result.status.value)
```

## 查询接口

| 方法 | 用途 |
|---|---|
| `list_recent(limit, box_id)` | 最近 task run 列表（倒序，可按 box 过滤）|
| `count_by_status()` | 按 status 计数 |
| `count_by_acceptance()` | 按 acceptance status 计数 |
| `list_exceptions(limit)` | 含异常或失败的 task run |
| `aggregate_metrics(box_id)` | 聚合指标（总数 / 通过率 / 平均时长）|
| `list_boxes()` | 所有出现过的 box |

## 限制

- store 由调用方 append——`trigger.py` 的 `trigger_task` 会落盘，但 executor 本身不自动落盘
- 触发是**同步执行**（设计盒 7 op 毫秒级，POST 直接返回终态）；
  真实 worker 接入后应异步化（POST 只落盘 triggered 状态）
- 没有 instance / runtime 视图（设计稿有，还没做）
- Web 看板无认证（线上部署也是裸的——这是个已知缺口，不是设计选择）|
