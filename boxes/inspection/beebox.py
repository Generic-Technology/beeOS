"""逐文件比对发布包与验收版本。"""

from core import assemble
from core.beebox import BoxDeclaration
from delivery.definitions import computers, contract

from .beeline import COMPONENTS
from .internal.schemas import ALL_SCHEMAS

DECLARATION = BoxDeclaration(**contract("inspection"))
BOX = assemble(DECLARATION, COMPONENTS, schemas=ALL_SCHEMAS)
COMPUTERS = computers("inspection")
