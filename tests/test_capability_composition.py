"""General capability composition: aggregate, synthesize, plan validation."""
from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

if "project_guardian" not in sys.modules:
    package = types.ModuleType("project_guardian")
    package.__path__ = [str(_ROOT / "project_guardian")]
    package.__package__ = "project_guardian"
    sys.modules["project_guardian"] = package

from project_guardian.capability_composition import (
    CompositionError,
    aggregate_usd_amounts,
    list_composable_capabilities,
    parse_model_plan_json,
    validate_proposed_plan,
    verify_synthesize_output,
)
from project_guardian.conversation_continuity import (
    ContinuityError,
    ConversationStore,
    resolve_conversation_root,
)
from project_guardian.local_documents_search import folder_fingerprint


@pytest.fixture()
def store(tmp_path: Path) -> ConversationStore:
    return ConversationStore(resolve_conversation_root(tmp_path))


@pytest.fixture()
def event_docs(tmp_path: Path) -> Path:
    folder = tmp_path / "community-event-budget"
    folder.mkdir()
    (folder / "venue-rental.md").write_text(
        "# Venue\nRental fee: USD 850.00\n", encoding="utf-8"
    )
    (folder / "catering.md").write_text(
        "# Catering\nQuoted catering: USD 1200.00\n", encoding="utf-8"
    )
    return folder


@pytest.fixture()
def research_docs(tmp_path: Path) -> Path:
    folder = tmp_path / "research-notes"
    folder.mkdir()
    (folder / "study-alpha.md").write_text(
        "# Study Alpha\nFinding: blue jays prefer oak nesting sites.\n"
        "Sample size: 42 nests observed.\n",
        encoding="utf-8",
    )
    (folder / "study-beta.md").write_text(
        "# Study Beta\nFinding: blue jays prefer pine nesting sites.\n"
        "Sample size: 18 nests observed.\n",
        encoding="utf-8",
    )
    return folder


def test_aggregate_usd_deterministic():
    out = aggregate_usd_amounts(
        components=[
            {"amount_usd": "850.00", "label": "venue"},
            {"amount_usd": "1200", "label": "catering"},
        ],
        bundle_label="event line-item subtotal",
        missing_categories=["contingency"],
    )
    assert out["subtotal_usd"] == "2050.00"
    assert out["components"]["venue"] == "850.00"
    assert out["components"]["catering"] == "1200.00"


def test_synthesize_rejects_invented_amount():
    draft = (
        "DRAFT / NOT APPROVED FOR CUSTOMER DELIVERY\n"
        "Venue 850.00 Catering 1200.00 Subtotal 2050.00\n"
        "Also budget 7777.00 for surprise fireworks.\n"
    )
    with pytest.raises(CompositionError, match="unsupported figure"):
        verify_synthesize_output(
            draft,
            banner="DRAFT / NOT APPROVED FOR CUSTOMER DELIVERY",
            required_amounts=["850.00", "1200.00", "2050.00"],
        )


def test_plan_validation_rejects_unknown_capability():
    caps = list_composable_capabilities()
    with pytest.raises(CompositionError, match="unavailable"):
        validate_proposed_plan(
            {
                "objective": "Do something",
                "steps": [
                    {
                        "capability": "cloud.magic.write",
                        "expected_outcome": "invent results",
                    }
                ],
            },
            caps,
        )


def test_plan_parse_and_validate_ok():
    raw = (
        '{"objective":"Event budget","steps":['
        '{"capability":"local.documents.search","expected_outcome":"venue cost"},'
        '{"capability":"compose.aggregate_usd","expected_outcome":"subtotal","depends_on":[0]}'
        "]}"
    )
    proposed = parse_model_plan_json(raw)
    assert proposed is not None
    validated = validate_proposed_plan(proposed, list_composable_capabilities())
    assert validated["ok"] is True
    assert validated["executable"] is False
    assert validated["authorization_inherited"] is False
    assert len(validated["steps"]) == 2


