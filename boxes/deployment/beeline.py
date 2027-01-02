"""本地发布的执行步骤。"""

from pathlib import Path

from delivery import workspace
from delivery.definitions import component
from delivery.stages import worker


def deployment(folder: Path, result: dict) -> dict:
    checksum = workspace.publish(folder, result["source_sha256"])
    result.update(
        archive_sha256=checksum, summary="已归档通过验收的源码，等待发布包巡检"
    )
    return result


COMPONENTS = [component("deployment", worker("deployment", deployment))]
