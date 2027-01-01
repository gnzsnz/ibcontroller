"""Unit tests for agent_client.py -- no live Gateway needed. Command/event
connection tests run against a small fake Unix-socket server started in-process, so the
locking, error-mapping, and parsing logic gets real socket-level coverage without
depending on the Java agent at all -- the live agent is validated separately, by hand,
through the existing socat watch relay."""

from __future__ import annotations

import asyncio
import json

import pytest
from typed_settings.types import Secret

from ibcontroller import agent_client
from ibcontroller.agent_client import (
    AgentCommandConnection,
    AgentError,
    AgentEventConnection,
    BadRequestError,
    Click,
    Component,
    CredentialRefusedError,
    Dump,
    ElementDisabledError,
    ElementNotFoundError,
    ExpandTree,
    GetText,
    Hello,
    Keepalive,
    MenuItemExists,
    NavigateMenu,
    Overflow,
    PingResult,
    ProtocolError,
    SetCheckbox,
    SetText,
    SetTextNearLabel,
    Snapshot,
    UnknownCommandError,
    WindowEvent,
    WindowGoneError,
    WindowInfo,
    derive_event_socket_path,
    parse_event_message,
)
from tests.fakes import FakeCommandServer, FakeEventServer

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    ("fields", "expected"),
    [({"dialog": True}, True), ({"dialog": False}, False), ({}, None)],
)
def test_window_info_dialog_is_optional(fields, expected):
    message = {
        "type": "event",
        "seq": 1,
        "kind": "window_opened",
        "window": {"class": "c", **fields},
    }

    event = parse_event_message(message)

    assert isinstance(event, WindowEvent)
    assert event.window.dialog is expected


# --- event reprs -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("window", "expected"),
    [
        (WindowInfo(class_="c"), "window_opened class=c seq=7"),
        (
            WindowInfo(class_="c", title="It's", window_id="w1", visible=False),
            """window_opened class=c title="It's" window_id=w1 visible=False seq=7""",
        ),
    ],
    ids=["required-only", "all-fields"],
)
def test_window_event_repr_leaves_out_missing_fields(window, expected):
    assert repr(WindowEvent(seq=7, kind="window_opened", window=window)) == expected


# --- derive_event_socket_path -----------------------------------------------------


def test_derive_event_socket_path_conforming(tmp_path):
    cmd = tmp_path / "ibcontroller-agent-dev-cmd.sock"
    assert (
        derive_event_socket_path(cmd) == tmp_path / "ibcontroller-agent-dev-events.sock"
    )


def test_derive_event_socket_path_non_conforming(tmp_path):
    cmd = tmp_path / "custom.sock"
    assert derive_event_socket_path(cmd) == tmp_path / "custom.sock.events"


# --- parse_event_message -----------------------------------------------------------


def test_parse_event_message_hello():
    msg = parse_event_message({"type": "hello", "protocol_version": 1})
    assert msg == Hello(protocol_version=1)


def test_parse_event_message_snapshot():
    msg = parse_event_message(
        {
            "type": "snapshot",
            "windows": [{"class": "ibgateway.ax", "title": "IBKR Gateway"}],
        }
    )
    assert isinstance(msg, Snapshot)
    assert msg.windows[0].class_ == "ibgateway.ax"
    assert msg.windows[0].title == "IBKR Gateway"


def test_parse_event_message_window_event():
    msg = parse_event_message(
        {
            "type": "event",
            "seq": 3,
            "kind": "window_opened",
            "window": {
                "class": "twslaunch.jauthentication.bh",
                "title": "Second Factor",
            },
        }
    )
    assert isinstance(msg, WindowEvent)
    assert msg.seq == 3
    assert msg.kind == "window_opened"
    assert msg.window.class_ == "twslaunch.jauthentication.bh"
    assert msg.window.window_id is None


def test_parse_event_message_window_event_carries_window_id():
    """`window_id` -- confirms
    it parses through when present, matching the real agent's wire shape."""
    msg = parse_event_message(
        {
            "type": "event",
            "seq": 4,
            "kind": "window_opened",
            "window": {
                "class": "some.class",
                "title": "IBKR Gateway",
                "window_id": "w7",
            },
        }
    )
    assert isinstance(msg, WindowEvent)
    assert msg.window.window_id == "w7"