def test_event_budget_compose_without_domain_module(store, event_docs):
    conv = store.create(objective="Prepare a fictional community event budget")
    cid = conv["conversation_id"]
    saved = store.commit_operator_task_state(
        cid,
        expected_revision=0,
        outstanding_steps=[
            "Retrieve venue rental cost",
            "Retrieve catering cost",
            "Aggregate verified event costs",
            "Summarize grounded budget",
        ],
        next_safe_action="Retrieve venue rental cost",
    )
    steps = saved["conversation"]["task_steps"]
    venue_id, catering_id, agg_id, syn_id = [s["step_id"] for s in steps]
    rev = int(saved["conversation"]["checkpoint_revision"])
    fp = folder_fingerprint(str(event_docs))

    bound = store.bind_operator_step(
        cid,
        step_id=venue_id,
        expected_revision=rev,
        capability="local.documents.search",
        arguments={
            "query": "venue rental",
            "min_matches": 1,
            "required_substring": "850.00",
            "expected_relative_path": "venue-rental.md",
            "folder_label": event_docs.name,
            "folder_fingerprint": fp,
        },
    )
    rev = int(bound["conversation"]["checkpoint_revision"])
    with pytest.raises(ContinuityError, match="not authorized"):
        store.execute_verified_bound_step(
            cid,
            step_id=venue_id,
            expected_revision=rev,
            authorize_documents_search=False,
            authorize_record_completion=True,
            documents_folder=str(event_docs),
        )
    venue = store.execute_verified_bound_step(
        cid,
        step_id=venue_id,
        expected_revision=rev,
        authorize_documents_search=True,
        authorize_record_completion=True,
        documents_folder=str(event_docs),
    )
    assert venue["verified"] is True
    rev = int(venue["conversation"]["checkpoint_revision"])

    bound = store.bind_operator_step(
        cid,
        step_id=catering_id,
        expected_revision=rev,
        capability="local.documents.search",
        arguments={
            "query": "catering",
            "min_matches": 1,
            "required_substring": "1200.00",
            "expected_relative_path": "catering.md",
            "folder_label": event_docs.name,
            "folder_fingerprint": fp,
        },
    )
    rev = int(bound["conversation"]["checkpoint_revision"])
    catering = store.execute_verified_bound_step(
        cid,
        step_id=catering_id,
        expected_revision=rev,
        authorize_documents_search=True,
        authorize_record_completion=True,
        documents_folder=str(event_docs),
    )
    rev = int(catering["conversation"]["checkpoint_revision"])

    bound = store.bind_operator_step(
        cid,
        step_id=agg_id,
        expected_revision=rev,
        capability="compose.aggregate_usd",
        arguments={
            "source_step_ids": [venue_id, catering_id],
            "component_labels": ["venue", "catering"],
            "domain_template": "event_budget",
        },
    )
    rev = int(bound["conversation"]["checkpoint_revision"])
    with pytest.raises(ContinuityError, match="not authorized"):
        store.execute_verified_bound_step(
            cid,
            step_id=agg_id,
            expected_revision=rev,
            authorize_compose_aggregate=False,
            authorize_record_completion=True,
        )
    aggregated = store.execute_verified_bound_step(
        cid,
        step_id=agg_id,
        expected_revision=rev,
        authorize_compose_aggregate=True,
        authorize_record_completion=True,
    )
    assert aggregated["receipt"]["subtotal_usd"] == "2050.00"
    rev = int(aggregated["conversation"]["checkpoint_revision"])

    class _MockModel:
        def generate(self, messages, *, json_mode=False):
            return (
                '{"draft":"DRAFT / NOT APPROVED FOR CUSTOMER DELIVERY\\n'
                "Venue USD 850.00 from venue-rental.md. "
                "Catering USD 1200.00 from catering.md. "
                'Event line-item subtotal USD 2050.00. Missing contingency."}'
            )

    bound = store.bind_operator_step(
        cid,
        step_id=syn_id,
        expected_revision=rev,
        capability="compose.synthesize",
        arguments={
            "evidence_step_ids": [venue_id, catering_id],
            "aggregate_step_id": agg_id,
            "mode": "summary",
            "domain_template": "event_budget",
            "required_phrases": ["venue-rental.md", "catering.md"],
        },
    )
    rev = int(bound["conversation"]["checkpoint_revision"])
    done = store.execute_verified_bound_step(
        cid,
        step_id=syn_id,
        expected_revision=rev,
        authorize_compose_synthesize=True,
        authorize_record_completion=True,
        draft_model=_MockModel(),
    )
    assert done["verified"] is True
    assert "2050.00" in done["conversation"]["estimate_draft"]["text"]
    assert done["conversation"]["estimate_draft"]["approved"] is False


