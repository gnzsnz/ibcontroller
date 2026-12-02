"""Unit tests for diagnostics.py -- same fake-socket-server pattern
test_recognisers.py's own `watch_for_unprompted_windows` tests use."""

from __future__ import annotations

import asyncio
import logging

import pytest

from ibcontroller.agent_client import (
    AgentCommandConnection,
    AgentEventConnection,
    Component,
    WindowEvent,
    WindowInfo,
)
from ibcontroller.config import DiagnosticScope, DiagnosticWhen
from ibcontroller.diagnostics import (
    format_dump,
    sweep_settings_tree,
    watch_for_diagnostics,
)
from ibcontroller.dialogs import ClickStep, DialogEntry, MatchGroup
from ibcontroller.dispatch import Dispatcher
from ibcontroller.recognisers import DialogRecognizer, RecognizerRegistry
from tests.fakes import FakeCommandServer, FakeEventServer

pytestmark = pytest.mark.asyncio

_ENTRY = DialogEntry(
    name="test_entry",
    default="on",
    match=[MatchGroup(title="Warning")],
    modes={"on": [ClickStep("OK")]},
)


async def _start(cmd_sock, event_sock) -> Dispatcher:
    dispatcher = Dispatcher(
        AgentCommandConnection(cmd_sock), AgentEventConnection(event_sock)
    )
    await dispatcher.start()
    return dispatcher


def _event(kind: str, title: str, window_id: str = "w1") -> WindowEvent:
    return WindowEvent(
        seq=1,
        kind=kind,
        window=WindowInfo(class_="x", title=title, window_id=window_id),
    )


def test_format_dump_includes_only_present_optional_fields():
    event = _event("window_opened", "Warning")
    components = [
        Component(
            class_="javax.swing.JLabel", text="hello", enabled=True, visible=True
        ),
        Component(class_="javax.swing.JButton", name="ok_button"),
    ]
    text = format_dump(event, components)
    assert "window_opened x 'Warning' window_id=w1" in text
    assert "javax.swing.JLabel text='hello' enabled=True visible=True" in text
    assert "javax.swing.JButton name='ok_button' enabled=False visible=False" in text


async def test_watch_for_diagnostics_is_a_noop_when_when_is_never(
    sock_path, event_sock_path
):
    async with (
        FakeCommandServer(sock_path, lambda request: {"ok": True}),
        FakeEventServer(event_sock_path, []),
    ):
        dispatcher = await _start(sock_path, event_sock_path)
        try:
            registry = RecognizerRegistry([])
            calls = []
            await asyncio.wait_for(
                watch_for_diagnostics(
                    registry,
                    dispatcher,
                    DiagnosticScope.ALL,
                    DiagnosticWhen.NEVER,
                    sink=lambda event, text: calls.append((event, text)),
                ),
                timeout=1.0,
            )
        finally:
            await dispatcher.stop()

    assert calls == []


async def test_watch_for_diagnostics_dumps_a_known_window_when_scope_is_known(
    sock_path, event_sock_path
):
    def responder(request):
        if request.get("cmd") == "dump":
            return {
                "ok": True,
                "components": [
                    {"class": "javax.swing.JLabel", "accessible_name": "Warning"}
                ],
            }
        return {"ok": True}

    async with (
        FakeCommandServer(sock_path, responder),
        FakeEventServer(event_sock_path, []),
    ):
        dispatcher = await _start(sock_path, event_sock_path)
        try:
            registry = RecognizerRegistry([DialogRecognizer(_ENTRY, "on")])
            calls = []
            watcher = asyncio.ensure_future(
                watch_for_diagnostics(
                    registry,
                    dispatcher,
                    DiagnosticScope.KNOWN,
                    DiagnosticWhen.OPEN,
                    sink=lambda event, text: calls.append((event, text)),
                )
            )
            await asyncio.sleep(0.05)
            dispatcher._window_events.emit(_event("window_opened", "Warning"))
            await asyncio.sleep(0.2)
            watcher.cancel()
            with pytest.raises(asyncio.CancelledError):
                await watcher
            assert len(dispatcher._window_events) == 0  # subscription released
        finally:
            await dispatcher.stop()

    assert len(calls) == 1
    assert "javax.swing.JLabel" in calls[0][1]


