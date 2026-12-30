"""control_loop.py -- the top-level orchestrator.

launch -> login (with the always-on background watcher running concurrently) ->
declarative settings (the entries that have a value in `[ibkr]`) ->
a main loop that keeps the instance alive -> clean shutdown, whatever the reason.

Ties together L1/L5/L6/L7 (`launcher.py`/`recognisers.py`/`login.py`/
`settings.py`) into one continuously-running instance session.

Not a state machine -- a fixed sequence (like Login and Settings) that falls
into an indefinite wait once there's nothing left to actively do. The real
work for as long as an instance runs happens in `watch_for_unprompted_windows`
(a background task) and `Dispatcher`'s own event-reader/command-worker tasks;
this module's "main loop" just waits for one of those to end, or for the
caller to cancel it.

Shutdown has six causes, raced together (`asyncio.wait(...,
return_when=FIRST_COMPLETED)`), all converging on one exit path:

- **REQUESTED**: caller cancels this coroutine's own task.
- **PROCESS_CLOSED** / **PROCESS_EXITED**: `launched.process.wait()` returns
  -- `PROCESS_CLOSED` for returncode 0 (Gateway/TWS chose to exit: a manual
  File>Close, auto-logoff), `PROCESS_EXITED` otherwise (crash, kill). Either
  can be a scheduled daily restart (it kills the whole JVM,
  not an in-place UI restart), decided by the `autorestart` marker. Raced
  against every phase of the cycle, not just the post-login `READY` wait, so
  a process dying during login or settings application is classified the
  same way instead of hanging on a login-side timeout that's either unbounded
  or unrelated to the process being gone.
- **CONNECTION_LOST**: `Dispatcher.tasks` ends while the process is still
  alive -- a distinct failure mode from process-exit, also raced across every
  phase.
- Login failures have no cause: `login.CredentialsRejectedError`/
  `TransientLoginError` (from `watch_for_unprompted_windows`) and
  `login.MfaTimeoutError` (the exit-interval watchdog) propagate as
  exceptions from every phase, including the post-login `READY` wait.
- **COLD_RESTART**: `Config.cold_restart_time` reached (TWS and Gateway
  alike, see `schedule.py`) -- a self-scheduled tidy close-down followed by a
  full fresh relogin via `launch_instance` (no restart hash, deliberately not
  a silent relogin, and not IBC's native-launcher `File > Restart`
  mechanism), forcing the weekly full reauth IBKR requires around Sunday
  01:00 US/Eastern token invalidation.
- **TIDY_CLOSEDOWN**: `Config.closedown_at` reached (TWS and Gateway alike)
  -- a self-scheduled tidy close-down with no relaunch; the control loop
  stops for good, same as any other terminal cause.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from datetime import datetime
from enum import Enum, auto
from pathlib import Path
from typing import Any, ClassVar, Protocol

import attrs

from ibcontroller.agent_client import AgentClientError, ProtocolError, WindowEvent
from ibcontroller.config import Config, MfaTimeoutAction, Program
from ibcontroller.diagnostics import sweep_settings_tree, watch_for_diagnostics
from ibcontroller.dialogs import DialogChoice
from ibcontroller.dispatch import Dispatcher
from ibcontroller.errors import IBControllerError
from ibcontroller.labels import Labels
from ibcontroller.launcher import (
    LaunchedInstance,
    find_autorestart_hash,
    is_restart,
    launch_instance,
)
from ibcontroller.logging_setup import stop_logging
from ibcontroller.login import (
    LoginFrameTimeoutError,
    LoginManager,
    MfaTimeoutError,
    SessionState,
    TransientLoginError,
)
from ibcontroller.management import clean_shutdown
from ibcontroller.recognisers import (
    ExitKind,
    ExitProgressRecognizer,
    build_default_registry,
    watch_for_unprompted_windows,
)
from ibcontroller.schedule import ScheduledAction, next_scheduled_shutdown
from ibcontroller.settings import (
    SettingChoice,
    SettingsError,
    apply_declarative_settings,
)

logger = logging.getLogger(__name__)


class ShutdownCause(Enum):
    REQUESTED = auto()
    PROCESS_CLOSED = auto()
    PROCESS_EXITED = auto()
    CONNECTION_LOST = auto()
    COLD_RESTART = auto()
    TIDY_CLOSEDOWN = auto()


# Either way the JVM is gone -- a scheduled restart can end as both.
_SCHEDULE_POLL_SECONDS = 60.0  # max sleep between wall-clock re-reads
_PROCESS_GONE = frozenset({ShutdownCause.PROCESS_CLOSED, ShutdownCause.PROCESS_EXITED})


def _process_gone_cause(returncode: int | None) -> ShutdownCause:
    """Returncode 0 means Gateway/TWS exited by choice (File>Close,
    auto-logoff); anything else is a crash or kill -- IBC's `ibcstart.sh`
    passes the same distinction through as its own exit status."""
    return (
        ShutdownCause.PROCESS_CLOSED
        if returncode == 0
        else ShutdownCause.PROCESS_EXITED
    )


class RestartCapExceededError(IBControllerError):
    """`Config.restart_cap` consecutive relaunches never reached READY. Stopping
    avoids looping on a login that cannot succeed (and a 2FA push per lap)."""

    exit_code: ClassVar[int] = 70  # EX_SOFTWARE


@attrs.define
class _Lap:
    """What one `_run_one_cycle` lap learned that `run_control_loop` needs
    even when the lap ends in an exception."""

    reached_ready: bool = False
    exit_kind: ExitKind | None = None  # from the progress window, if one was seen


@attrs.define
class _RelaunchBudget:
    """Consecutive relaunches that never reached READY, against `Config.restart_cap`."""

    cap: int
    failed: int = 0

    def note(self, lap: _Lap) -> None:
        """Counts one relaunch; raises `RestartCapExceededError` past the cap."""
        self.failed = 0 if lap.reached_ready else self.failed + 1
        if self.failed > self.cap:
            raise RestartCapExceededError(
                f"{self.cap} consecutive relaunches never reached READY "
                f"(restart_cap={self.cap})"
            )


class StartupState(Enum):
    """One instance's coarse lifecycle step, logged at each transition.
    Observer only -- has zero effect on control flow.

    `LOGGING_IN` deliberately covers both a fresh login and a restart-skip
    relogin -- `login.py`'s own `LoginManager.state` (a finer `LoginState`
    enum) already distinguishes those; this coarser field doesn't need to
    duplicate it."""

    LAUNCHING = auto()
    LOGGING_IN = auto()
    APPLYING_SETTINGS = auto()
    READY = auto()
    SHUTTING_DOWN = auto()


def _log_transition(previous: StartupState, new: StartupState) -> None:
    logger.info("IBController > startup state: %s -> %s", previous.name, new.name)


async def _run_to_completion(aw: Awaitable[None]) -> None:
    """Awaits `aw` through any number of cancellations, then re-raises the
    first one. A second SIGINT/SIGTERM must not abort a shutdown midway and
    leave the JVM running; `aw` must be bounded on its own."""
    task = asyncio.ensure_future(aw)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.cancelled():
                raise
            cancelled = True
    task.result()
    if cancelled:
        raise asyncio.CancelledError


def _settings_sweep(
    dispatcher: Dispatcher, labels: Labels, config: Config
) -> Callable[[str | None], Awaitable[None]] | None:
    """The `diagnostic_settings_sweep` step for `apply_declarative_settings`'s
    `after_apply` hook, or `None` when the option is off. Wired here so
    Settings does not depend on Diagnostic."""
    if not config.diagnostic_settings_sweep:
        return None
    return lambda window_id: sweep_settings_tree(
        dispatcher, window_id, labels.settings.sweep_paths
    )


async def _apply_declarative_settings_or_log(
    launched: LaunchedInstance,
    labels: Labels,
    config: Config,
    session: SessionState,
    settings: Sequence[SettingChoice],
) -> None:
    """`apply_declarative_settings`, with a local error boundary -- a
    Settings-application failure must not tear down an otherwise-healthy,
    already-logged-in session. Matches IBC's own `ConfigurationTask.java`,
    which recovers from exactly this step (`catch (Exception e) {
    Utils.logException(e); }`) while every other step stays fatal on an
    unhandled exception."""
    try:
        await apply_declarative_settings(
            launched.dispatcher,
            labels,
            config,
            session,
            settings,
            after_apply=_settings_sweep(launched.dispatcher, labels, config),
        )
    except (
        AgentClientError,
        SettingsError,
        TimeoutError,
    ) as exc:  # expected: bad path, no dialog, OK rejected
        logger.error(
            "IBController > declarative settings application failed: %s -- "
            "continuing without them",
            exc,
        )
    except Exception:
        logger.exception(
            "IBController > declarative settings application failed -- "
            "continuing without them"
        )


async def run_control_loop(
    config: Config,
    agent_jar: str | Path,
    *,
    labels: Labels,
    dialogs: Sequence[DialogChoice],
    settings: Sequence[SettingChoice] = (),
) -> ShutdownCause:
    """The outer loop -- ports IBC's own `ibcstart.sh` shape (a `while` loop
    wrapped around the entire JVM invocation) around one lap of
    `_run_one_cycle`. Gateway/TWS restarts on a schedule daily and that
    restart kills the whole JVM, so a naive single-lap loop would stop on the
    first restart. On `PROCESS_CLOSED`/`PROCESS_EXITED`, checks the
    `autorestart` marker file
    (`launcher.is_restart`) -- if present, Gateway expects a relaunch that skips
    full authentication, so loop back to `launch_instance`; if absent, this
    was a genuine unscheduled exit and the loop stops for good. Every other
    cause returns immediately -- only a confirmed scheduled restart loops.

    On a confirmed restart, extracts the marker's account hash
    (`launcher.find_autorestart_hash`) and passes it to the next lap's
    `launch_instance`, which adds `-Drestart=<hash>` to the JVM command line
    -- matching IBC's own `ibcstart.sh` and ibctl; the marker's mere presence
    is not sufficient on its own.

    The progress window seen before the exit (`ExitKind`) shortens this: a
    "Shutdown progress" window stops the loop without the marker poll. A
    "Restart in progress" window with a clean exit and no marker on TWS is a
    File > Logout: relaunch with a full fresh login (`restart_hash=None`).

    More cases relaunch (IBC parity): `LoginFrameTimeoutError` (the login
    frame itself never appeared -- IBC error code 1112, always relaunched, not
    gated by any config) keeps the current `restart_hash`, matching
    `ibcstart.sh`'s no-op branch for 1112, so a frame timeout after a scheduled
    restart still relogins silently. `MfaTimeoutError` when
    `Config.mfa_timeout_action` is `RESTART` relaunches with a full fresh login
    (`restart_hash=None`);
    `EXIT`, the default, re-raises instead so the caller sees it.
    `recognisers.TransientLoginError` (a "Login failed"/"Login Error"
    dialog, or a Gateway "Connection to server failed" reason that isn't a
    known credential/account one) always relaunches with a full
    fresh login, matching IBC's own unconditional cold-restart for these
    dialogs.

    Every relaunch of a lap that never reached READY counts toward
    `Config.restart_cap`; past it `RestartCapExceededError` ends the loop. A lap
    that reaches READY resets the count.

    Cancelling this coroutine's own task requests a graceful stop at any
    point, including mid-relaunch, and always returns
    `ShutdownCause.REQUESTED` rather than propagating `CancelledError` --
    this coroutine is the documented cancellation boundary, so nothing else
    needs a `try`/`except CancelledError` around it."""
    restart_hash: str | None = None
    budget = _RelaunchBudget(config.restart_cap)
    try:
        while True:
            lap = _Lap()
            try:
                cause, settings_dir = await _run_one_cycle(
                    config,
                    agent_jar,
                    labels,
                    dialogs,
                    settings,
                    restart_hash=restart_hash,
                    lap=lap,
                )
            except LoginFrameTimeoutError as exc:
                budget.note(lap)
                logger.warning(
                    "IBController > login frame never appeared -- relaunching "
                    "(restart hash=%s): %s",
                    restart_hash,
                    exc,
                )
                continue
            except MfaTimeoutError as exc:
                if config.mfa_timeout_action is not MfaTimeoutAction.RESTART:
                    raise
                budget.note(lap)
                restart_hash = None
                logger.warning(
                    "IBController > mfa_timeout_action=restart -- relaunching "
                    "with a full fresh login: %s",
                    exc,
                )
                continue
            except TransientLoginError as exc:
                budget.note(lap)
                restart_hash = None
                logger.warning(
                    "IBController > transient login failure -- relaunching "
                    "with a full fresh login: %s",
                    exc,
                )
                continue
            if cause is ShutdownCause.COLD_RESTART:
                budget.note(lap)
                restart_hash = None
                logger.warning(
                    "IBController > cold_restart_time reached -- relaunching "
                    "with a full fresh login (no restart hash)"
                )
                continue
            if cause in _PROCESS_GONE and lap.exit_kind is not ExitKind.SHUTDOWN:
                if await _is_restart_with_grace(settings_dir):
                    budget.note(lap)
                    restart_hash = await find_autorestart_hash(settings_dir)
                    logger.warning(
                        "Gateway restarted on its own schedule (autorestart marker "
                        "present at %s, hash=%s) -- relaunching",
                        settings_dir,
                        restart_hash,
                    )
                    continue
                if (
                    lap.exit_kind is ExitKind.RESTART
                    and cause is ShutdownCause.PROCESS_CLOSED
                    and config.program is Program.TWS
                ):
                    # Restart window, clean exit, no marker: File > Logout.
                    budget.note(lap)
                    restart_hash = None
                    logger.warning(
                        "IBController > TWS logged out (restart window, no "
                        "autorestart marker) -- relaunching with a full fresh login"
                    )
                    continue
            return cause
    except asyncio.CancelledError:
        logger.info("IBController > control loop stop requested (task cancelled)")
        return ShutdownCause.REQUESTED
    finally:
        # Drain `logging_setup`'s listener threads on the way out -- whatever the
        # last lap logged or traced is still in its queues until this joins them.
        stop_logging()


class _HasReturncode(Protocol):
    """The only slice of `asyncio.subprocess.Process` this function actually
    reads -- narrowed so tests can pass a lightweight stand-in instead of a
    real subprocess. A property, not a plain attribute, to structurally match
    `asyncio.subprocess.Process.returncode`, which is itself a property."""

    @property
    def returncode(self) -> int | None: ...


def _failed_by_lost_agent(task: asyncio.Task) -> bool:
    """True when `task` ended with a transport error, the way a command in
    flight fails when the JVM goes away."""
    if not task.done() or task.cancelled():
        return False
    exc = task.exception()
    return isinstance(exc, ProtocolError) or (
        isinstance(exc, OSError) and not isinstance(exc, TimeoutError)
    )


def _agent_gone_cause(
    task: asyncio.Task, process: _HasReturncode
) -> ShutdownCause | None:
    """Process-exit cause when `task` failed only because the agent died, else
    None. `returncode` is ground truth, whichever task asyncio reported first."""
    if process.returncode is not None and _failed_by_lost_agent(task):
        return _process_gone_cause(process.returncode)
    return None


async def _wait_for_first_completion(
    *,
    main_tasks: Sequence[asyncio.Task],
    process_done: asyncio.Task,
    dispatcher_tasks: Sequence[asyncio.Task],
    process: _HasReturncode,
    grace_period: float = 2.0,
) -> asyncio.Task:
    """Races `main_tasks` (the phase-specific work -- login, settings
    application, or the READY-state `watcher`/`scheduled_shutdown` pair)
    against `process_done`/`dispatcher_tasks` and returns whichever finished
    first. Shared by every phase of `_run_one_cycle` (directly at READY, via
    `_run_phase_watching_process` before it) so a dead process or lost
    connection is classified the same way regardless of the instance's
    current phase.

    A JVM closes its own sockets early in its shutdown sequence -- well
    before the OS reaps the process and asyncio's child watcher sets
    `process.returncode` -- so on a real process exit, a dispatcher task
    noticing the dropped connection can be the one `asyncio.wait` reports as
    first-completed, moments ahead of `process_done` itself, which would
    misclassify a scheduled restart as `CONNECTION_LOST`.

    When that happens (some other task finished first and `returncode` isn't
    set yet), gives `process_done` a short bounded window to catch up before
    returning -- same shape as `_is_restart_with_grace`'s own poll: bound the
    race statistically rather than trusting an instant check or waiting
    forever. Deliberately still returns the *original* first-finished task
    (not `process_done`) either way -- callers already fall back to checking
    `process.returncode` directly, so they pick up a `PROCESS_EXITED`
    classification correctly regardless of which task object this returns,
    as long as `returncode` itself is now set. The same grace applies to a
    main task that failed with a transport error (a command cut off by the
    JVM exiting). Ties resolve in argument order."""
    tasks = [*main_tasks, process_done, *dispatcher_tasks]
    done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finished = next(task for task in tasks if task in done)  # stable pick
    if (
        finished is not process_done
        and (finished not in main_tasks or _failed_by_lost_agent(finished))
        and process.returncode is None
    ):
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(process_done), timeout=grace_period)
    return finished


async def _is_restart_with_grace(
    settings_dir: str, *, grace_period: float = 5.0, poll_interval: float = 0.2
) -> bool:
    """`is_restart()`, retried for a short bounded window -- the `autorestart`
    marker can show up on disk slightly after `process.wait()` returns, so a
    single immediate check can miss a genuine restart. Same shape as
    `settings._await_menu_ready`'s splash-close wait: poll a short bounded
    window rather than trusting an instant check or waiting forever."""
    for _ in range(int(grace_period / poll_interval) + 1):
        if await is_restart(settings_dir):
            return True
        await asyncio.sleep(poll_interval)
    return False


class _PhaseAborted(Exception):
    """Signals that `process_done`/a dispatcher task won the race inside
    `_run_phase_watching_process`, carrying the `ShutdownCause` to report.
    Caught by `_run_one_cycle`, never propagates further."""

    def __init__(self, cause: ShutdownCause) -> None:
        super().__init__(cause)
        self.cause = cause


async def _run_phase_watching_process(
    phase: Coroutine[Any, Any, None] | asyncio.Task[None],
    *,
    process_done: asyncio.Task,
    dispatcher_tasks: Sequence[asyncio.Task],
    process: _HasReturncode,
    watcher: asyncio.Task[None] | None = None,
) -> None:
    """Runs `phase` (login or settings application) racing it against
    `process_done`/`dispatcher_tasks` via `_wait_for_first_completion` --
    the same mechanism the READY-state wait already uses for `watcher`/
    `scheduled_shutdown`, extended to cover the phases that run before it.

    `watcher`, when given, is raced too: a credential/transient
    dialog caught by `recognisers.watch_for_unprompted_windows` during login
    must abort the phase immediately, not wait out `phase`'s own timeout.
    Not owned by this function -- it keeps running for the rest of the
    cycle, so it's never cancelled here, only `phase` is.

    If `phase` finishes first, awaits it to completion, propagating its
    result or exception unchanged -- a login/settings failure that isn't
    caused by the process dying is not a `ShutdownCause`. Same for
    `watcher` finishing first: its exception (`login.CredentialsRejectedError`/
    `TransientLoginError`) propagates unchanged too. If the process or a
    dispatcher task finishes first instead, cancels `phase` and raises
    `_PhaseAborted` with the matching cause."""
    phase_task = asyncio.ensure_future(phase)
    main_tasks = [phase_task, watcher] if watcher is not None else [phase_task]
    try:
        finished = await _wait_for_first_completion(
            main_tasks=main_tasks,
            process_done=process_done,
            dispatcher_tasks=dispatcher_tasks,
            process=process,
        )
        if finished in main_tasks:
            if (gone := _agent_gone_cause(finished, process)) is not None:
                raise _PhaseAborted(gone)
            await finished
            return
        cause = (
            _process_gone_cause(process.returncode)
            if process.returncode is not None
            else ShutdownCause.CONNECTION_LOST
        )
        raise _PhaseAborted(cause)
    finally:
        if not phase_task.done():
            phase_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await phase_task


async def _sleep_until_scheduled_shutdown(config: Config) -> ShutdownCause:
    """Sleeps until `schedule.next_scheduled_shutdown` says to act, then
    returns the matching `ShutdownCause` -- raced alongside `watcher`/
    `process_done` in `_run_one_cycle`'s own `asyncio.wait`. Sleeps forever
    (until cancelled by that race's `finally`) if neither `cold_restart_time`
    nor `closedown_at` applies, so this task never itself decides to end the
    cycle in that case.

    Sleeps in bounded chunks and re-reads the wall clock each time, because
    the loop's monotonic clock drifts from a wall-clock target across DST
    changes and host suspend. Recomputed fresh
    each `_run_one_cycle` lap (never carried over from a previous cycle), so
    this only matters within one already-running cycle, not indefinitely."""
    scheduled = next_scheduled_shutdown(config, datetime.now())
    if scheduled is None:
        await asyncio.Event().wait()
        raise AssertionError("unreachable: the Event above is never set")
    delay = max((scheduled.at - datetime.now()).total_seconds(), 0.0)
    logger.info(
        "IBController > scheduled %s at %s (in %.0fs)",
        scheduled.action.name,
        scheduled.at,
        delay,
    )
    while (remaining := (scheduled.at - datetime.now()).total_seconds()) > 0:
        await asyncio.sleep(
            min(remaining, _SCHEDULE_POLL_SECONDS)
        )  # re-read wall clock
    return (
        ShutdownCause.COLD_RESTART
        if scheduled.action is ScheduledAction.COLD_RESTART
        else ShutdownCause.TIDY_CLOSEDOWN
    )


async def _reap(task: asyncio.Task, name: str) -> None:
    """Cancels `task` and awaits it. A task that already died with an
    exception is logged, not re-raised, so shutdown always proceeds."""
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception as exc:
        logger.warning("IBController > %s ended with %r", name, exc)


def _log_dialog_choices(dialogs: Sequence[DialogChoice]) -> None:
    """One line per dialog entry: its mode and where the mode came from. Logged
    each lap, after `launch_instance` has set up the log handlers, so a value that
    did not reach a dialog shows in the log file."""
    for choice in dialogs:
        logger.info(
            "IBController > dialog %s: mode=%s (%s)",
            choice.entry.name,
            choice.mode,
            choice.source,
        )


async def _run_one_cycle(  # noqa: PLR0913, PLR0915
    config: Config,
    agent_jar: str | Path,
    labels: Labels,
    dialogs: Sequence[DialogChoice],
    settings: Sequence[SettingChoice] = (),
    *,
    restart_hash: str | None = None,
    lap: _Lap | None = None,
) -> tuple[ShutdownCause, str]:
    """One lap: launch -> login (+ background watcher) -> settings (if
    configured) -> wait until something ends -> clean shutdown. Returns
    `(cause, settings_dir)` so `run_control_loop` can check `is_restart`
    against the same directory this lap actually used. Propagates any
    exception from login itself (`LoginError`/`CredentialsRejectedError`/
    `TimeoutError`) unchanged -- a failed login is not a `ShutdownCause`.

    `restart_hash`, when set, is passed to `launch_instance` (see
    `run_control_loop`) and to `LoginManager` as `restart_expected` rather
    than letting `login.py` re-derive the same fact from a later filesystem
    check -- Gateway can delete the marker quickly as part of a successful
    silent relogin, so a later check could wrongly find it gone and attempt
    a full credential fill on top of an already-succeeding relogin."""
    lap = lap or _Lap()
    state = StartupState.LAUNCHING
    launched = await launch_instance(config, agent_jar, restart_hash=restart_hash)
    _log_dialog_choices(dialogs)
    manager = LoginManager(
        config,
        labels,
        launched.dispatcher,
        restart_expected=restart_hash is not None,
    )
    registry = build_default_registry(
        config, labels, dialogs, manager, manager.schedule_retry
    )

    def note_exit_kind(recognizer: object, event: WindowEvent) -> None:
        if isinstance(recognizer, ExitProgressRecognizer):
            lap.exit_kind = recognizer.kind_of(event)

    registry.handled += note_exit_kind
    watcher = asyncio.ensure_future(
        watch_for_unprompted_windows(registry, launched.dispatcher, labels)
    )
    diagnostics_watcher = asyncio.ensure_future(
        watch_for_diagnostics(
            registry,
            launched.dispatcher,
            config.diagnostic_scope,
            config.diagnostic_when,
        )
    )
    cause = ShutdownCause.REQUESTED
    # Spans the whole cycle (not just the post-login READY wait) so
    # `_run_phase_watching_process` can race login/settings against it too.
    process_done = asyncio.ensure_future(launched.process.wait())
    try:
        try:
            _log_transition(state, StartupState.LOGGING_IN)
            state = StartupState.LOGGING_IN
            await _run_phase_watching_process(
                manager.run(),
                process_done=process_done,
                dispatcher_tasks=launched.dispatcher.tasks,
                process=launched.process,
                watcher=watcher,
            )
            logger.info("IBController > login completed, state=%s", manager.state)

            _log_transition(state, StartupState.APPLYING_SETTINGS)
            state = StartupState.APPLYING_SETTINGS
            await _run_phase_watching_process(
                _apply_declarative_settings_or_log(
                    launched, labels, config, manager, settings
                ),
                process_done=process_done,
                dispatcher_tasks=launched.dispatcher.tasks,
                process=launched.process,
                watcher=watcher,
            )

            _log_transition(state, StartupState.READY)
            state = StartupState.READY
            lap.reached_ready = True

            scheduled_shutdown = asyncio.ensure_future(
                _sleep_until_scheduled_shutdown(config)
            )
            try:
                finished = await _wait_for_first_completion(
                    main_tasks=[watcher, scheduled_shutdown],
                    process_done=process_done,
                    dispatcher_tasks=launched.dispatcher.tasks,
                    process=launched.process,
                )
            finally:
                scheduled_shutdown.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await scheduled_shutdown

            if finished is watcher and (
                gone := _agent_gone_cause(watcher, launched.process)
            ):
                cause = gone
                logger.warning(
                    "watcher failed as the agent process exited (returncode=%s)",
                    launched.process.returncode,
                )
            elif finished is watcher:
                # Re-raise the recogniser's own exception unchanged (same as
                # `_run_phase_watching_process`'s watcher branch above) --
                # a credential/transient dialog can show up after login
                # completes too (e.g. a reconnect attempt), and must be
                # classified the same way regardless of phase.
                await watcher
            elif finished is scheduled_shutdown:
                cause = scheduled_shutdown.result()
                logger.warning(
                    "IBController > scheduled shutdown fired: %s", cause.name
                )
            elif finished is process_done or launched.process.returncode is not None:
                # A restart kills the process and every socket it held at once,
                # so `asyncio.wait`'s FIRST_COMPLETED race between
                # `process_done` and the event-reader noticing EOF isn't a
                # reliable "process died" vs "connection dropped" signal on its
                # own -- `returncode` is ground truth, and
                # `_wait_for_first_completion` already gave it a short grace
                # period to catch up before returning.
                cause = _process_gone_cause(launched.process.returncode)
                logger.warning(
                    "agent process exited on its own (returncode=%s)",
                    launched.process.returncode,
                )
            else:
                cause = ShutdownCause.CONNECTION_LOST
                logger.warning(
                    "dispatcher background task ended unexpectedly, process still "
                    "alive: %r",
                    finished,
                )
        except _PhaseAborted as exc:
            # Process/connection died during login or settings application --
            # same causes the READY-state wait above already handles, just
            # reached from an earlier phase.
            cause = exc.cause
            logger.warning(
                "IBController > %s during %s -- aborting this cycle",
                cause.name,
                state.name,
            )
    except IBControllerError as exc:
        # An anticipated failure (bad credentials, a settings/launch problem)
        # that `cli.py` will already report as a clean one-line message --
        # log it plainly here too, no traceback, so it doesn't read as a bug.
        logger.warning("IBController > cycle aborted: %s", exc)
        raise
    except Exception:
        # `cause` defaults to REQUESTED (placeholder, above) -- log here so a
        # genuine mid-cycle failure isn't misreported as a clean requested
        # stop by the unconditional log line after `finally`. `except
        # Exception` (not `BaseException`) leaves `asyncio.CancelledError`
        # untouched, so a real cancellation still propagates.
        logger.exception(
            "IBController > control loop cycle aborted by an unhandled exception"
        )
        raise
    finally:
        await _reap(process_done, "process wait")
        _log_transition(state, StartupState.SHUTTING_DOWN)
        state = StartupState.SHUTTING_DOWN
        await _reap(diagnostics_watcher, "diagnostics watcher")
        # The watcher keeps running during shutdown: exiting can raise dialogs.
        try:
            await _run_to_completion(
                clean_shutdown(
                    launched,
                    program=config.program,
                    logged_in=manager.is_logged_in(),
                    labels=labels.shutdown,
                    main_window_id=manager.main_window_id,
                )
            )
        finally:
            await _reap(watcher, "watcher")
    logger.info("IBController > control loop cycle stopped: %s", cause.name)
    return cause, launched.settings_dir