def test_parse_event_message_overflow():
    assert parse_event_message({"type": "overflow", "from_seq": 7}) == Overflow(
        from_seq=7
    )


def test_parse_event_message_keepalive():
    assert parse_event_message({"type": "keepalive", "ts": 123}) == Keepalive(ts=123)


def test_parse_event_message_unknown_type_raises():
    with pytest.raises(ProtocolError, match="unknown event message type"):
        parse_event_message({"type": "something_new"})


# --- Request ------------------------------------------------------------------------


def test_request_wire_leaves_out_none_fields_and_unwraps_secrets():
    request = SetText("Password", Secret("s3cret"))
    assert request.wire() == {
        "cmd": "set_text",
        "target": "Password",
        "value": "s3cret",
    }


def test_request_trace_redacts_secrets():
    request = SetTextNearLabel("Label", 1, Secret("s3cret"), "w1")
    assert request.trace() == {
        "label": "Label",
        "index": 1,
        "value": "<redacted>",
        "window_id": "w1",
    }
    assert "s3cret" not in repr(request.trace())


def test_request_trace_has_no_cmd_and_keeps_plain_values():
    assert SetText("Field", "plain").trace() == {"target": "Field", "value": "plain"}


# --- AgentCommandConnection ---------------------------------------------------------


async def test_ping_success(sock_path):
    sock = sock_path

    def responder(request):
        assert request == {"cmd": "ping"}
        return {"ok": True, "version": "0.0.1-dev", "uptime_s": 42}

    async with FakeCommandServer(sock, responder):
        async with AgentCommandConnection(sock) as conn:
            result = await conn.ping()
    assert result == PingResult(version="0.0.1-dev", uptime_s=42)


async def test_dump_success(sock_path):
    sock = sock_path

    def responder(request):
        assert request == {"cmd": "dump"}
        return {
            "ok": True,
            "components": [
                {
                    "class": "twslaunch.trader.common.document.q",
                    "credential_field": True,
                    "enabled": True,
                    "showing": True,
                    "visible": True,
                    "text": "<redacted password len=0>",
                }
            ],
        }

    async with FakeCommandServer(sock, responder):
        async with AgentCommandConnection(sock) as conn:
            components = await conn.request(Dump())
    assert components == [
        Component(
            class_="twslaunch.trader.common.document.q",
            credential_field=True,
            enabled=True,
            showing=True,
            visible=True,
            text="<redacted password len=0>",
        )
    ]


async def test_dump_parses_text_truncation_fields(sock_path):
    """Regression test: Gateway's own
    File > Gateway Logs > View Logs window renders its whole log file into one
    JTextComponent -- dump()'s untruncated text field produced a response line past
    asyncio's default 64 KiB stream limit, crashing the read loop with a raw
    ValueError. ComponentLookup now truncates and reports it; this confirms the wire
    shape actually round-trips through cattrs into typed fields, not just that Java
    sends them."""
    sock = sock_path

    def responder(request):
        return {
            "ok": True,
            "components": [
                {
                    "class": "javax.swing.JTextArea",
                    "credential_field": False,
                    "enabled": True,
                    "showing": True,
                    "visible": True,
                    "text": "x" * 2000,
                    "text_truncated": True,
                    "text_length": 5_000_000,
                }
            ],
        }

    async with FakeCommandServer(sock, responder):
        async with AgentCommandConnection(sock) as conn:
            components = await conn.request(Dump())
    assert components == [
        Component(
            class_="javax.swing.JTextArea",
            credential_field=False,
            enabled=True,
            showing=True,
            visible=True,
            text="x" * 2000,
            text_truncated=True,
            text_length=5_000_000,
        )
    ]


async def test_dump_survives_a_response_past_the_default_stream_limit(sock_path):
    """The actual crash, reproduced directly: asyncio's stock stream-reader limit is
    64 KiB; before the fix (`AgentCommandConnection.connect`'s `limit=
    _STREAM_READ_LIMIT`), a response line this large raised a raw `ValueError` out of
    `readline()`. A real component's text is now also capped Java-side
    (`ComponentLookup.MAX_TEXT_LENGTH`), but this test exercises the Python-side
    buffer bump directly and in isolation, with many components rather than one huge
    field -- the case that cap alone doesn't cover."""
    sock = sock_path

    def responder(_request):
        # ~50 components, each with a near-cap-sized text field -- comfortably past
        # 64 KiB in aggregate, comfortably under the new 8 MiB limit.
        components = [
            {
                "class": "javax.swing.JLabel",
                "credential_field": False,
                "enabled": True,
                "showing": True,
                "visible": True,
                "text": "x" * 2000,
            }
            for _ in range(50)
        ]
        return {"ok": True, "components": components}

    async with FakeCommandServer(sock, responder):
        async with AgentCommandConnection(sock) as conn:
            components = await conn.request(Dump())
    assert len(components) == 50


