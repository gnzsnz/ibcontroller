"""L1: launches and supervises TWS/Gateway.

Resolves everything needed to start TWS or IB Gateway (install location, JRE,
classpath, JVM options) and spawns the agent-embedded process.

Three steps with different testing needs: `build_launch_plan` only reads
(classpath assembly, JRE discovery, `.vmoptions`/`i4jparams.conf` parsing),
testable against a synthetic directory tree. `prepare_installation` makes the
filesystem changes the launch needs (directories, `jts.ini`, native launcher
rename). `launch_instance` runs both off the event loop, then spawns the
process and waits for it to answer a real `ping`.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import os
import platform
import re
import shutil
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import anyio.to_thread
from anyio import Path as AsyncPath

from ibcontroller.agent_client import (
    AgentClientError,
    AgentCommandConnection,
    AgentEventConnection,
    derive_event_socket_path,
)
from ibcontroller.app_dirs import resolve_runtime_dir
from ibcontroller.config import (
    Config,
    ConfigError,
    LogSink,
    Program,
    _default_time_zone,
)
from ibcontroller.dispatch import Dispatcher
from ibcontroller.errors import TransientError
from ibcontroller.logging_setup import (
    configure_gateway_stdout,
    configure_logging,
    configure_trace,
)

logger = logging.getLogger(__name__)

_INSTALL4J_DPROPS_STATIC = [
    "-Dtwslaunch.autoupdate.serviceImpl=com.ib.tws.twslaunch.install4j.Install4jAutoUpdateService",
    "-Dexe4j.isInstall4j=true",
    "-Dinstall4jType=standalone",
]
_ENTRY_CLASSES = {
    Program.GATEWAY: "ibgateway.GWClient",
    Program.TWS: "jclient.LoginFrame",
}

_MACOS_PROGRAM_NAMES = {
    Program.GATEWAY: "IB Gateway",
    Program.TWS: "Trader Workstation",
}

# Longest AF_UNIX path in bytes, from the agent's Java bind (one under Python's on
# macOS, where it fails at 103 vs 104). On Linux Java fails at 107.
_SOCKET_PATH_MAX = {"macos": 102, "linux": 106}
# Bounds one connect+ping probe -- the agent serves one command client at a time,
# so a probe on another agent's socket otherwise blocks forever.
_PING_ATTEMPT_TIMEOUT = 2.0
# Gateway's stdout line limit; the 64 KiB default ended the drain on one long line.
_STDOUT_LINE_LIMIT = 1024 * 1024


class LauncherError(ConfigError):
    """Anything about assembling or launching the agent process -- a missing
    install, no JRE found, or the agent never becoming ready."""


class AgentStartupError(TransientError):
    """The agent JVM exited before answering its first `ping` -- e.g. the
    previous instance still held the command socket. Transient, unlike the
    install/JRE problems `LauncherError` covers."""


class _ChildProcess(Protocol):
    """The slice of `asyncio.subprocess.Process` this module signals and
    waits on -- narrowed so tests can pass a lightweight stand-in."""

    @property
    def returncode(self) -> int | None: ...

    def terminate(self) -> None: ...

    def kill(self) -> None: ...

    async def wait(self) -> int: ...


@dataclass(frozen=True)
class LaunchPlan:
    """Everything `build_launch_plan` resolves, before anything is actually
    spawned -- kept as its own value so the pure, filesystem-only resolution
    can be tested and inspected without spawning a real process."""

    java_bin: Path
    command: list[str]
    command_socket_path: str
    event_socket_path: str
    settings_dir: str
    program_path: Path
    os_name: str
    resolved_program: Program


@dataclass(frozen=True)
class LaunchedInstance:
    """What `launch_instance` hands back. Commands go through
    `dispatcher.send`, so there is no separate command connection field here
    to keep in sync with it."""

    process: asyncio.subprocess.Process
    dispatcher: Dispatcher
    command_socket_path: str
    event_socket_path: str
    settings_dir: str
    stdout_drain_task: asyncio.Task[None]


def _os_name() -> str:
    return "macos" if platform.system() == "Darwin" else "linux"


def _check_socket_path(socket_path: str, os_name: str) -> None:
    """Raises `LauncherError` if `socket_path` is too long to bind. The agent
    would otherwise die in `bind`, reported only as a ping timeout."""
    size = len(os.fsencode(socket_path))
    limit = _SOCKET_PATH_MAX[os_name]
    if size > limit:
        raise LauncherError(
            f"agent socket path is {size} bytes, over the {limit}-byte limit on "
            f"{os_name}: {socket_path} -- use a shorter instance name or set "
            "IBC_APP_DIR to a shorter directory"
        )


def _resolve_tws_path(config: Config, os_name: str) -> Path:
    if config.tws_path:
        return Path(config.tws_path)
    return Path.home() / ("Applications" if os_name == "macos" else "Jts")


def resolve_tws_settings_path(config: Config) -> Path:
    """Where TWS/Gateway itself stores its settings -- IBC's own
    `TWS_SETTINGS_PATH` concept, deliberately kept separate from
    `_resolve_tws_path`'s install location. Instances that share a settings
    directory collide on state, since some files TWS creates while running
    aren't separated by username and only one instance can access them at a
    time.

    Unlike IBC's own default (a shared install-folder settings directory
    unless a user opts into `TWS_SETTINGS_PATH`), ibcontroller always
    defaults to a separate per-instance directory, `~/Jts/{instance}` --
    running live and paper concurrently is this project's normal use case,
    not an edge case to opt into safety for."""
    if config.tws_settings_path:
        return Path(config.tws_settings_path)
    return Path.home() / "Jts" / config.instance


def _ini_section_bounds(lines: list[str], section: str) -> tuple[int, int] | None:
    """The line-index range (start, end), exclusive of the header itself, of
    `section`'s own lines -- `None` if the section doesn't exist at all.
    Matches IBC's own `JtsIniManager.getSettingIndex`'s section-scoping."""
    try:
        start = lines.index(section) + 1
    except ValueError:
        return None
    end = start
    while end < len(lines) and not lines[end].startswith("["):
        end += 1
    return start, end


def _ensure_ini_settings(
    lines: list[str], section: str, settings: list[tuple[str, str, bool]]
) -> tuple[list[str], bool]:
    """`settings` is `(key, expected_value, overwrite_if_different)` triples.
    A missing key is appended to the section (creating the section if it
    doesn't exist yet); an existing key with the wrong value is only
    overwritten if `overwrite_if_different` is true, so a value a deployment
    set deliberately is never silently reverted. Returns the possibly-
    modified lines and whether anything actually changed, so the caller only
    rewrites the file when needed."""
    lines = list(lines)
    changed = False
    bounds = _ini_section_bounds(lines, section)
    if bounds is None:
        lines.append(section)
        bounds = (len(lines), len(lines))
    start, end = bounds

    to_append = []
    for key, expected, overwrite in settings:
        prefix = f"{key}="
        found = next(
            (i for i in range(start, end) if lines[i].startswith(prefix)), None
        )
        if found is None:
            to_append.append(f"{key}={expected}")
            changed = True
        elif overwrite and lines[found] != prefix + expected:
            lines[found] = prefix + expected
            changed = True

    if to_append:
        lines[end:end] = to_append
    return lines, changed


def _ensure_jts_ini(
    settings_dir: Path, *, is_gateway: bool, time_zone: str | None = None
) -> None:
    """Ensures `jts.ini` contains a known-good minimal set of settings
    *before* Gateway/TWS ever starts, avoiding the "Use SSL encryption"
    dialog (and a Locale/proxy-message quirk) entirely rather than reacting
    to a dialog that may not even appear consistently.

    Sets `UseSSL=true` under `[Logon]` (without it, TWS/Gateway shows a
    dialog offering to restart using SSL or close the program), plus
    `Locale=en` (force English regardless of OS locale) and
    `displayedproxymsg=1` (suppress an unrelated proxy-access dialog).
    `ApiOnly=true` under `[IBGateway]` is Gateway-specific: without it,
    Gateway shows a login form with a structure this project doesn't expect
    and can't find the trading mode selector in.

    `time_zone` (`Config.time_zone`) is written as `TimeZone`
    under `[Logon]` only when resolved. Whether it overwrites an existing
    line depends on where the value came from: if it matches what
    `_default_time_zone` would auto-detect right now, it's treated as a
    guess and never overwrites (`overwrite=False`, same reasoning as
    `s3store` below); if it differs, the user explicitly set `IBC_TIME_ZONE`
    (or `time_zone` in `ibcontroller.toml`), and that deliberate choice does
    overwrite a stale value. Comparing against a fresh `_default_time_zone()`
    call -- rather than threading an "explicit" flag through `Config` -- keeps
    this a launcher-only decision; `config.py` still just resolves values.

    Deliberately does not set `TrustedIPs`/`LocalServerPort` -- ibcontroller
    has no config field for either yet, and a settings-file line it can't
    populate correctly would be worse than not adding it at all."""
    path = settings_dir / "jts.ini"
    lines = path.read_text().splitlines() if path.is_file() else []

    logon_settings = [
        ("s3store", "true", False),
        ("Locale", "en", True),
        ("displayedproxymsg", "1", True),
        ("UseSSL", "true", True),
    ]
    if time_zone:
        explicit = time_zone != _default_time_zone()
        logon_settings.append(("TimeZone", time_zone, explicit))
    lines, changed = _ensure_ini_settings(lines, "[Logon]", logon_settings)
    if is_gateway:
        lines, gw_changed = _ensure_ini_settings(
            lines, "[IBGateway]", [("ApiOnly", "true", True)]
        )
        changed = changed or gw_changed

    if changed or not path.is_file():
        path.write_text("\n".join(lines) + "\n")


def _program_path(
    program: Program, os_name: str, tws_path: Path, tws_version: str
) -> Path:
    """Resolves `program`'s install directory for `tws_version` under
    `tws_path`. `program` and `tws_version` are plain parameters, not read
    from `config`, so `_resolve_program_path`'s fallback can derive the
    *other* program's path without building a second `Config` -- keeps this
    function pure and testable against plain strings."""
    if os_name == "macos":
        name = _MACOS_PROGRAM_NAMES[program]
        return tws_path / f"{name} {tws_version}"
    if program == Program.GATEWAY:
        return tws_path / "ibgateway" / tws_version
    return tws_path / tws_version


async def find_autorestart_hash(settings_dir: str | Path) -> str | None:
    """Locates Gateway/TWS's own `autorestart` marker at
    `<settings_dir>/<hash>/autorestart` and returns the account-hash
    directory name -- passed as `-Drestart=<hash>` on relaunch. Only that
    depth counts, matching IBC's `find_auto_restart`. Returns `None` if zero
    or more than one marker is found: with more than one there's no way to
    tell which is right, so both are left in place (IBC deletes them) and
    the caller falls back to a full credential fill.

    Async (`anyio.Path`): `control_loop._is_restart_with_grace` calls it in a
    retry loop while the Dispatcher's tasks are live."""
    found = [p async for p in AsyncPath(settings_dir).glob("*/autorestart")]
    if len(found) != 1:
        return None
    return found[0].parent.name


async def is_restart(settings_dir: str | Path) -> bool:
    """Returns whether exactly one `autorestart` marker exists (see
    `find_autorestart_hash`)."""
    return await find_autorestart_hash(settings_dir) is not None


def _resolve_program_path(
    program: Program, os_name: str, tws_path: Path, tws_version: str
) -> tuple[Path, Program]:
    """Resolves `program`'s install directory. A TWS request whose install
    has no `jars/` directory falls back to the same-version Gateway install
    instead, with the TWS entry class (`jclient.LoginFrame`) unchanged -- the
    Gateway distribution's jars carry both entry classes. Only the
    TWS->Gateway direction falls back; a Gateway request never falls back to
    a TWS install.

    Returns `(install_dir, resolved_program)` -- the second value is the
    *actual* program of the resolved install (`"gateway"` when a TWS request
    fell back), which the caller uses to pick the right `.vmoptions` file
    (`ibgateway.vmoptions`, not `tws.vmoptions`, in a Gateway dir)."""
    program_path = _program_path(program, os_name, tws_path, tws_version)
    if program == Program.TWS and not (program_path / "jars").is_dir():
        gateway_path = _program_path(Program.GATEWAY, os_name, tws_path, tws_version)
        return gateway_path, Program.GATEWAY
    return program_path, program


def _scan_install_dirs(
    tws_path: Path, os_name: str, program: Program
) -> list[tuple[str, Path]]:
    """Every installed version of `program` found under `tws_path`, verified
    by a `jars/` subdirectory. Layout differs by OS and program: TWS lives at
    `Trader Workstation *` (macOS) or as top-level directories excluding
    `ibgateway/` (Linux); Gateway lives at `IB Gateway *` (macOS) or under
    `ibgateway/` (Linux). Returns `(version, path)` pairs. `program`'s own
    tree only -- `_list_version_candidates` calls this twice for a TWS
    request, once for its own tree and once for the Gateway tree as
    fallback."""
    candidates: list[tuple[str, Path]] = []
    if os_name == "macos":
        name = _MACOS_PROGRAM_NAMES[program]
        for entry in sorted(tws_path.glob(f"{name} *")):
            if entry.is_dir() and (entry / "jars").is_dir():
                candidates.append((entry.name.removeprefix(f"{name} "), entry))
    elif program == Program.GATEWAY:
        gw_dir = tws_path / "ibgateway"
        if gw_dir.is_dir():
            for entry in sorted(gw_dir.iterdir()):
                if entry.is_dir() and (entry / "jars").is_dir():
                    candidates.append((entry.name, entry))
    elif tws_path.is_dir():
        for entry in sorted(tws_path.iterdir()):
            if (
                entry.name != "ibgateway"
                and entry.is_dir()
                and (entry / "jars").is_dir()
            ):
                candidates.append((entry.name, entry))
    return candidates


def _list_version_candidates(
    tws_path: Path, os_name: str, program: Program
) -> list[tuple[str, Path]]:
    """Every installed version found under `tws_path`, verified by a `jars/`
    subdirectory -- the same check `_build_classpath` itself makes, so a
    candidate this returns is guaranteed launchable. Returns `(version,
    program_path)` pairs, sorted by directory name per tree for a
    deterministic iteration order (not by version -- `_detect_tws_version`
    does that numerically once it has the final candidate list).

    Shares `_resolve_program_path`'s TWS->Gateway fallback trigger: when a
    TWS request finds no TWS install at all, the Gateway installs become the
    candidate pool. `tws_channel`'s filter is applied afterwards, in
    `_detect_tws_version`, uniformly across whichever pool -- a channel
    mismatch is a config error surfaced by that filter, never silently
    relaxed."""
    candidates = _scan_install_dirs(tws_path, os_name, program)
    if candidates:
        return candidates
    if program == Program.TWS:
        return _scan_install_dirs(tws_path, os_name, Program.GATEWAY)
    return candidates


def _version_sort_key(version: str) -> tuple[int, ...]:
    """Numeric comparison, not lexical -- handles both macOS's dotted `"10.50"`
    and the Windows/Linux single-integer `"1050"` style without assuming
    either format; extracts every digit run and compares them as a tuple of
    ints (`"10.50"` -> `(10, 50)`, `"1050"` -> `(1050,)`)."""
    return tuple(int(part) for part in re.findall(r"\d+", version))


def _read_i4j_variable(install4j_dir: Path, name: str) -> str | None:
    """A plain install4j `<variable name="{name}" value="..." />` entry --
    distinct from `_read_i4j_vmoptions`'s own handling of the much larger
    `javaOptions` variable's own value blob (two different shapes in the same
    `i4jparams.conf` file). Used for `channel`, which each installed version
    carries its own real value for, not a fixed label."""
    conf = install4j_dir / "i4jparams.conf"
    if not conf.is_file():
        return None
    match = re.search(rf'name="{re.escape(name)}" value="([^"]*)"', conf.read_text())
    return match.group(1) if match else None


def _candidates_for_channel(
    tws_path: Path, os_name: str, program: Program, channel: str | None
) -> list[tuple[str, Path]]:
    """`_list_version_candidates`'s output, filtered by `channel` -- separated
    so `_detect_tws_version` can retry a TWS request against the Gateway pool
    after the TWS pool comes up empty under the filter. A TWS install present
    but on the wrong channel must not short-circuit that fallback."""
    candidates = _list_version_candidates(tws_path, os_name, program)
    if channel is not None:
        candidates = [
            (version, path)
            for version, path in candidates
            if _read_i4j_variable(path / ".install4j", "channel") == channel
        ]
    return candidates


def _detect_tws_version(
    tws_path: Path, os_name: str, program: Program, channel: str | None
) -> str:
    """Auto-detects the installed version of `program` under `tws_path`,
    optionally filtered by `channel` -- a real desktop install can carry
    several versions side by side, each on its own update channel, and
    `jars/` alone can't tell them apart.

    `channel`, if given, filters candidates by their own
    `_read_i4j_variable(..., "channel")` first. When the requested-program
    pool filters down to nothing, a TWS request retries against the Gateway
    pool: the filter still applies uniformly there, so a channel mismatch is
    still an error, but an empty TWS pool is not -- that's exactly when the
    fallback should engage. Whatever's left (or the unfiltered list, if
    `channel` is `None`) is resolved by picking the greatest version
    numerically, logged clearly either way so it's never a silent choice.

    Raises `LauncherError` when no candidate remains."""
    candidates = _candidates_for_channel(tws_path, os_name, program, channel)
    if not candidates and program == Program.TWS:
        candidates = _candidates_for_channel(
            tws_path, os_name, Program.GATEWAY, channel
        )

    if not candidates:
        where = f"channel={channel!r} under {tws_path}" if channel else str(tws_path)
        raise LauncherError(
            f"no {program} installation found ({where}) -- set tws_version "
            "explicitly, or check tws_path/tws_channel"
        )

    if len(candidates) == 1:
        version, _ = candidates[0]
        logger.info("IBController > auto-detected %s version: %s", program, version)
        return version

    chosen_version, _ = max(candidates, key=lambda vp: _version_sort_key(vp[0]))
    logger.info(
        "IBController > multiple %s installations found under %s (%s)%s -- using %s "
        "(the greatest)",
        program,
        tws_path,
        ", ".join(version for version, _ in candidates),
        f", channel={channel!r}" if channel else "",
        chosen_version,
    )
    return chosen_version


def _build_classpath(program_path: Path, install4j_dir: Path, agent_jar: Path) -> str:
    jars_dir = program_path / "jars"
    if not jars_dir.is_dir():
        raise LauncherError(
            f"IBController > {jars_dir} not found -- is it installed under "
            f"{program_path.parent}?"
        )
    jars = sorted(str(p) for p in jars_dir.glob("*.jar"))
    jars.append(str(install4j_dir / "i4jruntime.jar"))
    jars.append(str(agent_jar))
    return ":".join(jars)


def _find_java_bin(os_name: str, install4j_dir: Path, program_path: Path) -> Path:
    """Two genuinely different cascades, not one path with a branch, for
    locating the bundled java executable per OS."""
    if os_name == "macos":
        candidate = (
            install4j_dir / "jre.bundle" / "Contents" / "Home" / "jre" / "bin" / "java"
        )
        if candidate.is_file():
            return candidate
        candidate = install4j_dir / "jre.bundle" / "Contents" / "Home" / "bin" / "java"
        if candidate.is_file():
            return candidate
    else:
        for cfg_name in ("pref_jre.cfg", "inst_jre.cfg"):
            cfg = install4j_dir / cfg_name
            if cfg.is_file():
                candidate = Path(cfg.read_text().strip()) / "bin" / "java"
                if candidate.is_file():
                    return candidate
        candidate = program_path / "jre" / "bin" / "java"
        if candidate.is_file():
            return candidate
    raise LauncherError(
        f"no bundled java executable found (looked under {install4j_dir})"
    )


def _read_vmoptions_file(path: Path) -> list[str]:
    """Skips comments and `-D` lines -- `-D` properties are added explicitly
    instead, see `_INSTALL4J_DPROPS_STATIC`."""
    if not path.is_file():
        return []
    options = []
    for raw_line in path.read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("-D"):
            continue
        options.append(line)
    return options


def _read_i4j_vmoptions(install4j_dir: Path) -> list[str]:
    """`--add-opens`/`--add-exports` (JPMS strong encapsulation), the real
    XML-parser `-D` fixes (e.g. Gateway's `-Djdk.xml.elementAttributeLimit`),
    and `-DjxBrowserKey` all live in install4j's own `javaOptions` variable
    inside `i4jparams.conf`, not in `tws.vmoptions`/`ibgateway.vmoptions` --
    true on both Linux and macOS (checked directly against IBC's own
    `ibcstart.sh`, which reads this same variable, from this same
    `{program_path}/.install4j` location, on both platforms uniformly, and
    never touches macOS's `Info.plist` at all). `-D` tokens are kept here
    rather than filtered -- this is the only place some installs carry them,
    so filtering would silently drop real options."""
    raw = _read_i4j_variable(install4j_dir, "javaOptions")
    if not raw:
        return []
    return [opt for opt in raw.split() if "${" not in opt]


def _prevent_native_restart(program_path: Path) -> Path:
    """Renames the `.app` bundle so Gateway/TWS's own restart logic can't
    find and re-invoke its native launcher stub
    (`<name>.app/Contents/MacOS/JavaApplicationStub`) directly. Left alone,
    a scheduled restart relaunches Gateway that way, completely outside
    `launcher.py`, with no agent embedded -- ibcontroller silently loses
    control of the instance on every restart. Renaming the bundle breaks
    whatever internal reference Gateway's own restart logic uses to find and
    re-invoke it, so only an explicit relaunch through this module can bring
    it back.

    Idempotent: a second call after the rename already happened is a no-op,
    returning the same renamed path. A fresh bundle next to an existing
    renamed one (e.g. after an in-place update) replaces it.

    macOS only, called only under `os_name == "macos"` in
    `prepare_installation` -- see `_prevent_native_restart_linux` for the
    Linux equivalent, called under the `else` branch there."""
    original = program_path / f"{program_path.name}.app"
    renamed = program_path / f"{program_path.name}-1.app"
    if original.is_dir():
        if renamed.is_dir():
            shutil.rmtree(renamed)  # rename onto a non-empty dir fails
        original.rename(renamed)
        logger.warning(
            "renamed %s -> %s to prevent Gateway's own restart logic from "
            "relaunching itself outside ibcontroller's control",
            original,
            renamed,
        )
        return renamed
    return renamed if renamed.is_dir() else original


def _prevent_native_restart_linux(program_path: Path, script_name: str) -> Path:
    """`_prevent_native_restart`'s Linux equivalent -- renames the
    install4j-generated native launch script (`ibgateway`/`tws`, a plain
    shell script sitting directly in `program_path`) instead of a `.app`
    bundle, for the same reason: left alone, Gateway/TWS's own
    scheduled-restart logic invokes that script directly to relaunch itself,
    completely outside `launcher.py`, with no agent embedded -- ibcontroller
    loses control of the instance on every restart. Renaming the script
    breaks whatever internal reference that restart logic uses to find and
    re-invoke it, so only an explicit relaunch through this module can bring
    the instance back.

    Idempotent, matching `_prevent_native_restart`: a second call after the
    rename already happened is a no-op, returning the same renamed path. A
    fresh script next to an existing renamed one replaces it.
    The return value doesn't need to be read back by a vmoptions reader --
    `_read_i4j_vmoptions` reads from `.install4j/i4jparams.conf`, which
    doesn't move when this script is renamed -- so callers only need this
    for its side effect."""
    original = program_path / script_name
    renamed = program_path / f"{script_name}-1"
    if original.exists():
        original.replace(renamed)
        logger.warning(
            "renamed %s -> %s to prevent %s's own restart logic from "
            "relaunching itself outside ibcontroller's control",
            original,
            renamed,
            script_name,
        )
        return renamed
    return renamed if renamed.exists() else original


def build_launch_plan(
    config: Config,
    agent_jar: str | Path,
    *,
    os_name: str | None = None,
    runtime_dir: str | Path | None = None,
    restart_hash: str | None = None,
) -> LaunchPlan:
    """The read-only half of launching -- resolves everything needed to spawn
    the agent process (install location, JRE, classpath, JVM options) without
    changing anything on disk; `prepare_installation` does that. Raises
    `LauncherError` for a socket path over the AF_UNIX limit.

    `runtime_dir` is where the agent's own command/event sockets are created --
    resolved via `app_dirs.resolve_runtime_dir()` (platformdirs) unless a
    caller overrides it (tests do, to avoid depending on the real
    OS-specific runtime location). The command socket path is passed to
    `AgentMain` as a CLI argument; both sides derive the event socket
    from it (`agent_client.derive_event_socket_path`,
    `AgentMain.deriveEventSocketPath`).

    `restart_hash`, when given (`find_autorestart_hash`'s return
    value), adds `-Drestart=<hash>` to the command -- lets Gateway resume the
    session after a scheduled restart without a full 2FA prompt."""
    os_name = os_name or _os_name()
    sock_dir = Path(runtime_dir) if runtime_dir is not None else resolve_runtime_dir()
    command_socket_path = str(
        sock_dir / f"ibcontroller-agent-{config.instance}-cmd.sock"
    )
    # AgentMain derives the event socket from the command socket the same way.
    event_socket_path = str(derive_event_socket_path(command_socket_path))
    for socket_path in (command_socket_path, event_socket_path):
        _check_socket_path(socket_path, os_name)
    tws_path = _resolve_tws_path(config, os_name)
    settings_dir = resolve_tws_settings_path(config)
    tws_version = config.tws_version or _detect_tws_version(
        tws_path, os_name, config.program, config.tws_channel
    )
    program_path, resolved_program = _resolve_program_path(
        config.program, os_name, tws_path, tws_version
    )
    if resolved_program != config.program:
        logger.warning(
            "IBController > no %s installation found (tws_version=%s, tws_path=%s) -- "
            "falling back to the %s installation %s and running it as %s ",
            config.program,
            tws_version,
            tws_path,
            resolved_program,
            program_path,
            config.program,
        )
    install4j_dir = program_path / ".install4j"
    classpath = _build_classpath(program_path, install4j_dir, Path(agent_jar))
    java_bin = _find_java_bin(os_name, install4j_dir, program_path)

    program = config.program
    vmoptions_file = program_path / (
        "ibgateway.vmoptions"
        if resolved_program == Program.GATEWAY
        else "tws.vmoptions"
    )
    vm_options = _read_vmoptions_file(vmoptions_file)
    vm_options.extend(_INSTALL4J_DPROPS_STATIC)
    if config.java_heap_size:
        # Deterministic override: strip the installed file's -Xmx, don't rely
        # on "last -Xmx wins" JVM behavior.
        vm_options = [opt for opt in vm_options if not opt.startswith("-Xmx")]
        vm_options.append(f"-Xmx{config.java_heap_size}")
    channel = _read_i4j_variable(install4j_dir, "channel")
    if channel is None:
        channel = config.tws_channel
        logger.warning(
            "IBController > no 'channel' variable in %s -- using "
            "tws_channel=%s for -Dchannel",
            install4j_dir / "i4jparams.conf",
            channel,
        )
    vm_options.append(f"-Dchannel={channel}")

    vm_options.extend(_read_i4j_vmoptions(install4j_dir))

    # Agent-side logging (java.util.logging, AgentMain.configureLogging):
    # its own per-instance file under the same shared log dir Python uses, so the
    # streams (ibcontroller-{instance}.log / gateway-{instance}.log / this file)
    # never share a file.
    vm_options.append(
        f"-Dibcontroller.logfile="
        f"{Path(config.log_dir) / f'ibcontroller-java-agent-{config.instance}.log'}"
    )
    vm_options.append(
        f"-Dibcontroller.log.level={logging.getLevelName(config.log_level)}"
    )
    # Rotation -- mirrors Python's own log_max_bytes/log_backup_count;
    # read by AgentMain.configureLogging, which uses them for FileHandler's
    # generation-rotation constructor instead of the plain append-only one.
    vm_options.append(f"-Dibcontroller.logfile.maxbytes={config.log_max_bytes}")
    vm_options.append(f"-Dibcontroller.logfile.backupcount={config.log_backup_count}")

    entry_class = _ENTRY_CLASSES[program]

    command = [
        str(java_bin),
        *vm_options,
        f"-DjtsConfigDir={settings_dir}",
        # IB's own launcher passes "$prg_dir/" (trailing slash); str(Path) drops it.
        f"-DinstallDir={program_path}/",
        *([f"-Drestart={restart_hash}"] if restart_hash is not None else []),
        "-cp",
        classpath,
        "ibcontroller.agent.AgentMain",
        command_socket_path,
        entry_class,
        str(settings_dir),
    ]
    return LaunchPlan(
        java_bin=java_bin,
        command=command,
        command_socket_path=command_socket_path,
        event_socket_path=event_socket_path,
        settings_dir=str(settings_dir),
        program_path=program_path,
        os_name=os_name,
        resolved_program=resolved_program,
    )


def prepare_installation(config: Config, plan: LaunchPlan) -> None:
    """The side-effecting half of launching, run after `build_launch_plan`:
    creates the socket, log and settings directories, writes `jts.ini`, and
    renames the native launcher. Synchronous filesystem work -- call it via
    `anyio.to_thread`. Any `OSError` becomes a `LauncherError` naming the
    path, never a raw traceback."""
    log_dir = Path(config.log_dir)
    settings_dir = Path(plan.settings_dir)
    # The agent's FileHandler needs log_dir before binding its sockets;
    # logging_setup only creates it for sink=file or tracing.
    for directory in (Path(plan.command_socket_path).parent, log_dir, settings_dir):
        with _os_error_as_launcher_error(f"cannot create {directory}"):
            directory.mkdir(parents=True, exist_ok=True)
    with _os_error_as_launcher_error(f"cannot write {settings_dir / 'jts.ini'}"):
        _ensure_jts_ini(
            settings_dir,
            is_gateway=config.program == Program.GATEWAY,
            time_zone=config.time_zone,
        )
    with _os_error_as_launcher_error(
        f"cannot rename the native launcher in {plan.program_path} -- ibcontroller "
        "needs write access there so Gateway/TWS's own restart cannot relaunch it "
        "outside ibcontroller's control"
    ):
        if plan.os_name == "macos":
            _prevent_native_restart(plan.program_path)
        else:
            script_name = (
                "ibgateway" if plan.resolved_program == Program.GATEWAY else "tws"
            )
            _prevent_native_restart_linux(plan.program_path, script_name)


@contextlib.contextmanager
def _os_error_as_launcher_error(what: str) -> Iterator[None]:
    try:
        yield
    except OSError as exc:
        raise LauncherError(f"{what}: {exc}") from exc


async def _wait_for_ready(
    command_socket_path: str,
    timeout: float,
    *,
    process: _ChildProcess | None = None,
    output_hint: str | None = None,
) -> None:
    """Matches this project's own L1 framing exactly: "ping succeeding means
    the agent process is up." Retries a real `ping`, not just a raw connect --
    a bare connect succeeding doesn't prove the agent's own accept loop has
    picked the connection up yet (AF_UNIX accepts into the kernel backlog
    regardless), `ping` does.

    When `process` is given, raises `AgentStartupError` as soon as it has
    exited instead of probing a socket nothing will ever answer until
    `timeout`. Each probe is bounded by `_PING_ATTEMPT_TIMEOUT`, so a probe
    stuck on another agent's busy socket (duplicate instance name) cannot
    outlive `timeout` or hide the exit check. `output_hint` says where the
    JVM's own output (and so the reason it exited) went."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    last_error: Exception | None = None
    while (remaining := deadline - loop.time()) > 0:
        if process is not None and process.returncode is not None:
            raise AgentStartupError(
                f"agent process exited (returncode={process.returncode}) before "
                f"answering ping on {command_socket_path}"
                + (f" -- see {output_hint} for the reason" if output_hint else "")
            ) from last_error
        probe = AgentCommandConnection(command_socket_path)
        try:
            async with asyncio.timeout(min(_PING_ATTEMPT_TIMEOUT, remaining)):
                await probe.connect()
                await probe.ping()
            return
        except (OSError, AgentClientError, TimeoutError) as exc:
            last_error = exc
        finally:
            await probe.close()
        await asyncio.sleep(0.2)
    raise LauncherError(
        f"agent at {command_socket_path} did not respond to ping within {timeout}s"
    ) from last_error


async def terminate_and_wait(process: _ChildProcess, *, timeout: float = 5.0) -> None:
    """SIGTERM, then SIGKILL if still alive after `timeout`. Returns only once
    the process has exited, so a relaunch never races the old JVM for its
    command socket. A no-op on a process that already exited."""
    if process.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):  # exited since the check above
        process.terminate()
    try:
        await asyncio.wait_for(process.wait(), timeout=timeout)
    except TimeoutError:
        logger.warning(
            "IBController > process did not exit within %ss of SIGTERM -- killing",
            timeout,
        )
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()


async def _drain_stdout(
    process: asyncio.subprocess.Process, stdout_logger: logging.Logger
) -> None:
    """Reads the subprocess's stdout (Gateway's own console/log4j output,
    `stderr` redirected into the same stream) until EOF, i.e. until the
    process itself exits -- see `launch_instance`'s own callout for why this
    exists at all: an unread pipe eventually blocks the writer.

    Each line is handed to `stdout_logger` (built by
    `logging_setup.configure_gateway_stdout`) rather than written to a file
    directly -- the actual write happens on that logger's own listener
    thread, off this coroutine, the same way `configure_logging`/
    `configure_trace` already keep their own writes off the event loop.

    A line over the pipe's limit is dropped, not fatal: `readline()` discards
    it and raises `ValueError`, and draining continues."""
    assert process.stdout is not None
    warned = False
    while True:
        try:
            line = await process.stdout.readline()
        except ValueError:
            if not warned:
                logger.warning(
                    "IBController > dropped a Gateway/TWS stdout line over the "
                    "%s-byte limit (further drops not logged)",
                    _STDOUT_LINE_LIMIT,
                )
                warned = True
            continue
        if not line:
            return
        stdout_logger.info(line.decode("utf-8", errors="replace").rstrip("\n"))


def _jvm_output_hint(config: Config) -> str:
    """Where `_drain_stdout` sends the JVM's output, per `configure_gateway_stdout`."""
    if config.log_sink == LogSink.FILE:
        return str(Path(config.log_dir) / f"gateway-{config.instance}.log")
    return "the Gateway/TWS output above"


