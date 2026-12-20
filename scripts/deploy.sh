#!/usr/bin/env bash
#
# scripts/deploy.sh —— 把当前 HEAD 部署到服务器
#
# 用法：
#   scripts/deploy.sh                      # 默认 root@101.37.146.194
#   scripts/deploy.sh user@host            # 换目标
#   scripts/deploy.sh user@host /some/dir  # 连部署目录一起换
#   BEEOS_SKIP_HISTORY_MERGE=1 scripts/deploy.sh  # 仅发布，不合并运行记录
#
# ## 为什么不是 `git archive | ssh host 'tar xzf -'`
#
# 那个方式**只解压，不删除**。每一个被 git 删掉的文件都会永远留在服务器上。
#
# 实测踩过：把 9 条 beeline 从 `beelines/` 搬进 `boxes/<box>/` 之后，
# 服务器上 `beelines/` 整个包还在——两份 beeline 并存，旧的还带着过时的
# op 链。import 到哪一份取决于写法，而**没有任何东西会报错**。
#
# 所以这里分两步：先把 tarball 传上去（scp），再用 sync 脚本以 git 内容
# 为准做同步（更新 + 删除过期文件）。运行时资产（.venv / logs / data）不动。
#
# ## 为什么不用 rsync
#
# 服务器上没装。sync 逻辑用 python3 实现，服务器自带。

set -euo pipefail

HOST="${1:-root@101.37.146.194}"
REMOTE_DIR="${2:-/opt/beeos-kanban}"
SERVICE="${BEEOS_SERVICE:-beeos-kanban.service}"

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

# 未提交的改动会让「部署的」和「你以为的」不是同一份东西。
# `git diff` 看不见 untracked 文件，所以要单独查——
# 漏掉这一条的后果是：以为部署了新脚本，其实发上去的是旧版。
if ! git diff --quiet || ! git diff --cached --quiet \
   || [ -n "$(git ls-files --others --exclude-standard)" ]; then
  echo "⚠️  工作区有未提交的改动（含未跟踪文件）。部署的是 HEAD，不是工作区——"
  echo "    确认这是你要的，还是先 commit。"
fi

COMMIT="$(git rev-parse --short HEAD)"
echo "→ 部署 $COMMIT 到 $HOST:$REMOTE_DIR"

# 在提交快照中构建，避免发布工作区的未提交改动或上次构建的旧资源。
BUILD_DIR="$(mktemp -d)"
trap 'rm -rf "$BUILD_DIR"' EXIT
TARBALL="$BUILD_DIR/release.tar.gz"
git archive --format=tar --output="$BUILD_DIR/release.tar" "$COMMIT"
tar -xf "$BUILD_DIR/release.tar" -C "$BUILD_DIR" frontend
npm --prefix "$BUILD_DIR/frontend" ci --include=dev --prefer-offline --no-audit --no-fund
npm --prefix "$BUILD_DIR/frontend" run build
test -s "$BUILD_DIR/kanban/dist/index.html"
test -s "$BUILD_DIR/kanban/dist/workshop.html"
COPYFILE_DISABLE=1 tar -rf "$BUILD_DIR/release.tar" -C "$BUILD_DIR" kanban/dist
gzip "$BUILD_DIR/release.tar"

echo "→ 传输 $(du -h "$TARBALL" | cut -f1)"
scp -q -o BatchMode=yes "$TARBALL" "$HOST:/tmp/beeos-release.tar.gz"

echo "→ 同步（更新 + 删除 git 里已无的文件）"
ssh -o BatchMode=yes "$HOST" "bash -s" -- "$REMOTE_DIR" "$SERVICE" "$COMMIT" <<'REMOTE_SCRIPT'
set -euo pipefail

REMOTE_DIR="$1"
SERVICE="$2"
COMMIT="$3"

STAGE="$(mktemp -d /tmp/beeos-stage-XXXXXX)"
trap 'rm -rf "$STAGE" /tmp/beeos-release.tar.gz' EXIT
tar xzf /tmp/beeos-release.tar.gz -C "$STAGE"

# **先清 __pycache__，再同步**——顺序反了会留下空壳目录：
# sync 的「删空目录」那一步会跳过含 __pycache__ 的目录
# （__pycache__ 在保留名单里），所以先清掉它，那一步才看得见「空」。

# 用应用自己的 venv python：服务器的系统 python3 是 3.6，
# 而 sync 脚本要跑的目录里有 3.12 的包——两者不是一回事。
PY_BIN="$REMOTE_DIR/.venv/bin/python"
[ -x "$PY_BIN" ] || PY_BIN=python3

