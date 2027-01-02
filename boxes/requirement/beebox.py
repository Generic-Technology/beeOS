"""确定系统模板、交付范围和验收步骤。"""

from core import assemble
from core.beebox import BoxDeclaration
from delivery.definitions import computers, contract

from .beeline import COMPONENTS
from .internal.schemas import ALL_SCHEMAS

DECLARATION = BoxDeclaration(**contract("requirement"))
BOX = assemble(DECLARATION, COMPONENTS, schemas=ALL_SCHEMAS)
COMPUTERS = computers("requirement")
