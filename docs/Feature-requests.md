# How to report a feature request

Use this guide to ask for support of a dialog, a setting or a menu item, or to report a
dialog that ibcontroller does not handle. ibcontroller finds windows and controls by their
exact titles and labels, and we often cannot open the same window on our own accounts, so
a dump of the real window is the most useful thing you can send.

1. Pick your case and capture the dump: [a dialog or window](#a-dialog-or-window),
   [a setting](#a-setting-in-global-configuration) or [a menu item](#a-menu-item).
2. [Remove personal data](#before-you-post) from the files.
3. [Open an issue](#what-to-put-in-the-issue).

## Where the dump goes

Dumps are written to the ibcontroller log at `INFO` level. The examples below set
`log_sink = "file"`, which writes that log to `ibcontroller-{instance}.log`, for example
`ibcontroller-gateway-paper.log`. With the default `log_sink = "std"` the same lines go to
the console instead.

| | Default log directory |
| --- | --- |
| Linux | `~/.local/state/ibcontroller/log` |
| macOS | `~/Library/Logs/ibcontroller` |

With `IBC_APP_DIR` set, the directory is `IBC_APP_DIR/log`.

Each example gives the same settings in two forms. Use one of them: the keys in
`ibcontroller.toml`, or the variables in your `.env` file or environment. Variables win over
the file. If a key is already in your `[ibcontroller]` table, change it there: a TOML file
cannot have the same key or table twice.

## A dialog or window

1. Turn the diagnostics on:

   ```toml
   [ibcontroller]
   log_sink = "file"
   trace_enabled = true
   diagnostic_when = "open"
   diagnostic_scope = "unknown"
   ```

   ```bash
   IBC_LOG_SINK=file
   IBC_TRACE_ENABLED=true
   IBC_DIAGNOSTIC_WHEN=open
   IBC_DIAGNOSTIC_SCOPE=unknown
   ```

2. Start ibcontroller and do what makes the window appear.
3. Look in `ibcontroller-{instance}.log` for `diagnostic dump`. The line after it has the
   window's class and title, and the lines below list its controls. A dialog that
   ibcontroller does not handle may also have an `unhandled unprompted window` line. For a
   window that is not a dialog, that line appears only with `IBC_LOG_LEVEL=debug`.
4. Turn the diagnostics off: remove the settings from step 1, or put back your previous
   values, and restart ibcontroller.

If there is no dump for your window:

- **The window was already open, or is hidden and shown again.** Use
  `diagnostic_when = "activate"` (`IBC_DIAGNOSTIC_WHEN=activate`), then click another window
  and click yours again. This dumps on every change of focus, so keep the run short. Also set
  `log_level = "debug"` (`IBC_LOG_LEVEL=debug`) to log the `window_activated` and
  `window_deactivated` events.
- **ibcontroller already recognises the window.** Use `diagnostic_scope = "all"`
  (`IBC_DIAGNOSTIC_SCOPE=all`).

Attach these files from the log directory:

- `ibcontroller-{instance}.log`
- `events-{instance}.jsonl` and `cmd-{instance}.jsonl`. They are overwritten at the next
  start, so copy them first.
- `ibcontroller-java-agent-{instance}.log.0` (without the `.0` if you turned log rotation off)

## A setting in Global Configuration

The settings sweep opens Global Configuration after login, selects each screen in a list and
logs its controls. It works without any setting in `[ibkr]`.

> [!NOTE]
> The sweep itself changes nothing, but ibcontroller closes the dialog with "OK", and any
> setting that has a value in `[ibkr]` is applied as usual. On TWS only the Mosaic layout is
> supported.

1. Turn the sweep on:

   ```toml
   [ibcontroller]
   log_sink = "file"
   diagnostic_settings_sweep = true
   ```

   ```bash
   IBC_LOG_SINK=file
   IBC_DIAGNOSTIC_SETTINGS_SWEEP=true
   ```

2. The bundled list covers the common screens, such as `API/Settings` and `Lock and Exit`. If
   yours is not in it, name it in `labels.json` in the
   [config directory](../README.md#file-location). Write the path as the tree on the left of
   the dialog shows it, with `/` between levels:

   ```json
   {
     "settings": {
       "sweep_paths": ["Orders/Smart Routing"]
     }
   }
   ```

   Your list replaces the bundled one, so only the screens you name are dumped. If you already
   have a `labels.json`, add the key to it.
3. Start ibcontroller and wait until login is complete and the dialog has closed.
4. Look in `ibcontroller-{instance}.log` for `settings sweep:`. The next line has the path of
   the screen, and the lines below list its controls. `not found` means that this version has
   no screen with that path: check the spelling against the dialog.
5. Turn the sweep off: remove the settings from step 1 and the `sweep_paths` key, and restart
   ibcontroller.

Attach `ibcontroller-{instance}.log`, and say which control on the screen you need.

The dumps are large, so the log can reach its size limit and rotate in the middle of the sweep.
The first part is then in `ibcontroller-{instance}.log.1`: attach that file too. To keep
everything in one file, set `log_max_bytes = 0` (`IBC_LOG_MAX_BYTES=0`) for this run, which turns
log rotation off.

## A menu item

A window dump lists the top-level menus but not the items inside them. Send this instead:

- the exact menu path, for example `File > Global Configuration...`
- a screenshot with the menu open

If the item opens a window that ibcontroller should also handle, capture that window with the
steps in [A dialog or window](#a-dialog-or-window).

## Before you post

Issues are public. Your IBKR user name and password should not be in these files, but verify it:
search every file for both before you post. If you find one of them, that is a bug in ibcontroller.
Delete it from the file, and say in the issue which file it was in. Do not write the user name or
password itself in the issue.

Then check every file and screenshot, and replace:

- account numbers, which also appear in window titles
- your name and email address
- balances, positions and orders
- file paths that contain your computer user name

Keep titles, labels and button texts exactly as they are, including capitals and punctuation.

## What to put in the issue

Open an [issue](https://github.com/gnzsnz/ibcontroller/issues/new) with:

- **Program and version:** TWS or Gateway, for example `Gateway 10.50`
- **ibcontroller version:** the first line of its output has it
- **Account:** live or paper
- **Operating system:** and whether it runs in Docker
- **How to get there:** the exact menu path, or the steps that make the window appear
- **What ibcontroller should do:** for example "click OK", "leave it open" or "tick this box"
- **The dump:** the files listed for your case

You may not need to wait for a release: you can declare many dialogs and settings yourself, see
[Declarative configuration](Configuration.md#declarative-configuration).
