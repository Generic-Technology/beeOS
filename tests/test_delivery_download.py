"""通过实际 HTTP 接口检查交付包的权限、巡检状态和完整性。"""

import json
from unittest.mock import Mock
from uuid import uuid4

from access.cli import main
from access.identity import authenticate
from access.service import AccessService
from delivery import workspace
from tests.test_access import credential, headers, server


def test_order_package_download(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("BEEOS_DELIVERY_ROOT", str(tmp_path))
    monkeypatch.setenv("BEEOS_ORGANIZATION", "test")
    monkeypatch.setenv(
        "BEEOS_ACCESS_PRINCIPALS",
        json.dumps(
            [
                credential("owner", ["read"]),
                credential("admin", ["read"], all_tasks=True),
                credential("other", ["submit"]),
            ]
        ),
    )
    owner = authenticate(headers("owner")["Authorization"]).owner
    project_id, order = uuid4().hex, str(uuid4())
    tenant = workspace.tenant_id(owner)
    folder = workspace.project(tenant, project_id)
    source = folder / "source"
    source.mkdir(parents=True)
    (source / "README.md").write_text("test project")
    digest = workspace.digest(workspace.snapshot(source))
    archive = workspace.publish(folder, digest)
    artifact = {
        "ok": True,
        "stage": "inspection",
        "tenant": tenant,
        "project_id": project_id,
        "archive_sha256": archive,
        "source_sha256": digest,
    }
    assert workspace.inspect(folder, artifact) == 1
    record = {
        "status": "completed",
        "acceptance_status": "accepted",
        "box_id": "inspection_box",
        "artifact": artifact,
    }
    reader = Mock()
    monkeypatch.setattr(AccessService, "reader", reader)
    path = f"/api/v1/orders/{order}/package"
    url = path + "?download=1"
    with server() as api:
        assert api.get(url, headers=headers("unknown")).status_code == 401
        assert api.get(url, headers=headers("other")).status_code == 403
        reader.get_order_record.assert_not_called()
        reader.get_order_record.return_value = record
        assert api.get(url, headers=headers("admin")).status_code == 404
        response = api.get(url)
        reader.get_order_record.assert_called_with(order)
        assert response.status_code == 200
        assert response.content == (folder / "release.zip").read_bytes()
        assert response.headers["Content-Type"] == "application/zip"
        assert (
            response.headers["Content-Disposition"]
            == f'attachment; filename="{project_id}.zip"'
        )
        assert response.headers["Cache-Control"] == "no-store"
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["X-Request-ID"]
        monkeypatch.setenv("BEEOS_API_URL", str(api.base_url))
        monkeypatch.setenv("BEEOS_ACCESS_TOKEN", "test-token-owner")
        assert main(["get_order_package", "--id", order]) == 0
        output = capsys.readouterr()
        assert json.loads(output.out) == {
            "filename": f"{project_id}.zip",
            "size": len(response.content),
            "archive_sha256": archive,
        }
        assert response.headers["X-Request-ID"] in output.err
        assert tenant not in output.err and "test-token-owner" not in output.err
        for inaccessible in (
            None,
            dict(record, status="failed"),
            dict(record, acceptance_status="rejected"),
            dict(record, box_id="release_box"),
            dict(record, artifact=None),
            dict(record, artifact=dict(artifact, ok=False)),
            dict(record, artifact=dict(artifact, stage="release")),
            dict(record, artifact=dict(artifact, project_id="bad\r\nheader")),
        ):
            reader.get_order_record.return_value = inaccessible
            refused = api.get(url)
            assert refused.status_code == 404 and refused.json()["code"] == "not_found"
            assert "Content-Disposition" not in refused.headers
        reader.get_order_record.return_value = record
        (folder / "release.zip").write_bytes(b"tampered")
        assert api.get(url).status_code == 404
        assert api.get(path).status_code == 404