find "$REMOTE_DIR" -name '__pycache__' -type d -exec rm -rf {} + 2>/dev/null || true
find "$REMOTE_DIR" -name '*.pyc' -type f -delete 2>/dev/null || true

"$PY_BIN" "$STAGE/scripts/_sync_release.py" "$STAGE" "$REMOTE_DIR"

# 服务器上**没有 git**（靠手工同步），所以「线上跑的是哪个 commit」
# 平时无从查问。同步成功之后把这个 commit 记在目录**旁边**——
# 不放进目录里：目录里的东西按 git 内容为准，多一个 git 没有的文件
# 就是「两份真相」，下一次同步还会把它当成过期文件删掉。
printf '%s\n' "$COMMIT" > "${REMOTE_DIR}.deployed-commit"

chown -R deploy:deploy "$REMOTE_DIR"

systemctl restart "$SERVICE"
sleep 3
systemctl is-active "$SERVICE"
REMOTE_SCRIPT

# ===== 履约历史：本地与服务器各跑各的，**两边会分叉** =====
#
# 实测：服务器 156 条、本地 149 条，但各有 100 多条是对方没有的
# （不是包含关系）→ 不能直接覆盖，会丢历史。
#
# 不同步的代价：**看板照常渲染，只是那几只盒子显示「RUNS 0」**——
# 读者会以为「这些盒子从没跑过」，而它们真的跑过。
if [ "${BEEOS_SKIP_HISTORY_MERGE:-0}" = 1 ]; then
  echo "→ 仅发布，保留线上履约历史"
else
  echo "→ 合并履约历史"
  REMOTE_RUNS="/tmp/beeos-remote-runs.jsonl"
  scp -q -o BatchMode=yes "$HOST:$REMOTE_DIR/logs/task_runs.jsonl" "$REMOTE_RUNS"
  python3 scripts/_merge_run_history.py \
    --local logs/task_runs.jsonl --remote "$REMOTE_RUNS" --out /tmp/beeos-merged-runs.jsonl
  scp -q -o BatchMode=yes /tmp/beeos-merged-runs.jsonl "$HOST:/tmp/beeos-merged-runs.jsonl"
  ssh -o BatchMode=yes "$HOST" "set -e; \
    cp $REMOTE_DIR/logs/task_runs.jsonl /tmp/beeos-runs-before-merge.jsonl; \
    cp /tmp/beeos-merged-runs.jsonl $REMOTE_DIR/logs/task_runs.jsonl; \
    chown deploy:deploy $REMOTE_DIR/logs/task_runs.jsonl; \
    systemctl restart $SERVICE"
fi

echo "✓ 已部署 $COMMIT"
echo
echo "线上自检："
# **自检要问对问题**：不是「服务活着吗」，是「**线上是不是缺了东西**」。
# 页面照常渲染时，缺的那块只是「没画出来」——没有任何报错。
ssh -o BatchMode=yes "$HOST" "curl -s -o /dev/null -w '  看板 http=%{http_code}\n' http://127.0.0.1:8765/api/data; printf '  服务器记的 commit: '; cat ${REMOTE_DIR}.deployed-commit" 2>/dev/null || true

# **盒子名册对一遍**：本地注册的盒子，线上必须都有
# 用仓里的 venv python（系统 python3 可能缺依赖）
LOCAL_PY="python3"
[ -x .venv/bin/python ] && LOCAL_PY=".venv/bin/python"
LOCAL_BOXES="$("$LOCAL_PY" -c "
import sys; sys.path.insert(0, '.')
from kanban.trigger import BOX_REGISTRY
print(' '.join(sorted(BOX_REGISTRY.keys())))
")"
REMOTE_BOXES="$(ssh -o BatchMode=yes "$HOST" "curl -s http://127.0.0.1:8765/api/data | python3 -c \"
import json,sys
d = json.load(sys.stdin)
print(' '.join(sorted(d.get('boxes') or [])))
\"" 2>/dev/null || echo "")"
echo "  本地盒子: $LOCAL_BOXES"
echo "  线上盒子: $REMOTE_BOXES"
MISSING=""
for box in $LOCAL_BOXES; do
  case " $REMOTE_BOXES " in
    *" $box "*) ;;
    *) MISSING="$MISSING $box" ;;
  esac
done
if [ -n "$MISSING" ]; then
  echo "✗ 线上少了盒子:$MISSING"
  echo "  页面照常渲染，只是少了一块——别当成功。"
  exit 1
fi
echo "  ✓ 盒子一致"
