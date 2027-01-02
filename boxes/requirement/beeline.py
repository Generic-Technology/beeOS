"""需求规划的执行步骤。"""

from uuid import uuid4

from delivery.definitions import component
from delivery.plan import STEPS, Request


def requirement(payload: dict) -> dict:
    spec = Request.model_validate({k: v for k, v in payload.items() if k != "tenant"})
    steps = spec.steps()
    return dict(
        payload,
        ok=True,
        project_id=uuid4().hex,
        stage="requirement",
        steps=steps,
        summary=" → ".join(STEPS[key][0] for key in steps),
    )


COMPONENTS = [component("requirement", requirement)]
