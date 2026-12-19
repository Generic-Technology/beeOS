"""runtime.persistence.errors - 持久化层异常

每种失败说清是哪一类，调用方才能决定是回 400、409 还是 500，
以及要不要重试。不合并成一个万能异常。
"""

from __future__ import annotations


class PersistenceError(Exception):
    """持久化层基类异常"""


class DatabaseUrlMissing(PersistenceError):
    """没有配置 `BEEOS_DATABASE_URL`"""


class MigrationFileError(PersistenceError):
    """迁移文件命名不合规或版本号重复"""


class MigrationChecksumMismatch(MigrationFileError):
    """已应用的迁移文件内容被改动（与 schema_version 记录的摘要不符）"""


class OrderLockBusy(PersistenceError):
    """同一履约单已有别的执行者持有互斥锁"""


class OrderNotFound(PersistenceError, LookupError):
    """找不到履约单"""


class TaskNotFound(PersistenceError, LookupError):
    """找不到任务"""


class ItemNotFound(PersistenceError, LookupError):
    """找不到任务子项"""


class BoxResolutionError(PersistenceError):
    """按 (box_id, box_task) 解析履约目标或版本失败"""


class StateConflict(PersistenceError):
    """状态不允许该操作，或乐观锁版本不匹配"""


class IntakeError(ValueError):
    """单盒直投入口的请求不符合入口契约"""


class ArtifactStoreError(PersistenceError):
    """对象存储异常"""


class ArtifactStoreUnavailable(ArtifactStoreError):
    """内容超过内联阈值、需要写入 CAS，但没有配置对象存储"""


class ArtifactMissing(ArtifactStoreError):
    """CAS 中的对象不存在"""


class ArtifactCorrupt(ArtifactStoreError):
    """CAS 中的对象摘要或大小与引用不符"""
