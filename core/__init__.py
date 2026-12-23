"""BeeOS 的公共定义。BeeBox 通过 Contract 承诺交付内容，通过 Beeline 描述执行步骤。"""

import sys as _sys

from . import beebox, beeline
from .beebox import BeeBox, assemble
from .beeline import Beeline
from .contract import Contract
from .internal import conditions, metrics, plugins, validation

__all__ = ["BeeBox", "Contract", "Beeline", "assemble"]

# 兼容旧盒子的导入路径。别名共享同一批模型、插件注册表和上下文。
models = scaffold = beebox
beeline_models = beeline
decl_checks = validation
_sys.modules.update({
    f"{__name__}.models": models,
    f"{__name__}.scaffold": scaffold,
    f"{__name__}.beeline_models": beeline_models,
    f"{__name__}.decl_checks": decl_checks,
    f"{__name__}.conditions": conditions,
    f"{__name__}.metrics": metrics,
    f"{__name__}.plugins": plugins,
})