def test_research_comparison_compose(store, research_docs):
    conv = store.create(objective="Compare fictional nest-site findings")
    cid = conv["conversation_id"]
    saved = store.commit_operator_task_state(
        cid,
        expected_revision=0,
        outstanding_steps=[
            "Retrieve study alpha evidence",
            "Retrieve study beta evidence",
            "Compare verified findings",
        ],
        next_safe_action="Retrieve study alpha evidence",
    )
    a_id, b_id, syn_id = [s["step_id"] for s in saved["conversation"]["task_steps"]]
    rev = int(saved["conversation"]["checkpoint_revision"])
    fp = folder_fingerprint(str(research_docs))

    for step_id, query, path, phrase in (
        (a_id, "oak nesting", "study-alpha.md", "oak nesting sites"),
        (b_id, "pine nesting", "study-beta.md", "pine nesting sites"),
    ):
        bound = store.bind_operator_step(
            cid,
            step_id=step_id,
            expected_revision=rev,
            capability="local.documents.search",
            arguments={
                "query": query,
                "min_matches": 1,
                "required_substring": phrase,
                "expected_relative_path": path,
                "folder_label": research_docs.name,
                "folder_fingerprint": fp,
            },
        )
        rev = int(bound["conversation"]["checkpoint_revision"])
        result = store.execute_verified_bound_step(
            cid,
            step_id=step_id,
            expected_revision=rev,
            authorize_documents_search=True,
            authorize_record_completion=True,
            documents_folder=str(research_docs),
        )
        rev = int(result["conversation"]["checkpoint_revision"])

    class _MockModel:
        def generate(self, messages, *, json_mode=False):
            return (
                '{"draft":"COMPARISON DRAFT / SOURCE-GROUNDED ONLY\\n'
                "Agreements: both study blue jays. "
                "Differences: study-alpha.md reports oak nesting sites; "
                'study-beta.md reports pine nesting sites. Unsupported: cause."}'
            )

    bound = store.bind_operator_step(
        cid,
        step_id=syn_id,
        expected_revision=rev,
        capability="compose.synthesize",
        arguments={
            "evidence_step_ids": [a_id, b_id],
            "mode": "comparison",
            "domain_template": "research_comparison",
            "required_phrases": ["study-alpha.md", "study-beta.md", "oak", "pine"],
            "banner": "COMPARISON DRAFT / SOURCE-GROUNDED ONLY",
        },
    )
    rev = int(bound["conversation"]["checkpoint_revision"])
    done = store.execute_verified_bound_step(
        cid,
        step_id=syn_id,
        expected_revision=rev,
        authorize_compose_synthesize=True,
        authorize_record_completion=True,
        draft_model=_MockModel(),
    )
    text = done["conversation"]["estimate_draft"]["text"]
    assert "study-alpha.md" in text and "study-beta.md" in text
    assert done["conversation"]["estimate_draft"]["capability"] == "compose.synthesize"


def test_model_claim_cannot_complete_without_verification(store, event_docs):
    """Model-shaped text alone must not mark a compose step verified."""
    conv = store.create(objective="Invent a verified budget")
    cid = conv["conversation_id"]
    saved = store.commit_operator_task_state(
        cid,
        expected_revision=0,
        outstanding_steps=["Aggregate without evidence", "Done"],
        next_safe_action="Aggregate without evidence",
    )
    agg_id = saved["conversation"]["task_steps"][0]["step_id"]
    rev = int(saved["conversation"]["checkpoint_revision"])
    # Binding with fake upstream ids is rejected at execute via resolve.
    fake_a = "step_" + "a" * 12
    fake_b = "step_" + "b" * 12
    bound = store.bind_operator_step(
        cid,
        step_id=agg_id,
        expected_revision=rev,
        capability="compose.aggregate_usd",
        arguments={"source_step_ids": [fake_a, fake_b]},
    )
    rev = int(bound["conversation"]["checkpoint_revision"])
    with pytest.raises(ContinuityError, match="upstream step not found|failed"):
        store.execute_verified_bound_step(
            cid,
            step_id=agg_id,
            expected_revision=rev,
            authorize_compose_aggregate=True,
            authorize_record_completion=True,
        )
    step = next(
        s
        for s in store.get(cid)["task_steps"]
        if s["step_id"] == agg_id
    )
    assert step["status"] == "pending"


def test_colliding_component_labels_preserve_every_input():
    result = aggregate_usd_amounts(components=[
        {"label": label, "amount_usd": str(i)}
        for i, label in enumerate(("fee_3", "fee", "fee"), 1)
    ])
    assert result["subtotal_usd"] == "6.00"
    assert list(result["components"].values()) == ["1.00", "2.00", "3.00"]
    assert list(result["components"]) == list(result["inputs"])


