"""从指定模板生成可独立构建的工程。"""

from core import assemble
from core.beebox import BoxDeclaration
from delivery.definitions import computers, contract

from .beeline import COMPONENTS
from .internal.schemas import ALL_SCHEMAS

DECLARATION = BoxDeclaration(**contract("system_scaffold"))
BOX = assemble(DECLARATION, COMPONENTS, schemas=ALL_SCHEMAS)
COMPUTERS = computers("system_scaffold")
