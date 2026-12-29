"""A pending execution is never evidence of permission to initialize missing identity."""
import json
import os
import stat
from pathlib import Path

import pytest

from project_guardian import conversation_continuity as continuity
from project_guardian.conversation_continuity import ConversationStore, ContinuityError
from project_guardian.composition_outcome_feedback import OutcomeFeedbackStore
from project_guardian.local_memory_chat import LocalOllama
from test_synthesis_recovery import _prepared, _execute, _valid_draft, ScriptedModel
from test_synthesis_dashboard_recovery import _reload

EID = "exec_000000000000ff12"
ARGS = {"hourly_rate_usd": "40", "painters": 1, "days": 1, "hours_per_day": 2}
ERROR = "Pending execution state with missing identity storage; initialization refused"


def manifest(root):
    result = {}
    def visit(path):
        s = path.lstat()
        data = (os.readlink(path) if stat.S_ISLNK(s.st_mode) else
                path.read_bytes() if stat.S_ISREG(s.st_mode) else None)
        result[str(path.relative_to(root))] = (
            s.st_dev, s.st_ino, s.st_mode, s.st_nlink, s.st_size,
            s.st_mtime_ns, s.st_ctime_ns, data)
        if stat.S_ISDIR(s.st_mode) and not (
                getattr(s, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            for child in path.iterdir():
                visit(child)
    visit(root)
    return result


def make_marker(root, monkeypatch, kind):
    if kind == "legacy":
        store = ConversationStore(continuity.resolve_conversation_root(root))
        sibling = store.create(objective="Unaffected sibling")
        cid = store.create(objective="Calculate labor")["conversation_id"]
        state = store.commit_operator_task_state(
            cid, expected_revision=0, outstanding_steps=["Calculate labor"],
            next_safe_action="Calculate labor")["conversation"]
        sid = state["task_steps"][0]["step_id"]
        state = store.bind_operator_step(cid, step_id=sid,
            expected_revision=state["checkpoint_revision"],
            capability="calculator.labor", arguments=ARGS)["conversation"]
        path = store.root / cid / (EID + ".pending.json")
        real = os.replace
        def fail_record(src, dst):
            if Path(dst) == store.root / cid / "conversation.json":
                raise OSError("synthetic record fault")
            return real(src, dst)
        with monkeypatch.context() as m:
            m.setattr(os, "replace", fail_record)
            with pytest.raises(ContinuityError):
                store.execute_verified_bound_step(cid, step_id=sid,
                    expected_revision=state["checkpoint_revision"],
                    authorize_calculator=True, authorize_record_completion=True,
                    execution_id=EID)
        marker = json.loads(path.read_text())
        assert "phase" not in marker and marker["receipt"]["capability"] == "calculator.labor"
    else:
        store, cid, _, sid, state, sibling = _prepared(root, planned=True)
        path = store.root / cid / (EID + ".pending.json")
        outcome = store.outcome_store.path
        real = os.replace
        def fail_write(src, dst):
            if Path(dst) == outcome:
                raise OSError("synthetic feedback fault")
            if kind == "admitted" and Path(dst) == path:
                # Allow admission; fail the later verified receipt replace.
                if "receipt" in json.loads(Path(src).read_text()):
                    raise OSError("synthetic verified journal fault")
            return real(src, dst)
        model = ScriptedModel(_valid_draft())
        with monkeypatch.context() as m:
            m.setattr(os, "replace", fail_write)
            if kind == "admitted":
                with pytest.raises(ContinuityError, match="recoverable execution state"):
                    _execute(store, cid, sid, state, model, execution_id=EID)
            else:
                done = _execute(store, cid, sid, state, model, execution_id=EID)
                assert done["verified"]
        assert len(model.calls) == 1
        marker = json.loads(path.read_text())
        assert marker["phase"] == ("ADMITTED" if kind == "admitted" else "VERIFIED_RECEIPT")
        if kind == "admitted":
            assert "receipt" not in marker
        else:
            assert marker["receipt"] == done["receipt"]
    return store, cid, sid, state, sibling, path, marker


def remove_identity(store, missing, backup):
    primary = store.outcome_store.path
    bak = primary.with_suffix(".json.bak")
    if backup:
        bak.write_bytes(primary.read_bytes())
    elif bak.exists():
        bak.unlink()
    if "index" in missing:
        store._index_path().unlink()
    if "outcome" in missing:
        primary.unlink()


@pytest.mark.parametrize("kind", ["verified", "admitted", "legacy"])
@pytest.mark.parametrize("missing,backup", [
    ("index", False), ("outcome", False), ("index+outcome", False),
    ("outcome", True), ("index+outcome", True)])
def test_real_writer_missing_identity_refuses_before_writes(tmp_path, monkeypatch, kind, missing, backup):
    store, cid, sid, state, sibling, path, marker = make_marker(tmp_path, monkeypatch, kind)
    remove_identity(store, missing, backup)
    before = manifest(tmp_path)
    for _ in range(2):
        with pytest.raises(ContinuityError, match=ERROR):
            ConversationStore(store.root)
        assert manifest(tmp_path) == before
    observed = ConversationStore(store.root, initialize=False)
    assert observed.root == store.root
    assert manifest(tmp_path) == before


@pytest.mark.parametrize("kind,shape", [
    ("verified", "incomplete"), ("verified", "relabelled"), ("verified", "nan"),
    ("legacy", "missing-result"), ("legacy", "nan"), ("legacy", "valid"),
    ("verified", "duplicate"), ("verified", "escaped"), ("verified", "malformed"),
    ("verified", "unknown-name")])
@pytest.mark.parametrize("residue", ["primary", "tmp", "both", "sibling"])
def test_marker_contents_cannot_authorize_initialization(tmp_path, monkeypatch, kind, shape, residue):
    store, cid, sid, state, sibling, path, marker = make_marker(tmp_path, monkeypatch, kind)
    if kind == "verified" and shape in {"incomplete", "relabelled", "nan"}:
        # Match the prior rejected parser's legacy wrapper and explicit IDs,
        # with the original synthesis receipt relabelled or incomplete.
        marker = {key: marker[key] for key in ("schema", "step_id", "expected_revision", "receipt")}
        marker["receipt"]["capability"] = "calculator.labor"
        if shape != "relabelled":
            keys = ("execution_id", "step_id", "checkpoint_revision", "capability", "verified")
            marker["receipt"] = {key: marker["receipt"][key] for key in keys}
        if shape == "nan":
            marker["receipt"]["result"] = float("nan")
        text = json.dumps(marker)
    elif shape == "nan":
        marker["receipt"]["result"] = float("nan")
        text = json.dumps(marker)
    elif shape == "missing-result":
        assert "result" in marker["receipt"]
        marker["receipt"].pop("result")
        text = json.dumps(marker)
    elif shape == "duplicate":
        text = '{"receipt":{},"receipt":{}}'
    elif shape == "escaped":
        text = r'{"receipt":{},"recei\u0070t":{}}'
    elif shape == "malformed":
        text = "{not-json"
    else:
        text = json.dumps(marker)
    path.unlink()
    temp = path.with_suffix(".json.tmp")
    if temp.exists():
        temp.unlink()
    if shape == "unknown-name":
        path = path.with_name("unknown.pending.json")
    if residue == "sibling":
        path = store.root / sibling["conversation_id"] / path.name
    if residue != "tmp":
        path.write_text(text, encoding="utf-8")
    if residue in ("tmp", "both"):
        path.with_suffix(".json.tmp").write_text(text, encoding="utf-8")
    remove_identity(store, "index+outcome", False)
    before = manifest(tmp_path)
    with pytest.raises(ContinuityError, match=ERROR):
        ConversationStore(store.root)
    assert manifest(tmp_path) == before


@pytest.mark.parametrize("kind", ["verified", "admitted", "legacy"])
def test_intact_identity_keeps_existing_pending_behavior(tmp_path, monkeypatch, kind):
    store, cid, sid, state, sibling, journal, marker = make_marker(tmp_path, monkeypatch, kind)
    before = manifest(tmp_path)
    reopened = ConversationStore(store.root)
    assert len(reopened.list_conversations()) == 2
    assert reopened.get(sibling["conversation_id"]) == sibling
    assert manifest(tmp_path) == before  # Constructor remains read-only.
    model = ScriptedModel(_valid_draft())
    if kind == "verified":
        result = _execute(reopened, cid, sid, state, model, execution_id=EID)
        assert result["idempotent"] and not result["executed"]
        assert result["outcome_feedback_status"] == "recorded"
        rows = json.loads(reopened.outcome_store.path.read_text())["entries"]
        assert sum(row["receipt_id"] == EID for row in rows) == 1
        assert not journal.exists()
        allowed = {str(p.relative_to(tmp_path)) for p in (
            journal, journal.parent, reopened.outcome_store.root,
            reopened.outcome_store.path, reopened.outcome_store.path.with_suffix(".json.bak"),
            reopened.outcome_store.path.with_suffix(".json.tmp"))}
        after = manifest(tmp_path)
        assert {k:v for k,v in before.items() if k not in allowed} == {
            k:v for k,v in after.items() if k not in allowed}
        replay = _execute(ConversationStore(store.root), cid, sid, state, model, execution_id=EID)
        assert replay["outcome_feedback_status"] == "recorded" and not replay["executed"]
        assert manifest(tmp_path) == after
    elif kind == "admitted":
        with pytest.raises(ContinuityError, match="unresolved pending"):
            _execute(reopened, cid, sid, state, model, execution_id=EID)
    else:
        with pytest.raises(ContinuityError, match="unresolved pending"):
            reopened.execute_verified_bound_step(cid, step_id=sid,
                expected_revision=state["checkpoint_revision"],
                authorize_calculator=True, authorize_record_completion=True, execution_id=EID)
    assert not model.calls
    if kind != "verified":
        assert manifest(tmp_path) == before


@pytest.mark.parametrize("kind", ["verified", "legacy"])
@pytest.mark.parametrize("missing", ["index", "outcome", "index+outcome"])
def test_normal_http_routes_refuse_without_execution(tmp_path, monkeypatch, kind, missing):
    store, cid, sid, state, sibling, path, marker = make_marker(tmp_path, monkeypatch, kind)
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "synthetic-identity-fence")
    def deny(*args, **kwargs):
        pytest.fail("unexpected model work")
    monkeypatch.setattr(LocalOllama, "generate", deny)
    client = _reload(tmp_path)
    remove_identity(store, missing, True)
    before = manifest(tmp_path)
    prefix = "/api/conversations"
    payload = {"expected_revision": state["checkpoint_revision"], "execution_id": EID,
               "authorize_record_completion": True,
               ("authorize_calculator" if kind == "legacy" else "authorize_compose_synthesize"): True}
    for _ in range(2):
        requests = [("GET", prefix, None), ("POST", prefix + "/" + cid + "/resume", {}),
                    ("POST", prefix + "/" + cid + "/task-steps/" + sid + "/execute", payload)]
        for method, url, body in requests:
            response = client.open(url, method=method, json=body)
            result = response.get_json()
            assert isinstance(result, dict), (url, response.status_code)
            assert response.status_code >= 400 and result["success"] is False
            assert result["error"] == ERROR
            assert not result.get("executed") and not result.get("saved")
            assert not result.get("authorization_inherited")
            assert manifest(tmp_path) == before


def test_clean_and_injected_compatibility(tmp_path, monkeypatch):
    root = continuity.resolve_conversation_root(tmp_path / "fresh")
    before = manifest(tmp_path)
    ConversationStore(root, initialize=False)
    assert manifest(tmp_path) == before
    normal = ConversationStore(root)
    assert normal.list_conversations() == []
    normal._index_path().unlink()
    normal.outcome_store.path.unlink()
    bak = normal.outcome_store.path.with_suffix(".json.bak")
    if bak.exists():
        bak.unlink()
    assert ConversationStore(root).list_conversations() == []
    store, cid, sid, state, sibling, path, marker = make_marker(tmp_path / "pending", monkeypatch, "legacy")
    injected = OutcomeFeedbackStore(tmp_path / "independent")
    store.outcome_store.path.unlink()
    before = manifest(tmp_path)
    assert ConversationStore(store.root, outcome_store=injected).outcome_store is injected
    assert manifest(tmp_path) == before
    store._index_path().unlink()
    before = manifest(tmp_path)
    with pytest.raises(ContinuityError, match=ERROR):
        ConversationStore(store.root, outcome_store=injected)
    assert manifest(tmp_path) == before


def test_enumeration_uncertainty_refuses_before_writes(tmp_path, monkeypatch):
    store, cid, sid, state, sibling, path, marker = make_marker(tmp_path, monkeypatch, "verified")
    remove_identity(store, "index+outcome", False)
    before = manifest(tmp_path)
    actual = Path.iterdir
    def fail(self):
        if self == path.parent:
            raise PermissionError("synthetic private path")
        return actual(self)
    with monkeypatch.context() as m:
        m.setattr(Path, "iterdir", fail)
        with pytest.raises(ContinuityError, match="Cannot inspect conversation storage layout"):
            ConversationStore(store.root)
    assert manifest(tmp_path) == before


@pytest.mark.parametrize("redirect", ["journal-symlink", "journal-hardlink", "sibling-directory"])
def test_redirected_residue_refuses_before_initialization(tmp_path, monkeypatch, redirect):
    from test_conversation_store_containment import link
    root = tmp_path / "contained"
    store, cid, sid, state, sibling, path, marker = make_marker(root, monkeypatch, "legacy")
    unrelated = tmp_path / "sentinel"
    unrelated.mkdir()
    sentinel = unrelated / "untouched.pending.json"
    sentinel.write_bytes(path.read_bytes())
    if redirect == "sibling-directory":
        # Isolate the redirect so an earlier valid residue cannot stop the
        # scan before this path is reached.
        path.unlink()
        link(store.root / "conv_000000000000abcd", unrelated, directory=True)
    else:
        path.unlink()
        link(path, sentinel, hard=redirect == "journal-hardlink")
    remove_identity(store, "index+outcome", False)
    before = manifest(tmp_path)
    with pytest.raises(ContinuityError, match="Unsafe or unavailable conversation storage path"):
        ConversationStore(store.root)
    assert manifest(tmp_path) == before


def test_clean_missing_primary_with_backup_retains_existing_policy(tmp_path):
    store = ConversationStore(continuity.resolve_conversation_root(tmp_path))
    primary = store.outcome_store.path
    backup = primary.with_suffix(".json.bak")
    backup.write_bytes(primary.read_bytes())
    primary.unlink()
    before = manifest(tmp_path)
    reopened = ConversationStore(store.root)
    assert reopened.list_conversations() == []
    assert not primary.exists()
    assert manifest(tmp_path) == before


@pytest.mark.parametrize("target", ["root", "index", "outcome", "conversation"])
def test_stat_uncertainty_never_initializes(tmp_path, monkeypatch, target):
    store, cid, sid, state, sibling, path, marker = make_marker(tmp_path, monkeypatch, "legacy")
    remove_identity(store, "index+outcome", False)
    before = manifest(tmp_path)
    attacked = {"root": store.root, "index": store.root / "index.json",
                "outcome": store.outcome_store.path, "conversation": path.parent}[target]
    real = Path.lstat
    def fail(self):
        if self == attacked:
            raise PermissionError("synthetic private detail")
        return real(self)
    with monkeypatch.context() as m:
        m.setattr(Path, "lstat", fail)
        with pytest.raises(ContinuityError) as exc:
            ConversationStore(store.root)
        assert "synthetic private detail" not in str(exc.value)
    assert manifest(tmp_path) == before


def _case_rename(source, target):
    """Two-hop rename preserves stored spelling even on case-insensitive hosts."""
    intermediate = source.with_name(source.name + ".case-test")
    source.rename(intermediate)
    intermediate.rename(target)
    assert target.name in {entry.name for entry in target.parent.iterdir()}
    return target


def _case_alias(store, cid, sibling, path, placement):
    from pathlib import PureWindowsPath
    canonical = path
    content = path.read_bytes()
    if placement == "primary":
        alias = _case_rename(path, path.with_name(EID + ".PENDING.JSON"))
    elif placement == "tmp":
        canonical = path.with_suffix(".json.tmp")
        alias = _case_rename(path, path.with_name(EID + ".Pending.JSON.TMP"))
    elif placement == "directory":
        directory = _case_rename(path.parent, path.parent.with_name(cid.upper()))
        alias = directory / path.name
    elif placement == "combined":
        directory = _case_rename(path.parent, path.parent.with_name(
            "CoNv_" + cid[5:].upper()))
        canonical = path.with_suffix(".json.tmp")
        alias = _case_rename(directory / path.name, directory / (EID.upper() + ".pEnDiNg.JsOn.TmP"))
    elif placement == "sibling":
        canonical = store.root / sibling["conversation_id"] / path.name
        alias = canonical.with_name(EID + ".pENDING.jSON")
        path.rename(alias)
    else:
        raise AssertionError(placement)
    assert PureWindowsPath(str(alias)) == PureWindowsPath(str(canonical))
    assert alias.read_bytes() == content
    # Native Windows, if available, additionally proves actual alias lookup.
    # On a case-sensitive filesystem this remains a portable spelling test.
    if os.name == "nt" and canonical.exists():
        assert canonical.samefile(alias)
    return alias, canonical


@pytest.mark.parametrize("kind", ["legacy", "verified"])
@pytest.mark.parametrize("placement", ["primary", "tmp", "directory", "combined", "sibling"])
@pytest.mark.parametrize("missing,backup", [
    ("index", False), ("outcome", False), ("index+outcome", False),
    ("outcome", True), ("index+outcome", True)])
def test_windows_case_alias_pending_fence(tmp_path, monkeypatch, kind, placement, missing, backup):
    store, cid, sid, state, sibling, path, marker = make_marker(tmp_path, monkeypatch, kind)
    _case_alias(store, cid, sibling, path, placement)
    remove_identity(store, missing, backup)
    before = manifest(tmp_path)
    assert ConversationStore(store.root, initialize=False).root == store.root
    assert manifest(tmp_path) == before
    for _ in range(2):
        with pytest.raises(ContinuityError, match=ERROR):
            ConversationStore(store.root)
        assert manifest(tmp_path) == before


@pytest.mark.parametrize("kind", ["legacy", "verified", "admitted"])
def test_case_alias_intact_identity_and_no_init(tmp_path, monkeypatch, kind):
    store, cid, sid, state, sibling, path, marker = make_marker(tmp_path, monkeypatch, kind)
    directory = _case_rename(path.parent, path.parent.with_name(cid.upper()))
    assert (directory / path.name).is_file()
    before = manifest(tmp_path)
    reopened = ConversationStore(store.root)
    assert len(reopened.list_conversations()) == 2
    assert reopened.get(sibling["conversation_id"]) == sibling
    assert ConversationStore(store.root, initialize=False).root == store.root
    assert manifest(tmp_path) == before


@pytest.mark.parametrize("placement", ["primary", "tmp", "directory", "combined", "sibling"])
def test_case_alias_injected_outcome_compatibility(tmp_path, monkeypatch, placement):
    store, cid, sid, state, sibling, path, marker = make_marker(tmp_path, monkeypatch, "legacy")
    _case_alias(store, cid, sibling, path, placement)
    injected = OutcomeFeedbackStore(tmp_path / "independent")
    remove_identity(store, "outcome", False)
    before = manifest(tmp_path)
    assert ConversationStore(store.root, outcome_store=injected).outcome_store is injected
    assert manifest(tmp_path) == before
    store._index_path().unlink()
    before = manifest(tmp_path)
    with pytest.raises(ContinuityError, match=ERROR):
        ConversationStore(store.root, outcome_store=injected)
    assert manifest(tmp_path) == before


@pytest.mark.parametrize("placement", ["primary", "tmp", "directory", "combined", "sibling"])
def test_case_alias_normal_http_routes_refuse(tmp_path, monkeypatch, placement):
    store, cid, sid, state, sibling, path, marker = make_marker(tmp_path, monkeypatch, "verified")
    _case_alias(store, cid, sibling, path, placement)
    monkeypatch.setenv("ELYSIA_LOCAL_MODEL", "synthetic-identity-fence")
    def deny(*args, **kwargs):
        pytest.fail("unexpected model work")
    monkeypatch.setattr(LocalOllama, "generate", deny)
    client = _reload(tmp_path)
    remove_identity(store, "index+outcome", False)
    before = manifest(tmp_path)
    prefix = "/api/conversations"
    body = {"expected_revision": state["checkpoint_revision"], "execution_id": EID,
            "authorize_record_completion": True, "authorize_compose_synthesize": True}
    for method, url, payload in [
        ("GET", prefix, None), ("POST", prefix + "/" + cid + "/resume", {}),
        ("POST", prefix + "/" + cid + "/task-steps/" + sid + "/execute", body),
    ]:
        response = client.open(url, method=method, json=payload)
        result = response.get_json()
        assert response.status_code >= 400 and result["success"] is False
        assert result["error"] == ERROR
        assert not result.get("executed") and not result.get("saved")
        assert not result.get("authorization_inherited")
        assert manifest(tmp_path) == before


@pytest.mark.parametrize("redirect", ["primary-link", "tmp-hardlink", "directory-link"])
def test_case_alias_redirects_fail_closed(tmp_path, monkeypatch, redirect):
    from test_conversation_store_containment import link
    root = tmp_path / "contained"
    store, cid, sid, state, sibling, path, marker = make_marker(root, monkeypatch, "legacy")
    outside = tmp_path / "sentinel"
    outside.mkdir()
    sentinel = outside / "untouched.pending.json"
    sentinel.write_bytes(path.read_bytes())
    path.unlink()
    if redirect == "primary-link":
        link(path.with_name(EID + ".PENDING.JSON"), sentinel)
    elif redirect == "tmp-hardlink":
        link(path.with_name(EID + ".Pending.JSON.TMP"), sentinel, hard=True)
    else:
        link(store.root / "CONV_000000000000ABCD", outside, directory=True)
    remove_identity(store, "index+outcome", False)
    before = manifest(tmp_path)
    with pytest.raises(ContinuityError, match="Unsafe or unavailable conversation storage path"):
        ConversationStore(store.root)
    assert manifest(tmp_path) == before


def test_distinct_case_alias_directories_never_hide_residue(tmp_path, monkeypatch):
    store, cid, sid, state, sibling, path, marker = make_marker(tmp_path, monkeypatch, "legacy")
    alias = store.root / cid.upper()
    if alias.exists():
        pytest.skip("case-insensitive volume cannot contain both directory spellings")
    alias.mkdir()
    path.rename(alias / (EID + ".Pending.JSON.TMP"))
    remove_identity(store, "index+outcome", False)
    before = manifest(tmp_path)
    with pytest.raises(ContinuityError, match=ERROR):
        ConversationStore(store.root)
    assert manifest(tmp_path) == before


def test_clean_case_alias_without_pending_residue_keeps_initialization(tmp_path, monkeypatch):
    store, cid, sid, state, sibling, path, marker = make_marker(tmp_path, monkeypatch, "legacy")
    path.unlink()
    _case_rename(path.parent, path.parent.with_name(cid.upper()))
    remove_identity(store, "index+outcome", False)
    reopened = ConversationStore(store.root)
    assert reopened._index_path().is_file()
    assert reopened.outcome_store.path.is_file()


@pytest.mark.skipif(os.name != "nt", reason="native Windows case-insensitive alias verification")
def test_native_windows_case_alias_is_same_file_and_refused(tmp_path, monkeypatch):
    store, cid, sid, state, sibling, path, marker = make_marker(tmp_path, monkeypatch, "legacy")
    alias, canonical = _case_alias(store, cid, sibling, path, "combined")
    if not canonical.exists():
        pytest.skip("Windows volume is case-sensitive")
    assert canonical.samefile(alias)
    remove_identity(store, "index+outcome", False)
    before = manifest(tmp_path)
    with pytest.raises(ContinuityError, match=ERROR):
        ConversationStore(store.root)
    assert manifest(tmp_path) == before
