"""Operator-run synthetic comparison. No dashboard, owner files or provider setup."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import redirect_stdout
from dataclasses import dataclass
import io
import json
from pathlib import Path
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


@dataclass(frozen=True)
class Case:
    domain: str
    request: str
    statement: str
    unit: str
    expected: int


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
    bundle = chat.build_context_from_adapter(adapter, case.request, {})
    rows = bundle["evidence"]
    if (len(rows) != 1 or bundle.get("project_ambiguity")
            or rows[0]["source_id"] != source or rows[0]["revision"] != 2
            or [h["text"] for h in rows[0]["highlights"]] != [case.statement]):
        raise chat.ChatBoundaryError("unexpected or stale evidence")
    chat.verify_selected_fact_evidence(adapter, rows)
    return rows, {"source_id": source, "revision": 2, "text": case.statement}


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


def trial(case, reopen, source, arm):
    started = monotonic()
    order = ARMS[arm]
    limit = 512 // len(order)
    measurements, values = [], []
    outcome = "unavailable"
    for index, model_id in enumerate(order):
        try:
            rows, record = evidence(reopen, case, source)
            role = "check" if index else arm.split("-")[0]
            messages = prompt(case, record, role)
            model = chat.LocalOllama(MODELS[model_id], output_limit=limit)
            # Only the operator-invoked, fixed synthetic experiment uses this
            # per-attempt decision. No dashboard session, tools or live memory.
            grant = chat.ManualAuthorization(secrets.token_hex(12), True, True,
                                              frozenset({"local.chat", "memory.read"}))
            measurement = {"model": model.model, "limit": limit,
                           "bytes": len(chat.canonical(messages).encode()),
                           "input_tokens": None, "output_tokens": None}
            measurements.append(measurement)
            text = chat.invoke_context_adapter("local-ollama", grant, messages, model)
            inp, out = model.last_token_counts
            measurement.update(input_tokens=inp, output_tokens=out)
            if out is not None and out > limit:
                outcome = "over_budget"
                break
            chat.verify_selected_fact_evidence(reopen(), rows)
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
    return {"domain": case.domain, "arm": arm, "status": outcome,
            "seconds": round(monotonic() - started, 3), "calls": measurements,
            "first_correct": bool(values and values[0] == case.expected),
            "source_id": source if outcome == "correct" else None,
            "revision": 2 if outcome == "correct" else None,
            "answer": f"{values[0]} {case.unit}" if outcome == "correct" else None}


def recommendation(records):
    """Calibration-only suggestion. Never change production routing."""
    totals = Counter(row["arm"] for row in records if row["status"] == "correct")
    eligible = [arm for arm in ARMS if totals[arm] and
                all(row["status"] not in ("unavailable", "over_budget")
                    for row in records if row["arm"] == arm)]
    return min(eligible, key=lambda a: (-totals[a], len(ARMS[a]), a), default=None)


def compare(*, progress=False):
    report = {"models": MODELS, "max_output_tokens_per_arm": 512, "rows": []}
    arms = list(ARMS)
    for phase, held_out in (("calibration", False), ("evaluation", True)):
        for i, case in enumerate(cases(held_out)):
            with TemporaryDirectory() as directory:
                reopen, source = fixture(Path(directory), case)
                offset = (i + 5 * held_out) % len(arms)
                if progress:
                    print(f"{phase}: {case.domain}", file=sys.stderr, flush=True)
                for arm in arms[offset:] + arms[:offset]:
                    row = trial(case, reopen, source, arm)
                    report["rows"].append(dict(row, phase=phase))
        if not held_out:
            report["suggestion"] = recommendation(report["rows"])
    evaluated = [r for r in report["rows"] if r["phase"] == "evaluation"]
    report["scores"] = {a: dict(Counter(r["status"] for r in evaluated if r["arm"] == a))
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
    report["suggested_score"] = report["scores"].get(report["suggestion"])
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-installed-local-models", action="store_true")
    args = parser.parse_args()
    with redirect_stdout(io.StringIO()):
        if args.run_installed_local_models:
            for name in MODELS:
                if name not in chat.LocalOllama(name).installed_models():
                    raise SystemExit("Both installed local models are required.")
            report = compare(progress=True)
        else:
            for case in cases(False) + cases(True):
                with TemporaryDirectory() as directory:
                    reopen, source = fixture(Path(directory), case)
                    evidence(reopen, case, source)
            report = {"mode": "offline fixture check", "cases": 10, "model_calls": 0}
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    try:
        main()
    except chat.ChatBoundaryError:
        raise SystemExit("Local model or verified evidence unavailable. No fallback attempted.") from None
