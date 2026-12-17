"""Exercise source documents, typed extraction and USD composition through the store."""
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

from project_guardian.conversation_continuity import (
    ContinuityError,
    ConversationStore,
    resolve_conversation_root,
)


TABLE = "| Item | Qty | Unit price |\n|---|---|---|\n| Primer | 3 | $12 |"
QTY = {"id": "qty", "type": "integer"}
PRICE = {"id": "unit_price", "type": "currency_amount"}


def _quote(tmp_path, text, *, filename="quote.md", qty=QTY, price=PRICE,
           price_field="unit_price", scalar=False, reject=False, expected="36.00"):
    folder = tmp_path / "docs"
    folder.mkdir()
    (folder / filename).write_text(text, encoding="utf-8")
    store = ConversationStore(resolve_conversation_root(tmp_path))
    cid = store.create(objective="Check quote subtotal")["conversation_id"]
    state = store.commit_operator_task_state(
        cid, expected_revision=0, outstanding_steps=["Find quote", "Extract", "Total"],
        next_safe_action="Find quote",
    )["conversation"]
    docs, extract, total = [s["step_id"] for s in state["task_steps"]]

    def execute(step, capability, arguments, **grants):
        bound = store.bind_operator_step(
            cid, expected_revision=store.get(cid)["checkpoint_revision"],
            step_id=step, capability=capability, arguments=arguments,
        )
        return store.execute_verified_bound_step(
            cid, expected_revision=bound["conversation"]["checkpoint_revision"],
            step_id=step, authorize_record_completion=True, **grants,
        )

    found = execute(docs, "local.documents.search", {"query": "Primer"},
                    authorize_documents_search=True, documents_folder=str(folder))
    assert found["verified"] is True
    if filename == "primer.md":
        assert found["receipt"]["match_count"] == 2  # Filename and body hit the same row.

    def compose():
        fields = [{"id": "item", "type": "string"}, qty, price]
        args = {"evidence_step_ids": [docs], "schema": {"fields": fields}}
        if scalar:
            execute(extract, "compose.extract_fields", args, authorize_compose_extract=True)
            aggregate = {"components": [{"step_id": extract, "field_id": price_field}]}
        else:
            execute(extract, "compose.extract_records", args, authorize_compose_extract_records=True)
            aggregate = {"line_items": {"record_step_id": extract,
                                        "quantity_field": "qty", "unit_price_field": price_field}}
        return execute(total, "compose.aggregate_usd", aggregate, authorize_compose_aggregate=True)

    if reject:
        reason = (r"^compose\.(?:extract_(?:records|fields) (?:failed|incomplete)|aggregate_usd failed):"
                  r"|^line_items[. ]")
        with pytest.raises(ContinuityError, match=reason):
            compose()
        saved = store.get(cid)
        assert not saved.get("estimate_bundle")
        step = next(s for s in saved["task_steps"] if s["step_id"] == total)
        assert step["verification_status"] != "verified"
        assert (step.get("result_reference") or {}).get("amount_usd") is None
        return

    result = compose()
    assert result["verified"] is True
    assert result["receipt"]["subtotal_usd"] == expected
    assert store.get(cid)["estimate_bundle"]["subtotal_usd"] == expected
    return cid, total, result["receipt"]


@pytest.mark.parametrize("filename", ["quote.md", "primer.md"])
def test_one_row_counted_once(tmp_path, filename):
    _, _, receipt = _quote(tmp_path, TABLE, filename=filename)
    lines = receipt["inputs"]["line_items"]
    assert [(line["quantity"], line["unit_price"]) for line in lines] == [("3", "12.00")]


def test_exact_unit_price_takes_precedence_over_price(tmp_path):
    _quote(tmp_path, "| Item | Qty | Price | Unit price |\n|---|---|---|---|\n"
                     "| Primer | 3 | $36 | $12 |")


def test_integer_field_cannot_be_selected_as_usd(tmp_path):
    _quote(tmp_path, "Item: Primer\nQty: 3\nUnit price: $12",
           scalar=True, price_field="qty", reject=True)


