"""The Login domain's own state machine. `LoginState` tracks the progress of
one login sequence: `LOGGED_OUT`, `AWAITING_CREDENTIALS`, `LOGGING_IN`,
`MFA_IN_PROGRESS`, `LOGGED_IN`. `LOGGED_IN` is terminal for the cycle: a
session lost later does not change it, and a failed login leaves as an
exception, not as a state.

**Distinguishing the login frame from the main window, given both can share
the same title.** This module records the login frame's own window *class*
the moment it's first recognised, and treats a later window sharing the same
title but a *different* class as the main window -- a relative comparison,
not a hardcoded class string, since title alone can't tell the two apart.

**Restart check, before anything else.** If Gateway/TWS's own `autorestart`
marker file is present in its settings directory, this module skips straight
to waiting for the outcome instead of filling credentials, matching an
automatic relogin already in progress.

**Existing-session/login-failed/non-brokerage dialogs are `recognisers.py`'s
job, not this module's** -- `LoginManager` never dispatches to that registry
itself. Its own event waits are narrowed to only the two outcomes
it actually cares about (MFA, the main window); anything else is left
entirely to the separate, always-on `recognisers.watch_for_unprompted_windows`
background task, so a real dialog occurrence is never handled twice at once.

**Two distinct timeout/retry mechanisms, not one:**

1. The 2FA close handling, internal to this module (`_after_mfa_closed`).
   The wait for the 2FA dialog to close has no cap (IB closes an unanswered
   dialog by itself, after 200 s or more); elapsed time since
   login started is then compared with `mfa_timeout` (IB's own limit). Closed
   before it, with `relogin_after_mfa_timeout` enabled: arms the shorter
   `mfa_exit_interval` watchdog and raises `MfaTimeoutError` if login still
   hasn't completed. Closed at or after it (IB timed out on an unanswered push):
   resubmits the login after a fixed `_IBC_RELOGIN_DELAY_SECONDS`, but only
   if the login form is shown again; a failed resubmit is logged and the
   wait continues.
2. `recognisers.TooManyFailedLoginAttemptsRecognizer`, a real server-side
   rate-limit dialog, unrelated to the MFA timing above. Its `handle()`
   calls `LoginManager.schedule_retry`, which re-fills credentials and
   resubmits after the cooldown.

Both retries only resubmit: `run()` keeps its single wait for the outcome, and
there is no overall login deadline (IBC has none). A stuck login is detected
from outside. `run()` cancels a pending scheduled retry when it ends.

**Gateway and TWS need different `LOGGED_IN` signals.** Gateway's main
window already exists, with an enabled menu, before login completes -- so
"main window opened" can't be Gateway's completion signal the way it is for
TWS. `_wait_for_outcome` dispatches on `config.program`:
`_wait_for_outcome_tws` waits for a newly opened window to carry a
`File > Lock Application` menu item; `_wait_for_outcome_gateway` waits for
the splash/"Authenticating..." window's own `WINDOW_CLOSED` event instead,
the one signal that's correct in both trading modes without needing to know
which one it is. On live-mode TWS, `_poll_tws_2fa_frame` also watches the login
frame for the 2FA heading (no window event announces it) to set `MFA_IN_PROGRESS`.

When the 2FA window lists devices ("Select second factor device"), the
`second_factor_device` entry is selected and OK clicked
(`_select_second_factor_device`). An unset or unmatched value is logged and the
choice is left to the user.

When the 2FA screen asks for a Passkey, nothing happens until its button is
clicked, so login clicks it (`_start_passkey_check`). The user or a FIDO key answers
the check that follows; the normal 2FA wait covers it.

Both steps run once each time their screen appears, not once per login: IB can show
a 2FA screen again with no new credentials, for example after "Re-login is
required". On Gateway every screen is a new window. TWS shows them all in the login
frame, so there a screen is new once the poll saw the frame without it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from enum import Enum, auto
from typing import ClassVar, Protocol

from ibcontroller.actions import (
    click,
    dump,
    menu_item_exists,
    read_text,
    select_list,
    type_text,
    wait_for_window,
)
from ibcontroller.agent_client import (
    AgentError,
    Component,
    CredentialRefusedError,
    ElementDisabledError,
    ElementNotFoundError,
    WindowGoneError,
)
from ibcontroller.config import Config, Program, TradingMode
from ibcontroller.dispatch import Dispatcher
from ibcontroller.errors import IBControllerError, TransientError
from ibcontroller.labels import Labels, label_matches, text_matches

logger = logging.getLogger(__name__)

# IBC's own hardcoded constant (LoginManager.java's
# secondFactorAuthenticationDialogClosed), not a config value -- kept literal
# here for the same reason IBC never exposed it as one.
_IBC_RELOGIN_DELAY_SECONDS = 5.0

# TWS shows 2FA in the login frame with no window event; IBC polls every 200 ms,
# a status needs second-level accuracy and each check is an agent command.
_TWS_2FA_POLL_SECONDS = 1.0


class LoginState(Enum):
    LOGGED_OUT = auto()
    AWAITING_CREDENTIALS = auto()
    LOGGING_IN = auto()
    MFA_IN_PROGRESS = auto()
    LOGGED_IN = auto()


class LoginError(TransientError):
    """The login frame itself was never recognised within the timeout, or some
    other condition this module can't recover from on its own."""


