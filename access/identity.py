"""将账号会话、企业 API 密钥和旧版部署凭证解析为统一身份。"""

import json
import os
import re
from dataclasses import dataclass
from hashlib import sha256
from hmac import compare_digest
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .contract import ENDPOINTS, PERMISSIONS, AccessError

_ID = r"^[A-Za-z0-9_.-]{1,64}$"


class Credential(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    subject: str = Field(pattern=_ID)
    source: Literal["human", "agent", "system"]
    token_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    permissions: list[str]
    boxes: list[str]
    all_tasks: bool = False
    historical: bool = False


@dataclass(frozen=True)
class Principal:
    subject: str
    source: str
    permissions: frozenset[str]
    boxes: frozenset[str] | None
    organization: str
    all_tasks: bool = False
    historical: bool = False
    role: str = "legacy"

    @property
    def owner(self):
        if self.role == "legacy":
            return f"{self.organization}:{self.subject}:submit_task"
        kind = "api_key" if self.role == "api_key" else "user"
        return f"{self.organization}:{kind}:{self.subject}:submit_task"

    def permits(self, action: str) -> bool:
        return ENDPOINTS[action].permission in self.permissions

    def require(self, action: str):
        if not self.permits(action):
            raise AccessError(403, "forbidden", "没有此操作权限")


def authenticate(authorization: str | None, *, local: bool = False) -> Principal:
    org = os.environ.get("BEEOS_ORGANIZATION", "default")
    if not re.fullmatch(_ID, org):
        raise AccessError(503, "access_config", "组织配置无效")
    config = os.environ.get("BEEOS_ACCESS_PRINCIPALS")
    if (
        not config
        and not authorization
        and local
        and os.getenv("BEEOS_TRUSTED_LOCAL") == "1"
    ):
        return Principal("local", "human", PERMISSIONS, None, org, True, True)
    invalid = AccessError(401, "unauthorized", "需要有效的访问令牌")
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token or not config:
        raise invalid
    digest = sha256(token.encode()).hexdigest()
    try:
        rows = json.loads(config)
        if not isinstance(rows, list):
            raise TypeError
        seen = set()
        users = set()
        principal = None
        for raw in rows:
            row = Credential.model_validate(raw)
            if (
                row.token_sha256 in seen
                or row.subject in users
                or set(row.permissions) - PERMISSIONS
                or (row.historical and not row.all_tasks)
                or ("*" in row.boxes and row.boxes != ["*"])
            ):
                raise ValueError
            seen.add(row.token_sha256)
            users.add(row.subject)
            if compare_digest(row.token_sha256, digest):
                principal = Principal(
                    row.subject,
                    row.source,
                    frozenset(row.permissions),
                    None if row.boxes == ["*"] else frozenset(row.boxes),
                    org,
                    row.all_tasks,
                    row.historical,
                )
    except (ValueError, TypeError, ValidationError):
        raise AccessError(503, "access_config", "访问配置无效") from None
    if principal is None:
        raise invalid
    return principal


def permitted_boxes(org: str, boxes) -> frozenset[str]:
    """外部系统的单企业凭证只能由其所属企业使用。"""
    try:
        bindings = json.loads(os.environ.get("BEEOS_BOX_ORGANIZATIONS", "{}"))
        if not isinstance(bindings, dict):
            raise TypeError
    except (TypeError, ValueError):
        raise AccessError(503, "access_config", "盒子组织配置无效") from None
    return frozenset(b for b in boxes if bindings.get(b, org) == org)


def account_actor(user: dict) -> Principal:
    role = user["role"]
    org = user["organization_id"]
    if role == "platform_admin":
        permissions, boxes = PERMISSIONS, None
    else:
        permissions = {"read", "discover", "submit", "check", "execute", "advance"}
        if role == "org_admin":
            permissions.update({"decide", "cancel", "confirm_version", "refill"})
        elif user["can_decide"]:
            permissions.add("decide")
        boxes = permitted_boxes(org, user["boxes"])
    return Principal(
        user["user_id"],
        "human",
        frozenset(permissions),
        boxes,
        org,
        all_tasks=True,
        role=role,
    )


def machine_actor(db, token: str) -> Principal:
    with db.transaction() as conn:
        row = conn.execute(
            """
            SELECT k.key_id,k.source,k.organization_id,k.boxes,k.permissions,
                   o.boxes AS enabled_boxes
            FROM beeos_identity_api_key k JOIN beeos_identity_organization o USING (organization_id)
            WHERE k.token_sha256=%s AND k.enabled AND o.enabled
        """,
            (sha256(token.encode()).hexdigest(),),
        ).fetchone()
    if not row:
        raise AccessError(401, "unauthorized", "访问密钥无效")
    org = row["organization_id"]
    boxes = permitted_boxes(org, set(row["boxes"]).intersection(row["enabled_boxes"]))
    permissions = frozenset(row["permissions"]) & (PERMISSIONS - {"inspect", "decide"})
    return Principal(
        row["key_id"], row["source"], permissions, boxes, org, role="api_key"
    )
