"""项目档案盒。接入层通过 BOX 和 COMPUTERS 注册整只盒子。"""

import sys as _sys

from core import Beeline
from core.beebox import BeeBoxDefinition
from runtime.execution.runner import HandlerRunner

# 旧包名继续指向相同的模块，避免重复装配或绕过对外部调用的替换。
from . import beebox as definition
from .beebox import BOX, DECLARATION
from .beeline import COMPONENTS
from .integrations import intranet, publish
from .internal import handlers as runner
from .internal import measure, schemas
from .internal.measure import COMPUTERS
from .internal.schemas import ALL_SCHEMAS

_sys.modules.update({
    f"{__name__}.definition": definition,
    f"{__name__}.runner": runner,
    f"{__name__}.schemas": schemas,
    f"{__name__}.measure": measure,
    f"{__name__}.intranet": intranet,
    f"{__name__}.publish": publish,
})

ASSEMBLED = BOX
PROJECT_ARCHIVE_BOX = BOX.definition
PROJECT_ARCHIVE_BEELINE = BOX.beeline
PROJECT_ARCHIVE_HANDLERS = runner.PROJECT_ARCHIVE_HANDLERS = runner.HANDLERS
RUNNER = runner.RUNNER = HandlerRunner(BOX.handlers, owner=BOX.definition.id)


def get_definition() -> BeeBoxDefinition:
    return BOX.definition


def get_beeline() -> Beeline:
    return BOX.beeline


__all__ = [
    "ALL_SCHEMAS",
    "ASSEMBLED",
    "BOX",
    "COMPONENTS",
    "COMPUTERS",
    "DECLARATION",
    "PROJECT_ARCHIVE_BEELINE",
    "PROJECT_ARCHIVE_BOX",
    "PROJECT_ARCHIVE_HANDLERS",
    "RUNNER",
    "get_beeline",
    "get_definition",
]
