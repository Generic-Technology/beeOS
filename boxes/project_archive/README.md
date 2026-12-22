# 项目档案盒

把运营提供的项目档案录入万鑫内网业务系统，并通过官网发布链路把项目上线，回读核验两端结果。

| | |
|---|---|
| box_id | `project_archive_box` |
| 价值流 | 档案运营 |
| 成熟度 | **live**（四跳都实现，判据读的是回读出来的事实） |
| 判据 | 2 条（`recorded`、`publish_verified`） |
| 例外 | 3 条（写入后回读不一致 → escalate；未写入 → no_deliver；发布未通过 → escalate） |

## 它是什么

`run_project_archive` 吃 `schema_project_archive_input`，走 `beeline_project_archive_v1`（4 跳）：

1. `project_archive_intake` — 投料校验与归一化（不碰外部系统，不合格时 `ready=false`）
2. `project_archive_record` — 调内网 API 新建/修改项目档案（按项目号 upsert），再回读详情逐字段比对 → `recorded`
3. `project_archive_publish` — 官网发布链路：导出快照 → 校验快照含该项目 → 构建 → 上线 → 回读页面 → `publish_verified`
4. `project_archive_packager` — 装配最终产出 → `schema_project_archive_output`

声明在 `definition.py`（`DECLARATION`），组件链在 `beeline.py`（`COMPONENTS`），
`__init__.py` 把它们**装配**成运行时认识的那几样。

## 投料字段（`schema_project_archive_input`）

必填：`code`（项目号）、`name`（项目名）、`intro`（项目介绍原文）、
`materials`（须含「公司画册第 N 页」）、`images`（实景图路径列表，第一张为封面）、
`slug`（官网公开 slug，小写字母/数字/连字符）。

可选：`alias`、`space_type_id`（空间分类二级 UUID）、`scope`、`owner`、`pending_note`
（不传 = 新建时不填、更新时不改）。

**图片文件要先到位**：`images` 里的路径（如 `cases/PR-042-1.jpg`）对应发布素材目录
`system/frontend/public/cases/` 下的图片文件；缺图会被官网构建拒掉并写进产出。

## 两件事都在回读之后才算成

- `recorded`：新建/修改后重新 `GET /api/v1/projects/{id}`，字段与投料逐项一致
- `publish_verified`：快照含该项目且字段一致、`build.mjs` 零报错、上线后
  `/projects/<slug>/` 返回 200 且含项目名与项目介绍原文、列表页含该项目链接、
  上线前后既有页面响应码不变

## 例外（3 条）

| 条件 | 动作 | 含义 |
|---|---|---|
| `intranet_touched == true AND recorded == false` | escalate | 写进过内网但回读不一致，现场有残留 |
| `recorded == false` | no_deliver | 没写入内网（投料不合格 / 登录或接口失败 / 缺权限） |
| `publish_verified == false` | escalate | 档案已进内网但官网发布或回读没过 |

## 环境变量（凭据不落仓库）

| 变量 | 用途 |
|---|---|
| `WANXIN_BASE_URL` | 内网系统地址（如 `http://101.37.146.194/wanxin/system`） |
| `WANXIN_USERNAME` / `WANXIN_PASSWORD` | 内网账号（需 `archive.read` 与 `archive.write` 功能点） |
| `WANXIN_PUBLISH_KIT` | 官网发布工具链目录（如 `/opt/wanxin-publish`） |
| `WANXIN_SLUG_REGISTRY` | 新项目公开 slug 登记表（JSON：`{项目号: slug}`） |
| `WANXIN_SITE_URL` | 官网对外地址（如 `http://101.37.146.194/wanxin`） |
| `WANXIN_DB_URL` | 导出快照用的内网库只读连接串 |
| `WANXIN_PUBLISH_STAGE_ROOT` | 上线前暂存目录根（默认 `/opt/wanxin-publish-state/stage`） |
| `WANXIN_PUBLISH_INSTALL` | 覆盖上线安装命令（默认 `sudo -n /usr/local/bin/wanxin-publish-install`） |

## 规矩（跟本仓其它盒子一样）

- **判据只判能机械判的**：读产出里的字段，不读「我觉得对不对」。
- **schema 归消费者所有**：本盒声明自己吃什么、吐什么（5 个 schema）。
- **不许 import 别的盒子**：`tests/test_layering.py` 管着这条。
- **业务知识住在盒子里**，不进 `core/`。
- **声明自相矛盾时装配期就报错**：改完 `definition.py` 或 `beeline.py`
  之后，import 一下这只盒子——装不上就是声明有问题。