class CredentialsRejectedError(IBControllerError):
    """A real credential/account rejection (wrong password, wrong username for
    the trading mode, a known non-brokerage reason). Exits 77: no retry, because
    of account-lockout risk. Not raised for a bug in a
    recogniser, which propagates as whatever exception it actually is."""

    exit_code: ClassVar[int] = 77  # EX_NOPERM


class SessionCededError(IBControllerError):
    """This session ended itself on purpose to let the other session proceed
    (`existing_session_action`). Exit 0, no relaunch: relaunching would only
    take the session back."""

    exit_code: ClassVar[int] = 0


class InvalidSessionStateError(IBControllerError):
    """A dialog arrived that `existing_session_action` rules out (IBC's
    `INVALID_STATE`), e.g. the Trading Login Handoff with `secondary`. Exit 76,
    no relaunch: the configuration and the other session disagree."""

    exit_code: ClassVar[int] = 76  # EX_PROTOCOL


class TransientLoginError(TransientError):
    """A login-blocking dialog that is a server-side condition, not a credential
    rejection (a "Login failed"/"Login Error" dialog, or a Gateway "Connection to
    server failed" reason not in `known_reasons` -- e.g. a stale restart token).
    `run_control_loop` catches it and relaunches (bounded by `restart_cap`) with a
    full fresh login, the same shape as a scheduled `ShutdownCause.COLD_RESTART`,
    matching IBC's unconditional cold-restart for these dialogs.
    Never reaches `cli.py` under normal operation."""


class LoginFrameTimeoutError(LoginError):
    """The login frame never appeared within `login_dialog_display_timeout`
    -- matches IBC's own error code 1112, always relaunched unconditionally
    by `control_loop.run_control_loop` (not gated by any config field)."""


class MfaTimeoutError(LoginError):
    """Login still hadn't completed `mfa_exit_interval` seconds after 2FA
    closed (IBC's own `SecondFactorAuthenticationExitInterval` watchdog).
    `Config.mfa_timeout_action` decides what `control_loop.run_control_loop`
    does with it: `exit` propagates as-is, `restart` relaunches instead."""

    exit_code: ClassVar[int] = 75  # EX_TEMPFAIL


class SessionState(Protocol):
    """Read-only view of the login session for the other L5 domains.
    `LoginManager` owns the state and satisfies this structurally."""

    main_window_id: str | None

    def is_logged_in(self) -> bool: ...


