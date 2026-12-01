# @vibecontrols/vibe-plugin-desk-x11

The Linux desktop provider for BotManor Stewards desks. It drives an X11 display (Xvfb on a cloud desk) behind the common desk API of [`@vibecontrols/vibe-plugin-desk`](https://github.com/Algoshred/vibe-plugin-desk).

Install it next to the desk meta plugin. The meta routes actions here and enforces fencing, idempotency, workspace-folder confinement, timeouts, local consent and the kill switch. This plugin works the screen, the workspace files and the shell.

## Actions

| Action         | What it does                                                                                                                            |
| -------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| `screenshot`   | PNG of the whole screen. Password fields, and text fields labelled as secrets, are blacked out.                                         |
| `snapshot`     | The visible elements of every window from the accessibility tree (AT-SPI), each with a ref (`e1`, `e2`, ...), plus the readable text.   |
| `click`        | Clicks a ref, a point or a window. Takes `button` and a double-click `count`.                                                           |
| `type`         | Types text, after clicking a target if one is given. Any Unicode character can be typed.                                                |
| `key`          | Presses keys or combinations in Playwright syntax, for example `Enter`, `Control+a` or `Control+Shift+t`.                               |
| `scroll`       | Scrolls by `dx`/`dy` pixels (100 pixels per wheel step), over a target if one is given.                                                 |
| `focus_window` | Raises and focuses a top-level window by WM_CLASS (`app`) and, optionally, part of its title.                                           |
| `read_file`    | Reads a file in the workspace folder as UTF-8, up to `maxBytes`.                                                                        |
| `write_file`   | Creates or replaces a file in the workspace folder (mode 0600).                                                                         |
| `shell`        | Runs a command with `/bin/sh` in the workspace folder. The result text starts with `exit <code>`. A command past its timeout is killed. |

`navigate` and `secret_fill` are browser actions. The meta refuses them for this provider.

### Targets

Refs from the last `snapshot` are the default target. Pixel points are the fallback: they break when a window moves or its layout shifts. A ref is checked again before each use; one that is no longer on screen returns `TARGET_NOT_FOUND`, so take a new snapshot. `{ by: "window", app, title? }` aims at the middle of a top-level window after focusing it.

### Clipboard

Copy and paste go through `key` (`Control+c`, `Control+v`), as they would for a person. In-process callers can also use `backend.readClipboard()` and `backend.writeClipboard(text)` (up to 64 KB); the desk keeps serving text it put on the clipboard until something else copies.

### Secret masking

The helper finds secret fields through AT-SPI and masks them before the image leaves the desk (Stewards tech spec §5.8). In a snapshot their value reads `(hidden)`. Without AT-SPI there are no snapshots or refs, and a screenshot is returned with the warning text `secret fields were not masked: ...`, so the gateway runs its own PII pass. The same warning comes back when the accessibility tree is too large to walk in full (more than 100,000 nodes): the fields that were found are still masked, but the frame is flagged because some may have been missed.

## How it works

Starting `import` and `xdotool` for every action costs 194 to 372 ms (spike 1, BOFF-16204). This plugin keeps ONE helper process per desk, `helper/desk_x11_helper.py`, which holds one X connection, the keyboard map and the AT-SPI registry open between actions. A click costs about a millisecond.

- The helper speaks one JSON object per line over stdin and stdout, and accepts only its fixed set of screen operations. It never starts a process or touches a file.
- Input goes through the XTEST extension. Characters that are not on the keyboard are mapped onto a spare keycode for the keystroke and unmapped afterwards.
- A helper that dies, or that stops answering after an action timed out, is replaced on the next action.
- The helper and `shell` commands get only an allow-listed environment (`PATH`, `HOME`, locale, `XAUTHORITY`, the session and accessibility bus addresses) plus `DISPLAY`. Agent secrets never reach them.
- File actions open the confined path with `O_NOFOLLOW`, so a symlink swapped in after the guard checked the path is refused, and with `O_NONBLOCK`, so a FIFO or other special file cannot block the open. Anything that is not a regular file is refused.

## Requirements

- Linux with an X display: Xvfb, Xorg or XWayland. Pure Wayland is not supported.
- Python 3 with python3-xlib, and the XTEST extension on the X server.
- For snapshots, refs and secret masking: python3-gi, gir1.2-atspi-2.0, at-spi2-core and a session D-Bus.

On Ubuntu or Debian:

```bash
sudo apt-get install xvfb dbus at-spi2-core python3-xlib python3-gi gir1.2-atspi-2.0
```

The Stewards DESKTOP image (`tool-sandbox-images` `profiles/desktop`, Debian 13) needs `python3 python3-xlib python3-gi gir1.2-atspi-2.0 at-spi2-core` added to its package list for this plugin; xdotool and ImageMagick are not used. Snapshots report AT-SPI 2.56's `button` role as `push button`, the name older releases use, so roles do not change with the distribution.

The plugin refuses to start when there is no display: `DISPLAY` unset, a display that does not answer, or python3-xlib missing. The error says what is wrong, and no provider is registered.

## Configuration

Set with `vibe config set <key> <value>`:

| Key                | Default                                    | Meaning                       |
| ------------------ | ------------------------------------------ | ----------------------------- |
| `desk-x11.display` | `$DISPLAY`                                 | X display name, such as `:99` |
| `desk-x11.python`  | `/usr/bin/python3`, else `python3` on PATH | Interpreter for the helper    |

## Development

```bash
bun install
bun run sanity            # format, lint, type check, build, unit tests
bun run test:x11          # the common desk API against a fresh Xvfb
bun run test:x11 --docker # the same in an Ubuntu 24.04 container
```

`bun run test:x11` starts Xvfb on a free display and a private session D-Bus, runs the helper's Python unit tests, then drives a GTK test window through the desk guard: snapshot refs, clicks, typing, keys, scrolling, the clipboard, masking, files, shell and the refusal to start without a display. Without `DESK_X11_TEST_DISPLAY`, as in `bun run sanity`, those tests are skipped. CI runs them in the `X11 desk tests (Xvfb)` job.

## License

MIT
