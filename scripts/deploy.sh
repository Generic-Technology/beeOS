#!/usr/bin/env bash
#
# scripts/deploy.sh —— 把当前 HEAD 部署到服务器
#
# 用法：
#   scripts/deploy.sh                      # 默认 root@101.37.146.194
#   scripts/deploy.sh user@host            # 换目标
#   scripts/deploy.sh user@host /some/dir  # 连部署目录一起换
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

# 客户端令牌只经标准输入传递，不写入命令行、归档或配置文件。
if [[ -z "${BEEOS_ACCESS_TOKEN:-}" || "$BEEOS_ACCESS_TOKEN" =~ [[:space:]] ]]; then
  echo "✗ 请设置 BEEOS_ACCESS_TOKEN，部署自检需要能读取所有启用盒子的令牌。" >&2
  exit 1
fi
TOKEN="$BEEOS_ACCESS_TOKEN"
unset BEEOS_ACCESS_TOKEN
if [[ ! "$REMOTE_DIR" =~ ^/[a-zA-Z0-9_./-]+$ || ! "$SERVICE" =~ ^[a-zA-Z0-9_.@-]+$ ]]; then
  echo "✗ 部署路径或服务名无效。" >&2
  exit 1
fi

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
tar -xf "$BUILD_DIR/release.tar" -C "$BUILD_DIR" frontend boxes delivery runtime core bootstrap.py
LOCAL_PY="$(command -v python3)"
[ -x .venv/bin/python ] && LOCAL_PY="$PWD/.venv/bin/python"
LOCAL_BOXES="$(cd "$BUILD_DIR" && "$LOCAL_PY" -c '
from bootstrap import catalog
print(" ".join(sorted(catalog.registered_box_ids())))
')"
npm --prefix "$BUILD_DIR/frontend" ci --include=dev --prefer-offline --no-audit --no-fund
npm --prefix "$BUILD_DIR/frontend" run build
test -s "$BUILD_DIR/kanban/dist/index.html"
test -s "$BUILD_DIR/kanban/dist/workshop.html"
COPYFILE_DISABLE=1 tar -rf "$BUILD_DIR/release.tar" -C "$BUILD_DIR" kanban/dist
gzip "$BUILD_DIR/release.tar"

echo "→ 传输 $(du -h "$TARBALL" | cut -f1)"
scp -q -o BatchMode=yes "$TARBALL" "$HOST:/tmp/beeos-release.tar.gz"

echo "→ 同步（更新 + 删除 git 里已无的文件）"
{
printf '%s\n' "$TOKEN"
cat <<'REMOTE_SCRIPT'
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

# 同步之前用暂存区的代码检查 systemd 的配置，备份数据库并执行待应用迁移。
# 数据库连接串仅由远程服务配置提供。部署令牌不留在后续子进程环境中。
(
  cd "$STAGE"
  "$PY_BIN" - "$SERVICE" "$REMOTE_DIR" "$COMMIT" <<'PREPARE'
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile

from psycopg import pq
from psycopg.conninfo import conninfo_to_dict

from access.contract import AccessError
from access.identity import authenticate
from bootstrap import catalog
from runtime.persistence.database import Database

service, target, commit = sys.argv[1:]
token = os.environ.pop("BEEOS_DEPLOY_TOKEN")
wanted = {"BEEOS_ACCESS_PRINCIPALS", "BEEOS_ORGANIZATION", "BEEOS_DATABASE_URL"}
for name in wanted:
    os.environ.pop(name, None)


def setting(prop):
    return subprocess.check_output(
        ["systemctl", "show", service, "--property", prop, "--value"], text=True
    ).strip()


def configure(pair):
    key, _, value = pair.partition("=")
    if key in wanted:
        os.environ[key] = value


for item in shlex.split(setting("Environment")):
    configure(item)
for name in shlex.split(setting("EnvironmentFiles")):
    if not name.startswith("/"):
        continue
    path = Path(name)
    if not path.is_file():
        continue
    for line in path.read_text().splitlines():
        key, _, raw = line.strip().partition("=")
        if key not in wanted:
            continue
        value = raw.strip()
        if value.startswith(("'", '"')):
            [value] = shlex.split(value)
        configure(f"{key}={value}")

if not os.environ.get("BEEOS_ACCESS_PRINCIPALS"):
    raise SystemExit("✗ 请先为 systemd 服务配置 BEEOS_ACCESS_PRINCIPALS")
try:
    actor = authenticate(f"Bearer {token}")
    actor.require("list_boxes")
except AccessError as exc:
    raise SystemExit(f"✗ 部署自检令牌或服务配置无效，{exc}") from None
if actor.boxes is not None and not catalog.registered_box_ids() <= actor.boxes:
    raise SystemExit("✗ 自检身份须能读取本次启用的全部盒子")

database = Database.from_env()
# 使用 libpq 的参数映射，让 pg_dump 和迁移使用同一数据库，避免连接串进入 argv。
variables = {option.keyword.decode(): option.envvar.decode()
             for option in pq.Conninfo.get_defaults() if option.envvar}
pg_env = os.environ.copy()
for key, value in conninfo_to_dict(database.url).items():
    if key not in variables:
        raise SystemExit(f"✗ pg_dump 不支持该连接参数 {key}")
    pg_env[variables[key]] = value
backup_dir = Path(target + ".backups")
backup_dir.mkdir(mode=0o700, exist_ok=True)
with tempfile.NamedTemporaryFile(dir=backup_dir, prefix=f"{commit}-", suffix=".dump", delete=False) as backup:
    try:
        subprocess.run(["pg_dump", "--no-password", "--format=custom"],
                       env=pg_env, stdout=backup, check=True)
    except Exception:
        Path(backup.name).unlink(missing_ok=True)
        raise
print("✓ 已备份数据库", backup.name, flush=True)
print("✓ 已应用迁移", database.apply_migrations(), flush=True)
PREPARE
)
unset BEEOS_DEPLOY_TOKEN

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
} | ssh -o BatchMode=yes "$HOST" "IFS= read -r BEEOS_DEPLOY_TOKEN && export BEEOS_DEPLOY_TOKEN && exec bash -s -- '$REMOTE_DIR' '$SERVICE' '$COMMIT'"

# 自检使用与客户端相同的认证入口，核对提交快照中的启用清单。
REMOTE_BOXES="$(
  printf 'Authorization: Bearer %s\n' "$TOKEN" |
    ssh -o BatchMode=yes "$HOST" 'curl --fail --silent --show-error --max-time 15 -H @- http://127.0.0.1:8765/api/v1/boxes' |
    "$LOCAL_PY" -c '
import json, sys
print(" ".join(sorted(row["box_id"] for row in json.load(sys.stdin)["boxes"])))
'
)"
echo "  提交中的盒子 $LOCAL_BOXES"
echo "  服务中的盒子 $REMOTE_BOXES"
if [ "$LOCAL_BOXES" != "$REMOTE_BOXES" ]; then
  echo "✗ 服务中的盒子与提交快照不一致。" >&2
  exit 1
fi
echo "✓ $COMMIT 已部署，授权目录自检通过"
