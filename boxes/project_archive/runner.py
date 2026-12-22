"""boxes.project_archive.runner - 项目档案盒 的 operation 实现

op 链：
  1. `project_archive_intake`      投料校验与归一化（不碰外部系统）
  2. `project_archive_record`      调内网 API 新建/修改项目档案，再回读详情逐字段比对
  3. `project_archive_publish`     官网发布链路（导出 → 构建 → 上线 → 回读核验）
  4. `project_archive_packager`    装配最终产出

**失败路径必须显式**：每一次失败都带原因进 `errors` 并让对应布尔位为 false，
不静默跳过、不填默认值。判据（`recorded` / `publish_verified`）读的就是这两个
布尔位——它们只在**回读对得上**时才为 true。
"""

from __future__ import annotations

import os
import re
import uuid
from typing import Any, Mapping

from boxes.project_archive.intranet import IntranetClient, IntranetConfig, IntranetError
from boxes.project_archive.publish import PublishConfig, PublishError, run_publish
from runtime.runner import HandlerRunner

_SLUG_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
_PAGE_RE = re.compile(r"公司画册第\s*(\d+)\s*页")

#: 内网接口要求的两个功能点
_REQUIRED_PERMS = ("archive.read", "archive.write")

#: 投料字段名 → 内网 ProjectDetailVO 字段名
_FIELD_PAIRS = (
    ("name", "name"),
    ("intro", "intro"),
    ("materials", "materials"),
    ("alias", "alias"),
    ("space_type_id", "spaceTypeId"),
    ("scope", "scope"),
    ("owner", "owner"),
    ("pending_note", "pendingNote"),
)


def _optional_text(value: Any) -> str | None:
    """可选文本字段：空串 / 空白归一化为 None（= 没提供）"""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


# ============================================================
# op 1：投料校验与归一化
# ============================================================


def project_archive_intake_handler(input_data: dict[str, Any]) -> dict[str, Any]:
    """把投料归一化并做业务校验——**不碰外部系统**

    投料不合格时 `ready=false`，后面两跳会跳过真实动作直接产出失败原因
    （这样「没写入过」与「写了但回读不一致」能分得开）。
    """
    code = str(input_data.get("code") or "").strip()
    name = str(input_data.get("name") or "").strip()
    intro = str(input_data.get("intro") or "").strip()
    materials = str(input_data.get("materials") or "").strip()
    slug = str(input_data.get("slug") or "").strip()
    raw_images = input_data.get("images")
    images = (
        [str(item).strip() for item in raw_images if str(item).strip()]
        if isinstance(raw_images, (list, tuple))
        else []
    )

    reasons: list[str] = []
    if not code:
        reasons.append("项目号 code 不能为空")
    elif len(code) > 64:
        reasons.append("项目号 code 长度不能超过 64")
    if not name:
        reasons.append("项目名 name 不能为空")
    elif len(name) > 128:
        reasons.append("项目名 name 长度不能超过 128")
    if not intro:
        reasons.append("项目介绍 intro 不能为空（官网详情页要展示项目介绍原文）")
    if not materials:
        reasons.append("资料出处 materials 不能为空（须含「公司画册第 N 页」）")
    elif not _PAGE_RE.search(materials):
        reasons.append("资料出处 materials 里找不到「公司画册第 N 页」——官网出处栏要靠它导出页码")
    if not slug:
        reasons.append("公开 slug 不能为空")
    elif len(slug) > 80 or not _SLUG_RE.fullmatch(slug):
        reasons.append("公开 slug 不合法（只允许小写字母、数字和连字符，如 xxx-hotel）")
    if not images:
        reasons.append("实景图 images 不能为空（至少一张）")

    alias = _optional_text(input_data.get("alias"))
    if alias and len(alias) > 256:
        reasons.append("别名 alias 长度不能超过 256")
    owner = _optional_text(input_data.get("owner"))
    if owner and len(owner) > 64:
        reasons.append("负责人 owner 长度不能超过 64")
    space_type_id = _optional_text(input_data.get("space_type_id"))
    if space_type_id:
        try:
            space_type_id = str(uuid.UUID(space_type_id))
        except ValueError:
            reasons.append("space_type_id 不是合法的 UUID")

    ready = not reasons
    plan_text = (
        f"录入项目档案 {code}（{name}）并发布到官网 /projects/{slug}/"
        if ready
        else f"投料校验未通过（{len(reasons)} 项）"
    )
    return {
        "plan": plan_text,
        "ready": ready,
        "reasons": reasons,
        "code": code,
        "name": name,
        "intro": intro,
        "materials": materials,
        "slug": slug,
        "images": images,
        "alias": alias,
        "space_type_id": space_type_id,
        "scope": _optional_text(input_data.get("scope")),
        "owner": owner,
        "pending_note": _optional_text(input_data.get("pending_note")),
    }


# ============================================================
# op 2：内网录入 + 回读比对
# ============================================================


def _intranet_payload(plan: Mapping[str, Any]) -> dict[str, Any]:
    """把计划里的字段翻译成内网接口 JSON（只带**提供了**的可选字段）"""
    payload: dict[str, Any] = {
        "code": plan["code"],
        "name": plan["name"],
        "intro": plan["intro"],
        "materials": plan["materials"],
        "images": list(plan.get("images") or []),
    }
    for plan_key, json_key in (
        ("alias", "alias"),
        ("space_type_id", "spaceTypeId"),
        ("scope", "scope"),
        ("owner", "owner"),
        ("pending_note", "pendingNote"),
    ):
        value = plan.get(plan_key)
        if value is not None:
            payload[json_key] = value
    return payload


