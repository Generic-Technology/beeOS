"""企业资产领域支持。

首期资产由履约结果投影得到，数据库中的结果记录仍然是事实来源。
"""

from .projection import ASSET_TYPES, project_result_asset

__all__ = ["ASSET_TYPES", "project_result_asset"]
