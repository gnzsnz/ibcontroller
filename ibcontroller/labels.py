"""Window/button labels the built-in recognisers (`recognisers.py`, L5) match
against -- externalized to JSON rather than hardcoded. If IBKR renames a
button in a future release, a user patches this file instead of waiting for a
new ibcontroller release or forking Python code.

A bundled default (`data/labels.json`, shipped with the package so
ibcontroller works out of the box) is layered under an optional
`labels.json` in `app_dirs.resolve_app_dirs()`'s `config_dir` -- merged one
field at a time (`{"login": {"gateway_titles": [...]}}` overrides just that
one field, leaving every other label and domain untouched), not a full
replacement. Dialog handling that needs no code (match a window, click a
button) is not here: it lives in the bundled dialog catalog (`dialogs.py`).

The module also holds the pure matching helpers every domain shares, so all
comparisons of UI text ignore case the same way: `text_matches` (substring),
`text_starts_with` (anchored prefix), `label_matches` (whole label) and
`strip_html`.
"""

from __future__ import annotations

import html
import json
import logging
import re
from collections.abc import Mapping
from importlib import resources
from pathlib import Path
from typing import Any

import attrs
import cattrs

from ibcontroller.config import ConfigError

logger = logging.getLogger(__name__)

_HTML_TAG_PATTERN = re.compile(r"<[^>]+>")


def strip_html(text: str) -> str:
    """Strips HTML tags from an IB `JTextPane` message (always HTML, e.g.
    `<html>...<br><br>...</html>`), collapsing the whitespace left behind."""
    return re.sub(r"\s+", " ", _HTML_TAG_PATTERN.sub(" ", text)).strip()


def text_matches(match_text: str, value: str) -> bool:
    """Case-insensitive substring test. Raw match first; then HTML-stripped,
    since IB message panes are HTML and a phrase copied from the screen can
    span a tag or hold an entity (`&quot;`)."""
    needle = match_text.casefold()
    return (
        needle in value.casefold()
        or needle in html.unescape(strip_html(value)).casefold()
    )


def label_matches(target: str, actual: str | None) -> bool:
    """Case-insensitive whole-label test, ignoring surrounding whitespace.
    A missing (`None`) label never matches."""
    if actual is None:
        return False
    return target.strip().casefold() == actual.strip().casefold()


def text_starts_with(prefix: str, value: str) -> bool:
    """Case-insensitive anchored prefix test on the HTML-stripped `value`."""
    return strip_html(value).casefold().startswith(prefix.casefold())


converter = cattrs.Converter()


class LabelsError(ConfigError):
    """A malformed `labels.json` (bundled or override) -- invalid JSON, a wrong
    type or an empty candidate list. A `ConfigError`, so `cli.py` exits 78."""


def _structure_str(value: Any, _type: Any) -> str:
    if not isinstance(value, str):
        raise LabelsError(f"expected a string, got {type(value).__name__}")
    return value


def _structure_str_list(value: Any, _type: Any) -> list[str]:
    # A bare string is iterable: cattrs would split it into characters.
    if not isinstance(value, list):
        raise LabelsError(f"expected a list of strings, got {type(value).__name__}")
    return [_structure_str(item, str) for item in value]


converter.register_structure_hook(str, _structure_str)
converter.register_structure_hook_func(lambda t: t == list[str], _structure_str_list)


def _non_empty(instance: Any, attribute: attrs.Attribute[list[str]], value: list[str]):
    """Validator for candidate lists: an empty one can never match or click."""
    if not value:
        raise LabelsError(
            f"{type(instance).__name__}.{attribute.name} must not be empty"
        )


@attrs.define(frozen=True)
class LoginLabels:
    gateway_titles: list[str] = attrs.field(validator=_non_empty)
    tws_titles: list[str] = attrs.field(validator=_non_empty)
    login_buttons: list[str] = attrs.field(validator=_non_empty)
    api_type_ib_api: str
    api_type_fix: str
    trading_mode_live: str
    trading_mode_paper: str
    username_field: str
    password_field: str
    starting_application_title: str
    """Gateway only. The splash/"Authenticating..." frame's *final* title, read
    at `WINDOW_CLOSED` time, is the Gateway login-completion signal --
    the main window opening is not a valid signal, since it renders fully
    before authentication (including 2FA) actually finishes. See
    `login.py`'s `_wait_for_outcome_gateway`."""
    tws_main_window_menu_item: str
    """TWS only. A `File > Lock Application` menu item existing on a
    newly-opened top-level window is the TWS login-completion signal -- TWS's
    real main window title is account-specific, so a title match can't be
    used here the way it can for Gateway. See `login.py`'s
    `_wait_for_outcome_tws`."""
    gateway_main_window_menu_items: list[str] = attrs.field(validator=_non_empty)
    """Gateway only. Any of these menu items existing marks a frame as the
    main window, whose id then scopes menu navigation (IBC's
    `GatewayMainWindowFrameHandler` recognises it the same way)."""
    password_notice_title: str
    """Title of the notices about an expiring or expired password and a locked-out
    user. They are frames; the title keeps their log line at INFO."""


