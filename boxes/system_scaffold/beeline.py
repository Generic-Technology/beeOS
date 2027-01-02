"""系统生成的执行步骤。"""

from pathlib import Path
from tempfile import TemporaryDirectory

from delivery import scaffold, workspace
from delivery.definitions import component
from delivery.stages import worker
from delivery.tree import snapshot


def system_scaffold(folder: Path, result: dict) -> dict:
    folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    with TemporaryDirectory(dir=folder) as temp:
        source = Path(temp) / "generated"
        manifest = scaffold.generate(
            source,
            name=result["name"],
            template=result["template"],
            project_id=result["project_id"],
        )
        files = snapshot(source)
        result.update(
            source_sha256=workspace.digest(files),
            scaffold_version=manifest["scaffold_version"],
            summary=f"已按模板生成 {len(files)} 个文件，尚未执行独立验收",
        )
        source.rename(folder / ("seed" if result["customize"] else "source"))
    if result["goal"] == "generate":
        workspace.mark_available(folder, result)
    return result


COMPONENTS = [component("system_scaffold", worker("system_scaffold", system_scaffold))]
