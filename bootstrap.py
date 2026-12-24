"""BeeOS 装配入口。加载显式启用的业务盒子，创建可注入的运行时服务。"""

from __future__ import annotations

import os
from collections.abc import Iterable
from importlib import import_module
from pathlib import Path

from boxes.enabled import ENABLED_BOXES
from runtime.catalog import BoxCatalog
from runtime.persistence.cas import ARTIFACT_DIR_ENV, ContentAddressedStore
from runtime.persistence.database import Database
from runtime.registry import BoxRegistry
from runtime.service import RuntimeService


def build_registry(modules: Iterable[str] = ENABLED_BOXES) -> BoxRegistry:
    return BoxRegistry(import_module(f"boxes.{name}") for name in modules)


registry = build_registry()
catalog = BoxCatalog(registry)
resolve_box_binding = registry.resolve_box_binding


def create_runtime_service(
    *,
    database: Database | None = None,
    artifact_store: ContentAddressedStore | None = None,
    registry: BoxRegistry = registry,
) -> RuntimeService:
    """按指定注册表装配服务，调用时才读取未显式提供的数据库和存储配置。"""
    if database is None:
        database = Database.from_env()
    if artifact_store is None:
        root = os.environ.get(ARTIFACT_DIR_ENV, "").strip()
        if root:
            artifact_store = ContentAddressedStore(root=Path(root))
    return RuntimeService(database, registry.resolve_box_binding, artifact_store)
