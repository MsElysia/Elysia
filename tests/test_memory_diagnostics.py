"""Memory writes must not repeat their payload in local diagnostics."""
import logging

from project_guardian.restricted_runtime_adapter import (
    API_PREFIX, OPERATOR_FACT_PERMISSIONS, LocalPrincipal, RestrictedRuntimeAdapter,
)


def test_save_and_correction_are_private(tmp_path, capsys, caplog):
    caplog.set_level(logging.DEBUG)
    path = str(tmp_path / "memory.json")
    principal = LocalPrincipal("dashboard-operator", "offline", OPERATOR_FACT_PERMISSIONS)
    headers = {"X-Elysia-Identity": principal.identity, "X-Elysia-Token": principal.token}

    def reopen():
        return RestrictedRuntimeAdapter(principals=[principal], memory_filepath=path)

    adapter = reopen()
    route = API_PREFIX + "/facts"
    old, new = "Canary oak parcel.", "Canary birch parcel."
    saved = adapter.handle("POST", route, headers, {"statement": old})
    assert saved.status == 201
    source = saved.body["fact"]["fact_id"]
    result = adapter.handle("POST", route + f"/{source}/corrections", headers, {"statement": new})
    assert result.status == 200 and result.body["persistence_verified"]
    current, = reopen().current_fact_snapshots(verify_primary=True)
    assert (current["fact_id"], current["revision"], current["statement"]) == (source, 2, new)
    out, err = capsys.readouterr()
    for channel in (out, err, caplog.text):
        assert all(marker not in channel for marker in (old, new, source))