async def test_watch_for_diagnostics_skips_an_unknown_window_when_scope_is_known(
    sock_path, event_sock_path
):
    def responder(request):
        if request.get("cmd") == "dump":
            return {"ok": True, "components": []}
        return {"ok": True}

    async with (
        FakeCommandServer(sock_path, responder),
        FakeEventServer(event_sock_path, []),
    ):
        dispatcher = await _start(sock_path, event_sock_path)
        try:
            registry = RecognizerRegistry([DialogRecognizer(_ENTRY, "on")])
            calls = []
            watcher = asyncio.ensure_future(
                watch_for_diagnostics(
                    registry,
                    dispatcher,
                    DiagnosticScope.KNOWN,
                    DiagnosticWhen.OPEN,
                    sink=lambda event, text: calls.append((event, text)),
                )
            )
            await asyncio.sleep(0.05)
            dispatcher._window_events.emit(_event("window_opened", "Unrelated"))
            await asyncio.sleep(0.2)
            watcher.cancel()
            with pytest.raises(asyncio.CancelledError):
                await watcher
        finally:
            await dispatcher.stop()

    assert calls == []


async def test_watch_for_diagnostics_falls_back_on_a_vanished_window(
    sock_path, event_sock_path
):
    """`window_closed` can't be dumped -- the window is already gone by the
    time this task reacts to the push over the socket."""

    def responder(request):
        if request.get("cmd") == "dump":
            return {"ok": False, "error": "window_gone", "detail": "gone"}
        return {"ok": True}

    async with (
        FakeCommandServer(sock_path, responder),
        FakeEventServer(event_sock_path, []),
    ):
        dispatcher = await _start(sock_path, event_sock_path)
        try:
            registry = RecognizerRegistry([])
            calls = []
            watcher = asyncio.ensure_future(
                watch_for_diagnostics(
                    registry,
                    dispatcher,
                    DiagnosticScope.ALL,
                    DiagnosticWhen.OPENCLOSE,
                    sink=lambda event, text: calls.append((event, text)),
                )
            )
            await asyncio.sleep(0.05)
            dispatcher._window_events.emit(_event("window_closed", "Warning"))
            await asyncio.sleep(0.2)
            watcher.cancel()
            with pytest.raises(asyncio.CancelledError):
                await watcher
        finally:
            await dispatcher.stop()

    assert len(calls) == 1
    assert "window already gone" in calls[0][1]


async def test_sweep_settings_tree_dumps_each_path_and_reports_missing_ones(
    sock_path, event_sock_path
):
    requests = []

    def responder(request):
        requests.append(request)
        if request.get("cmd") == "expand_tree" and request["path"] == "Nope":
            return {"ok": False, "error": "not_found", "detail": "no such node"}
        if request.get("cmd") == "dump":
            return {
                "ok": True,
                "components": [{"class": "javax.swing.JLabel", "text": "panel"}],
            }
        return {"ok": True}

    async with (
        FakeCommandServer(sock_path, responder),
        FakeEventServer(event_sock_path, []),
    ):
        dispatcher = await _start(sock_path, event_sock_path)
        try:
            out: list[str] = []
            await sweep_settings_tree(
                dispatcher, "w1", ["API", "Nope", "Orders"], out.append
            )
        finally:
            await dispatcher.stop()

    assert [r["cmd"] for r in requests] == [
        "expand_tree",
        "dump",
        "expand_tree",
        "expand_tree",
        "dump",
    ]
    assert len(out) == 3
    assert "'API' window_id=w1" in out[0]
    assert "text='panel'" in out[0]
    assert out[1] == "'Nope' not found"
    assert "'Orders'" in out[2]


