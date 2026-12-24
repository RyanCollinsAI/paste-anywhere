# paste-anywhere

Screenshots, pasteable literally anywhere, including agent terminals.
One snip puts the image, the file, and the path on your clipboard at once.

![Snip a screenshot, paste it straight into Claude Code](assets/demo.gif)

## The problem

You press Win+Shift+S, snip a screenshot, and switch to your terminal to show it to Claude Code, Codex, or any other coding agent.
Nothing pastes.
The Windows clipboard holds only an image, and a terminal wants text.
So you save the file by hand, find the path, and type it out.
Every single time.

## What this does

A small resident listener watches the clipboard.
When a screenshot lands on it, the bridge saves the image to `Pictures\Clips\clip_<timestamp>.png` and puts it back on the clipboard in every format at once:

| You paste into | You get |
|---|---|
| A terminal / coding agent | The file path as text, with forward slashes (agents read the path and open the image) |
| Word, Google Docs, Paint | The image |
| Slack, Discord, Gmail, Explorer | The file |

Each paste target picks the format it prefers.
You never choose, and you never save a file by hand again.

It is ready in a fraction of a second, so you can paste as soon as you have snipped.

Copies that carry text with them (a snippet from a browser or Word) are left untouched, and so are Office objects such as charts and shapes.
The bridge only reacts to pure image copies: a screenshot, or Copy Image in a browser.

### Paste several screenshots at once

Take a few snips, then press Win+Shift+D.
The whole run is now on the clipboard: a terminal gets all the paths on one line, and Slack or Explorer gets all the files.
A run is the newest group of clips taken less than two minutes apart.

## Install

Requires Windows 10/11 and Python 3.9+ with two packages:

```
pip install pywin32 Pillow
```

Then clone and register:

```
git clone https://github.com/RyanCollinsAI/paste-anywhere.git
cd paste-anywhere
powershell -ExecutionPolicy Bypass -File register_task.ps1
```

This registers a per-user scheduled task that starts now, at each logon, at each unlock, and each time the machine wakes from sleep.
It runs hidden under `pythonw.exe` and restarts itself if it crashes.
A start while the bridge is already running does nothing.
No admin rights needed.
If you installed an older version, run `register_task.ps1` again to get the unlock and wake triggers.

## Uninstall

```
powershell -ExecutionPolicy Bypass -File unregister_task.ps1
```

Your saved clips in `Pictures\Clips` stay.

## Configuration

Set the `PASTE_ANYWHERE_DIR` environment variable to change where clips are saved.
The default is `Pictures\Clips`.

| Variable | Default | Effect |
|---|---|---|
| `PASTE_ANYWHERE_DIR` | `Pictures\Clips` | Where clips are saved. |
| `PASTE_ANYWHERE_MAX_AGE_DAYS` | `30` | Deletes clips older than this many days. The purge runs after a capture, at most once per hour; an idle bridge purges nothing until the next capture. `0` disables. |
| `PASTE_ANYWHERE_MAX_TOTAL_MB` | `2048` | Deletes the oldest clips once the folder passes this size. Same purge timing as above. `0` disables. |
| `PASTE_ANYWHERE_MAX_EDGE` | `2576` | Downscales the saved file proportionally if either edge exceeds this many pixels. 2576 is the most a high-resolution Claude model reads; use `1568` for smaller files. Image paste (Word, Paint) always gets the full size. `0` disables. |
| `PASTE_ANYWHERE_BATCH_KEY` | `win+shift+d` | The key that collects the last run of clips. Modifiers plus one letter or digit. Empty disables. |
| `PASTE_ANYWHERE_MIRROR` | unset | A folder on another machine as `host:folder`, for example `mybox:Pictures/Clips/`. Each clip is also copied there over `sftp`. Unset disables. |

### Agents on another machine

If you snip on a laptop but your coding agent runs on a remote machine over SSH, the pasted path points at a file the agent cannot see.
Set `PASTE_ANYWHERE_MIRROR` to the same clips folder on the remote machine, then restart the task.
When both machines use the same user name, the pasted path is valid on both.
The copy runs in the background, so a paste is never delayed.
The bridge keeps one `sftp` connection open, so a clip lands on the remote machine about a second later instead of waiting for a new connection each time.
If the network is down, the bridge keeps trying for a day, or until the bridge restarts.
It needs key-based SSH (no password prompt), and an outage is logged to `state\bridge.log`.

## How it works

- A hidden window subscribes to `WM_CLIPBOARDUPDATE` via `AddClipboardFormatListener`.
- A clipboard update triggers only when a bitmap is present and no text, file, RTF, or Office object is.
- The image is saved as a PNG, then the clipboard is re-set with the original `CF_DIB`, a registered `PNG` format, `CF_HDROP`, and `CF_UNICODETEXT` together.
- An image seen recently re-uses its file. Snipping Tool writes the clipboard twice for one snip, so this keeps one file per snip.
- The path text uses forward slashes (`C:/Users/...`). Some terminal apps unescape a paste, so `C:\Users\ryan...` would arrive with a line break where `\r` was. Windows reads both forms.
- A custom marker format is written first, so the bridge never reprocesses its own write.
- A clipboard sequence-number check aborts the re-set if you copied something else while the bridge was saving, so it never clobbers a newer copy.
- Activity is logged to `state\bridge.log` next to the script.

## Test it

```
py smoke_test.py
```

Runs an end-to-end check on the real clipboard against a fresh bridge with a temporary clips folder, then puts your clipboard back.
Stop the installed task first (`Stop-ScheduledTask PasteAnywhere`), because only one bridge can run at a time.

`py -m pytest` runs the tests that do not touch the clipboard.

## Maintenance

- `py status.py` (add `--json` for machine-readable output) - reports whether the bridge is running, last capture time, today's capture count, clips folder size, and last error.
- `powershell -ExecutionPolicy Bypass -File diagnose.ps1` - runs an ordered set of health checks and prints the first failure with its fix, or "all checks pass" plus the status line.
- `powershell -ExecutionPolicy Bypass -File update.ps1` - pulls the latest code, re-checks dependencies, restarts the task, and prints the new commit hash.

## License

MIT