async def test_dump_with_window_filter(sock_path):
    sock = sock_path

    def responder(request):
        assert request == {"cmd": "dump", "window": "login"}
        return {"ok": True, "components": []}

    async with FakeCommandServer(sock, responder):
        async with AgentCommandConnection(sock) as conn:
            await conn.request(Dump(window="login"))


async def test_dump_with_window_id_ignores_title_filter_on_the_wire(sock_path):
    """Regression test: a title like
    "IBKR Gateway" can match several simultaneously-open windows at once (the
    persisting login frame, the real main window, a fresh popup); on a live
    account, dumping all of them into one response was large enough to
    corrupt the shared command connection. `window_id` (when given) is what
    scopes the dump to exactly one window."""
    sock = sock_path

    def responder(request):
        assert request == {"cmd": "dump", "window": "IBKR Gateway", "window_id": "w7"}
        return {"ok": True, "components": []}

    async with FakeCommandServer(sock, responder):
        async with AgentCommandConnection(sock) as conn:
            await conn.request(Dump(window="IBKR Gateway", window_id="w7"))


async def test_dump_window_gone_raises_window_gone_error(sock_path):
    sock = sock_path

    def responder(request):
        return {
            "ok": False,
            "error": "window_gone",
            "detail": "window w7 is no longer open",
        }

    async with FakeCommandServer(sock, responder):
        async with AgentCommandConnection(sock) as conn:
            with pytest.raises(WindowGoneError, match="no longer open"):
                await conn.request(Dump(window_id="w7"))


async def test_get_text_success(sock_path):
    sock = sock_path

    async with FakeCommandServer(sock, lambda _req: {"ok": True, "value": "jsmith"}):
        async with AgentCommandConnection(sock) as conn:
            assert await conn.request(GetText("Username")) == "jsmith"


async def test_get_text_sends_window_id_only_when_given(sock_path):
    sock = sock_path
    seen = []

    def responder(request):
        seen.append(request)
        return {"ok": True, "value": "jsmith"}

    async with FakeCommandServer(sock, responder):
        async with AgentCommandConnection(sock) as conn:
            await conn.request(GetText("Username"))
            await conn.request(GetText("Username", window_id="w7"))

    assert seen == [
        {"cmd": "get_text", "target": "Username"},
        {"cmd": "get_text", "target": "Username", "window_id": "w7"},
    ]


async def test_get_text_window_gone_raises_window_gone_error(sock_path):
    sock = sock_path

    def responder(_request):
        return {
            "ok": False,
            "error": "window_gone",
            "detail": "window w7 is no longer open",
        }

    async with FakeCommandServer(sock, responder):
        async with AgentCommandConnection(sock) as conn:
            with pytest.raises(WindowGoneError, match="no longer open"):
                await conn.request(GetText("Username", window_id="w7"))


async def test_set_text_success(sock_path):
    sock = sock_path

    def responder(request):
        assert request == {"cmd": "set_text", "target": "Username", "value": "jsmith"}
        return {"ok": True}

    async with FakeCommandServer(sock, responder):
        async with AgentCommandConnection(sock) as conn:
            await conn.request(SetText("Username", "jsmith"))


async def test_set_checkbox_success(sock_path):
    sock = sock_path

    def responder(request):
        assert request == {
            "cmd": "set_checkbox",
            "target": "Paper Trading",
            "checked": True,
        }
        return {"ok": True}

    async with FakeCommandServer(sock, responder):
        async with AgentCommandConnection(sock) as conn:
            await conn.request(SetCheckbox("Paper Trading", True))


async def test_click_success(sock_path):
    sock = sock_path

    def responder(request):
        assert request == {"cmd": "click", "target": "IB API"}
        return {"ok": True}

    async with FakeCommandServer(sock, responder):
        async with AgentCommandConnection(sock) as conn:
            await conn.request(Click("IB API"))


