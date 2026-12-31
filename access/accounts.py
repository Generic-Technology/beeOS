"""平台管理企业与授权盒子，企业管理员仅能维护本企业的业务员。"""

from typing import Literal
from uuid import uuid4

from psycopg.errors import UniqueViolation
from pydantic import Field

from .contract import AccessError, not_found
from .identity import permitted_boxes
from .models import Request
from .sessions import hash_password

_NAME = r"^[A-Za-z0-9_.-]{3,64}$"


class Login(Request):
    username: str = Field(max_length=64)
    password: str = Field(max_length=128)


class Password(Request):
    current_password: str = Field(max_length=128)
    new_password: str = Field(min_length=12, max_length=128)


class AddUser(Login):
    username: str = Field(pattern=_NAME)
    role: Literal["org_admin", "member"]
    organization_id: str = Field(pattern=_NAME)
    can_decide: bool = False


class EditUser(Request):
    password: str | None = None
    enabled: bool | None = None
    can_decide: bool | None = None


class AddOrganization(Request):
    organization_id: str = Field(pattern=_NAME)
    name: str = Field(min_length=1, max_length=128)
    boxes: list[str]


class EditOrganization(Request):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    boxes: list[str] | None = None
    enabled: bool | None = None


def forbid():
    return AccessError(403, "forbidden", "无权管理此账号或企业")


def _organizations(conn, actor, action, key, data, registry):
    if actor.role != "platform_admin":
        raise forbid()
    if action == "list_organizations":
        rows = conn.execute(
            "SELECT organization_id,name,enabled,boxes FROM beeos_identity_organization ORDER BY name"
        ).fetchall()
        return {
            "organizations": [
                {**row, "boxes": [box for box in row["boxes"] if box in registry]}
                for row in rows
            ],
            "available_boxes": sorted(registry),
        }
    creating = action == "create_organization"
    request = (AddOrganization if creating else EditOrganization).model_validate(data)
    if creating:
        key = request.organization_id
    elif request.enabled is False and key == actor.organization:
        raise AccessError(409, "conflict", "不能停用自己所属的企业")
    boxes = request.boxes
    if boxes is not None and (
        set(boxes) - set(registry) or set(boxes) != permitted_boxes(key, boxes)
    ):
        raise AccessError(
            400, "invalid_target", "企业不能使用所选盒子，请核对外部系统的组织绑定"
        )
    name = request.name.strip() if request.name is not None else None
    if name == "":
        raise AccessError(400, "invalid_request", "请输入企业名称")
    if creating:
        conn.execute(
            "INSERT INTO beeos_identity_organization (organization_id,name,boxes) VALUES (%s,%s,%s)",
            (key, name, boxes),
        )
    else:
        updated = conn.execute(
            """UPDATE beeos_identity_organization SET name=COALESCE(%s,name),
            boxes=COALESCE(%s,boxes),enabled=COALESCE(%s,enabled),updated_at=now()
            WHERE organization_id=%s""",
            (name, boxes, request.enabled, key),
        )
        if not updated.rowcount:
            raise not_found()
        if request.enabled is False:
            conn.execute(
                """DELETE FROM beeos_identity_session WHERE user_id IN
                (SELECT user_id FROM beeos_identity_user WHERE organization_id=%s)""",
                (key,),
            )
    return {"ok": True}


def _users(conn, actor, action, key, data):
    platform = actor.role == "platform_admin"
    if not platform and actor.role != "org_admin":
        raise forbid()
    if action == "list_users":
        rows = conn.execute(
            """SELECT u.user_id,u.username,u.role,u.organization_id,
                    o.name AS organization_name,u.enabled,(u.can_decide OR u.role<>'member') AS can_decide,u.must_change_password
                FROM beeos_identity_user u JOIN beeos_identity_organization o USING (organization_id)
                WHERE %s OR (u.organization_id=%s AND u.role<>'platform_admin')
                ORDER BY o.name, u.username""",
            (platform, actor.organization),
        ).fetchall()
        return {"users": rows}
    if action == "create_user":
        add = AddUser.model_validate(data)
        if not platform and (
            add.organization_id != actor.organization or add.role != "member"
        ):
            raise forbid()
        if not conn.execute(
            "SELECT 1 FROM beeos_identity_organization WHERE organization_id=%s AND enabled",
            (add.organization_id,),
        ).fetchone():
            raise not_found()
        conn.execute(
            """INSERT INTO beeos_identity_user(user_id,username,organization_id,role,password_hash,
            can_decide,must_change_password) VALUES (%s,%s,%s,%s,%s,%s,true)""",
            (
                str(uuid4()),
                add.username.lower(),
                add.organization_id,
                add.role,
                hash_password(add.password),
                add.can_decide or add.role == "org_admin",
            ),
        )
    else:
        edit = EditUser.model_validate(data)
        target = conn.execute(
            """SELECT role,organization_id FROM beeos_identity_user
            WHERE user_id=%s AND (%s OR (organization_id=%s AND role='member')) FOR UPDATE""",
            (key, platform, actor.organization),
        ).fetchone()
        if not target:
            raise not_found()
        if target["role"] == "platform_admin" or actor.subject == key:
            raise forbid()
        password = hash_password(edit.password) if edit.password is not None else None
        reset = password is not None
        conn.execute(
            """UPDATE beeos_identity_user SET enabled=COALESCE(%s,enabled),
            can_decide=CASE WHEN role='org_admin' THEN true ELSE COALESCE(%s,can_decide) END,
            password_hash=COALESCE(%s,password_hash), must_change_password=must_change_password OR %s,
            failed_attempts=CASE WHEN %s THEN 0 ELSE failed_attempts END,
            locked_until=CASE WHEN %s THEN NULL ELSE locked_until END,updated_at=now()
            WHERE user_id=%s""",
            (edit.enabled, edit.can_decide, password, reset, reset, reset, key),
        )
        if reset or edit.enabled is False:
            conn.execute("DELETE FROM beeos_identity_session WHERE user_id=%s", (key,))
    return {"ok": True}


def manage(db, actor, action, key, data, registry):
    try:
        with db.transaction() as conn:
            if action.endswith(("_organization", "_organizations")):
                return _organizations(conn, actor, action, key, data, registry)
            return _users(conn, actor, action, key, data)
    except UniqueViolation:
        raise AccessError(409, "conflict", "账号或企业编号已存在") from None
