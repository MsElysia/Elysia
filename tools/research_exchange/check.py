"""Read-only shape and correlation checks for operator-carried research packets."""

import hashlib
import json
import re
import sys
from pathlib import Path

MAX_BYTES = 16384
MAX_REPLIES = 16
TOKEN = r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}"
MODEL = r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,119}"
SHA = r"[0-9a-f]{40}"
PR = r"https://github[.]com/MsElysia/Elysia/pull/[1-9][0-9]{0,9}"
ISSUE = r"https://github[.]com/MsElysia/Elysia/issues/[1-9][0-9]{0,9}"


def require(ok):
    if not ok:
        raise ValueError("invalid research exchange")


def unique_object(pairs):
    obj = dict(pairs)
    require(len(pairs) == len(obj))
    return obj


def fields(value, names):
    require(type(value) is dict and value.keys() == set(names.split()))


def string(value, pattern=None):
    require(type(value) is str and 0 < len(value) <= 2048)
    require(value.strip() and value.isprintable())
    if pattern:
        require(re.fullmatch(pattern, value))


def strings(items, pattern=None):
    require(type(items) is list and 1 <= len(items) <= 12)
    for item in items:
        string(item, pattern)


def load(raw, reply=False):
    require(0 < len(raw) <= MAX_BYTES)
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
    keys = "protocol kind id scope base_sha packet"
    fields(obj, keys + (" reply_to request_sha256" if reply else ""))
    require(obj["protocol"] == "elysia.research/1" and obj["scope"] == "public-synthetic")
    string(obj["id"], TOKEN)
    string(obj["base_sha"], SHA)
    return obj


def request_packet(packet):
    fields(packet, "task_id title objective status risk_class human_approval_required "
           "source_refs acceptance_criteria")
    string(packet["task_id"], r"ELY-TASK-[0-9]{6,16}")
    string(packet["title"])
    string(packet["objective"])
    require(packet["status"] == "review" and packet["risk_class"] == "read_only")
    require(packet["human_approval_required"] is True)
    strings(packet["source_refs"], ISSUE)
    strings(packet["acceptance_criteria"])


def response_packet(packet, kind, task_id, message_id):
    require(kind in ("finding", "proposal", "contribution"))
    names = "task_id packet_id worker outcome summary checks next_recommendation"
    fields(packet, names + (" commits pull_requests" if kind == "contribution" else ""))
    require(packet["task_id"] == task_id and packet["packet_id"] == message_id)
    worker = packet["worker"]
    fields(worker, "provider role model")
    string(worker["provider"], TOKEN)
    string(worker["role"], TOKEN)
    string(worker["model"], MODEL)
    require(packet["outcome"] in ("partial", "completed", "blocked", "failed", "rejected"))
    string(packet["summary"])
    require(packet["next_recommendation"] == {"action": "human_review"})
    checks = packet["checks"]
    require(type(checks) is list and 1 <= len(checks) <= 12)
    for check in checks:
        fields(check, "name result details")
        string(check["name"])
        string(check["details"])
        require(check["result"] in ("pass", "fail", "skip", "not_run"))
    if kind == "contribution":
        strings(packet["commits"], SHA)
        strings(packet["pull_requests"], PR)
        require(len(packet["commits"]) == len(packet["pull_requests"]) == 1)


def check(raw_request, replies):
    """Check one exact request and a batch. No result or identity is certified."""
    require(len(replies) <= MAX_REPLIES)
    request = load(raw_request)
    require(request["kind"] == "request")
    request_packet(request["packet"])
    digest = hashlib.sha256(raw_request).hexdigest()
    seen = {request["id"]}
    for raw in replies:
        response = load(raw, reply=True)
        require(response["id"] not in seen)
        seen.add(response["id"])
        require(response["reply_to"] == request["id"])
        require(response["request_sha256"] == digest)
        require(response["base_sha"] == request["base_sha"])
        response_packet(response["packet"], response["kind"],
                        request["packet"]["task_id"], response["id"])
    return digest


def read_local(name):
    with Path(name).open("rb") as stream:
        return stream.read(MAX_BYTES + 1)


def main(names):
    if not 1 <= len(names) <= MAX_REPLIES + 1:
        print("Usage: check.py REQUEST [REPLY ...]", file=sys.stderr)
        return 2
    try:
        digest = check(read_local(names[0]), [read_local(name) for name in names[1:]])
    except (OSError, ValueError, RecursionError):
        print("Rejected input or unmatched reply. No action taken.", file=sys.stderr)
        return 1
    print(f"Format OK. Request SHA-256 {digest}. Matched replies {len(names) - 1}.")
    print("Unverified content and identities. Human review required.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