@attrs.define(frozen=True)
class MfaLabels:
    title: str
    tws_frame_label: str
    """TWS only. Heading the login frame shows once it has turned into the 2FA
    frame in place (no window event), matched case-sensitively."""
    read_only_button: str
    """TWS only. Button on the 2FA frame that logs in without trading rights."""
    device_prompt: str
    """Text shown when the 2FA window asks to pick a device (substring match)."""
    device_ok_button: str
    """Button that confirms the selected device."""
    passkey_window_title: str
    """Title of the window with the Passkey QR code, expected on a Passkey login."""
    passkey_prompt: str
    """Label on the 2FA screen that waits for a Passkey."""
    passkey_button: str
    """Button on that screen that starts the Passkey check."""


@attrs.define(frozen=True)
class ExistingSessionLabels:
    title: str
    continue_buttons: list[str] = attrs.field(validator=_non_empty)
    cancel_buttons: list[str] = attrs.field(validator=_non_empty)


@attrs.define(frozen=True)
class ReloginLabels:
    """The "Re-login is required" dialog, shown after the other session took
    over. `relogin_buttons` reconnects, `cancel_buttons` ends this session."""

    title: str
    relogin_buttons: list[str] = attrs.field(validator=_non_empty)
    cancel_buttons: list[str] = attrs.field(validator=_non_empty)


@attrs.define(frozen=True)
class TradingLoginHandoffLabels:
    """The "Trading Login Handoff" dialog (accounts with 2FA), as in IBC.
    `disconnect_buttons` ends the other session."""

    title: str
    disconnect_buttons: list[str] = attrs.field(validator=_non_empty)


@attrs.define(frozen=True)
class LoginFailedLabels:
    """The "Login failed" dialog -- despite the wording, IB reuses this
    title for a "server disconnected" condition, not rejected credentials
    (per IBC's own commit history). See
    `recognisers.LoginFailedRecognizer`."""

    title: str
    dismiss_button: str


@attrs.define(frozen=True)
class LoginErrorLabels:
    """The "Login Error" dialog (ported from IBC's `LoginErrorDialogHandler`)
    -- a transient server condition, never a credential rejection. See
    `recognisers.LoginErrorRecognizer`."""

    title: str
    dismiss_button: str


@attrs.define(frozen=True)
class UnrecognizedCredentialsLabels:
    """The "Unrecognized Username or Password" dialog -- a real rejected
    login, distinct from `LoginFailedLabels`'s dialog despite the similar
    name. See `recognisers.UnrecognizedCredentialsRecognizer`."""

    title: str
    dismiss_button: str


@attrs.define(frozen=True)
class GatewayConnectionFailedLabels:
    """The generic `JDialog` titled "Gateway" IBKR reuses for several
    unrelated purposes (ported from IBC's `GatewayDialogHandler`); only the
    ones whose text starts with `message_prefix` are a login outcome.
    `known_reasons` lists the reason substrings (checked against the
    HTML-stripped text) that mean a credential/account problem -- anything
    else is transient (e.g. a stale restart token). See
    `recognisers.GatewayConnectionFailedRecognizer`."""

    title: str
    message_prefix: str
    known_reasons: list[str]
    dismiss_button: str


@attrs.define(frozen=True)
class NotCurrentlyAvailableLabels:
    """The "not currently available" login dialog (ported from IBC's
    `NotCurrentlyAvailableDialogHandler`). `message_marker` is matched
    case-insensitively against the dialog text, not the title. See
    `recognisers.NotCurrentlyAvailableRecognizer`."""

    message_marker: str
    dismiss_button: str


@attrs.define(frozen=True)
class TooManyFailedLoginAttemptsLabels:
    """`message_prefix` matches the start of the dialog text ("Too many
    failed login attempts. Please wait N minute(s) & M second(s) before
    attempting to re-login again."), not the window title."""

    message_prefix: str
    dismiss_button: str


@attrs.define(frozen=True)
class SettingsLabels:
    """Labels for the Global Configuration dialog (see `settings.py`).

    `gateway_menu_path` is Gateway's `Configure/Settings`. TWS has no
    `Configure` menu at all; `open_settings_dialog` uses `tws_menu_path`
    (`File/Global Configuration...`, Mosaic layout). Mosaic has no
    `Edit/Global Configuration...` item, so `tws_menu_path_classic`
    (Classic layout) is defined but unused.

    `controls` is a flat name -> widget-label map, deliberately decoupled
    from tree paths (which stay literal on each `settings.SettingEntry` in
    `catalog.toml`): this dict exists to version-proof against IBKR
    renaming a *label*, not to describe a setting's navigation.

    `api_precautions_*` covers the API/Precautions panel. The control set is
    account/permission dependent (e.g. market-data entitlements), so a given
    deployment may not have every entry here, and a future account could
    expose controls not listed here.

    `splash_title_marker` matches the splash/"Starting application..." frame
    that must close before `Configure/Settings` is safely reachable --
    opening the menu too early can silently fail to open the dialog.
    `settings.py`'s `open_settings_dialog` waits for this signal first.

    `ok_button` is what `close_settings_dialog` clicks to commit and close
    the dialog -- `"OK"` has Swing's standard apply-and-close semantics,
    unlike `"Apply"`, which commits without closing. `apply_button`/
    `cancel_button` are kept for callers that need those semantics
    explicitly.

    `sweep_paths` are the tree nodes `diagnostics.sweep_settings_tree` probes;
    a node absent from the running build is reported, not an error."""

    gateway_menu_path: str
    tws_menu_path: str
    tws_menu_path_classic: str
    dialog_title_marker: str
    apply_button: str
    cancel_button: str
    ok_button: str
    splash_title_marker: str
    controls: dict[str, str]
    sweep_paths: list[str]


