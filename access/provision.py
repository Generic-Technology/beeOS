"""供平台运维在服务端执行。输入从标准输入读取，命令行不接收密码或令牌。"""

from __future__ import annotations

import argparse
import hashlib
import json
import secrets
import sys
from typing import Annotated, Literal
from uuid import UUID, uuid4

import psycopg
from pydantic import Field, SecretStr

from runtime.persistence.database import Database
from runtime.persistence.errors import DatabaseUrlMissing

from .contract import PERMISSIONS, AccessError
from .identity import permitted_boxes
from .models import Request
from .sessions import hash_password

Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]{3,64}$")]


class Account(Request):
    username: Identifier
    role: Literal["platform_admin", "org_admin", "member"]
    password: SecretStr


class TaskReference(Request):
    task_id: UUID
    biz_id: str = Field(min_length=1)


class Init(Request):
    organization_id: Identifier
    name: str = Field(min_length=1, max_length=128)
    boxes: list[str] = Field(min_length=1)
    users: list[Account] = Field(min_length=1)
    tasks: list[TaskReference] = Field(default_factory=list)


class IssueKey(Request):
    organization_id: Identifier
    name: str = Field(min_length=1, max_length=128)
    source: Literal["agent", "system"]
    permissions: list[str] = Field(min_length=1)
    boxes: list[str] = Field(min_length=1)


class RevokeKey(Request):
    organization_id: Identifier
    key_id: str = Field(min_length=1)


def _require(ok, message):
    if not ok:
        raise AccessError(400, "provision_failed", message)


def _check_boxes(organization_id, boxes):
    from bootstrap import registry

    _require(
        len(boxes) == len(set(boxes))
        and set(boxes) <= registry.keys()
        and set(boxes) == permitted_boxes(organization_id, boxes),
        "请核对启用盒子清单",
    )


def _assign(conn, ref: TaskReference, org: str, boxes: list[str]) -> bool:
    task = conn.execute(
        """SELECT organization_id, creator_id, creator_type, biz_source,
                  task_ext_json->>'request_scope' AS scope
           FROM beeos_task WHERE task_id=%s AND biz_id=%s AND NOT is_deleted FOR UPDATE""",
        (ref.task_id, ref.biz_id),
    ).fetchone()
    _require(task, "未找到与任务 ID 和业务编号同时匹配的历史任务")
    _require(task["organization_id"] in (None, org), "任务已归属其他企业")
    _require(
        not task["scope"] or task["scope"].partition(":")[0] == org,
        "历史来源与企业冲突",
    )
    creator = {"human": "user", "agent": "agent", "system": "system"}[
        task["biz_source"]
    ]
    _require(
        task["creator_id"] is None and task["creator_type"] in (None, creator),
        "仅允许为未明确创建人的历史任务补录组织",
    )
    # 同时核对任务图和履约单。避免把同一任务的其他盒子带给新组织。
    rows = conn.execute(
        """SELECT beebox_id FROM beeos_task_item WHERE task_id=%s
           UNION SELECT beebox_id FROM beeos_task_fulfillment_order WHERE task_id=%s""",
        (ref.task_id, ref.task_id),
    ).fetchall()
    _require(
        rows and all(row["beebox_id"] in boxes for row in rows),
        "历史任务的盒子不在组织范围内",
    )
    if task["organization_id"] is not None:
        return False
    conn.execute(
        """UPDATE beeos_task SET organization_id=%s, creator_type=%s,
                  updated_at=now(), version=version+1 WHERE task_id=%s""",
        (org, creator, ref.task_id),
    )
    return True


