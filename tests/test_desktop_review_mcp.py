"""Real MCP client and child process, authenticated Flask test client, scripted Ollama."""
import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
import hashlib
import json
from pathlib import Path
import sys
import time

import pytest

from test_plan_review_exchange_route import (
    PRIVATE, RULE, RETURN, _SHARE, _coordinated, _post_review, _saved_request, actual_wire, rig,
)
from test_conversation_store_containment import snapshot

SERVER = Path(__file__).resolve().parents[1] / "scripts" / "desktop_review_mcp.py"
ORDER, CHECK = "sequencing", "verification"


@pytest.fixture(scope="module")
def desktop_loop():
    # Create the Windows event loop's internal socket pair before the app's
    # network guard. The guard remains active during every handoff.
    pytest.importorskip("mcp", reason="Desktop round trip needs the optional MCP SDK")
    loop = asyncio.new_event_loop()
    try:
        yield loop
    finally:
        loop.close()


@asynccontextmanager
async def _client(folder, role):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    assert SERVER.is_file()
    params = StdioServerParameters(
        command=sys.executable,
        args=["-I", "-B", str(SERVER), "--folder", str(folder), "--role", role],
        cwd=folder,
    )
    async with stdio_client(params) as pipes:
        async with ClientSession(*pipes, read_timeout_seconds=timedelta(seconds=20)) as client:
            await client.initialize()
            tools = (await client.list_tools()).tools
            assert {tool.name for tool in tools} == {"get_review", "submit_review"}
            yield client


def _packet_file(folder, role, raw):
    code = hashlib.sha256(raw).hexdigest()[:32]
    source = folder / f"elysia-{role}-{code}.json"
    source.write_bytes(raw)
    return code, source


def _prepare(server, tmp_path):
    # The connector folder is the only place expected to change.
    folder = tmp_path / "desktop exchange"
    folder.mkdir()
    body = _saved_request(server)
    pair, expected = _coordinated(server, body)
    inputs = {}
    for role in (ORDER, CHECK):
        answer = json.loads(expected[role])
        raw = json.dumps({
            "version": 1, "role": role, "expires_ms": int(time.time() * 1000) + 300000,
            "question": pair[role],
        }, ensure_ascii=False, separators=(",", ":")).encode()
        code, source = _packet_file(folder, role, raw)
        inputs[role] = (code, source, source.with_suffix(".reply.json"), answer)
    return folder, pair, expected, inputs


def _run(loop, task):
    loop.run_until_complete(asyncio.wait_for(task, timeout=60))


def test_two_desktop_clients_to_local_judge(desktop_loop, actual_wire, tmp_path):
    server = actual_wire
    folder, pair, request, inputs = _prepare(server, tmp_path)
    before = snapshot(tmp_path)
    for role in (ORDER, CHECK):
        del request[role]  # Only actual files returned by the servers may reach the judge.

    async def exchange():
        for role in (CHECK, ORDER):
            code, _, target, answer = inputs[role]
            async with _client(folder, role) as client:
                result = await client.call_tool("get_review", {"code": code})
                assert not result.isError and len(result.content) == 1
                question = result.content[0].text
                assert question == pair[role]
                assert all(private not in question for private in (
                    PRIVATE, RULE, pair["batch_id"], request["conversation_id"],
                    server.headers["X-Elysia-Token"], _SHARE["notes"][2],
                    _SHARE["notes"][0 if role == CHECK else 1],
                ))
                result = await client.call_tool("submit_review", answer)
                assert not result.isError and result.content[0].text == "Reply ready."
                request[role] = target.read_text(encoding="utf-8")
                assert json.loads(request[role]) == answer
                assert (await client.call_tool("submit_review", answer)).isError
                assert target.read_text(encoding="utf-8") == request[role]

    _run(desktop_loop, exchange())
    server.replies.append({"next": CHECK, "reason": "evidence"})
    result = _post_review(server, RETURN, request)
    assert result.status_code == 200 and result.json["success"]
    assert result.json["coordination"]["next"] == CHECK
    assert result.json["executed"] is result.json["authorization_granted"] is False
    assert _post_review(server, RETURN, request).status_code == 409
    assert len(server.calls) == 2
    after = snapshot(tmp_path)
    for _, _, target, _ in inputs.values():
        del after[str(target.relative_to(tmp_path))]
    assert before == after


def test_bad_requests_cannot_supply_advice(desktop_loop, actual_wire, tmp_path):
    folder, _, _, inputs = _prepare(actual_wire, tmp_path)
    code, source, target, answer = inputs[ORDER]
    original = source.read_bytes()
    other_code, _, _, other = inputs[CHECK]

    async def rejected():
        async with _client(folder, ORDER) as client:
            assert (await client.call_tool("submit_review", answer)).isError
            for args in ({"code": other_code}, {"code": code, "path": str(source)},
                         {"code": "../" + code}, {"code": code.upper() + "X"}):
                assert (await client.call_tool("get_review", args)).isError
            for changes in ({"expires_ms": int(time.time() * 1000) - 1},
                            {"role": CHECK}, {"version": True}):
                raw = json.dumps({**json.loads(original), **changes}).encode()
                changed_code, _ = _packet_file(folder, ORDER, raw)
                assert (await client.call_tool("get_review", {"code": changed_code})).isError
            assert not (await client.call_tool("get_review", {"code": code})).isError
            for bad in (dict(answer, request_id=other["request_id"]), dict(answer, advice=other["advice"]),
                        dict(answer, advice=dict(answer["advice"], step=True)),
                        dict(answer, execute=True)):
                assert (await client.call_tool("submit_review", bad)).isError
            assert not target.exists()

    _run(desktop_loop, rejected())
    assert not target.exists() and len(actual_wire.calls) == 1


