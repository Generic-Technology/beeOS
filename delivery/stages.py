"""交接检查与统一的阶段失败结果。"""

from zipfile import BadZipFile

from . import workspace


def worker(stage, operation):
    def run(payload):
        previous = payload["previous"]
        steps = previous["steps"]
        if (
            not previous["ok"]
            or stage not in steps
            or steps.index(stage) < 1
            or (steps[steps.index(stage) - 1] != previous["stage"])
        ):
            raise ValueError("缺少已验收的前序交付")
        result = dict(previous, stage=stage)
        try:
            folder = workspace.project(result["tenant"], result["project_id"])
            return operation(folder, result)
        except (OSError, BadZipFile):
            return dict(
                result,
                ok=False,
                summary="无法读写工程或发布包，请检查文件完整性和目录权限",
            )
        except (RuntimeError, ValueError) as exc:
            return dict(result, ok=False, summary=str(exc))

    return run