class LoginManager:
    """One instance per running agent -- this module's own state, not shared
    across instances, matching every other per-instance object in this
    project (`Dispatcher`, the recogniser registry)."""

    def __init__(
        self,
        config: Config,
        labels: Labels,
        dispatcher: Dispatcher,
        *,
        restart_expected: bool,
    ) -> None:
        """`config`/`labels`/`dispatcher`: this instance's configuration,
        labels, and `Dispatcher`. `restart_expected`: whether this launch is
        a scheduled restart (`control_loop` passes `restart_hash is not None`),
        in which case Gateway/TWS relogs in by itself and credentials are not
        filled. Decided by the caller, never re-checked on disk here: Gateway
        can consume the marker before a later check would see it."""
        self._config = config
        self._labels = labels
        self._dispatcher = dispatcher
        self._restart_expected = restart_expected
        self.state = LoginState.LOGGED_OUT
        self._login_frame_class: str | None = None
        self._login_frame_window_id: str | None = None
        self._login_start_time: float | None = None
        self._retry_task: asyncio.Task[None] | None = None
        self._retry_failed: asyncio.Future[None] | None = None  # set by run()
        self.main_window_id: str | None = None
        self._read_only_clicked = False  # the 2FA close is then expected, not timed
        self._device_selection_done = False  # for the list now on screen
        self._passkey_click_done = False  # for the Passkey screen now on screen

    def is_logged_in(self) -> bool:
        """Returns whether this cycle's login sequence completed (`state` is
        `LOGGED_IN`); stays true after a later session loss. Supplied to
        `ExistingSessionRecognizer` (`recognisers.py`) as its
        `is_logged_in` callable -- that recogniser reacts to login state, it
        doesn't own it."""
        return self.state is LoginState.LOGGED_IN

    def _gateway_or_tws_titles(self) -> list[str]:
        return (
            self._labels.login.gateway_titles
            if self._config.program == Program.GATEWAY
            else self._labels.login.tws_titles
        )

    async def run(self, *, login_timeout: float | None = None) -> None:
        """Drives the whole Login domain sequence, end to end: waits for the
        login frame, skips credential fill if a restart is already in
        progress, otherwise fills and submits credentials, then waits for
        the outcome, without an overall bound. Raises `LoginError`/
        `CredentialsRejectedError`/`MfaTimeoutError` on failure; returns
        normally once `state` is `LOGGED_IN`. `login_timeout` defaults from
        `Config.login_dialog_display_timeout`. A pending scheduled retry is
        cancelled when this ends; a scheduled retry that fails ends the wait
        with its exception."""
        login_timeout = (
            login_timeout
            if login_timeout is not None
            else self._config.login_dialog_display_timeout
        )
        if self._config.read_only_login and self._config.program == Program.GATEWAY:
            logger.warning(
                "IBController > read_only_login is not supported by Gateway -- "
                "logging in normally"
            )
        titles = self._gateway_or_tws_titles()
        try:
            login_frame = await wait_for_window(
                self._dispatcher,
                lambda w: any(label_matches(t, w.title) for t in titles),
                timeout=login_timeout,
            )
        except TimeoutError as exc:
            raise LoginFrameTimeoutError(
                f"login frame never appeared within {login_timeout}s "
                f"(expected one of {titles})"
            ) from exc
        assert login_frame is not None  # closed=False always returns the window
        self._login_frame_class = login_frame.class_
        self._login_frame_window_id = login_frame.window_id
        self.main_window_id = None  # a relaunch must not keep the previous id

        self._retry_failed = asyncio.get_running_loop().create_future()
        outcome: asyncio.Task[None] | None = None
        try:
            if self._restart_expected:
                logger.info(
                    "IBController > scheduled restart -- skipping credential fill"
                )
                self.state = LoginState.LOGGING_IN
                self._login_start_time = time.monotonic()
            else:
                await self._fill_credentials_and_submit()
            outcome = asyncio.ensure_future(self._wait_for_outcome())
            await asyncio.wait(
                {outcome, self._retry_failed}, return_when=asyncio.FIRST_COMPLETED
            )
            if outcome.done():
                outcome.result()
            else:
                raise self._retry_failed.exception()  # type: ignore[misc]
        finally:
            if outcome is not None and not outcome.done():
                outcome.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await outcome
            if self._retry_task is not None:
                self._retry_task.cancel()
            if self._retry_failed.done() and not self._retry_failed.cancelled():
                self._retry_failed.exception()  # mark retrieved
            self._retry_failed = None

    async def _fill_credentials(self) -> None:
        """Fills the trading-mode/username/password fields on the login
        frame, scoped to `self._login_frame_window_id` (the login frame's
        FIX Login and IB API sections both carry Username/Password pairs
        with identical accessible names, so an unscoped search would be
        ambiguous). On Gateway, first clicks the API-type toggle to select
        IB API -- TWS has no such control, so that click is skipped there."""
        labels = self._labels.login
        window_id = self._login_frame_window_id
        if self._config.program == Program.GATEWAY:
            await click(
                self._dispatcher,
                labels.api_type_ib_api,
                window_id=window_id,
            )
        trading_mode_label = (
            labels.trading_mode_live
            if self._config.trading_mode is TradingMode.LIVE
            else labels.trading_mode_paper
        )
        await click(self._dispatcher, trading_mode_label, window_id=window_id)
        await type_text(
            self._dispatcher,
            labels.username_field,
            self._config.userid,
            window_id=window_id,
        )
        await type_text(
            self._dispatcher,
            labels.password_field,
            self._config.password,
            window_id=window_id,
        )

    async def _fill_credentials_and_submit(self) -> None:
        """Fills credentials, then clicks the login button. Factored out of
        `run()` so a retry can redo just this part on an already-open login
        frame, without re-waiting for a fresh login-frame `window_opened`
        event that will never re-fire for a frame that's already open."""
        self.state = LoginState.AWAITING_CREDENTIALS
        await self._fill_credentials()
        self.state = LoginState.LOGGING_IN
        self._login_start_time = time.monotonic()
        self._device_selection_done = False
        self._passkey_click_done = False
        await click(
            self._dispatcher,
            self._labels.login.login_buttons,
            window_id=self._login_frame_window_id,
        )
        logger.info("IBController > credentials submitted, awaiting outcome")

    async def retry_login(self, wait_seconds: float) -> None:
        """Waits `wait_seconds`, then re-submits credentials. Does not wait for
        the outcome: the wait already running in `run()` keeps watching."""
        await asyncio.sleep(wait_seconds)
        await self._fill_credentials_and_submit()

    def schedule_retry(self, wait_seconds: float) -> None:
        """Synchronous callback given to `TooManyFailedLoginAttemptsRecognizer`
        (`recognisers.py`): fires `retry_login` as a background task after
        `wait_seconds`, so the caller (running inside
        `watch_for_unprompted_windows`'s own loop) never blocks on the
        cooldown itself. `run()` owns the task and cancels it when it ends; a
        failure of the task is passed on to `run()`."""
        if self._retry_task is not None:
            self._retry_task.cancel()  # a newer cooldown replaces a pending one
        self._retry_task = asyncio.ensure_future(self.retry_login(wait_seconds))
        self._retry_task.add_done_callback(self._on_retry_done)

    def _on_retry_done(self, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if (
            exc is not None
            and self._retry_failed is not None
            and not self._retry_failed.done()
        ):
            self._retry_failed.set_exception(exc)

    async def _wait_for_outcome(self) -> None:
        """Waits for the login outcome, dispatching on `config.program` --
        Gateway and TWS need different completion signals (see the module
        docstring). Unbounded: only the `mfa_exit_interval` watchdog raises."""
        if self._config.program == Program.GATEWAY:
            await self._wait_for_outcome_gateway()
            return
        poll: asyncio.Task[None] | None = None
        if self._config.trading_mode is TradingMode.LIVE:  # paper has no 2FA
            poll = asyncio.ensure_future(self._poll_tws_2fa_frame())
        try:
            await self._wait_for_outcome_tws()
        finally:
            if poll is not None:
                poll.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await poll

    async def _poll_tws_2fa_frame(self) -> None:
        """Sets `MFA_IN_PROGRESS` while the login frame shows the 2FA heading,
        then keeps checking the frame for the device list and the Passkey
        screen until login ends: they can appear after the heading, in any order
        and more than once. Best effort: `state` is status only, so a failed
        check ends the poll instead of the login."""
        label = self._labels.mfa.tws_frame_label
        while True:
            await asyncio.sleep(_TWS_2FA_POLL_SECONDS)
            if self._login_frame_window_id is None:
                continue
            awaiting_screen = (
                self.state is LoginState.MFA_IN_PROGRESS
                and not self._config.read_only_login
            )
            if self.state is not LoginState.LOGGING_IN and not awaiting_screen:
                continue
            try:
                components = await dump(
                    self._dispatcher, window_id=self._login_frame_window_id
                )
            except WindowGoneError:
                continue  # frame closed; the outcome wait handles the rest
            except Exception as exc:
                logger.warning("IBController > 2FA frame poll stopped: %s", exc)
                return
            if awaiting_screen:
                # A screen that is gone counts as new when it comes back.
                if not self._shows_device_list(components):
                    self._device_selection_done = False
                if not self._shows_passkey_prompt(components):
                    self._passkey_click_done = False
                await self._answer_2fa_screen(self._login_frame_window_id, components)
                continue
            if self.state is LoginState.LOGGING_IN and any(
                label_matches(label, c.accessible_name) or label_matches(label, c.text)
                for c in components
            ):
                self.state = LoginState.MFA_IN_PROGRESS
                logger.info("IBController > second factor authentication in progress")
                if self._config.read_only_login:
                    await self._enter_read_only()
                else:
                    await self._answer_2fa_screen(
                        self._login_frame_window_id, components
                    )

    def _exit_interval_error(self) -> MfaTimeoutError:
        return MfaTimeoutError(
            f"login did not complete within {self._config.mfa_exit_interval}s "
            "of second factor authentication completing (IBC's own "
            "SecondFactorAuthenticationExitInterval watchdog)"
        )

    async def _wait_for_outcome_tws(self) -> None:
        """Loops over `window_opened` events (other than the login frame's
        own class) until one carries a `File > Lock Application` menu item
        (the main window, checked via `menu_item_exists`). The MFA dialog
        only updates `state` and, once it closes, may arm the
        `mfa_exit_interval` watchdog (see `_after_mfa_closed`) -- it is never
        itself a terminal signal. The close alone triggers that handling: on
        TWS the login frame turns into the 2FA frame in place, so a
        `window_opened` for it may never arrive,
        while its `window_closed` (with a null `window_id`) does.

        Deliberately does *not* fall back to the shared recogniser registry
        for anything else it sees (existing-session, login-failed,
        non-brokerage, a stray pop-up, an intermediate window like
        "Downloading settings from server") -- those are left entirely to
        the separate, always-on `recognisers.watch_for_unprompted_windows`
        background task."""
        mfa_title = self._labels.mfa.title
        watchdog: float | None = None  # monotonic end of the post-MFA exit interval
        seen: set[str] = set()

        # One subscription spans the loop, so a window opening during the
        # menu_item_exists round trip is buffered. Windows already open when
        # the wait starts come from the registry first.
        with self._dispatcher.subscribe() as sub:
            backlog = [
                w
                for w in self._dispatcher.windows.values()
                if w.class_ != self._login_frame_class
            ]
            while True:
                if backlog:
                    window = backlog.pop(0)
                else:
                    try:
                        async with asyncio.timeout(
                            None
                            if watchdog is None
                            else max(0.0, watchdog - time.monotonic())
                        ):
                            event = await anext(sub)
                    except TimeoutError as exc:
                        raise self._exit_interval_error() from exc
                    if event.kind == "window_closed" and label_matches(
                        mfa_title, event.window.title
                    ):
                        self.state = LoginState.MFA_IN_PROGRESS
                        interval = await self._after_mfa_closed()
                        watchdog = (
                            None if interval is None else time.monotonic() + interval
                        )
                        continue
                    if (
                        event.kind != "window_opened"
                        or event.window.class_ == self._login_frame_class
                    ):
                        continue
                    window = event.window
                if window.window_id is not None:
                    if window.window_id in seen:
                        continue
                    seen.add(window.window_id)

                if label_matches(mfa_title, window.title):
                    self.state = LoginState.MFA_IN_PROGRESS
                    watchdog = None
                    logger.info(
                        "IBController > second factor authentication in progress"
                    )
                    await self._answer_2fa_screen(window.window_id)
                    continue

                if window.window_id is None:
                    # No window_id to scope menu_item_exists to (real
                    # window_opened events always carry one, but WindowInfo's own
                    # type doesn't guarantee it); can't
                    # be the main window without one, keep looping.
                    continue

                try:
                    exists, _enabled = await menu_item_exists(
                        self._dispatcher,
                        self._labels.login.tws_main_window_menu_item,
                        window_id=window.window_id,
                    )
                except WindowGoneError:
                    continue  # short-lived intermediate window closed already
                if exists:
                    self.state = LoginState.LOGGED_IN
                    # Keep the window_id this same check just validated;
                    # None means "no scoping available, fall back".
                    self.main_window_id = window.window_id
                    logger.info("IBController > login completed")
                    return
                # Not the main window (an intermediate dialog, e.g.
                # "Downloading settings from server") -- keep looping for the
                # next candidate.

    async def _wait_for_outcome_gateway(self) -> None:
        """Waits for the splash/"Authenticating..." window's own
        `WINDOW_CLOSED` event (matched by its final title,
        "Starting application...") -- Gateway's real login-completion
        signal, since its main window already exists, with an enabled menu,
        before login finishes, so "main window opened" can't be used here.

        An MFA dialog opening/closing along the way only updates `state` and
        may arm `_after_mfa_closed`'s exit-interval watchdog -- unlike
        the TWS path, it is never itself a terminal signal. One subscription
        and one loop cover both events. `main_window_id` is captured when the
        splash closes."""
        splash_title = self._labels.login.starting_application_title
        mfa_title = self._labels.mfa.title
        watchdog: float | None = None  # monotonic end of the post-MFA exit interval

        with self._dispatcher.subscribe() as sub:
            while True:
                try:
                    async with asyncio.timeout(
                        None if watchdog is None else watchdog - time.monotonic()
                    ):
                        event = await anext(sub)
                except TimeoutError as exc:
                    raise self._exit_interval_error() from exc
                if event.kind == "window_closed" and label_matches(
                    splash_title, event.window.title
                ):
                    break
                if event.kind == "window_opened" and label_matches(
                    mfa_title, event.window.title
                ):
                    self.state = LoginState.MFA_IN_PROGRESS
                    watchdog = None
                    logger.info(
                        "IBController > second factor authentication in progress"
                    )
                    self._device_selection_done = False  # every window is a new screen
                    self._passkey_click_done = False
                    await self._answer_2fa_screen(event.window.window_id)
                    # No cap: IB closes the dialog itself, and when decides the branch
                    await sub.wait(
                        "window_closed",
                        lambda e: label_matches(mfa_title, e.window.title),
                        timeout=None,
                    )
                    interval = await self._after_mfa_closed()
                    if interval is not None:
                        watchdog = time.monotonic() + interval

        await self._capture_gateway_main_window()
        self.state = LoginState.LOGGED_IN
        logger.info("IBController > login completed")

    async def _capture_gateway_main_window(self) -> None:
        """Sets `main_window_id` to the open Gateway frame (not the login
        frame) whose menu bar has a `gateway_main_window_menu_items` entry.
        The main frame opens before login ends, so it comes from the window
        registry. Best effort: with no match the id stays None and consumers
        fall back to an unscoped menu search."""
        titles = self._labels.login.gateway_titles
        for window in list(self._dispatcher.windows.values()):
            if (
                window.window_id is None
                or not any(label_matches(t, window.title) for t in titles)
                or window.class_ == self._login_frame_class
            ):
                continue
            for path in self._labels.login.gateway_main_window_menu_items:
                try:
                    exists, _enabled = await menu_item_exists(
                        self._dispatcher, path, window_id=window.window_id
                    )
                except WindowGoneError:
                    break  # closed since the snapshot
                logger.info(
                    "IBController > main window probe %s (%s) %s: %s",
                    window.window_id,
                    window.class_,
                    path,
                    exists,
                )
                if exists:
                    self.main_window_id = window.window_id
                    return

    async def _after_mfa_closed(self) -> float | None:
        """Does nothing after a read-only click (the close is expected).
        Otherwise measures elapsed time since login started against `mfa_timeout`
        (IB's own limit for an unanswered 2FA push, default 180s). Returns the
        `mfa_exit_interval` (seconds) the caller must enforce as a watchdog
        when `relogin_after_mfa_timeout` is enabled and 2FA closed within
        `mfa_timeout`, `None` when the caller just keeps waiting. If 2FA
        closed at or after `mfa_timeout` (IB timed out an unanswered push)
        and relogin is enabled, resubmits the login after
        `_IBC_RELOGIN_DELAY_SECONDS` if the login form is shown (TWS can report
        spurious 2FA closes); the caller's wait then continues, also when the
        resubmit fails."""
        if self._read_only_clicked:
            return None  # the close is the read-only login itself
        elapsed = time.monotonic() - (self._login_start_time or time.monotonic())

        if elapsed < self._config.mfa_timeout:
            if not self._config.relogin_after_mfa_timeout:
                return None
            return self._config.mfa_exit_interval

        if not self._config.relogin_after_mfa_timeout:
            logger.info(
                "IBController > re-login after second factor authentication "
                "timeout not required"
            )
            return None
        logger.info(
            "IBController > re-login after second factor authentication timeout in %ss",
            _IBC_RELOGIN_DELAY_SECONDS,
        )
        await asyncio.sleep(_IBC_RELOGIN_DELAY_SECONDS)
        if not await self._login_form_shown():
            logger.info(
                "IBController > 2FA dialog reported closed but the login form is "
                "not shown -- not re-logging in"
            )
            return None
        try:
            await self._fill_credentials_and_submit()
        except (ElementNotFoundError, ElementDisabledError, WindowGoneError) as exc:
            logger.warning("IBController > re-login failed, still waiting: %s", exc)
        return None

    async def _enter_read_only(self) -> None:
        """Clicks the 2FA frame's read-only button instead of waiting for the
        push. A failed click is logged and the push can still be approved."""
        try:
            await click(
                self._dispatcher,
                self._labels.mfa.read_only_button,
                window_id=self._login_frame_window_id,
            )
        except (ElementNotFoundError, WindowGoneError) as exc:
            logger.error("IBController > could not initiate read-only login: %s", exc)
            return
        self._read_only_clicked = True
        logger.info("IBController > initiating read-only login")

    async def _answer_2fa_screen(
        self, window_id: str | None, components: list[Component] | None = None
    ) -> None:
        """Does the step the 2FA screen asks for, if any: picks the device or
        starts the Passkey check. `components` is a dump of the window the
        caller already has."""
        if window_id is None:
            return
        if components is None:
            try:
                components = await dump(self._dispatcher, window_id=window_id)
            except WindowGoneError:
                return
        await self._select_second_factor_device(window_id, components)
        await self._start_passkey_check(window_id, components)

    def _shows_device_list(self, components: list[Component]) -> bool:
        """Whether the device prompt is showing. TWS keeps hidden 2FA screens in
        the component tree, so a prompt that is only present does not count."""
        prompt = self._labels.mfa.device_prompt
        return any(
            c.showing
            and (
                text_matches(prompt, c.text or "")
                or text_matches(prompt, c.accessible_name or "")
            )
            for c in components
        )

    def _shows_passkey_prompt(self, components: list[Component]) -> bool:
        """Whether the Passkey prompt is showing; see `_shows_device_list`."""
        prompt = self._labels.mfa.passkey_prompt
        return any(
            c.showing
            and (
                label_matches(prompt, c.accessible_name)
                or label_matches(prompt, c.text)
            )
            for c in components
        )

    async def _start_passkey_check(
        self, window_id: str, components: list[Component]
    ) -> None:
        """Clicks the Passkey button, once per appearance of the Passkey screen.
        Never clicks for a read-only login on TWS: it would start a full trading
        login. A failed click is logged and the window is left to the user."""
        if self._passkey_click_done:
            return
        if self._config.read_only_login and self._config.program == Program.TWS:
            return
        if not self._shows_passkey_prompt(components):
            return
        self._passkey_click_done = True
        button = self._labels.mfa.passkey_button
        try:
            await click(self._dispatcher, button, window_id=window_id)
        except (ElementNotFoundError, WindowGoneError, AgentError) as exc:
            logger.error(
                "IBController > could not start the Passkey authentication, click %r "
                "in the window: %s",
                button,
                exc,
            )
            return
        logger.info(
            "IBController > Passkey authentication started, waiting for the Passkey"
        )

    async def _select_second_factor_device(
        self, window_id: str, components: list[Component]
    ) -> None:
        """Picks `second_factor_device` in the 2FA window's device list and
        clicks OK, once per appearance of the list. Every UI failure is logged
        and the window is left to the user."""
        if self._device_selection_done:
            return
        if not self._shows_device_list(components):
            return
        self._device_selection_done = True
        device = (self._config.second_factor_device or "").strip()
        if not device:
            logger.error(
                "IBController > second factor device selection is required: set "
                "second_factor_device (IBC_SECOND_FACTOR_DEVICE); choose the device "
                "in the window"
            )
            return
        if await self._pick_device(window_id, device):
            logger.info("IBController > second factor device selected: %s", device)

    async def _pick_device(self, window_id: str, device: str) -> bool:
        """Selects `device` in the window's list and clicks OK. Returns whether
        both steps worked; each failure is logged here."""
        try:
            await select_list(self._dispatcher, device, window_id=window_id)
        except ElementNotFoundError as exc:
            if exc.items is not None:
                logger.error(
                    "IBController > second factor device %r not in the device "
                    "list; available: %s",
                    device,
                    ", ".join(exc.items),
                )
            else:
                logger.error(
                    "IBController > could not select second factor device %r: "
                    "no device list in the window",
                    device,
                )
            return False
        except ElementDisabledError as exc:
            logger.error(
                "IBController > could not select second factor device %r: %s",
                device,
                exc,
            )
            return False
        except WindowGoneError:
            logger.warning(
                "IBController > could not select second factor device %r: "
                "window closed",
                device,
            )
            return False
        try:
            await click(
                self._dispatcher,
                self._labels.mfa.device_ok_button,
                window_id=window_id,
            )
        except (ElementNotFoundError, WindowGoneError) as exc:
            logger.error(
                "IBController > could not select second factor device: %s", exc
            )
            return False
        return True

    async def _login_form_shown(self) -> bool:
        """Whether the login frame shows its username field. TWS can report a 2FA
        close while the frame still shows 2FA, so a refill is only safe once the
        form is back. The agent refuses to return the user name, which proves
        the field was found."""
        try:
            await read_text(
                self._dispatcher,
                self._labels.login.username_field,
                window_id=self._login_frame_window_id,
            )
        except CredentialRefusedError:
            return True
        except (ElementNotFoundError, WindowGoneError):
            return False
        return True
