"""Operator-run synthetic comparison. No dashboard, owner files or provider setup."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager, redirect_stdout
from dataclasses import dataclass
import io
import json
from pathlib import Path
import re
import secrets
import sys
from tempfile import TemporaryDirectory
from time import monotonic

from project_guardian import local_memory_chat as chat
from project_guardian import restricted_runtime_adapter as runtime

MODELS = ("llama3.2:3b", "qwen3:4b")
# First two groups independently measure both single models. The last two
# isolate a second pass from a second model. Reverse order to measure both.
ARMS = {f"{mode}-{i}": (i,) for mode in ("raw", "prepared") for i in range(2)}
ARMS.update({"repeat-0": (0, 0), "repeat-1": (1, 1),
             "pair-01": (0, 1), "pair-10": (1, 0)})
FORMAT = ('Return only JSON with integer value, string unit, string source_id '
          'and integer revision. Copy the source identity exactly. No other keys.')


class InventoryError(chat.ChatBoundaryError):
    """No comparison is valid across two different or unidentifiable rosters."""


class ModelPair:
    """One identity snapshot for the entire calibration and evaluation."""

    def __init__(self):
        self.digests = None

    def observe(self, catalog):
        digests = {}
        for name in MODELS:
            found = [m for m in catalog if type(m) is dict and m.get("name") == name]
            if (len(found) != 1 or found[0].get("remote_host")
                    or found[0].get("remote_model")):
                raise InventoryError("Two installed local models are required.")
            digest = found[0].get("digest")
            if type(digest) is not str or not re.fullmatch(r"(?:sha256:)?[0-9a-f]{64}", digest):
                raise InventoryError("Local model identity unavailable.")
            digests[name] = digest.removeprefix("sha256:")
        if len(set(digests.values())) != len(MODELS):
            raise InventoryError("Both names refer to the same model.")
        if self.digests is not None and digests != self.digests:
            raise InventoryError("Model identity changed during comparison.")
        self.digests = digests

    def verify(self):
        probe = chat.LocalOllama(MODELS[0])
        probe.catalog_guard = self.observe
        if not set(MODELS).issubset(probe.installed_models()) or not self.digests:
            raise InventoryError("Two installed local models are required.")


@dataclass(frozen=True)
class Case:
    domain: str
    request: str
    statement: str
    unit: str
    expected: int
    label: str = ""


def equation_cases(held_out):
    """Separate, explicit formulas. No equation inferred from the prose suite."""
    data = (
        ("construction", "Porch tiles", "tiles", "8 * 6", 48),
        ("business", "Warehouse inventory", "boxes", "71 - 13", 58),
        ("research", "Eligible samples", "samples", "60 - 9", 51),
        ("math", "Combined area", "m2", "3 * 7 + 14", 35),
        ("household", "Weekly chores", "hours", "2 * (5 - 2)", 6),
    ) if held_out else (
        ("construction", "Fence finish", "gallons", "7 * 2", 14),
        ("business", "Invoice subtotal", "dollars", "4 * 7", 28),
        ("research", "Unique responses", "responses", "35 - 4", 31),
        ("math", "Rectangle area", "m2", "7 * 6", 42),
        ("household", "Breakfast muffins", "muffins", "7 - 3", 4),
    )
    return tuple(Case(domain, f"Calculate {label} in {unit} using the saved formula.",
                      f"{label} [{unit}] = {expr}", unit, expected, label)
                 for domain, label, unit, expr, expected in data)


def equation_value(label, unit, statement):
    """Only a bounded integer formula from the verified record can be used."""
    if (type(label) is not str or type(unit) is not str or type(statement) is not str
            or not label.strip() or not unit.strip()
            or any(c in label + unit for c in "[]=\r\n")):
        raise chat.ChatBoundaryError("Unsupported saved formula.")
    prefix = f"{label} [{unit}] = "
    expr = statement[len(prefix):]
    if (not statement.startswith(prefix) or "**" in expr
            or not re.fullmatch(r"[0-9 +*()-]{1,120}", expr)):
        raise chat.ChatBoundaryError("Unsupported saved formula.")
    try:
        return int(chat.calculate_local(expr))
    except ValueError:
        raise chat.ChatBoundaryError("Invalid saved formula.") from None


def select_proposal(values, computed, record, unit):
    """Only select an existing validated proposal. No scoring labels here."""
    if len(values) not in (1, 2) or type(computed) is not int or any(type(v) is not int for v in values):
        return {"effect": "ineligible", "value": None}
    selected = next((v for v in values if v == computed), None)
    if selected is None:
        return {"effect": "withheld", "value": None}
    if len(values) == 1:
        effect = "single_verified"
    elif values[0] != computed:
        effect = "recovered"
    else:
        effect = "confirmed" if values[1] == computed else "retained"
    return {"effect": effect, "value": selected, "unit": unit,
            "source_id": record["source_id"], "revision": record["revision"]}


def cases(held_out):
    if held_out:
        return (
            Case("construction", "How many tiles for the porch? Exclude spares.",
                 "Porch tiles fill 8 rows of 6 tiles plus 7 spares.", "tiles", 48),
            Case("business", "How many boxes remain in inventory after returns?",
                 "Inventory started with 71 boxes. Returns removed 13 boxes.", "boxes", 58),
            Case("research", "What is the sample count after exclusions?",
                 "Sample count was 60 before 9 exclusions.", "samples", 51),
            Case("math", "Find the triangle area in m2 using base and height.",
                 "Triangle base is 14 meters and height is 5 meters.", "m2", 35),
            Case("household", "How many hours of chores per roommate? Divide equally.",
                 "Three roommates share 18 hours of chores equally.", "hours", 6),
        )
    n = 7
    return (
        Case("construction", "How many gallons for the cedar fence? Exclude primer.",
             f"Cedar fence needs {n} gallons per coat for two coats plus 3 gallons primer.",
             "gallons", n * 2),
        Case("business", "What is the invoice total in dollars? Exclude freight.",
             f"Invoice has 4 crates at {n} dollars each and 9 dollars freight.",
             "dollars", n * 4),
        Case("research", "How many survey responses remain? Remove duplicates.",
             f"Survey has {n * 5} responses including 4 duplicates.", "responses", n * 5 - 4),
        Case("math", "Using rectangle width and length, give area in m2. Ignore perimeter.",
             f"Rectangle width is {n} meters and length is 6 meters.", "m2", n * 6),
        Case("household", "How many muffins remain after breakfast? Ignore rolls.",
             f"Breakfast started with {n} muffins and 5 rolls. We ate 3 muffins.",
             "muffins", n - 3),
    )


def fixture(root, case):
    """Write a correction and unrelated canary to a disposable real store."""
    token = secrets.token_hex(16)
    principal = runtime.LocalPrincipal("dashboard-operator", token, runtime.OPERATOR_FACT_PERMISSIONS)
    headers = {"X-Elysia-Identity": principal.identity, "X-Elysia-Token": token}

    def reopen():
        return runtime.RestrictedRuntimeAdapter(
            principals=[principal], memory_filepath=str(root / "memory.json"))

    writer = reopen()

    def save(statement, source=None):
        path = runtime.API_PREFIX + "/facts" + (f"/{source}/corrections" if source else "")
        result = writer.handle("POST", path, headers, {"statement": statement})
        if result.status != (200 if source else 201) or not result.body.get("persistence_verified"):
            raise RuntimeError("synthetic persistence failed")
        return result.body["fact"]

    save("Orchid private canary violet.")
    fact = save("Superseded record 99999 for " + case.domain + ".")
    updated = save(case.statement, fact["fact_id"])
    if updated["revision"] != 2:
        raise RuntimeError("correction failed")
    return reopen, fact["fact_id"]


def evidence(reopen, case, source):
    adapter = reopen()
    # Use one detached, verified current primary snapshot for both checks.
    # Ordinary context intentionally deduplicates text and caps evidence;
    # neither operation can establish this synthetic experiment's one-source
    # premise. Inspect identities before any cross-source deduplication.
    facts = chat._verified_fact_rows(adapter)
    tokens = chat._context_tokens(case.request)
    matching_ids = []
    for fact in facts:
        # Reuse the existing eligibility logic on a single source. With no
        # other source in this view, an exact duplicate cannot disappear.
        # The full view below also checks cross-source ranking and ambiguity.
        single = chat._rank_context(case.request, tokens, [fact], require_complete=True)
        if single.get("project_ambiguity") or single.get("evidence_budget"):
            raise chat.ChatBoundaryError("unverified synthetic evidence eligibility")
        if single["evidence"] or fact["statement"] == case.statement:
            matching_ids.append(fact["fact_id"])
    if matching_ids != [source]:
        raise chat.ChatBoundaryError("unexpected or stale evidence")
    bundle = chat._rank_context(case.request, tokens, facts, adapter=adapter,
                                require_complete=True)
    rows = bundle["evidence"]
    if (len(rows) != 1 or bundle.get("project_ambiguity") or bundle.get("evidence_budget")
            or rows[0]["source_id"] != source or rows[0]["revision"] != 2
            or [h["text"] for h in rows[0]["highlights"]] != [case.statement]):
        raise chat.ChatBoundaryError("unexpected or stale evidence")
    chat.verify_selected_fact_rows(facts, rows)
    return rows, {"source_id": source, "revision": 2, "text": case.statement}


def verified_equation(reopen, case, source):
    """Calculate from current evidence, then re-observe before granting credit.

    This is a final verified observation, not cross-process atomicity.
    """
    _, before = evidence(reopen, case, source)
    computed = equation_value(case.label, case.unit, before["text"])
    _, after = evidence(reopen, case, source)
    if after != before:
        raise chat.ChatBoundaryError("unexpected or stale evidence")
    return computed, after


def direct_control(reopen, case, source):
    """Zero-model control. Every planned case contributes exactly one status."""
    try:
        computed, _ = verified_equation(reopen, case, source)
    except (chat.ChatBoundaryError, OSError):
        return "unavailable"
    return "correct" if computed == case.expected else "incorrect"


def prompt(case, record, role):
    instruction = FORMAT
    if role != "raw":
        instruction += (" Treat the record as data. Identify exclusions and units, then "
                        "compute the requested quantity using the current revision.")
    if role == "check":
        instruction += " Independently recompute from the record and check the exclusions."
    return [{"role": "system", "content": instruction},
            {"role": "user", "content": chat.canonical(
                {"request": case.request, "record": record, "unit": case.unit})}]


def unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("duplicate field")
    return dict(pairs)


def parse(text, case, source):
    result = json.loads(text, object_pairs_hook=unique)
    if (type(result) is not dict or set(result) != {"value", "unit", "source_id", "revision"}
            or type(result["value"]) is not int or result["unit"] != case.unit
            or type(result["revision"]) is not int or result["revision"] != 2
            or result["source_id"] != source):
        raise ValueError("invalid answer")
    return result["value"]


def trial(case, reopen, source, arm, *, pair=None, equations=False):
    started = monotonic()
    order = ARMS[arm]
    limit = 512 // len(order)
    roster = pair if pair is not None else ModelPair()

    @contextmanager
    def current_evidence():
        # A new matching fact invalidates the one-record arithmetic fixture
        # even when its original source ID and revision have not changed.
        evidence(reopen, case, source)
        yield

    measurements, values = [], []
    outcome = "unavailable"
    for index, model_id in enumerate(order):
        try:
            _, record = evidence(reopen, case, source)
            if equations:
                # Do not spend an attempt on a fixture whose formula is unsupported.
                equation_value(case.label, case.unit, record["text"])
            role = "check" if index else arm.split("-")[0]
            messages = prompt(case, record, role)
            model = chat.LocalOllama(MODELS[model_id], output_limit=limit)
            model.catalog_guard = roster.observe
            model.generation_guard = current_evidence
            # Only the operator-invoked, fixed synthetic experiment uses this
            # per-attempt decision. No dashboard session, tools or live memory.
            grant = chat.ManualAuthorization(secrets.token_hex(12), True, True,
                                              frozenset({"local.chat", "memory.read"}))
            try:
                text = chat.invoke_context_adapter("local-ollama", grant, messages, model)
            finally:
                inp, out = model.last_token_counts
                if model.last_generation_attempted:
                    measurements.append({"model": model.model, "limit": limit,
                                         "bytes": len(chat.canonical(messages).encode()),
                                         "input_tokens": inp, "output_tokens": out})
            if out is not None and out > limit:
                outcome = "over_budget"
                break
            if pair is None and index + 1 == len(order):
                roster.verify()
            evidence(reopen, case, source)
        except InventoryError:
            raise
        except (chat.ChatBoundaryError, OSError):
            break
        try:
            values.append(parse(text, case, source))
        except (ValueError, RecursionError):
            values.append(None)
    else:
        if None in values:
            outcome = "invalid"
        elif len(set(values)) != 1:
            outcome = "disagree"
        else:
            outcome = "correct" if values[0] == case.expected else "wrong"
    budget_verified = (len(measurements) == len(order)
                       and all(m["output_tokens"] is not None
                               and 0 < m["output_tokens"] <= m["limit"] for m in measurements))
    row = {"domain": case.domain, "arm": arm, "status": outcome,
            "seconds": round(monotonic() - started, 3), "calls": measurements,
            "output_budget_verified": budget_verified,
            "passes": ["invalid" if v is None else "correct" if v == case.expected else "wrong"
                       for v in values],
            "first_correct": bool(values and values[0] == case.expected),
            "source_id": source if outcome == "correct" else None,
            "revision": 2 if outcome == "correct" else None,
            "answer": f"{values[0]} {case.unit}" if outcome == "correct" else None}

    if equations:
        review = {"effect": "ineligible", "value": None}
        if comparable(row) and outcome in ("correct", "wrong", "disagree"):
            # The final evidence check ran after inference. Fail closed on
            # ambiguous or invalid formulas, even if the models agree.
            try:
                computed, current = verified_equation(reopen, case, source)
                review = select_proposal(values, computed, current, case.unit)
                review["correct"] = review["value"] == case.expected
            except (chat.ChatBoundaryError, OSError):
                row.update(status="unavailable", source_id=None, revision=None, answer=None)
        row["equation_review"] = review
        row["seconds"] = round(monotonic() - started, 3)
    return row


def recommendation(records, *, suite=cases):
    """Calibration-only suggestion. Never change production routing."""
    records = [r for r in records if r.get("phase") == "calibration"]
    domains = Counter(c.domain for c in suite(False))
    totals = Counter(row["arm"] for row in records if row["status"] == "correct")
    eligible = []
    for arm in ARMS:
        rows = [r for r in records if r["arm"] == arm]
        if (totals[arm] and Counter(r["domain"] for r in rows) == domains
                and all(comparable(r) for r in rows)):
            eligible.append(arm)
    return min(eligible, key=lambda a: (-totals[a], len(ARMS[a]), a), default=None)


def comparable(row):
    return row["output_budget_verified"] and row["status"] not in ("unavailable", "over_budget")


def review_effect(row):
    """The second pass can veto an answer. It never replaces one."""
    if row["status"] == "disagree":
        if row["passes"][0] == "correct":
            return "correct_rejected"
        if row["passes"][1] == "correct":
            return "error_caught"
        return "different_errors"
    return {"correct": "correct_kept", "wrong": "same_error"}.get(row["status"], row["status"])


def matched_results(rows, *, suite=cases):
    """Join by held-out case, never by rotating execution order."""
    lookup = {(r["domain"], r["arm"]): r for r in rows}
    results = []
    for candidate, controls in (
        ("prepared-0", ("raw-0",)), ("prepared-1", ("raw-1",)),
        ("pair-01", ("repeat-0", "prepared-0", "prepared-1")),
        ("pair-10", ("repeat-1", "prepared-0", "prepared-1")),
    ):
        for control in controls:
            counts = Counter()
            for case in suite(True):
                left, right = (lookup[case.domain, name] for name in (candidate, control))
                if not comparable(left) or not comparable(right):
                    counts["unverified"] += 1
                    continue
                a, b = left["status"] == "correct", right["status"] == "correct"
                if a == b:
                    counts["both_correct" if a else "neither_correct"] += 1
                else:
                    counts["candidate_only" if a else "control_only"] += 1
            results.append({"candidate": candidate, "control": control, **counts})
    return results


def compare(*, progress=False, equations=False):
    suite = equation_cases if equations else cases
    pair = ModelPair()
    pair.verify()
    report = {"models": MODELS, "max_output_tokens_per_arm": 512, "rows": []}
    arms = list(ARMS)
    if equations:
        report["host_control"] = {}
    for phase, held_out in (("calibration", False), ("evaluation", True)):
        if equations:
            report["host_control"][phase] = {
                "cases": 0, "correct": 0, "incorrect": 0, "unavailable": 0, "model_calls": 0,
            }
        for i, case in enumerate(suite(held_out)):
            with TemporaryDirectory() as directory:
                reopen, source = fixture(Path(directory), case)
                if equations:
                    control = report["host_control"][phase]
                    control["cases"] += 1
                    control[direct_control(reopen, case, source)] += 1
                offset = (i + 5 * held_out) % len(arms)
                if progress:
                    print(f"{phase}: {case.domain}", file=sys.stderr, flush=True)
                for arm in arms[offset:] + arms[:offset]:
                    row = trial(case, reopen, source, arm, pair=pair, equations=equations)
                    report["rows"].append(dict(row, phase=phase))
        pair.verify()
        if not held_out:
            report["suggestion"] = recommendation(report["rows"], suite=suite)
    report["model_digests"] = pair.digests
    evaluated = [r for r in report["rows"] if r["phase"] == "evaluation"]
    report["scores"] = {a: dict(Counter(r["status"] for r in evaluated if r["arm"] == a))
                        for a in arms}
    report["all_trials_comparable"] = all(comparable(r) for r in report["rows"])
    report["matched_results"] = matched_results(evaluated, suite=suite)
    report["review_effects"] = {
        a: dict(Counter(review_effect(r) for r in evaluated if r["arm"] == a))
        for a in arms if len(ARMS[a]) == 2}
    if equations:
        report["suite"] = "explicit_integer_formulas"
        report["equation_effects"] = {
            a: dict(Counter(r["equation_review"]["effect"] for r in evaluated if r["arm"] == a))
            for a in arms}
    report["costs"] = {}
    for arm in arms:
        rows = [r for r in evaluated if r["arm"] == arm]
        calls = [call for row in rows for call in row["calls"]]
        cost = {"attempts": len(calls), "seconds": round(sum(r["seconds"] for r in rows), 3),
                "prompt_bytes": sum(c["bytes"] for c in calls)}
        for field in ("input_tokens", "output_tokens"):
            cost[field] = (sum(c[field] for c in calls)
                           if calls and all(c[field] is not None for c in calls) else None)
        report["costs"][arm] = cost
    chosen = report["suggestion"]
    report["suggested_score"] = (report["scores"].get(chosen) if all(
        comparable(r) for r in evaluated if r["arm"] == chosen) else None)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-installed-local-models", action="store_true")
    parser.add_argument("--equations", action="store_true",
                        help="Use the separate explicit integer formula fixtures")
    args = parser.parse_args()
    with redirect_stdout(io.StringIO()):
        if args.run_installed_local_models:
            try:
                report = compare(progress=True, equations=args.equations)
            except InventoryError as exc:
                raise SystemExit(f"Comparison stopped. {exc}") from None
        else:
            suite = equation_cases if args.equations else cases
            fixtures = suite(False) + suite(True)
            host_counts = {"correct": 0, "incorrect": 0, "unavailable": 0}
            for case in fixtures:
                with TemporaryDirectory() as directory:
                    reopen, source = fixture(Path(directory), case)
                    if args.equations:
                        host_counts[direct_control(reopen, case, source)] += 1
                    else:
                        evidence(reopen, case, source)
            report = {"mode": "offline fixture check", "cases": len(fixtures), "model_calls": 0}
            if args.equations:
                report.update({"host_" + status: count for status, count in host_counts.items()})
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    try:
        main()
    except chat.ChatBoundaryError:
        raise SystemExit("Local model or verified evidence unavailable. No fallback attempted.") from None