@attrs.define(frozen=True)
class GenericLabels:
    """Buttons for a pop-up no specific handler recognises. See `actions.dismiss`."""

    dismiss_buttons: list[str] = attrs.field(validator=_non_empty)


@attrs.define(frozen=True)
class ShutdownLabels:
    """The graceful shutdown menu item (Gateway's `File > Close`, TWS's
    `File > Exit`; see `management.clean_shutdown`) and the titles of the progress
    windows TWS/Gateway shows before exiting."""

    gateway_menu_path: str
    tws_menu_path: str
    shutdown_progress_title: str
    restart_progress_title: str


@attrs.define(frozen=True)
class Labels:
    login: LoginLabels
    mfa: MfaLabels
    existing_session: ExistingSessionLabels
    relogin: ReloginLabels
    trading_login_handoff: TradingLoginHandoffLabels
    login_failed: LoginFailedLabels
    login_error: LoginErrorLabels
    unrecognized_credentials: UnrecognizedCredentialsLabels
    gateway_connection_failed: GatewayConnectionFailedLabels
    not_currently_available: NotCurrentlyAvailableLabels
    too_many_failed_login_attempts: TooManyFailedLoginAttemptsLabels
    settings: SettingsLabels
    shutdown: ShutdownLabels
    generic: GenericLabels


def _deep_merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    """`override` wins per-field, not per-domain -- a user's file only needs to name
    the one label that changed, not repeat every sibling field or every other domain
    untouched."""
    merged = dict(base)
    for key, value in override.items():
        existing = merged.get(key)
        if isinstance(existing, Mapping) and isinstance(value, Mapping):
            merged[key] = _deep_merge(existing, value)
        else:
            merged[key] = value
    return merged


def _load_bundled_default() -> dict[str, Any]:
    raw = (
        resources.files("ibcontroller")
        .joinpath("data", "labels.json")
        .read_text(encoding="utf-8")
    )
    return json.loads(raw)


def _warn_unknown_keys(data: Mapping[str, Any], cls: type, path: str) -> None:
    """Logs each key of `data` that `cls` (an attrs class) has no field for;
    recurses into nested attrs classes and lists of them."""
    fields = attrs.fields_dict(attrs.resolve_types(cls))
    for key, value in data.items():
        dotted = f"{path}.{key}" if path else key
        field = fields.get(key)
        if field is None:
            logger.warning("labels.json: unknown key %r ignored", dotted)
            continue
        field_type = field.type
        if field_type is None:
            continue
        if attrs.has(field_type) and isinstance(value, Mapping):
            _warn_unknown_keys(value, field_type, dotted)
        elif getattr(field_type, "__origin__", None) is list and isinstance(
            value, list
        ):
            (item_type,) = getattr(field_type, "__args__")  # noqa: B009
            if attrs.has(item_type):
                for index, item in enumerate(value):
                    if isinstance(item, Mapping):
                        _warn_unknown_keys(item, item_type, f"{dotted}[{index}]")


def _describe(exception: BaseException, _type: type | None) -> str:
    return str(exception) if isinstance(exception, LabelsError) else repr(exception)


def load_labels(config_dir: str | Path | None = None) -> Labels:
    """Loads the bundled default, then merges an optional `{config_dir}/labels.json`
    override on top if one exists. `config_dir` is typically
    `app_dirs.resolve_app_dirs()`'s first element -- passed explicitly rather than
    resolved here, matching
    `config.py`'s own convention of callers resolving app dirs once and threading the
    result through.

    Raises `LabelsError` (a `ConfigError`) naming the file and the field for invalid
    JSON, a wrong type (e.g. a string where a list is expected), an empty candidate
    list. Unknown keys are logged and ignored."""
    data = _load_bundled_default()
    source = "bundled labels.json"
    if config_dir is not None:
        override_path = Path(config_dir) / "labels.json"
        if override_path.is_file():
            source = str(override_path)
            try:
                override_data = json.loads(override_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                raise LabelsError(f"{source}: invalid JSON: {exc}") from exc
            if not isinstance(override_data, dict):
                raise LabelsError(f"{source}: expected a JSON object at the top level")
            _warn_unknown_keys(override_data, Labels, "")
            data = _deep_merge(data, override_data)
    try:
        return converter.structure(data, Labels)
    except cattrs.ClassValidationError as exc:
        details = "; ".join(cattrs.transform_error(exc, format_exception=_describe))
        raise LabelsError(f"{source}: {details}") from exc
    except LabelsError as exc:
        raise LabelsError(f"{source}: {exc}") from exc
