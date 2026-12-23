"""boxes.project_archive.integrations.publish - 官网发布链路（导出快照 → 构建 → 上线 → 回读）

调用的是**同一套官网发布脚本**（`wxzm` 仓库里的 `website/scripts/export-archive.mjs`
与 `website/scripts/build.mjs`）——这一点很重要：盒子里不另写一份「从内网库拼快照」
的逻辑，否则官网数据就会有两份来源，迟早分叉。

服务器上的布局（由 `wxzm/scripts/deploy-publish-kit.sh` 准备）：

```
/opt/wanxin-publish/                    发布工具链（website/* + cases 素材），deploy 可写
/opt/wanxin-publish-state/
  project-slugs.json                    新项目的公开 slug 登记表（导出脚本读它）
  stage/                                上线前暂存目录（root 安装脚本会校验它在这个前缀下）
```

上线那一步交给 root 拥有的安装脚本（`/usr/local/bin/wanxin-publish-install`，
由 sudoers 只放行这一条命令）——它只做一件事：把暂存目录里的
`website/wanxin/` 装成 `/opt/wanxin/releases/<ts>/website/wanxin` 并原子切换
`/opt/wanxin/current`，再把旧版本裁剪到 3 份。

环境变量（都从环境读，不落盘到仓库）：

| 变量 | 含义 |
| --- | --- |
| `WANXIN_PUBLISH_KIT` | 发布工具链目录（如 `/opt/wanxin-publish`） |
| `WANXIN_SLUG_REGISTRY` | 新项目公开 slug 登记表（JSON：`{项目号: slug}`） |
| `WANXIN_SITE_URL` | 官网对外地址（如 `http://101.37.146.194/wanxin`） |
| `WANXIN_DB_URL` | 导出脚本用的内网库连接串（只读角色） |
| `WANXIN_PUBLISH_INSTALL` | 覆盖安装命令（默认 `sudo -n /usr/local/bin/wanxin-publish-install`） |
| `WANXIN_PUBLISH_STAGE_ROOT` | 上线前暂存目录根（默认 `/opt/wanxin-publish-state/stage`） |
| `WANXIN_HEALTH_URL` | 探测内网健康接口（默认由 `WANXIN_BASE_URL` 推出 `/api/v1/health`） |
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping


class PublishError(RuntimeError):
    """发布链路失败（配置缺失 / 步骤失败）"""


#: 发布前后要逐项对比的既有页面（状态码变化 = 影响到了别的页面，要拦下）
_PROBE_PATHS = ("/", "/projects/", "/products/", "/about/", "/contact/")

_DEFAULT_INSTALL_CMD = ("sudo", "-n", "/usr/local/bin/wanxin-publish-install")
_DEFAULT_STAGE_ROOT = "/opt/wanxin-publish-state/stage"


@dataclass(frozen=True)
class PublishConfig:
    kit_dir: Path
    site_url: str
    slug_registry: Path
    stage_root: Path
    db_url: str = ""
    install_cmd: tuple[str, ...] = _DEFAULT_INSTALL_CMD
    health_url: str = ""
    timeout_export: float = 120.0
    timeout_build: float = 180.0
    timeout_install: float = 120.0
    timeout_http: float = 15.0

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "PublishConfig":
        """从环境变量读发布配置；缺哪个报哪个（不报值）"""
        kit = (env.get("WANXIN_PUBLISH_KIT") or "").strip()
        if not kit:
            raise PublishError("缺少发布配置环境变量：WANXIN_PUBLISH_KIT（官网发布工具链目录）")
        site_url = (env.get("WANXIN_SITE_URL") or "").strip().rstrip("/")
        if not site_url:
            raise PublishError(
                "缺少发布配置环境变量：WANXIN_SITE_URL（官网对外地址，如 http://101.37.146.194/wanxin）"
            )
        registry = (env.get("WANXIN_SLUG_REGISTRY") or "").strip()
        if not registry:
            raise PublishError(
                "缺少发布配置环境变量：WANXIN_SLUG_REGISTRY（新项目公开 slug 登记表路径）"
            )
        install = (env.get("WANXIN_PUBLISH_INSTALL") or "").strip()
        install_cmd = tuple(install.split()) if install else _DEFAULT_INSTALL_CMD
        stage_root = (env.get("WANXIN_PUBLISH_STAGE_ROOT") or "").strip() or _DEFAULT_STAGE_ROOT
        health = (env.get("WANXIN_HEALTH_URL") or "").strip()
        if not health:
            base = (env.get("WANXIN_BASE_URL") or "").strip().rstrip("/")
            health = f"{base}/api/v1/health" if base else ""
        return cls(
            kit_dir=Path(kit),
            site_url=site_url,
            slug_registry=Path(registry),
            stage_root=Path(stage_root),
            db_url=(env.get("WANXIN_DB_URL") or "").strip(),
            install_cmd=install_cmd,
            health_url=health,
        )


@dataclass
class CommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


@dataclass
class HttpResult:
    status: int
    body: str = ""


@dataclass
class PublishOutcome:
    verified: bool = False
    slug: str = ""
    url: str = ""
    release_id: str = ""
    errors: list[str] = field(default_factory=list)


CommandRunner = Callable[..., CommandResult]
HttpGetter = Callable[[str, float], HttpResult]


# ============================================================
# 默认实现（真命令 / 真 HTTP）
# ============================================================


def _run_command(
    args: list[str], *, cwd: str | None = None,
    env: Mapping[str, str] | None = None, timeout: float = 120.0,
) -> CommandResult:
    try:
        completed = subprocess.run(
            args,
            cwd=cwd,
            env=dict(env) if env is not None else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return CommandResult(completed.returncode, completed.stdout or "", completed.stderr or "")
    except subprocess.TimeoutExpired as exc:
        return CommandResult(124, _to_text(exc.stdout), f"命令超时（{timeout:g}s）：{' '.join(args)}")
    except OSError as exc:
        return CommandResult(127, "", f"命令起不来：{exc}")


def _http_get(url: str, timeout: float = 15.0) -> HttpResult:
    request = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            return HttpResult(response.status, response.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - 读错误体失败时只回状态码
            body = ""
        return HttpResult(exc.code, body)
    except (urllib.error.URLError, OSError):
        return HttpResult(0, "")


def _to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _tail(result: CommandResult, limit: int = 400) -> str:
    text = (result.stderr or "").strip() or (result.stdout or "").strip()
    text = re.sub(r"\s+", " ", text)
    return text[-limit:]


def _js_escape(value: str) -> str:
    """与官网 build.mjs 的 esc() 完全同口径的转义（用于回读页面里找原文）"""
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#39;")
    )


def _probe(config: PublishConfig, http_get: HttpGetter) -> dict[str, int]:
    targets: list[tuple[str, str]] = [
        (path, f"{config.site_url}{path}") for path in _PROBE_PATHS
    ]
    if config.health_url:
        targets.append(("intranet_health", config.health_url))
    out: dict[str, int] = {}
    for key, url in targets:
        try:
            out[key] = http_get(url, config.timeout_http).status
        except Exception:  # noqa: BLE001 - 探测失败就是 0，不掀翻整次回读
            out[key] = 0
    return out


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _ensure_slug_registry(path: Path, code: str, slug: str) -> str:
    """把新项目的公开 slug 登记进登记表；返回错误串（空串 = 成功）

    已登记的 slug 不许改：公开链接一旦发出去就不该变。
    """
    data: dict[str, Any] = {}
    if path.exists():
        try:
            loaded = _load_json(path)
        except (OSError, ValueError) as exc:
            return f"slug 登记表读不出来（{path}）：{exc}"
        if not isinstance(loaded, dict):
            return f"slug 登记表不是 JSON 对象：{path}"
        data = dict(loaded)
    existing = data.get(code)
    if existing is not None and existing != slug:
        return (
            f"项目号 {code} 的公开 slug 已登记为 {existing!r}，不能改成 {slug!r}"
            "（已发布链接不应变更）"
        )
    if existing == slug:
        return ""
    data[code] = slug
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        return f"写 slug 登记表失败（{path}）：{exc}"
    return ""


def _protocol_relative_pages(dist: Path) -> list[str]:
    """构建产物里有没有协议相对地址（src/href="//..."）——浏览器会把它当主机名解析"""
    pattern = re.compile(r'(?:src|href)="//')
    bad: list[str] = []
    for path in sorted(dist.rglob("*.html")):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if pattern.search(text):
            bad.append(str(path.relative_to(dist)))
    return bad


# ============================================================
# 发布主流程
# ============================================================


def run_publish(
    project: Mapping[str, Any],
    *,
    config: PublishConfig,
    env: Mapping[str, str] | None = None,
    run_command: CommandRunner = _run_command,
    http_get: HttpGetter = _http_get,
) -> PublishOutcome:
    """走完「导出 → 校验快照 → 构建 → 上线 → 回读核验」

    任何一步失败都**显式记进 `errors`** 并返回 `verified=False`——
    不抛异常吞掉现场，也不编一个成功的值。
    """
    code = str(project.get("code") or "")
    slug = str(project.get("slug") or "")
    name = str(project.get("name") or "")
    intro = str(project.get("intro") or "")
    images = [str(item) for item in (project.get("images") or [])]
    outcome = PublishOutcome(slug=slug)

    def fail(message: str) -> PublishOutcome:
        outcome.verified = False
        outcome.errors.append(message)
        return outcome

    if not code or not slug:
        return fail("发布缺少项目号或公开 slug")
    if not config.kit_dir.is_dir():
        return fail(f"发布工具链目录不存在：{config.kit_dir}（检查 WANXIN_PUBLISH_KIT）")
    for required_script in (
        config.kit_dir / "website" / "scripts" / "export-archive.mjs",
        config.kit_dir / "website" / "scripts" / "build.mjs",
    ):
        if not required_script.is_file():
            return fail(f"发布工具链缺少脚本：{required_script}")

    base_env = dict(os.environ if env is None else env)

    # ---- 1. 基线：上线前先量一遍既有页面 ----
    before = _probe(config, http_get)

    # ---- 2. 公开 slug 登记 ----
    slug_error = _ensure_slug_registry(config.slug_registry, code, slug)
    if slug_error:
        return fail(slug_error)

    # ---- 3. 导出快照（读线上内网库） ----
    export_env = dict(base_env)
    export_env["WANXIN_SLUG_REGISTRY"] = str(config.slug_registry)
    if config.db_url:
        export_env["WANXIN_DB_URL"] = config.db_url
    exported = run_command(
        ["node", "website/scripts/export-archive.mjs"],
        cwd=str(config.kit_dir),
        env=export_env,
        timeout=config.timeout_export,
    )
    if exported.returncode != 0:
        return fail(f"导出快照失败（退出码 {exported.returncode}）：{_tail(exported)}")

    # ---- 4. 快照里必须有这个项目，且字段与输入一致 ----
    snapshot_path = config.kit_dir / "website" / "data" / "publish-snapshot.json"
    try:
        snapshot = _load_json(snapshot_path)
    except (OSError, ValueError) as exc:
        return fail(f"读不出导出的快照（{snapshot_path}）：{exc}")
    projects = snapshot.get("projects") if isinstance(snapshot, dict) else None
    found = next(
        (p for p in (projects or []) if isinstance(p, dict) and p.get("id") == code),
        None,
    )
    if found is None:
        return fail(f"导出的快照里没有项目 {code}（导出脚本可能跳过了它）")

    mismatches: list[str] = []
    if found.get("slug") != slug:
        mismatches.append(
            f"slug 不一致（期望 {slug}，快照里是 {found.get('slug')!r}——"
            "该项目的公开 slug 可能已在导出脚本里登记为别的值）"
        )
    if found.get("name") != name:
        mismatches.append(f"项目名不一致（快照里是 {found.get('name')!r}）")
    if found.get("intro") != intro:
        mismatches.append("项目介绍不一致")
    expected_images = [f"assets/cases/{Path(item).name}" for item in images]
    if list(found.get("images") or []) != expected_images:
        mismatches.append(
            f"实景图不一致（期望 {expected_images}，快照里是 {found.get('images')!r}）"
        )
    source = found.get("source") if isinstance(found.get("source"), dict) else {}
    if not source.get("page"):
        mismatches.append("快照里缺少资料出处页码（materials 须含「公司画册第 N 页」）")
    if mismatches:
        return fail("导出的快照与输入不一致：" + "；".join(mismatches))

    # ---- 5. 构建静态站（零依赖，校验 + 链接自检） ----
    build_env = dict(base_env)
    build_env["SITE_URL"] = config.site_url
    built = run_command(
        ["node", "scripts/build.mjs"],
        cwd=str(config.kit_dir / "website"),
        env=build_env,
        timeout=config.timeout_build,
    )
    if built.returncode != 0:
        return fail(f"官网构建失败（退出码 {built.returncode}）：{_tail(built)}")
    dist = config.kit_dir / "website" / "dist"
    if not (dist / "index.html").is_file():
        return fail("官网构建产物缺少 website/dist/index.html")
    bad_pages = _protocol_relative_pages(dist)
    if bad_pages:
        return fail(
            "构建产物里有协议相对地址（//...），浏览器会把它当主机名解析："
            + "、".join(bad_pages[:5])
        )

    # ---- 6. 组装发布包并调用安装脚本上线 ----
    stamp = time.strftime("%Y%m%d-%H%M%S")
    stage = config.stage_root / f"{stamp}-{os.getpid()}"
    target = stage / "website" / "wanxin"
    try:
        target.mkdir(parents=True, exist_ok=True)
        shutil.copytree(dist, target, dirs_exist_ok=True)
    except OSError as exc:
        shutil.rmtree(stage, ignore_errors=True)
        return fail(f"组装发布包失败：{exc}")

    installed = run_command(
        list(config.install_cmd) + [str(stage)],
        cwd=str(config.kit_dir),
        env=base_env,
        timeout=config.timeout_install,
    )
    if installed.returncode != 0:
        shutil.rmtree(stage, ignore_errors=True)
        return fail(f"上线安装失败（退出码 {installed.returncode}）：{_tail(installed)}")
    if stage.exists():
        shutil.rmtree(stage, ignore_errors=True)
    match = re.search(r"release=([A-Za-z0-9._-]+)", installed.stdout or "")
    if match:
        outcome.release_id = match.group(1)

    # ---- 7. 上线后基线对比：既有页面状态码不许变 ----
    after = _probe(config, http_get)
    changed = [
        f"{key}: {before.get(key)} → {after.get(key)}"
        for key in before
        if before.get(key) != after.get(key)
    ]
    if changed:
        return fail("上线前后既有页面响应码发生变化：" + "；".join(changed))

    # ---- 8. 回读线下页面：详情页 200 且含项目名/介绍；列表页含链接 ----
    detail_url = f"{config.site_url}/projects/{slug}/"
    page = http_get(detail_url, config.timeout_http)
    if page.status != 200:
        return fail(f"上线后回读项目详情页失败（HTTP {page.status}）：{detail_url}")
    if _js_escape(name) not in page.body:
        return fail(f"上线后项目详情页里没有项目名「{name}」：{detail_url}")
    if _js_escape(intro) not in page.body:
        return fail(f"上线后项目详情页里没有项目介绍原文：{detail_url}")
    listing_url = f"{config.site_url}/projects/"
    listing = http_get(listing_url, config.timeout_http)
    if listing.status != 200:
        return fail(f"上线后回读项目列表页失败（HTTP {listing.status}）：{listing_url}")
    if f"projects/{slug}/" not in listing.body:
        return fail(f"上线后项目列表页没有链接到 /projects/{slug}/：{listing_url}")

    outcome.verified = True
    outcome.url = detail_url
    return outcome