@pytest.mark.parametrize("text, options", [
    pytest.param(TABLE, {"price_field": "qty"}, id="same-field-twice"),
    pytest.param(TABLE.replace(" 3 ", " yes "),
                 {"qty": {"id": "qty", "type": "boolean"}}, id="boolean-quantity"),
    pytest.param(TABLE.replace("$12", "5 gal"),
                 {"price": {"id": "unit_price", "type": "quantity", "units": ["gal"]}},
                 id="measurement-as-price"),
    pytest.param(TABLE + "\n| Brush | 2 | unknown |", {}, id="partial-subtotal"),
])
def test_unusable_line_items_cannot_produce_a_verified_total(tmp_path, text, options):
    _quote(tmp_path, text, reject=True, **options)


def _field(field, text, **kwargs):
    from project_guardian.structured_field_extraction import extract_fields

    return extract_fields(schema={"fields": [field]},
                          excerpts=[{"relative_path": "order.txt", "excerpt": text}],
                          **kwargs)["fields"][field["id"]]


@pytest.mark.parametrize("raw", [
    "EUR 12", "12 CAD", "-$12", "$12.345", "12,50", "12.00 / 4", "3 kg @ $12", "$12 per gal",
])
def test_currency_requires_one_complete_usd_value(raw):
    assert _field(PRICE, "Unit price: " + raw)["status"] != "verified"


@pytest.mark.parametrize("raw", ["USD 1,203.40", "$1,203.40", "1203.4 USD", "1203.40"])
def test_typed_usd_supports_grouping_and_bare_values(raw):
    field = _field(PRICE, "Unit price: " + raw)
    assert field["normalized_value"] == "1203.40"
    assert field["source_span"] == "Unit price: " + raw


@pytest.mark.parametrize("text", ["Qty:\nUnit price: $12", "Qty remaining: 3", "Qty: 2.5", "Qty: 3 qt"])
def test_count_cannot_borrow_a_different_field_or_unit(text):
    assert _field(QTY, text)["status"] != "verified"


def test_optional_unit_does_not_allow_an_incompatible_unit():
    distance = {"id": "depth", "type": "quantity", "units": ["mm"], "require_unit": False}
    assert _field(distance, "Depth: 5 in")["status"] == "invalid"
    assert _field(distance, "Depth: 5")["status"] == "uncertain"
    assert _field(distance, "Depth: 5 mm")["status"] == "verified"


@pytest.mark.parametrize("value,span,path", [
    ("12", "Delivery: $12", "order.txt"),
    ("12", "Delivery: $12", "other.txt"),
    ("12", "Quantity: 3", "order.txt"),
    ("2", "Delivery: $12", "order.txt"),
])
def test_a_real_number_is_not_a_price_just_because_the_model_says_so(value, span, path):
    import json

    class Model:
        called = False

        def generate(self, messages, *, json_mode):
            self.called = True
            return json.dumps({"fields": {"unit_price": {
                "value": value, "source_span": span, "relative_path": path,
            }}})

    model = Model()
    result = _field(PRICE, "Quantity: 3\nDelivery: $12", model=model)
    assert model.called
    assert result["status"] != "verified"
    assert result["normalized_value"] is None


def test_two_identical_rows_at_distinct_lines_are_two_charges():
    from project_guardian.structured_field_extraction import aggregate_record_line_items, extract_records

    excerpt = {"relative_path": "bills.md", "excerpt": TABLE + "\n| Primer | 3 | $12 |"}
    out = extract_records(schema={"fields": [QTY, PRICE]}, excerpts=[excerpt, excerpt])
    result = aggregate_record_line_items(out["records"], quantity_field="qty", unit_price_field="unit_price")
    assert result["subtotal_usd"] == "72.00"


def test_competing_headers_need_review():
    from project_guardian.structured_field_extraction import extract_records
    headers = "| Item | Qty | Unit price | Unit price |\n|---|---|---|---|\n| Primer | 3 | $6 | $12 |"

    out = extract_records(schema={"fields": [QTY, PRICE]},
                          excerpts=[{"relative_path": "order.md", "excerpt": headers}])
    assert not out["ok"]


