"""发布包巡检的执行步骤。"""

from pathlib import Path

from delivery import workspace
from delivery.definitions import component
from delivery.stages import worker


def inspection(folder: Path, result: dict) -> dict:
    count = workspace.inspect(folder, result)
    result["summary"] = f"发布包中 {count} 个文件均与验收版本一致，可下载源码"
    return result


COMPONENTS = [component("inspection", worker("inspection", inspection))]