def _compare_detail(plan: Mapping[str, Any], detail: Mapping[str, Any]) -> list[str]:
    """回读的项目详情与投料逐字段比对；返回不一致清单"""
    mismatches: list[str] = []
    if detail.get("code") != plan.get("code"):
        mismatches.append(f"code 期望 {plan.get('code')!r} 实际 {detail.get('code')!r}")
    for plan_key, detail_key in _FIELD_PAIRS:
        expected = plan.get(plan_key)
        if expected is None:
            continue  # 没提供的字段不比对（更新时「不传 = 不改」）
        actual = detail.get(detail_key)
        if (actual or None) != expected:
            mismatches.append(
                f"{detail_key} 期望 {expected!r} 实际 {actual!r}"
            )
    expected_images = list(plan.get("images") or [])
    actual_images = list(detail.get("images") or [])
    if actual_images != expected_images:
        mismatches.append(f"images 期望 {expected_images!r} 实际 {actual_images!r}")
    return mismatches


def project_archive_record_handler(plan: dict[str, Any]) -> dict[str, Any]:
    """op 2：内网新建/修改项目档案（按项目号 upsert），再回读详情比对"""
    result: dict[str, Any] = {
        "plan": plan.get("plan", ""),
        "ready": bool(plan.get("ready")),
        "code": plan.get("code", ""),
        "name": plan.get("name", ""),
        "intro": plan.get("intro", ""),
        "slug": plan.get("slug", ""),
        "images": list(plan.get("images") or []),
        "recorded": False,
        "intranet_touched": False,
        "project_id": None,
        "errors": list(plan.get("reasons") or []),
    }
    if not plan.get("ready"):
        return result

    touched = False
    client: IntranetClient | None = None
    try:
        config = IntranetConfig.from_env(os.environ)
        client = IntranetClient(config)
        session = client.login()
        user = session.get("user") if isinstance(session, dict) else {}
        perms = set((user or {}).get("perms") or [])
        missing = [perm for perm in _REQUIRED_PERMS if perm not in perms]
        if missing:
            raise IntranetError(
                "当前账号缺少内网功能点：" + "、".join(missing)
                + "（请给盒子专用账号补齐 archive.read / archive.write）"
            )

        payload = _intranet_payload(plan)
        existing = client.find_project(str(plan["code"]))
        if existing is None:
            created = client.create_project(payload)
            project_id = str(created.get("id") or "")
            touched = True
        else:
            project_id = str(existing.get("id") or "")
            update_payload = {key: value for key, value in payload.items() if key != "code"}
            client.update_project(project_id, update_payload)
            touched = True
        if not project_id:
            raise IntranetError("内网返回的项目 id 为空")
        result["project_id"] = project_id

        detail = client.get_project(project_id)
        mismatches = _compare_detail(plan, detail)
        if mismatches:
            result["errors"].append("内网回读与投料不一致：" + "；".join(mismatches))
        else:
            result["recorded"] = True
    except IntranetError as exc:
        result["errors"].append(f"内网录入失败：{exc}")
    finally:
        result["intranet_touched"] = touched
    return result


# ============================================================
# op 3：官网发布 + 上线回读
# ============================================================


def project_archive_publish_handler(record_result: dict[str, Any]) -> dict[str, Any]:
    """op 3：走官网发布链路（仅当档案已成功录入内网）"""
    result: dict[str, Any] = {
        "code": record_result.get("code", ""),
        "recorded": bool(record_result.get("recorded")),
        "intranet_touched": bool(record_result.get("intranet_touched")),
        "project_id": record_result.get("project_id") or None,
        "publish_verified": False,
        "published_slug": None,
        "published_url": None,
        "release_id": None,
        "errors": list(record_result.get("errors") or []),
    }
    if not result["recorded"]:
        # 档案没录进内网就不动官网——避免把半截状态发上线
        return result

    project = {
        "code": record_result.get("code", ""),
        "slug": record_result.get("slug", ""),
        "name": record_result.get("name", ""),
        "intro": record_result.get("intro", ""),
        "images": list(record_result.get("images") or []),
    }
    try:
        config = PublishConfig.from_env(os.environ)
    except PublishError as exc:
        result["errors"].append(f"官网发布失败：{exc}")
        return result

    outcome = run_publish(project, config=config)
    result["published_slug"] = outcome.slug or None
    result["published_url"] = outcome.url or None
    result["release_id"] = outcome.release_id or None
    if outcome.verified:
        result["publish_verified"] = True
    else:
        for message in outcome.errors:
            result["errors"].append(f"官网发布失败：{message}")
    return result


# ============================================================
# op 4：装配产出
# ============================================================


def project_archive_packager_handler(publish_result: dict[str, Any]) -> dict[str, Any]:
    """op 4：装配最终产出（判据读 `recorded` / `publish_verified`）"""
    code = publish_result.get("code") or ""
    return {
        "code": code or None,
        "recorded": bool(publish_result.get("recorded")),
        "intranet_touched": bool(publish_result.get("intranet_touched")),
        "publish_verified": bool(publish_result.get("publish_verified")),
        "project_id": publish_result.get("project_id") or None,
        "published_slug": publish_result.get("published_slug") or None,
        "published_url": publish_result.get("published_url") or None,
        "release_id": publish_result.get("release_id") or None,
        "errors": list(publish_result.get("errors") or []),
    }


PROJECT_ARCHIVE_HANDLERS: dict[str, Any] = {
    "project_archive_intake": project_archive_intake_handler,
    "project_archive_record": project_archive_record_handler,
    "project_archive_publish": project_archive_publish_handler,
    "project_archive_packager": project_archive_packager_handler,
}

RUNNER = HandlerRunner(PROJECT_ARCHIVE_HANDLERS, owner="project_archive_box")
