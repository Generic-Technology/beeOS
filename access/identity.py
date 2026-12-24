"""单组织部署的身份与授权。凭证配置只保存随机令牌的 SHA-256 摘要。"""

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

    @property
    def owner(self):
        return f"{self.organization}:{self.subject}:submit_task"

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