def initialize(db: Database, request: Init) -> dict:
    org = request.organization_id
    _check_boxes(org, request.boxes)
    _require(request.name.strip(), "企业名称不能为空")
    _require(
        len({u.username.lower() for u in request.users}) == len(request.users),
        "用户名重复",
    )
    _require(
        len({ref.task_id for ref in request.tasks}) == len(request.tasks),
        "任务 ID 重复",
    )
    created, assigned = [], []
    with db.transaction() as conn:
        conn.execute(
            """INSERT INTO beeos_identity_organization(organization_id,name,boxes) VALUES (%s,%s,%s)
               ON CONFLICT (organization_id) DO NOTHING""",
            (org, request.name, request.boxes),
        )
        existing = conn.execute(
            "SELECT name,boxes,enabled FROM beeos_identity_organization WHERE organization_id=%s FOR UPDATE",
            (org,),
        ).fetchone()
        _require(
            existing["enabled"]
            and existing["name"] == request.name
            and set(existing["boxes"]) == set(request.boxes),
            "企业已停用或名称、盒子清单冲突",
        )
        for ref in sorted(request.tasks, key=lambda r: r.task_id):
            if _assign(conn, ref, org, request.boxes):
                assigned.append(str(ref.task_id))
        for user in sorted(request.users, key=lambda u: u.username.lower()):
            username = user.username.lower()
            previous = conn.execute(
                """SELECT organization_id,role,enabled FROM beeos_identity_user
                   WHERE username=%s FOR UPDATE""",
                (username,),
            ).fetchone()
            if previous is not None:
                _require(
                    previous["enabled"]
                    and previous["organization_id"] == org
                    and previous["role"] == user.role,
                    "账号已停用或组织、角色冲突",
                )
                continue
            conn.execute(
                """INSERT INTO beeos_identity_user
                    (user_id, organization_id, username, password_hash, role, must_change_password)
                    VALUES (%s,%s,%s,%s,%s,true)""",
                (
                    str(uuid4()),
                    org,
                    username,
                    hash_password(user.password.get_secret_value()),
                    user.role,
                ),
            )
            created.append(username)
    return {
        "organization_id": org,
        "created_users": created,
        "assigned_tasks": assigned,
    }


def issue_key(db: Database, request: IssueKey) -> dict:
    _check_boxes(request.organization_id, request.boxes)
    _require(request.name.strip(), "机器凭证名称不能为空")
    _require(
        set(request.permissions) <= PERMISSIONS - {"inspect", "decide"},
        "机器凭证权限无效",
    )
    token, key_id = "bee_" + secrets.token_urlsafe(32), str(uuid4())
    with db.transaction() as conn:
        org = conn.execute(
            "SELECT boxes FROM beeos_identity_organization WHERE organization_id=%s AND enabled FOR SHARE",
            (request.organization_id,),
        ).fetchone()
        _require(
            org and set(request.boxes) <= set(org["boxes"]),
            "请核对组织、启用状态与盒子范围",
        )
        conn.execute(
            """INSERT INTO beeos_identity_api_key
               (key_id,organization_id,name,source,token_sha256,permissions,boxes)
               VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (
                key_id,
                request.organization_id,
                request.name,
                request.source,
                hashlib.sha256(token.encode()).hexdigest(),
                request.permissions,
                request.boxes,
            ),
        )
    return {"key_id": key_id, "token": token}


def revoke_key(db: Database, request: RevokeKey) -> dict:
    with db.transaction() as conn:
        updated = conn.execute(
            """UPDATE beeos_identity_api_key SET enabled=false WHERE key_id=%s AND organization_id=%s""",
            (request.key_id, request.organization_id),
        )
        _require(updated.rowcount == 1, "请核对机器凭证所属企业与编号")
    return {"key_id": request.key_id, "revoked": True}


_COMMANDS = {
    "init": (Init, initialize),
    "issue-key": (IssueKey, issue_key),
    "revoke-key": (RevokeKey, revoke_key),
}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=tuple(_COMMANDS))
    model, action = _COMMANDS[parser.parse_args(argv).command]
    try:
        request = model.model_validate_json(sys.stdin.read())
        result = action(Database.from_env(), request)
    except AccessError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except (ValueError, psycopg.Error, DatabaseUrlMissing):
        # 参数校验和数据库异常可能包含原始输入或连接串，禁止原样输出。
        print(
            "操作失败，请检查 JSON 字段、数据库连接、迁移版本和唯一键冲突",
            file=sys.stderr,
        )
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