async def test_click_omits_window_id_when_not_given(sock_path):
    """Backward compatibility: a caller that doesn't pass `window_id` gets the
    original wire shape exactly, no `null` field added."""
    sock = sock_path

    def responder(request):
        assert request == {"cmd": "click", "target": "IB API"}
        return {"ok": True}

    async with FakeCommandServer(sock, responder):
        async with AgentCommandConnection(sock) as conn:
            await conn.request(Click("IB API"))


async def test_click_includes_window_id_when_given(sock_path):
    """Regression test: scoping the
    agent's own search to one window is what this field exists for."""
    sock = sock_path

    def responder(request):
        assert request == {"cmd": "click", "target": "OK", "window_id": "w7"}
        return {"ok": True}

    async with FakeCommandServer(sock, responder):
        async with AgentCommandConnection(sock) as conn:
            await conn.request(Click("OK", window_id="w7"))


async def test_click_window_gone_raises_window_gone_error(sock_path):
    sock = sock_path

    def responder(request):
        return {
            "ok": False,
            "error": "window_gone",
            "detail": "window w7 is no longer open",
        }

    async with FakeCommandServer(sock, responder):
        async with AgentCommandConnection(sock) as conn:
            with pytest.raises(WindowGoneError, match="no longer open"):
                await conn.request(Click("OK", window_id="w7"))


async def test_navigate_menu_success(sock_path):
    sock = sock_path

    def responder(request):
        assert request == {"cmd": "navigate_menu", "path": "File/Close"}
        return {"ok": True, "clicked": True}

    async with FakeCommandServer(sock, responder):
        async with AgentCommandConnection(sock) as conn:
            assert await conn.request(NavigateMenu("File/Close")) is True


async def test_navigate_menu_reports_disabled_without_clicking(sock_path):
    """`clicked: False` means the resolved menu item exists but Gateway hasn't
    enabled it yet (ported from IBC's own `Utils.invokeMenuItem`'s `isEnabled()`
    check) -- a real, retriable condition `actions.navigate_menu` retries on,
    not an error."""
    sock = sock_path

    def responder(request):
        assert request == {"cmd": "navigate_menu", "path": "Configure/Settings"}
        return {"ok": True, "clicked": False}

    async with FakeCommandServer(sock, responder):
        async with AgentCommandConnection(sock) as conn:
            assert await conn.request(NavigateMenu("Configure/Settings")) is False


async def test_navigate_menu_missing_clicked_raises_protocol_error(sock_path):
    sock = sock_path

    def responder(request):
        return {"ok": True}

    async with FakeCommandServer(sock, responder):
        async with AgentCommandConnection(sock) as conn:
            with pytest.raises(ProtocolError, match="no 'clicked'"):
                await conn.request(NavigateMenu("File/Close"))


async def test_navigate_menu_sends_window_id_when_given(sock_path):
    """`window_id`, when given, scopes the agent's menu-bar lookup to
    that exact window instead of its global "first displayable frame"
    search -- omitted from the payload entirely when `None` (the default),
    matching `expand_tree`'s existing optional-scoping shape."""
    sock = sock_path

    def responder(request):
        assert request == {
            "cmd": "navigate_menu",
            "path": "File/Global Configuration...",
            "window_id": "w2",
        }
        return {"ok": True, "clicked": True}

    async with FakeCommandServer(sock, responder):
        async with AgentCommandConnection(sock) as conn:
            assert (
                await conn.request(NavigateMenu("File/Global Configuration...", "w2"))
                is True
            )


async def test_navigate_menu_omits_window_id_when_none(sock_path):
    sock = sock_path

    def responder(request):
        assert "window_id" not in request
        return {"ok": True, "clicked": True}

    async with FakeCommandServer(sock, responder):
        async with AgentCommandConnection(sock) as conn:
            assert await conn.request(NavigateMenu("File/Close", None)) is True


async def test_expand_tree_success(sock_path):
    sock = sock_path

    def responder(request):
        assert request == {"cmd": "expand_tree", "path": "API/Settings"}
        return {"ok": True}

    async with FakeCommandServer(sock, responder):
        async with AgentCommandConnection(sock) as conn:
            await conn.request(ExpandTree("API/Settings"))


