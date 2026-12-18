"""Dashboard cleanup is unavailable until a retention-safe workflow is authorized."""
from types import SimpleNamespace

import pytest

from project_guardian.ui_control_panel import UIControlPanel


@pytest.mark.parametrize("contained,host,peer,identity,status,error", [
    (True, "127.0.0.1", "127.0.0.1", "missing", 403, "contained_immutable"),
    (True, "127.0.0.1", "127.0.0.1", "valid", 403, "contained_immutable"),
    (True, "::1", "::1", "valid", 403, "contained_immutable"),
    (True, "127.0.0.1", "192.0.2.3", "valid", 403, "contained_immutable"),
    (False, "0.0.0.0", "127.0.0.1", "valid", 403, "forbidden"),
    (False, "127.0.0.1", "192.0.2.3", "valid", 403, "forbidden"),
    (False, "127.0.0.1", "127.0.0.1", "missing", 401, "unauthorized"),
    (False, "127.0.0.1", "127.0.0.1", "wrong_token", 401, "unauthorized"),
    (False, "127.0.0.1", "127.0.0.1", "wrong_identity", 401, "unauthorized"),
    (False, "127.0.0.1", "127.0.0.1", "valid", 403, "retention_policy_unavailable"),
])
@pytest.mark.parametrize("payload", ["{}", '{"max_memories":1,"keep_recent_days":0,"confirm":true}', "not-json"])
def test_cleanup_denied_before_memory_access(contained, host, peer, identity, status, error, payload):
    accesses = []

    class Owner:
        config = {"contained_startup": contained, "autonomy_config": {"enabled": True}}

        @property
        def memory(self):
            accesses.append("memory")
            return SimpleNamespace(consolidate=lambda **kw: accesses.append(("consolidate", kw)))

    panel = UIControlPanel(orchestrator=Owner(), host=host, port=5000)
    accesses.clear()
    headers = {"X-Forwarded-For": "127.0.0.1", "X-Real-IP": "::1"}
    if identity != "missing":
        headers.update({
            "X-Elysia-Identity": "wrong" if identity == "wrong_identity" else "dashboard-operator",
            "X-Elysia-Token": "wrong" if identity == "wrong_token" else panel._dashboard_operator_token(),
        })
    response = panel.app.test_client().post(
        "/api/memory/cleanup", data=payload, content_type="application/json",
        headers=headers, environ_base={"REMOTE_ADDR": peer},
    )
    assert accesses == [], "denied cleanup accessed memory"
    assert response.status_code == status
    body = response.get_json()
    assert body["success"] is False and body["error"] == error
    assert body.get("executed", False) is False


def test_dashboard_does_not_offer_cleanup_action():
    panel = UIControlPanel(
        orchestrator=SimpleNamespace(config={"contained_startup": True}),
        host="127.0.0.1", port=5000,
    )
    response = panel.app.test_client().get("/")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "/api/memory/cleanup" not in html
    assert "cleanupMemory(" not in html
