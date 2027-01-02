"""按业务需求定制源码并执行开发自检。"""

from core import assemble
from core.beebox import BoxDeclaration
from delivery.definitions import computers, contract

from .beeline import COMPONENTS
from .internal.schemas import ALL_SCHEMAS

DECLARATION = BoxDeclaration(**contract("development"))
BOX = assemble(DECLARATION, COMPONENTS, schemas=ALL_SCHEMAS)
COMPUTERS = computers("development")
