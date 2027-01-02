"""功能开发的执行步骤。"""

from pathlib import Path
from tempfile import TemporaryDirectory

from delivery import coding, scaffold, workspace
from delivery.definitions import component
from delivery.stages import worker
from delivery.tree import snapshot


def development(folder: Path, result: dict) -> dict:
    coding.ensure_configured()
    with TemporaryDirectory(dir=folder) as temp:
        candidate = workspace.copy(
            folder / "seed", Path(temp) / "candidate", result["source_sha256"]
        )
        report = coding.develop(
            candidate, requirement=result["requirement"], check=scaffold.verify
        )
        result.update(report)
        if report["ok"]:
            result["source_sha256"] = workspace.digest(snapshot(candidate))
            candidate.rename(folder / "source")
    return result


COMPONENTS = [component("development", worker("development", development))]
