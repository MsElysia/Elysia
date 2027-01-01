"""Rendered dashboard and real Chromium popups. Only the Ollama transport is scripted."""
import json
import os
import socket

import pytest

from test_plan_review_exchange_route import (
    PRIVATE, RULE, _FOCUS, _SHARE, _saved_request, actual_wire, rig,
)
from test_conversation_store_containment import snapshot

ORIGIN = "http://127.0.0.1:5000"
ROLE_ROUTE = "/api/composition/browser-review"


@pytest.fixture
def chromium_browser():
    """Start the driver's event loop before creating the guarded application."""
    pw = pytest.importorskip("playwright.sync_api")
    with pw.sync_playwright() as runtime:
        executable = os.getenv("ELYSIA_TEST_CHROMIUM")
        try:
            browser = runtime.chromium.launch(executable_path=executable)
        except pw.Error as exc:
            if not executable and "Executable doesn't exist" in str(exc):
                pytest.skip("Install Playwright Chromium or set ELYSIA_TEST_CHROMIUM")
            raise
        try:
            yield browser
        finally:
            browser.close()


def _assert_application_network_guard():
    # Use a non-socket receiver so a missing guard cannot make a real connection.
    # Both local model and external destinations must still hit the rig's denial.
    for address in (("127.0.0.1", 11434), ("192.0.2.1", 443)):
        with pytest.raises(pytest.fail.Exception, match="unexpected network"):
            socket.socket.connect(object(), address)


@pytest.fixture
def dashboard(chromium_browser, request, tmp_path):
    """Route intercepted browser HTTP into Flask after the driver has started."""
    # Resolve dynamically, not as a static fixture dependency: on Windows the
    # Proactor event loop creates a loopback self-pipe during driver startup,
    # which conflicts with the rig's unconditional application connect guard.
    server = request.getfixturevalue("actual_wire")
    _assert_application_network_guard()
    cid = _saved_request(server)["conversation_id"]
    server.replies.extend([
        _FOCUS,
        {"decision": "check", "step": 2, "reason": "prerequisites"},
        {"decision": "check", "operation": "extract values", "check": "source_match"},
        {"next": "verification", "reason": "evidence"},
        {"choice": 1},
    ])
    errors, posted = [], []
    server.hold_first = False

    def dispatch(route):
        req = route.request
        if not req.url.startswith(ORIGIN + "/"):
            errors.append("external request")
            route.abort()
            return
        path = req.url[len(ORIGIN):]
        if req.method == "POST":
            posted.append((path, req.post_data_json))
        response = server.client.open(path, base_url=ORIGIN, method=req.method,
                                      headers=req.headers, data=req.post_data_buffer)
        if path.startswith("/api/composition/") and response.status_code != 200:
            errors.append((path, response.status_code))

        def deliver():
            route.fulfill(status=response.status_code, body=response.data,
                          headers=dict(response.headers))

        if path == ROLE_ROUTE and server.hold_first:
            server.hold_first = False
            server.deliver = deliver
        else:
            deliver()

    browser = chromium_browser
    context = browser.new_context(service_workers="block")
    try:
        context.route("**/*", dispatch)
        context.on("weberror", lambda e: errors.append(str(e.error)))
        page = context.new_page()
        page.set_default_timeout(5000)
        page.goto(ORIGIN)
        page.locator("#conversation-select").select_option(cid)
        page.get_by_role("button", name="Resume", exact=True).click()
        page.get_by_text("Coordinate with local AI", exact=True).click()
        page.locator("#plan-coordinate-saved").check()
        page.locator("#plan-coordinate-notes").fill("\n".join(_SHARE["notes"]))
        before = snapshot(tmp_path)
        page.locator("#plan-coordinate-run").click()
        page.locator("#plan-offline-review").wait_for()
        assert not errors and len(server.calls) == 1
        posted.clear()
        yield server, page, posted
        assert not errors
        assert snapshot(tmp_path) == before
        _assert_application_network_guard()
    finally:
        context.close()


def _attachments(window):
    return window.locator('input[type="file"]').evaluate_all("""nodes => Promise.all(
        nodes.map(async node => {
            if (node.files.length !== 1 || !(node.files[0] instanceof File) ||
                !node.files[0].name.endsWith('.txt')) throw Error('Missing text attachment');
            return node.files[0].text();
        })
    )""")