@pytest.mark.parametrize("case", ["repeat", "nested", "shared", "disjoint"])
def test_sum_uses_each_charge_once_across_bind_restart_and_retry(store, tmp_path, monkeypatch, case):
    from project_guardian import conversation_continuity as continuity

    cid = store.create(objective="Event staffing")["conversation_id"]
    names = ["Setup", "Sound", "Cleanup", "Morning", "Evening", "Event total"]
    state = store.commit_operator_task_state(
        cid, expected_revision=0, outstanding_steps=names, next_safe_action=names[0],
    )["conversation"]
    a, b, c, left, right, final = [s["step_id"] for s in state["task_steps"]]

    def bind(sid, args, capability="compose.aggregate_usd", revision=None):
        return store.bind_operator_step(
            cid, expected_revision=rev() if revision is None else revision,
            step_id=sid, capability=capability, arguments=args,
        )

    def rev():
        return store.get(cid)["checkpoint_revision"]

    def execute(sid, retry=None):
        labor = sid in (a, b, c)
        return store.execute_verified_bound_step(
            cid, step_id=sid, expected_revision=rev() - int(bool(retry)),
            authorize_record_completion=True, authorize_compose_aggregate=not labor,
            authorize_calculator=labor, execution_id=retry,
        )["receipt"]

    # Setup and cleanup really are two separate $70 charges.
    for sid, rate in ((a, "35"), (b, "50"), (c, "35")):
        bind(sid, {"painters": 1, "days": 1, "hours_per_day": 2,
                   "hourly_rate_usd": rate}, "calculator.labor")
        execute(sid)
    bind(left, {"source_step_ids": [a, b]})
    assert execute(left)["subtotal_usd"] == "170.00"
    bind(right, {"source_step_ids": [b, c] if case == "shared" else [c]})
    execute(right)
    args = {"source_step_ids": [left, a if case == "nested" else right]}
    if case == "repeat":
        args = {"components": [{"step_id": a, "label": label} for label in ("base", "extra")]}

    invalid = case != "disjoint"
    before = store.get(cid)
    if invalid:
        with pytest.raises(ContinuityError, match="overlap"):
            bind(final, args)
        assert store.get(cid) == before
    # Create a genuine legacy binding, then a legacy receipt, without editing saved JSON.
    with monkeypatch.context() as old:
        if invalid:
            old.setattr(continuity, "_check_aggregate_sources", lambda *args: None)
        bind(final, args)
    pending = store.get(cid)
    if invalid:
        with pytest.raises(ContinuityError, match="overlap"):
            bind(final, args, revision=rev() - 1)
        with pytest.raises(ContinuityError, match="overlap"):
            execute(final)
        assert store.get(cid) == pending
    with monkeypatch.context() as old:
        if invalid:
            old.setattr(continuity, "_check_aggregate_sources", lambda *args: None)
        receipt = execute(final)
    store = ConversationStore(resolve_conversation_root(tmp_path))
    saved = store.get(cid)
    chat = store.chat_summaries(cid)
    display = store.dashboard_record(saved)
    if invalid:
        assert chat["withhold_recent"] and chat["stale_step_ids"] == [final]
        assert chat["estimate_bundle"] == display["estimate_bundle"] == {"stale": True}
        assert display["task_steps"][-1]["result_reference"]["stale"]
        with pytest.raises(ContinuityError, match="receipt needs review"):
            execute(final, receipt["execution_id"])
    else:
        assert not chat["stale_step_ids"]
        assert chat["estimate_bundle"]["subtotal_usd"] == "240.00"
        assert display["estimate_bundle"] == chat["estimate_bundle"]
        assert execute(final, receipt["execution_id"]) == receipt
    assert store.get(cid) == saved
    assert saved["estimate_bundle"]["subtotal_usd"] == receipt["subtotal_usd"]


def test_monetary_edges_exclude_shared_evidence_and_include_only_the_selected_fields():
    from project_guardian.conversation_continuity import _check_aggregate_sources

    a, b, c, d, e = [f"step_{i:012x}" for i in range(5)]
    steps = [
        {"step_id": a, "capability": "compose.extract_fields", "arguments": {"evidence_step_ids": [e]}},
        {"step_id": b, "capability": "compose.aggregate_usd",
         "arguments": {"source_step_ids": [a], "component_field_ids": ["shipping"]}},
        {"step_id": c, "capability": "compose.aggregate_usd",
         "arguments": {"components": [{"step_id": a, "field_id": "price"}]}},
    ]
    args = {"source_step_ids": [b, c]}
    _check_aggregate_sources(steps, d, args)
    for field in ("shipping", None):
        steps[-1]["arguments"]["components"][0]["field_id"] = field
        with pytest.raises(ContinuityError, match="overlap"):
            _check_aggregate_sources(steps, d, args)
    for repeated in (c, d):
        steps[-1]["arguments"] = {"source_step_ids": [repeated]}
        with pytest.raises(ContinuityError):
            _check_aggregate_sources(steps, d, args)
    for step in steps[1:]:
        step["arguments"] = {"line_items": {"record_step_id": e, "quantity_field": "qty",
                                             "unit_price_field": "price"}}
    with pytest.raises(ContinuityError, match="overlap"):
        _check_aggregate_sources(steps, d, args)
    steps[-1].update(capability="estimate.assemble", arguments={"material_step_id": e, "labor_step_id": a})
    with pytest.raises(ContinuityError, match="overlap"):
        _check_aggregate_sources(steps, d, {"source_step_ids": [c, e]})