async def test_set_text_near_label_success(sock_path):
    sock = sock_path

    def responder(request):
        assert request == {
            "cmd": "set_text_near_label",
            "label": "Set Auto Restart Time (HH:MM)",
            "index": 0,
            "value": "09:30",
        }
        return {"ok": True}

    async with FakeCommandServer(sock, responder):
        async with AgentCommandConnection(sock) as conn:
            await conn.request(
                SetTextNearLabel("Set Auto Restart Time (HH:MM)", 0, "09:30")
            )


@pytest.mark.parametrize(
    ("code", "exc_type"),
    [
        ("disabled", ElementDisabledError),
        ("not_found", ElementNotFoundError),
        ("refused_credential_field", CredentialRefusedError),
        ("bad_request", BadRequestError),
        ("unknown_command", UnknownCommandError),
        ("agent_error", AgentError),
        (
            "some_future_code",
            AgentError,
        ),  # forward-compatible: unknown code -> AgentError
    ],
)
async def test_error_codes_map_to_typed_exceptions(sock_path, code, exc_type):
    sock = sock_path

    def responder(_req):
        return {"ok": False, "error": code, "detail": "boom"}

    async with FakeCommandServer(sock, responder):
        async with AgentCommandConnection(sock) as conn:
            with pytest.raises(exc_type, match="boom"):
                await conn.request(GetText("Password"))


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({"items": ["a", "b"]}, ["a", "b"]),
        ({}, None),
        ({"items": []}, []),
        ({"items": "nope"}, None),
    ],
)
async def test_not_found_carries_items(sock_path, extra, expected):
    def responder(_req):
        return {"ok": False, "error": "not_found", "detail": "boom", **extra}

    async with FakeCommandServer(sock_path, responder):
        async with AgentCommandConnection(sock_path) as conn:
            with pytest.raises(ElementNotFoundError) as info:
                await conn.request(GetText("x"))
    assert info.value.items == expected


async def test_window_gone_raises_window_gone_error(sock_path):
    def responder(_req):
        return {"ok": False, "error": "window_gone", "detail": "gone"}

    async with FakeCommandServer(sock_path, responder):
        async with AgentCommandConnection(sock_path) as conn:
            with pytest.raises(WindowGoneError):
                await conn.request(GetText("x"))