def _log_drain_failure(task: asyncio.Task[None]) -> None:
    """Done-callback for the stdout drain: a drain that dies silently would
    eventually block every Java thread writing to stdout."""
    if not task.cancelled() and (exc := task.exception()) is not None:
        logger.error("IBController > Gateway/TWS stdout drain stopped: %r", exc)


async def _abort_launch(
    process: _ChildProcess, stdout_drain_task: asyncio.Task[None]
) -> None:
    """Undoes a spawn whose launch did not complete, so no JVM outlives it."""
    await terminate_and_wait(process)
    stdout_drain_task.cancel()
    await asyncio.gather(stdout_drain_task, return_exceptions=True)


def configure_app_logging(config: Config) -> None:
    """Sets up the `ibcontroller` application log for this instance. Safe to
    repeat: it replaces the handlers. Creates the log directory and opens the
    file, so callers run it off the event loop."""
    configure_logging(
        level=config.log_level,
        log_dir=config.log_dir,
        filename=f"ibcontroller-{config.instance}.log",
        sink=config.log_sink,
        max_bytes=config.log_max_bytes,
        backup_count=config.log_backup_count,
        instance=config.instance,
        user_name=config.userid,
    )


def _configure_instance_logging(config: Config) -> logging.Logger:
    """Sets up `ibcontroller` logging, the wire trace and the Gateway/TWS
    stdout logger for this instance. Creates directories and opens files, so
    `launch_instance` runs it off the event loop. Returns the stdout logger."""
    configure_app_logging(config)
    configure_trace(
        instance=config.instance,
        enabled=config.trace_enabled,
        trace_dir=config.log_dir,
        max_bytes=config.log_max_bytes,
        backup_count=config.log_backup_count,
        user_name=config.userid,
    )
    return configure_gateway_stdout(
        config.instance,
        config.log_dir,
        sink=config.log_sink,
        max_bytes=config.log_max_bytes,
        backup_count=config.log_backup_count,
    )