@pytest.mark.parametrize("extra", ["$89", "USD 89.00", "89 USD", "89 dollars", "$.25",
                                    "$0.99", "-$8", "USD -8", "$89.999", "$1,089.00"])
def test_explicit_prices_have_no_minimum_for_verification(extra):
    with pytest.raises(CompositionError, match="unsupported figure"):
        verify_synthesize_output(f"DRAFT labor $8, plus {extra}", banner="DRAFT", required_amounts=["8"])


def test_amount_presence_requires_a_whole_number_token_and_counts_remain_counts():
    with pytest.raises(CompositionError, match="omitted"):
        verify_synthesize_output("DRAFT 18 people", banner="DRAFT", required_amounts=["8"])
    with pytest.raises(CompositionError, match="unsupported figure"):
        verify_synthesize_output("DRAFT invented USD 5", banner="DRAFT", required_amounts=[])
    assert verify_synthesize_output(
        "DRAFT 89 tickets, 2 days, 8 hours.\n- $1,240.00\n- 8.50 USD.",
        banner="DRAFT", required_amounts=["1240", "8.50"],
    )["ok"]


@pytest.mark.parametrize("legacy", [False, True])
def test_unverified_small_fee_cannot_reach_dashboard_chat_or_retry(store, tmp_path, monkeypatch, legacy):
    import json
    import re
    from project_guardian import capability_composition as composition

    cid = store.create(objective="Summarize event labor")["conversation_id"]
    state = store.commit_operator_task_state(
        cid, expected_revision=0, outstanding_steps=["Staff", "Summary"], next_safe_action="Staff",
    )["conversation"]
    labor, summary = [s["step_id"] for s in state["task_steps"]]
    bound = store.bind_operator_step(
        cid, expected_revision=state["checkpoint_revision"], step_id=labor, capability="calculator.labor",
        arguments={"hourly_rate_usd": "46", "painters": 1, "hours_per_day": 4, "days": 1},
    )
    done = store.execute_verified_bound_step(
        cid, expected_revision=bound["conversation"]["checkpoint_revision"], step_id=labor,
        authorize_calculator=True, authorize_record_completion=True,
    )
    bound = store.bind_operator_step(
        cid, expected_revision=done["conversation"]["checkpoint_revision"], step_id=summary,
        capability="compose.synthesize", arguments={"evidence_step_ids": [labor]},
    )

    class Model:
        calls = 0

        def generate(self, messages, **kwargs):
            self.calls += 1
            return json.dumps({"draft": composition.DEFAULT_DRAFT_BANNER + "\nLabor $184, extra fee $89."})

    model = Model()
    options = dict(step_id=summary, expected_revision=bound["conversation"]["checkpoint_revision"],
                   authorize_record_completion=True, authorize_compose_synthesize=True, draft_model=model)
    with monkeypatch.context() as old:
        if legacy:
            old.setattr(composition, "_MONEY_MARKER", re.compile(r"(?!)"))
        result = store.execute_verified_bound_step(cid, **options)
    store = ConversationStore(resolve_conversation_root(tmp_path))
    saved = store.get(cid)
    retry = result["receipt"]["execution_id"]
    if legacy:
        assert model.calls == 1 and "$89" in saved["estimate_draft"]["text"]
        assert store.chat_summaries(cid)["estimate_draft"] == {"stale": True}
        assert store.dashboard_record(saved)["estimate_draft"] == {"stale": True}
        with pytest.raises(ContinuityError, match="receipt needs review"):
            store.execute_verified_bound_step(cid, execution_id=retry, **options)
    else:
        assert model.calls == 2
        text = store.chat_summaries(cid)["estimate_draft"]["text"]
        assert "Host-assembled" in text and "184" in text and "89" not in text
        assert store.execute_verified_bound_step(cid, execution_id=retry, **options)["idempotent"]
        assert model.calls == 2
    assert store.get(cid) == saved