async def test_malformed_response_raises_protocol_error(sock_path):
    sock = sock_path

    async def handle(reader, writer):
        await reader.readline()
        writer.write(b"not json\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_unix_server(handle, path=str(sock))
    try:
        async with AgentCommandConnection(sock) as conn:
            with pytest.raises(ProtocolError, match="malformed response"):
                await conn.ping()
    finally:
        server.close()
        await server.wait_closed()


async def test_connection_closed_raises_protocol_error(sock_path):
    sock = sock_path

    async def handle(reader, writer):
        await reader.readline()
        writer.close()

    server = await asyncio.start_unix_server(handle, path=str(sock))
    try:
        async with AgentCommandConnection(sock) as conn:
            with pytest.raises(ProtocolError, match="closed"):
                await conn.ping()
    finally:
        server.close()
        await server.wait_closed()


async def test_request_before_connect_raises_protocol_error():
    conn = AgentCommandConnection("/nonexistent/does-not-matter.sock")
    with pytest.raises(ProtocolError, match="not connected"):
        await conn.ping()


async def test_concurrent_requests_do_not_interleave(sock_path):
    """The wire protocol has no request IDs -- two concurrent callers on one
    connection must be serialized by `_request`'s lock, or a fast second response
    could be read by the first caller's `readline()`."""
    sock = sock_path

    call_order = []

    async def responder(request):
        target = request["target"]
        call_order.append(target)
        if target == "slow":
            await asyncio.sleep(0.05)
        return {"ok": True, "value": target}

    async def handle(reader, writer):
        while line := await reader.readline():
            response = await responder(json.loads(line))
            writer.write((json.dumps(response) + "\n").encode("utf-8"))
            await writer.drain()
        writer.close()

    server = await asyncio.start_unix_server(handle, path=str(sock))
    try:
        async with AgentCommandConnection(sock) as conn:
            results = await asyncio.gather(
                conn.request(GetText("slow")),
                conn.request(GetText("fast")),
            )
    finally:
        server.close()
        await server.wait_closed()

    assert results == ["slow", "fast"]
    assert call_order == ["slow", "fast"]


# --- Failure handling ----------------------------------------------------------
#
# The wire has no request IDs, so a request that fails between the write and a fully
# parsed line leaves the stream at an unknown position. The connection must refuse
# further use rather than hand back the response to a previous request.


async def test_overlong_response_breaks_the_connection_and_never_returns_a_stale_one(
    sock_path, monkeypatch
):
    monkeypatch.setattr(agent_client, "_STREAM_READ_LIMIT", 1024)
    ping = (json.dumps({"ok": True, "version": "v", "uptime_s": 1}) + "\n").encode()

    async def handle(reader, writer):
        await reader.readline()
        # One response over the limit, delivered in two chunks, then a valid one
        # that a desynchronised client would hand back for the *next* request.
        writer.write(b'{"ok": true, "pad": "' + b"x" * 1500)
        await writer.drain()
        await asyncio.sleep(0.05)
        writer.write(b'"}\n' + ping)
        await writer.drain()
        await asyncio.sleep(0.2)
        writer.close()

    server = await asyncio.start_unix_server(handle, path=str(sock_path))
    try:
        async with AgentCommandConnection(sock_path) as conn:
            with pytest.raises(ProtocolError):
                await conn.ping()
            with pytest.raises(ProtocolError, match="connection broken"):
                await conn.ping()
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.parametrize(
    "failure",
    [BrokenPipeError("broken pipe"), ConnectionResetError("reset by peer")],
)
async def test_write_to_a_gone_peer_raises_protocol_error(
    sock_path, monkeypatch, failure
):
    async with FakeCommandServer(sock_path, lambda _request: {"ok": True}):
        async with AgentCommandConnection(sock_path) as conn:

            async def drain():
                raise failure

            monkeypatch.setattr(conn._writer, "drain", drain)
            with pytest.raises(ProtocolError) as excinfo:
                await conn.request(Click("OK"))
            assert excinfo.value.__cause__ is failure
            with pytest.raises(ProtocolError, match="connection broken"):
                await conn.request(Click("OK"))


@pytest.mark.parametrize(
    ("call", "response"),
    [
        (lambda conn: conn.ping(), {"ok": True, "version": "v"}),
        (lambda conn: conn.request(Dump()), {"ok": True}),
        (
            lambda conn: conn.request(Dump()),
            {"ok": True, "components": [{"name": "x"}]},
        ),
        (lambda conn: conn.request(Dump()), {"ok": True, "components": "nope"}),
        (lambda conn: conn.request(GetText("t")), {"ok": True}),
        (lambda conn: conn.request(MenuItemExists("File/Exit", "w1")), {"ok": True}),
        (
            lambda conn: conn.request(MenuItemExists("File/Exit", "w1")),
            {"ok": True, "exists": True},
        ),
    ],
)
async def test_response_missing_a_required_field_raises_protocol_error(
    sock_path, call, response
):
    """The stream is still in sync here (one full line was read), so the
    connection stays usable."""
    responses = [response, {"ok": True, "version": "v", "uptime_s": 1}]
    async with FakeCommandServer(sock_path, lambda _request: responses.pop(0)):
        async with AgentCommandConnection(sock_path) as conn:
            with pytest.raises(ProtocolError, match="unexpected response shape"):
                await call(conn)
            assert (await conn.ping()).version == "v"


async def test_failed_request_after_eof_marks_connection_broken(sock_path):
    async def handle(reader, writer):
        await reader.readline()
        writer.close()

    server = await asyncio.start_unix_server(handle, path=str(sock_path))
    try:
        async with AgentCommandConnection(sock_path) as conn:
            with pytest.raises(ProtocolError, match="closed"):
                await conn.ping()
            with pytest.raises(ProtocolError, match="connection broken"):
                await conn.ping()
    finally:
        server.close()
        await server.wait_closed()


async def test_broken_property_follows_connection_state(sock_path):
    async with FakeCommandServer(sock_path, lambda _req: {"ok": True}):
        conn = AgentCommandConnection(sock_path)
        assert not conn.broken
        await conn.connect()
        try:
            assert not conn.broken
            conn._mark_broken()
            assert conn.broken
            await conn.connect()
            assert not conn.broken
        finally:
            await conn.close()


async def test_malformed_response_marks_connection_broken(sock_path):
    async def handle(reader, writer):
        await reader.readline()
        writer.write(b"not json\n")
        await writer.drain()
        await asyncio.sleep(0.2)
        writer.close()

    server = await asyncio.start_unix_server(handle, path=str(sock_path))
    try:
        async with AgentCommandConnection(sock_path) as conn:
            with pytest.raises(ProtocolError, match="malformed response"):
                await conn.ping()
            with pytest.raises(ProtocolError, match="connection broken"):
                await conn.ping()
    finally:
        server.close()
        await server.wait_closed()


async def test_cancelled_request_marks_connection_broken(sock_path):
    """A cancelled request may or may not have been answered; its response, if
    it arrives, must never be read by the next request."""

    async def handle(reader, writer):
        await reader.readline()  # never answers
        await asyncio.sleep(1)
        writer.close()

    server = await asyncio.start_unix_server(handle, path=str(sock_path))
    try:
        async with AgentCommandConnection(sock_path) as conn:
            task = asyncio.ensure_future(conn.ping())
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            with pytest.raises(ProtocolError, match="connection broken"):
                await conn.ping()
    finally:
        server.close()
        await server.wait_closed()


async def test_close_during_an_in_flight_request_raises_protocol_error(sock_path):
    """`close()` between a request's start and its write must not surface as an
    `AttributeError` on a cleared reader/writer."""

    async def handle(reader, writer):
        await reader.readline()  # never answers
        await asyncio.sleep(1)
        writer.close()

    server = await asyncio.start_unix_server(handle, path=str(sock_path))
    try:
        conn = AgentCommandConnection(sock_path)
        await conn.connect()
        task = asyncio.ensure_future(conn.ping())
        await asyncio.sleep(0.05)
        await conn.close()
        with pytest.raises(ProtocolError):
            await task
    finally:
        server.close()
        await server.wait_closed()


async def _silent_server(sock_path):
    async def handle(reader, writer):
        await reader.readline()  # accepts, never answers
        await asyncio.sleep(5)
        writer.close()

    return await asyncio.start_unix_server(handle, path=str(sock_path))


async def test_request_times_out_and_breaks_the_connection(sock_path):
    server = await _silent_server(sock_path)
    try:
        async with AgentCommandConnection(sock_path, request_timeout=0.1) as conn:
            with pytest.raises(ProtocolError, match=r"no response within 0\.1s"):
                await conn.request(Click("OK"))
            with pytest.raises(ProtocolError, match="connection broken"):
                await conn.request(Click("OK"))
    finally:
        server.close()
        await server.wait_closed()


async def test_dump_uses_its_own_longer_timeout(sock_path, monkeypatch):
    monkeypatch.setattr(Dump, "timeout", 2.0)

    async def handle(reader, writer):
        while await reader.readline():
            await asyncio.sleep(0.2)
            writer.write(b'{"ok": true, "components": []}\n')
            await writer.drain()
        writer.close()

    server = await asyncio.start_unix_server(handle, path=str(sock_path))
    try:
        async with AgentCommandConnection(sock_path, request_timeout=0.05) as conn:
            assert await conn.request(Dump()) == []
            with pytest.raises(ProtocolError, match=r"no response within 0\.05s"):
                await conn.request(Click("OK"))
    finally:
        server.close()
        await server.wait_closed()


async def test_dump_times_out_at_its_own_limit(sock_path, monkeypatch):
    monkeypatch.setattr(Dump, "timeout", 0.1)
    server = await _silent_server(sock_path)
    try:
        async with AgentCommandConnection(sock_path, request_timeout=5.0) as conn:
            with pytest.raises(ProtocolError, match=r"no response within 0\.1s"):
                await conn.request(Dump())
    finally:
        server.close()
        await server.wait_closed()


async def test_time_waiting_for_the_lock_does_not_count_towards_the_timeout(
    sock_path,
):
    async def handle(reader, writer):
        while await reader.readline():
            await asyncio.sleep(0.15)
            writer.write(b'{"ok": true, "value": "v"}\n')
            await writer.drain()
        writer.close()

    server = await asyncio.start_unix_server(handle, path=str(sock_path))
    try:
        async with AgentCommandConnection(sock_path, request_timeout=0.25) as conn:
            # The second caller waits ~0.15s for the lock, then ~0.15s on the wire.
            results = await asyncio.gather(
                conn.request(GetText("a")), conn.request(GetText("b"))
            )
        assert results == ["v", "v"]
    finally:
        server.close()
        await server.wait_closed()


async def test_connect_resets_the_broken_state(sock_path):
    async def handle(reader, writer):
        await reader.readline()
        writer.close()

    server = await asyncio.start_unix_server(handle, path=str(sock_path))
    try:
        conn = AgentCommandConnection(sock_path)
        await conn.connect()
        with pytest.raises(ProtocolError, match="closed"):
            await conn.ping()
        await conn.close()
        await conn.connect()
        with pytest.raises(ProtocolError, match="closed"):  # not "broken"
            await conn.ping()
        await conn.close()
    finally:
        server.close()
        await server.wait_closed()


# --- AgentEventConnection -----------------------------------------------------------


async def test_messages_yields_parsed_events_in_order(sock_path):
    sock = sock_path

    scripted = [
        {"type": "hello", "protocol_version": 1},
        {"type": "snapshot", "windows": []},
        {
            "type": "event",
            "seq": 1,
            "kind": "window_opened",
            "window": {"class": "ibgateway.ax", "title": "IBKR Gateway"},
        },
        {"type": "overflow", "from_seq": 1},
        {"type": "keepalive", "ts": 100},
    ]
    async with FakeEventServer(sock, scripted):
        async with AgentEventConnection(sock) as conn:
            received = [msg async for msg in conn.messages()]

    assert received == [
        Hello(protocol_version=1),
        Snapshot(windows=[]),
        WindowEvent(
            seq=1,
            kind="window_opened",
            window=WindowInfo(class_="ibgateway.ax", title="IBKR Gateway"),
        ),
        Overflow(from_seq=1),
        Keepalive(ts=100),
    ]


async def test_messages_stops_cleanly_on_eof(sock_path):
    sock = sock_path

    async with FakeEventServer(sock, [{"type": "hello", "protocol_version": 1}]):
        async with AgentEventConnection(sock) as conn:
            received = [msg async for msg in conn.messages()]
    assert received == [Hello(protocol_version=1)]


async def test_malformed_response_message_is_truncated(sock_path):
    sock = sock_path

    async def handle(reader, writer):
        await reader.readline()
        writer.write(b"x" * 5000 + b"\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_unix_server(handle, path=str(sock))
    try:
        async with AgentCommandConnection(sock) as conn:
            with pytest.raises(ProtocolError, match="malformed response") as info:
                await conn.ping()
    finally:
        server.close()
        await server.wait_closed()
    assert len(str(info.value)) < 400
    assert "(5005 chars)" in str(info.value)  # repr length: b'' + 5000 x + \n


async def test_malformed_event_message_is_truncated(sock_path):
    sock = sock_path

    async with FakeEventServer(sock, ["x" * 5000]):
        async with AgentEventConnection(sock) as conn:
            with pytest.raises(ProtocolError, match="malformed event line") as info:
                async for _ in conn.messages():
                    pass
    assert len(str(info.value)) < 400
    assert " chars)" in str(info.value)


async def test_messages_raises_on_malformed_line(sock_path):
    sock = sock_path

    async with FakeEventServer(sock, ["not json"]):
        async with AgentEventConnection(sock) as conn:
            with pytest.raises(ProtocolError, match="malformed event line"):
                async for _ in conn.messages():
                    pass


@pytest.mark.parametrize(
    "message",
    [
        {"type": "hello"},
        {"type": "snapshot", "windows": "nope"},
        {"type": "event", "seq": 1, "kind": "window_opened"},
        {"type": "overflow", "from_seq": "x"},
    ],
)
async def test_messages_raises_protocol_error_on_a_bad_shape(sock_path, message):
    async with FakeEventServer(sock_path, [message]):
        async with AgentEventConnection(sock_path) as conn:
            with pytest.raises(ProtocolError, match="unexpected event shape"):
                async for _ in conn.messages():
                    pass


async def test_messages_raises_protocol_error_on_an_overlong_line(
    sock_path, monkeypatch
):
    monkeypatch.setattr(agent_client, "_STREAM_READ_LIMIT", 1024)
    line = json.dumps({"type": "keepalive", "ts": 1, "pad": "x" * 1500})
    async with FakeEventServer(sock_path, [line]):
        async with AgentEventConnection(sock_path) as conn:
            with pytest.raises(ProtocolError):
                async for _ in conn.messages():
                    pass


async def test_event_messages_before_connect_raises_protocol_error():
    conn = AgentEventConnection("/nonexistent/does-not-matter.sock")
    with pytest.raises(ProtocolError, match="not connected"):
        async for _ in conn.messages():
            pass