async def test_watch_for_diagnostics_survives_a_failed_dump(
    sock_path, event_sock_path, caplog
):
    """A dump failing with an agent error is logged; the next window
    is still dumped."""
    dumps = []

    def responder(request):
        if request.get("cmd") == "dump":
            dumps.append(request.get("window_id"))
            if request.get("window_id") == "w1":
                return {"ok": False, "error": "agent_error", "detail": "x"}
            return {"ok": True, "components": [{"class": "javax.swing.JLabel"}]}
        return {"ok": True}

    async with (
        FakeCommandServer(sock_path, responder),
        FakeEventServer(event_sock_path, []),
    ):
        dispatcher = await _start(sock_path, event_sock_path)
        try:
            calls = []
            watcher = asyncio.ensure_future(
                watch_for_diagnostics(
                    RecognizerRegistry([]),
                    dispatcher,
                    DiagnosticScope.ALL,
                    DiagnosticWhen.OPEN,
                    sink=lambda event, text: calls.append(event),
                )
            )
            await asyncio.sleep(0.05)
            with caplog.at_level(logging.WARNING, logger="ibcontroller.diagnostics"):
                dispatcher._window_events.emit(_event("window_opened", "A", "w1"))
                dispatcher._window_events.emit(_event("window_opened", "B", "w2"))
                await asyncio.sleep(0.3)
            assert not watcher.done()
            watcher.cancel()
            with pytest.raises(asyncio.CancelledError):
                await watcher
        finally:
            await dispatcher.stop()

    assert dumps == ["w1", "w2"]
    assert len(calls) == 1
    assert any("diagnostic dump failed" in m for m in caplog.messages)


async def _run_watcher(
    sock_path, event_sock_path, scope, when, emissions, registry=None
):
    """Runs the watcher, performs `emissions(dispatcher)`, returns
    `(sink_calls, dump_command_count)`."""
    dumps = []

    def responder(request):
        if request.get("cmd") == "dump":
            dumps.append(request)
            return {
                "ok": True,
                "components": [{"class": "javax.swing.JLabel"}],
            }
        return {"ok": True}

    calls = []
    async with (
        FakeCommandServer(sock_path, responder),
        FakeEventServer(event_sock_path, []),
    ):
        dispatcher = await _start(sock_path, event_sock_path)
        try:
            watcher = asyncio.ensure_future(
                watch_for_diagnostics(
                    registry or RecognizerRegistry([]),
                    dispatcher,
                    scope,
                    when,
                    sink=lambda event, text: calls.append((event, text)),
                )
            )
            await asyncio.sleep(0.05)
            emissions(dispatcher)
            await asyncio.sleep(0.2)
            watcher.cancel()
            with pytest.raises(asyncio.CancelledError):
                await watcher
        finally:
            await dispatcher.stop()
    return calls, len(dumps)


async def test_activate_dumps_on_window_activated(sock_path, event_sock_path):
    calls, _ = await _run_watcher(
        sock_path,
        event_sock_path,
        DiagnosticScope.ALL,
        DiagnosticWhen.ACTIVATE,
        lambda d: d._observation_events.emit(_event("window_activated", "Main")),
    )
    assert len(calls) == 1
    assert calls[0][0].kind == "window_activated"
    assert "javax.swing.JLabel" in calls[0][1]


async def test_activate_also_dumps_on_open_but_ignores_deactivated(
    sock_path, event_sock_path
):
    def emit(dispatcher):
        dispatcher._window_events.emit(_event("window_opened", "Main"))
        dispatcher._observation_events.emit(_event("window_deactivated", "Main"))

    calls, _ = await _run_watcher(
        sock_path,
        event_sock_path,
        DiagnosticScope.ALL,
        DiagnosticWhen.ACTIVATE,
        emit,
    )
    assert [c[0].kind for c in calls] == ["window_opened"]


async def test_open_ignores_activation_events(sock_path, event_sock_path):
    calls, dumps = await _run_watcher(
        sock_path,
        event_sock_path,
        DiagnosticScope.ALL,
        DiagnosticWhen.OPEN,
        lambda d: d._observation_events.emit(_event("window_activated", "Main")),
    )
    assert calls == []
    assert dumps == 0


async def test_activate_respects_scope(sock_path, event_sock_path):
    calls, _ = await _run_watcher(
        sock_path,
        event_sock_path,
        DiagnosticScope.KNOWN,
        DiagnosticWhen.ACTIVATE,
        lambda d: d._observation_events.emit(_event("window_activated", "Unrelated")),
        registry=RecognizerRegistry([DialogRecognizer(_ENTRY, "on")]),
    )
    assert calls == []
