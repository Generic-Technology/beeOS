"""已有系统分析的执行步骤。"""

from pathlib import Path
from tempfile import TemporaryDirectory

from delivery import workspace
from delivery.definitions import component
from delivery.stages import worker


def system_analysis(folder: Path, result: dict) -> dict:
    tenant, base_id = result["tenant"], result["base_id"]
    info = workspace.base(tenant, base_id, result["template"])
    folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    with TemporaryDirectory(dir=folder) as temp:
        source = workspace.project(tenant, base_id) / "source"
        seed = workspace.copy(source, Path(temp) / "seed", info["source_sha256"])
        seed.rename(folder / "seed")
    result.update(
        info,
        summary=f"已核对 {result['template']} 工程并创建独立开发副本，原工程保持不变",
    )
    return result


COMPONENTS = [component("system_analysis", worker("system_analysis", system_analysis))]
