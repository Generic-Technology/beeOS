"""Configuration-driven enterprise system asset directory.

System links are organization-level entries and do not belong to a fulfillment
result.  The directory can be supplied explicitly through ``BEEOS_SYSTEM_ASSETS``
or derived from the project-archive integration's existing Wanxin URL settings.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit


def _url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    parsed = urlsplit(candidate)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    return candidate


def _entry(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    link = _url(value.get("url") or value.get("access_url") or value.get("link"))
    name = str(value.get("name") or value.get("asset_name") or "").strip()
    if link is None or not name:
        return None
    ref = str(value.get("asset_ref") or value.get("ref") or name).strip()
    if not ref:
        return None
    organization = value.get("organization_id") or value.get("organization")
    if organization is not None:
        organization = str(organization).strip() or None
    return {
        "asset_type": "system",
        "asset_ref": ref,
        "name": name,
        "url": link,
        "description": str(value["description"]).strip()
        if value.get("description") is not None
        else None,
        "status": str(value.get("status") or "active"),
        "acceptance_status": "accepted",
        "relation": "configured_system",
        "materialized": True,
        "materialization_reason": "system_asset_catalog",
        "source": {"catalog": "configuration"},
        "content": None,
        "result_type": None,
        "result_key": None,
        "result_record_id": None,
        "created_at": value.get("created_at") or "",
        "updated_at": value.get("updated_at") or "",
        "organization_id": organization,
    }


def _configured_entries() -> list[dict[str, Any]]:
    raw = os.getenv("BEEOS_SYSTEM_ASSETS", "").strip()
    if raw:
        try:
            values = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            return []
        if isinstance(values, Mapping):
            values = values.get("items", values.get("assets", []))
        if not isinstance(values, list):
            return []
        return [item for item in (_entry(value) for value in values) if item is not None]

    # Reuse URL settings already required by the project-archive integration.
    organization = (
        os.getenv("WANXIN_ORGANIZATION", "").strip()
        or os.getenv("BEEOS_ORGANIZATION", "").strip()
        or None
    )
    base = os.getenv("WANXIN_BASE_URL", "").strip().rstrip("/")
    site = os.getenv("WANXIN_SITE_URL", "").strip().rstrip("/")
    values: list[dict[str, Any]] = []
    if base:
        values.append({
            "asset_ref": "wanxin:intranet",
            "name": "万鑫内网",
            "url": f"{base}/archive/projects",
            "description": "万鑫内网项目档案",
            "organization_id": organization,
        })
    if site:
        values.append({
            "asset_ref": "wanxin:website",
            "name": "万鑫官网",
            "url": f"{site}/index.html",
            "description": "万鑫官网",
            "organization_id": organization,
        })
    return [item for item in (_entry(value) for value in values) if item is not None]


def list_system_assets(organization: str | None = None) -> list[dict[str, Any]]:
    """Return configured links visible to ``organization``."""
    result = []
    for entry in _configured_entries():
        entry_org = entry.get("organization_id")
        if entry_org is not None and organization is not None and entry_org != organization:
            continue
        if entry_org is not None and organization is None:
            # Platform administrators have unrestricted directory visibility.
            pass
        elif entry_org is not None and organization != entry_org:
            continue
        visible = dict(entry)
        visible.pop("organization_id", None)
        result.append(visible)
    return result