@pytest.mark.parametrize("legacy", [False, True], ids=["current", "previous-column-selection"])
def test_reopen_retry_and_nested_total_check_the_same_evidence(tmp_path, monkeypatch, legacy):
    from project_guardian import structured_field_extraction as extraction

    # Reproduce old selection without rewriting a completed task or its receipts.
    text = "| Item | Qty | Price | Unit price |\n|---|---|---|---|\n| Primer | 3 | $36 | $12 |"
    with monkeypatch.context() as patch:
        if legacy:
            patch.setattr(extraction, "_header_to_field_map",
                          lambda headers, fields: {0: "item", 1: "qty", 2: "unit_price"})
        cid, total, receipt = _quote(tmp_path, text, expected="108.00" if legacy else "36.00")

    store = ConversationStore(resolve_conversation_root(tmp_path))
    saved = store.get(cid)
    assert store.chat_summaries(cid)["estimate_bundle"] == {"stale": True}
    view = store.chat_summaries(cid, authorize_documents_search=True,
                                documents_folder=str(tmp_path / "docs"))
    if legacy:
        assert view["estimate_bundle"] == {"stale": True}
        assert total in view["stale_step_ids"] and view["withhold_recent"]
    else:
        assert view["estimate_bundle"]["subtotal_usd"] == "36.00"

    def run(sid, revision, execution_id=None):
        return store.execute_verified_bound_step(
            cid, step_id=sid, expected_revision=revision, execution_id=execution_id,
            authorize_compose_aggregate=True, authorize_record_completion=True,
        )

    rev = saved["checkpoint_revision"]
    if legacy:
        with pytest.raises(ContinuityError, match="receipt needs review"):
            run(total, rev - 1, receipt["execution_id"])
    else:
        assert run(total, rev - 1, receipt["execution_id"])["idempotent"]
    assert store.get(cid) == saved

    state = store.commit_operator_task_state(
        cid, expected_revision=rev, outstanding_steps=["Final"], next_safe_action="Final",
    )["conversation"]
    sid = next(s["step_id"] for s in state["task_steps"] if s["description"] == "Final")
    bound = store.bind_operator_step(
        cid, step_id=sid, expected_revision=state["checkpoint_revision"],
        capability="compose.aggregate_usd", arguments={"source_step_ids": [total]},
    )["conversation"]
    if legacy:
        with pytest.raises(ContinuityError, match="Review the saved subtotal"):
            run(sid, bound["checkpoint_revision"])
        assert store.get(cid) == bound
    else:
        assert run(sid, bound["checkpoint_revision"])["receipt"]["subtotal_usd"] == "36.00"


def test_unit_prefix_case_and_declared_aliases():
    power = {"id": "power", "type": "quantity", "units": ["mW", "milliwatts"]}
    assert _field(power, "Power: 5 MW")["status"] != "verified"
    assert _field(power, "Power: 5 milliwatts")["status"] == "verified"
    assert _field(power, "Power: 5 mW")["status"] == "verified"


def test_row_cap_does_not_certify_a_truncated_table():
    from project_guardian.structured_field_extraction import MAX_RECORDS, ExtractionError, extract_records

    schema = {"fields": [QTY, PRICE]}
    header = "|Qty|Unit price|\n|---|---|\n"
    text = header + "|3|12|\n" * MAX_RECORDS
    assert extract_records(schema=schema, excerpts=[{"excerpt": text}])["record_count"] == MAX_RECORDS
    with pytest.raises(ExtractionError, match="record limit"):
        extract_records(schema=schema, excerpts=[{"excerpt": text + "|4|14|"}])


def test_receipt_retry_requires_a_new_grant(tmp_path):
    cid, total, receipt = _quote(tmp_path, TABLE)
    store = ConversationStore(resolve_conversation_root(tmp_path))
    rev = store.get(cid)["checkpoint_revision"]
    with pytest.raises(ContinuityError, match="not authorized"):
        store.execute_verified_bound_step(
            cid, step_id=total, expected_revision=rev - 1, execution_id=receipt["execution_id"],
            authorize_record_completion=True,
        )
    assert store.get(cid)["checkpoint_revision"] == rev