async def launch_instance(
    config: Config,
    agent_jar: str | Path,
    *,
    ready_timeout: float = 30.0,
    restart_hash: str | None = None,
) -> LaunchedInstance:
    """Becomes the parent of the agent's own JVM process. Waits for a real
    `ping` before returning, then builds and starts the real `Dispatcher`
    callers actually use. If anything after the spawn fails or is cancelled,
    the process is terminated and its stdout drain cancelled, rather than
    handed back half-working or left orphaned.

    `restart_hash` is passed straight through to `build_launch_plan` -- see
    that function's own docstring for what it does and why.

    Logging setup, `build_launch_plan` and `prepare_installation` run via
    `anyio.to_thread.run_sync`, not called directly -- they're synchronous
    filesystem work, and this runs on every launch *and* every scheduled
    restart while other tasks are live on the same loop.

    Configures the `ibcontroller` logging hierarchy first
    (`configure_logging`/`configure_trace`), and the launched process's own
    stdout logger (`configure_gateway_stdout`), so `_drain_stdout` has it
    ready before the process is spawned below. `configure_trace` gates
    purely on the `trace_enabled` toggle; its files (the raw wire trace) and
    `ibcontroller.log` both land under `config.log_dir`.
    """
    stdout_logger = await anyio.to_thread.run_sync(_configure_instance_logging, config)
    plan = await anyio.to_thread.run_sync(
        functools.partial(
            build_launch_plan, config, agent_jar, restart_hash=restart_hash
        )
    )
    await anyio.to_thread.run_sync(prepare_installation, config, plan)
    logger.info(
        "IBController > launching instance %s (%s)",
        config.instance,
        config.trading_mode,
    )
    logger.info(
        "IBController > launch command for %s: %s", config.instance, plan.command
    )
    process = await asyncio.create_subprocess_exec(
        *plan.command,
        cwd=plan.program_path,
        # Matches the native install4j launcher, whose classpath/JRE paths are relative
        # to program_path (e.g. "./jars/..."); without this, relative paths install4j
        # itself writes (e.g. restarter.log) land in the invoking directory.
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        limit=_STDOUT_LINE_LIMIT,
        start_new_session=True,
        # New session/process group: a terminal Ctrl-C's SIGINT is delivered to the
        # whole foreground process group. Without this, the JVM child gets it
        # directly, races our own signal handler, and exits via its own
        # Shutdown/Terminator hook (returncode 128+SIGINT) instead of via
        # management.clean_shutdown's File/Close -- skipping Gateway/TWS's own
        # UI-close path (and its "Shutdown progress" dialog) entirely. This makes
        # Ctrl-C reach the child only through clean_shutdown, same as a real
        # File/Close.
    )
    # Must stay drained for the process's whole life: Gateway logs continuously
    # (log4j, stderr=STDOUT too), and once the OS pipe buffer fills, any Java
    # thread writing to stdout blocks forever. Self-terminates on EOF.
    stdout_drain_task = asyncio.ensure_future(_drain_stdout(process, stdout_logger))
    stdout_drain_task.add_done_callback(_log_drain_failure)
    dispatcher = Dispatcher(
        AgentCommandConnection(plan.command_socket_path),
        AgentEventConnection(plan.event_socket_path),
        instance=config.instance,
    )
    # Any failure or cancellation (SIGINT/SIGTERM) from here on must not orphan
    # the JVM: it runs in its own session, so nothing else would stop it.
    try:
        await _wait_for_ready(
            plan.command_socket_path,
            ready_timeout,
            process=process,
            output_hint=_jvm_output_hint(config),
        )
        await dispatcher.start()
    except BaseException:
        logger.warning(
            "IBController > instance %s did not start, terminating", config.instance
        )
        await asyncio.shield(_abort_launch(process, stdout_drain_task))
        await dispatcher.stop()
        raise

    logger.info(
        "IBController > instance %s ready, pid=%s", config.instance, process.pid
    )
    return LaunchedInstance(
        process=process,
        dispatcher=dispatcher,
        command_socket_path=plan.command_socket_path,
        event_socket_path=plan.event_socket_path,
        settings_dir=plan.settings_dir,
        stdout_drain_task=stdout_drain_task,
    )
