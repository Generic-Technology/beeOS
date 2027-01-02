"""在干净的工程副本上独立构建和验证。"""

from core import assemble
from core.beebox import BoxDeclaration
from delivery.definitions import computers, contract

from .beeline import COMPONENTS
from .internal.schemas import ALL_SCHEMAS

DECLARATION = BoxDeclaration(**contract("verification"))
BOX = assemble(DECLARATION, COMPONENTS, schemas=ALL_SCHEMAS)
COMPUTERS = computers("verification")