@pytest.mark.parametrize("blocked", [False, True], ids=["two-popups", "popup-blocked"])
def test_review_file_handoff_and_single_followup(dashboard, blocked):
    server, page, posted = dashboard
    a, b = [page.locator("#plan-offline-" + role).input_value()
            for role in ("sequencing", "verification")]
    left, right, unused = _SHARE["notes"]
    if blocked:
        page.evaluate("window.open = () => null")
        server.replies[2] = {"next": "sequencing", "reason": "dependency"}
        selected, letter, target = "sequencing", "A", 2
        question = "Does each earlier step produce the fields this step expects?"
        chosen_note, other_note = left, right
    else:
        page.locator("#plan-browser-peer").check()
        selected, letter, target = "verification", "B", "extract values"
        question = "Which result can be traced back to a specific source entry?"
        chosen_note, other_note = right, left
    page.locator("#plan-browser-run").click()
    page.locator("#plan-review-result").filter(has_text="Follow-up question").wait_for()
    result = page.locator("#plan-review-result").inner_text()
    assert f"Next reviewer: {letter}" in result
    assert question in result
    assert [path for path, _ in posted] == [
        ROLE_ROUTE, ROLE_ROUTE, "/api/composition/receive-reviews", ROLE_ROUTE,
    ]
    turns = [data for path, data in posted if path == ROLE_ROUTE]
    assert [(t["role"], t["phase"]) for t in turns] == [
        ("sequencing", "initial"), ("verification", "initial"), (selected, "follow_up"),
    ]
    assert [t["file_text"] for t in turns[:2]] == [a, b]
    third = turns[2]["file_text"]
    assert json.loads(third)["target"] == target
    if blocked:
        assert len(page.context.pages) == 1
        frames = page.locator("#plan-browser-inline iframe")
        windows = [frame.content_frame() for frame in frames.element_handles()]
    else:
        windows = [p for p in page.context.pages if p != page]
    assert len(windows) == 2
    windows.sort(key=lambda w: w.locator("h2").inner_text())
    assert [_attachments(w) for w in windows] == ([[a, third], [b]] if blocked else [[a], [b, third]])
    displayed = [w.locator("body").inner_text() for w in windows]
    assert "prerequisites" in displayed[0] and "source match" in displayed[1]
    assert question in displayed[0 if blocked else 1]
    assert question not in displayed[1 if blocked else 0]
    assert not server.replies
    primary, peer = [tag["name"] for tag in server.tags]
    reviewer = primary if blocked else peer
    assert primary in displayed[0] and reviewer in displayed[1]
    assert primary in result and reviewer in result
    assert [model for model, _ in server.calls] == [primary, primary, reviewer, primary, reviewer]
    for text, payload, expected, excluded in (
            (a, server.calls[1][1], left, right),
            (b, server.calls[2][1], right, left),
            (third, server.calls[4][1], chosen_note, other_note)):
        for item in (text, str(payload)):
            assert expected in item
            assert all(secret not in item for secret in (
                excluded, unused, PRIVATE, RULE, turns[0]["conversation_id"],
                turns[0]["batch_id"], server.headers["X-Elysia-Token"],
            ))


def test_clarification_ends_round_without_another_question(dashboard):
    server, page, posted = dashboard
    server.replies[2] = {"next": "clarify", "reason": "scope"}
    page.locator("#plan-browser-run").click()
    summary = page.locator("#plan-review-result").filter(has_text="Clarify the task")
    summary.wait_for()
    assert "Follow-up question" not in summary.inner_text()
    assert [path for path, _ in posted] == [ROLE_ROUTE, ROLE_ROUTE, "/api/composition/receive-reviews"]
    assert len(server.calls) == 4
    windows = [p for p in page.context.pages if p != page]
    assert len(windows) == 2
    page.locator("#plan-browser-close").click()
    for popup in windows:
        if not popup.is_closed():
            popup.wait_for_event("close", timeout=2000)


@pytest.mark.parametrize("close_popup", [False, True], ids=["stop", "window-closed"])
def test_interruption_discards_late_review_and_stops_dispatch(dashboard, close_popup):
    server, page, posted = dashboard
    server.hold_first = True
    with page.expect_request(ORIGIN + ROLE_ROUTE):
        page.locator("#plan-browser-run").click()
    if close_popup:
        windows = [p for p in page.context.pages if p != page]
        assert len(windows) == 2
        windows[0].close()
    else:
        page.locator("#plan-browser-stop").click()
    server.deliver()
    page.locator("#plan-review-result").filter(has_text="stopped").wait_for()
    assert "Next reviewer" not in page.locator("#plan-review-result").inner_text()
    assert [path for path, _ in posted] == [ROLE_ROUTE]
    assert len(server.calls) == 2