@pytest.mark.parametrize("fault", ["existing_reply", "question_expired", "question_changed"])
def test_rechecks_before_publication(desktop_loop, actual_wire, tmp_path, fault):
    folder, _, _, inputs = _prepare(actual_wire, tmp_path)
    code, source, target, answer = inputs[CHECK]

    async def changed():
        async with _client(folder, CHECK) as client:
            assert not (await client.call_tool("get_review", {"code": code})).isError
            if fault == "existing_reply":
                target.write_bytes(b"preserve this reply")
            else:
                data = json.loads(source.read_bytes())
                if fault == "question_expired":
                    data["expires_ms"] = int(time.time() * 1000) - 1
                else:
                    data["question"] = data["question"].replace("Check tax", "Check fees")
                source.write_text(json.dumps(data), encoding="utf-8")
            assert (await client.call_tool("submit_review", answer)).isError

    _run(desktop_loop, changed())
    if fault == "existing_reply":
        assert target.read_bytes() == b"preserve this reply"
    else:
        assert not target.exists()


def test_malformed_packets_never_reach_desktop(desktop_loop, actual_wire, tmp_path):
    folder, _, _, inputs = _prepare(actual_wire, tmp_path)
    code, source, target, _ = inputs[ORDER]
    original = source.read_bytes()
    packet = json.loads(original)
    wrong_target = packet["question"].replace("Check only step 2", "Check only step 1")
    assert wrong_target != packet["question"]
    cases = [
        b"\xff", b'{"version":1,' + original[1:], original + b" " * 16385,
        json.dumps(dict(packet, expires_ms=int(time.time() * 1000) + 3600000)).encode(),
        json.dumps(dict(packet, private_note=PRIVATE)).encode(),
        json.dumps(dict(packet, question=wrong_target)).encode(),
    ]

    async def malformed():
        async with _client(folder, ORDER) as client:
            for raw in cases:
                changed_code, _ = _packet_file(folder, ORDER, raw)
                result = await client.call_tool("get_review", {"code": changed_code})
                assert result.isError
                assert all(PRIVATE not in part.text and str(folder) not in part.text
                           for part in result.content)
            assert not (await client.call_tool("get_review", {"code": code})).isError

    _run(desktop_loop, malformed())
    assert not target.exists()


def test_replacement_before_first_read_needs_a_new_code(desktop_loop, actual_wire, tmp_path):
    folder, _, _, inputs = _prepare(actual_wire, tmp_path)
    code, source, target, answer = inputs[CHECK]
    raw = source.read_bytes()
    # Same expiry, ticket, role, length and well-formed note. Only the bytes change.
    replacement = raw.replace(b"Check tax", b"Check fee")
    assert replacement != raw and len(replacement) == len(raw)
    assert answer["request_id"] in json.loads(replacement)["question"]
    source.write_bytes(replacement)
    new_code, _ = _packet_file(folder, CHECK, replacement)
    assert new_code != code

    async def replaced():
        async with _client(folder, CHECK) as client:
            denied = await client.call_tool("get_review", {"code": code})
            assert denied.isError and all("Check fee" not in part.text for part in denied.content)
            assert (await client.call_tool("submit_review", answer)).isError
            fresh = await client.call_tool("get_review", {"code": new_code})
            assert not fresh.isError and fresh.content[0].text == json.loads(replacement)["question"]

    _run(desktop_loop, replaced())
    assert not target.exists()


def test_defer_and_reopen_preserve_one_reply(desktop_loop, actual_wire, tmp_path):
    folder, _, _, inputs = _prepare(actual_wire, tmp_path)
    code, _, target, answer = inputs[CHECK]
    deferred = dict(answer, advice={"decision": "defer", "operation": None, "check": None})

    async def defer():
        async with _client(folder, CHECK) as client:
            assert not (await client.call_tool("get_review", {"code": code})).isError
            assert not (await client.call_tool("submit_review", deferred)).isError
        async with _client(folder, CHECK) as fresh:
            assert (await fresh.call_tool("get_review", {"code": code})).isError
            assert (await fresh.call_tool("submit_review", answer)).isError

    _run(desktop_loop, defer())
    assert json.loads(target.read_bytes()) == deferred


def test_link_guards_without_os_privileges(desktop_loop):
    # Exercise Windows reparse and multi-link metadata even on CI filesystems
    # where ordinary test users cannot create links.
    import runpy
    import stat
    from types import SimpleNamespace

    module = runpy.run_path(str(SERVER))
    for mode, flags, count in ((stat.S_IFLNK, 0, 1),
                               (stat.S_IFREG, stat.FILE_ATTRIBUTE_REPARSE_POINT, 1),
                               (stat.S_IFREG, 0, 2)):
        info = SimpleNamespace(st_mode=mode, st_file_attributes=flags, st_nlink=count, st_size=300)
        with pytest.raises(ValueError):
            module["read_packet"](SimpleNamespace(lstat=lambda: info))
