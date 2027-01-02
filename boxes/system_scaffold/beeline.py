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
        if result.get("base_id"):
            workspace.copy(folder / "seed", source, result["source_sha256"])
            changes = scaffold.update(
                source,
                profile=result["profile"],
                dry_run=False,
                preview_sha256=result.get("preview_sha256"),
            )
            result["changed_files"] = changes["created"] + changes["updated"]
            summary = f"增量更新新增 {len(changes['created'])} 个文件，修改 {len(changes['updated'])} 个文件"
        else:
            manifest = scaffold.generate(
                source,
                name=result["name"],
                template=result["template"],
                project_id=result["project_id"],
                profile=result.get("profile"),
            )
            result["scaffold_version"] = manifest["scaffold_version"]
            summary = "已按模板生成工程"
        files = snapshot(source)
        result.update(
            source_sha256=workspace.digest(files),
            summary=f"{summary}，共 {len(files)} 个文件，尚未执行独立验收",
        )
        source.rename(folder / ("seed" if result["customize"] else "source"))
    if result["goal"] == "generate":
        workspace.mark_available(folder, result)
    return result


COMPONENTS = [component("system_scaffold", worker("system_scaffold", system_scaffold))]
