"""构建验收的执行步骤。"""

from pathlib import Path
from tempfile import TemporaryDirectory

from delivery import coding, scaffold, workspace
from delivery.definitions import component
from delivery.stages import worker


def verification(folder: Path, result: dict) -> dict:
    if result["customize"]:
        coding.ensure_configured()
    with TemporaryDirectory(prefix="ibuild-verification-") as temp:
        clean = workspace.copy(
            folder / "source", Path(temp) / "source", result["source_sha256"]
        )
        result.update(scaffold.verify(clean))
    if result["ok"]:
        workspace.validated(folder / "source", result["source_sha256"])
        workspace.mark_available(folder, result)
    return result


COMPONENTS = [component("verification", worker("verification", verification))]
