# @vibecontrols/vibe-plugin-desk-x11

The Linux desktop provider for BotManor Stewards desks. It drives an X11 display (Xvfb on a cloud desk) behind the common desk API of [`@vibecontrols/vibe-plugin-desk`](https://github.com/BurdenOff/vibe-plugin-desk).

Install it next to the desk meta plugin. The meta routes actions here and enforces fencing, idempotency, workspace-folder confinement, timeouts, local consent and the kill switch. This plugin works the screen, the workspace files and the shell.

## Install

**What the machine needs.**

- Linux with an X display (Xvfb, Xorg or XWayland) and a person's desktop session on it, or a Stewards cloud desk. The agent must run as the user who owns the display, with `DISPLAY` (and `XAUTHORITY` where the display needs it) set, or with `desk-x11.display` configured. Pure Wayland is not supported.
- The runtime packages listed under [Requirements](#requirements): Python 3 with python3-xlib for input and screenshots, and AT-SPI with a session D-Bus for snapshots, refs and secret masking. xdotool, xclip and ImageMagick are not needed.
- The VibeControls agent with the desk meta plugin, `@vibecontrols/vibe-plugin-desk`.

**Install both plugins** as the user who owns the display:

```bash
vibe plugin install @vibecontrols/vibe-plugin-desk
vibe plugin install @vibecontrols/vibe-plugin-desk-x11
```

Desk plugins are never trusted by default, so each install asks for confirmation (`--yes` confirms in a non-interactive run). The agent loads a desk plugin only when its `vibe-plugin.sig.json` verifies against a key in the agent's trust root; a changed or unsigned package is refused.

**Turn remote control on.** It stays off after the install. The person at the machine turns it on with `vibe config --set desk.remote-control=on`, and can stop everything at any time with `vibe desk kill`.

**Status.** The package is published and signed, but it is not offered yet: it is not in the agent's plugin catalog, and it is not in the desk meta's `DESK_PROVIDERS`, so neither the agent nor the meta installs it for anyone. Installed by hand as above, it registers as a desk provider and the meta routes actions to it like any other. The Stewards DESKTOP image installs it at build time from the version pinned in `DESK_X11_PLUGIN_VERSION`. Offering it on people's own machines is a separate change that:

1. catalogues the package in the agent as `trusted: false`, not a default, Linux only, pinned to the signed release's `integrity`;
2. adds it to the desk meta's `DESK_PROVIDERS` as opt-in.

## Release and signing

This plugin hands a person's own machine to a Steward, so every release is signed (BOFF-16561, BotManor spec 10 §8 T7).

- Every push to `main` that changes more than documentation runs `.github/workflows/release.yml` (a manual dispatch or a pushed CalVer tag also releases). It stamps the next free CalVer version, runs `boff sanity --force`, builds, signs the package with the `VIBE_PLUGIN_SIGNING_KEY` secret under the key id in the `VIBE_PLUGIN_SIGNING_KEY_ID` variable (`vc-plugins-2026-11`), checks the packed tarball the way the agent does, and publishes it to npm under `latest` through npm trusted publishing (GitHub Actions OIDC, no npm token). The repository is private, so the release carries no npm provenance.
- npm trusts the calling file: the trusted publisher of `@vibecontrols/vibe-plugin-desk-x11` is `BurdenOff/vibe-plugin-desk-x11` with `release.yml`. Renaming the file, or publishing from another workflow, breaks the publish until the registration on npmjs.com is changed.
- Never clear the `VIBE_PLUGIN_SIGNING_KEY_ID` variable to get a release through: an unsigned desk plugin does not load.
- Unpublish and deprecate are not trusted-publishing operations. A maintainer runs them from their own npm session with 2FA (`npm-unpublish.yml` documents the commands). To withdraw a bad release, deprecate it (`npm deprecate @vibecontrols/vibe-plugin-desk-x11@<version> "<reason>"`); a catalog or image pin keeps desks on the release it names.

The one-time bootstrap is done: the signing key is a repository secret, `2026.1202.1` was published by hand with the npm token, and `2026.1202.2` was the first release published through OIDC (BOFF-16563).

**Check a published release.** The VibeControls agent checks the signature itself every time it installs the plugin and refuses a package that does not match. Maintainers can run the same check by hand with the agent's verifier and trust root. The agent's source is not public, so this needs a maintainer's checkout of it next to this repository:

```bash
mkdir -p ../desk-x11-check && cd ../desk-x11-check
npm pack @vibecontrols/vibe-plugin-desk-x11@<version> && tar -xzf *.tgz
bun -e 'import { verifyPluginPackage } from "../vibecontrols-agent/src/core/plugin-signature.ts";
import { PLUGIN_SIGNING_KEYS } from "../vibecontrols-agent/src/config/plugin-trust-root.ts";
console.log(verifyPluginPackage("package", "@vibecontrols/vibe-plugin-desk-x11", PLUGIN_SIGNING_KEYS));'
```

It prints `{ ok: true, keyId: "vc-plugins-2026-11", ... }` for a good release and `ok: false` with a reason, such as `FILE_CHANGED`, otherwise.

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

### App allow list

On a person's own machine the desk meta lets a Steward act only in the apps the person approved. Before each screen action it asks this provider which app is in front, through `activeApp()`. The answer is the WM_CLASS of the focused top-level window: `name` is the class (for example `Mousepad`) and `bundleId` is the instance when it differs (for example `mousepad`). Either one, in lower case, matches an approved app name, the same names `focus_window` and `{ by: "window" }` accept. The window title is never reported. With no window in focus the answer is `null` and the meta refuses the action; when the helper cannot answer, the meta refuses it too.

When the focus sits on a window manager's frame rather than on the app's own window (a reparenting window manager that does not set `_NET_ACTIVE_WINDOW`), the provider uses the one client window inside that frame, the one that carries `WM_STATE`. If the frame holds no client, more than one, or more windows or deeper nesting than the helper will search (64 windows, 3 levels), the answer is `null` and the action is refused.

The app in front is not the whole story: a click goes to the window under the pointer, and a snapshot or screenshot can read every app on screen. So the meta also hands this provider the approved apps as the action's app scope (`enforcesAppScope`, BOFF-18156), and the helper holds the list itself, in the same request that does the work:

- A point, ref or window target must land in an approved app's window: the top-level window on top at that point (a window manager frame stands for the client inside it). Otherwise the action is refused with `LOCAL_CONSENT_OFF` and `app '<name>' is not on the allow list` (`none` when no app's window is there), before the pointer moves. For a window target the helper waits up to half a second for the window manager to raise the window.
- `type` checks the app in front after it clicked the target (waiting up to half a second for the focus to move to the clicked app) and again every 16 keystrokes, and `key` before each combination. If the app in front is not approved, or changes while typing, it stops.
- An untargeted `scroll` is refused when the window under the pointer belongs to another app.
- `key` refuses, before it presses anything, a combination that the window manager or the desktop handles instead of the app in front (BOFF-18641): anything with Super, Hyper or Meta, Ctrl+Alt with another key, Alt+Tab, Alt+Esc, Alt+`, Ctrl+Esc, Ctrl+Shift+Esc, Alt+F1 to Alt+F3, Print and the XF86 launcher and media keys, and any key the X modifier mapping puts in Mod3 or Mod4 (where XKB puts Super and Hyper, and where an option such as `altwin:menu_win`can move another key). One of them could open or switch to an app outside the allow list. The refusal is`LOCAL_CONSENT_OFF`with`key combination '<combo>' is <reason> that the system handles, not the app in front`. The desk meta refuses the same list first and audits it as `desk.key.refused`. Shortcuts that the person binds to other keys cannot be listed; the app in front is checked again before the next action.
- A snapshot keeps only the elements whose centre lies in an approved app's window that is on top there, and whose accessibility-tree process is the process that window names in `_NET_WM_PID`. Elements of other apps, and elements of an approved app that another window covers, are left out, together with their text and refs. An app that does not set `_NET_WM_PID` shows no elements.
- A screenshot shows only approved apps' windows. Every pixel another app's window draws on top, and the desktop behind all windows, is black. Popups (menus, tooltips) count as the app their WM_CLASS names, and a popup without one is blacked out and cannot be clicked.

The check and the click (or wheel) run under one X server grab, and so do the window layout and the image of a screenshot, so no other client can move a window in between. Windows that only take input (InputOnly) count for clicks and scrolls but hide nothing in a screenshot or snapshot. Windows are treated as rectangles: a shaped (non-rectangular) window is judged by its bounding box. A sandboxed app (Flatpak, Snap) reports a process id in `_NET_WM_PID` that differs from the one its accessibility tree shows, so its snapshot elements are left out; point targets and screenshots still work. Cloud desks send no scope, so nothing above applies there.

**Limit: WM_CLASS is not a verified identity.** Every X client sets its own WM_CLASS, and any program connected to the display can claim any name, for example `Mousepad`. The allow list therefore keeps a well-behaved Steward to the apps the person approved, and stops it from acting in an app by mistake. It does not tell apart two programs that claim the same WM_CLASS, and it cannot stop a program that is already running as the person from posing as an approved app. `_NET_WM_PID` does not help, because the client sets that property too. X11 has no isolation between clients of the same user: any of them can read the screen and send input to any window. Approve only apps on a machine whose other programs you trust, and use a cloud desk or a separate user session for anything you would not let every program on the machine see.

### Indicator, kill hotkey and pause on input (BOFF-16567, S-16567)

These run on a second X connection and thread inside the helper, so they work while an action runs.

- **Indicator.** While a Steward is in control, an orange border around the screen and a label at the top, "Steward <name> is in control. Stop: Ctrl+Alt+Shift+K". For a FluidGrids session it reads "FluidGrids workflow <name> is in control". While a live-view stream is watching the screen (`showViewing`, BOFF-19327 / DR12), the border turns purple and the label adds or shows "being viewed" with viewer holder kinds only (never viewer names); stopping live view restores the orange control indicator when a session is still active, or hides the overlay when idle. They are override-redirect windows with an empty input region (SHAPE), so clicks go through them, the window manager never moves or focuses them, and the app allow list, lock check and app lookups never see them. They are raised again every second, and come back if the helper restarts. The name is shown in printable ASCII (the X core font has no more).
- **Kill hotkey.** Ctrl+Alt+Shift+K (also with Caps Lock or Num Lock on) presses the desk meta's kill switch (source `x11-hotkey`) for as long as the agent runs, also while an action is running. Releasing it stays with the person (`vibe desk resume`). If another program already holds the key, the agent log says so and `vibe desk kill` still works.
- **Pause on your input.** While a session is active and the person's `vibe desk pause-on-input` setting is on for its kind (off for Steward sessions by default, on for FluidGrids sessions), the helper selects XInput2 raw events on the root window and reports the person's own mouse and keyboard input to the desk meta, which pauses the session at once (`desk.session` `ended`, reason `preempted`). Input from the XTEST devices ("Virtual core XTEST pointer" and "keyboard") is left out: XTEST is how this desk, a live-view takeover and any other program inject input. Input through a VNC server that is its own X server (TigerVNC `Xvnc`, as on the Ubuntu test desk) or through Xorg's input drivers is the person's. A VNC server that injects through XTEST into another X server (`x11vnc`) looks like a program, so a person working through it does not pause anything. Needs XInput 2.0 or later; without it the meta's subscription fails and the agent log says why.
- **An aborted input action stops at once.** When a `click`, `type`, `key` or `scroll` is aborted (the kill switch, the person taking control, a cancelled request), the plugin stops its helper process right away, so no further keystroke or click of that action reaches the screen; the next action starts a fresh helper. While the indicator is up or the person's input is watched, a helper that exits is started again at once (at most every 5 seconds), so the indicator, the kill hotkey and the input watch come back without waiting for an action.

### Desk contract v3

Since P2-05x the provider implements its part of desk contract v3 (fluidgrids-specs `product/specs/rpa/contracts/desk-contract-v3.md`, `@vibecontrols/plugin-sdk` 2026.1203.4 or later). These actions reach it only through a desk meta whose guard speaks v3; a version 2 caller sees none of them.

| Action / member      | What it does                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| -------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `capabilities()`     | The actions in this README, the target kinds `ref`, `point` and `window`, and no selector platform. The SDK guard refuses `selector`, `image` and `text` targets, and actions such as `find`, `invoke` or `set_value`, with `UNSUPPORTED_ON_DESK` before the provider is called.                                                                                                                                                                                         |
| `list_windows`       | The top-level windows from the EWMH client list (`_NET_CLIENT_LIST`; without a window manager, the mapped windows that have a WM_CLASS), at most 200, optionally only those of one WM_CLASS (`app`). Each has `app` (class), `title`, `pid` and `processName` when the app sets `_NET_WM_PID`, `bounds` including the window manager frame, `state` and `focused`.                                                                                                       |
| `open_app`           | Starts a **registered desktop entry** only (below) and returns its windows.                                                                                                                                                                                                                                                                                                                                                                                              |
| `close_app`          | Closes every window of `app` (and part of `title`) politely: `_NET_CLOSE_WINDOW` through the window manager, else `WM_DELETE_WINDOW` to the client. There is no forced kill; a window that accepts neither is `UNSUPPORTED_ON_DESK`.                                                                                                                                                                                                                                     |
| `window_state`       | `normal`, `minimized` or `maximized` through the window manager (`WM_CHANGE_STATE`, `_NET_WM_STATE`); waits up to a second for it to apply, then returns the window. On a desk without a window manager (a bare Xvfb) the desk maximizes, restores and hides the window itself. Focus is still the job of `focus_window`.                                                                                                                                                |
| `get`                | Reads `name`, `text`, `value`, `state`, `bounds` or `attributes` of an element (a snapshot ref) or of a window (a window target, a window ref, or the window at a point). The value of a secret field is always `null`. Read text is untrusted.                                                                                                                                                                                                                          |
| `highlight`          | Draws a click-through orange-red outline around the target for `durationMs` (1 to 3,000, default 1,000) and returns the match. It never acts, and the outline is invisible to the app allow list.                                                                                                                                                                                                                                                                        |
| `snapshot` + options | With `scope` (`{ app?, title? }` or `{ target }`), `depth`, `attributes` or `maxNodes`, the answer is the `desk-tree-v1` tree: every showing element with a position, its `depth` below the window and its `parentRef`, values only for non-secret text fields, and with `attributes` the named AT-SPI attributes of each element. A scope that names no window (or none of an approved app) is `TARGET_NOT_FOUND`. Without options the version 2 snapshot is unchanged. |
| `sessions()`         | One session: `sessionKey: "default"`, `kind: "x11"`, the display, user, screen size, scale (`Xft.dpi` / 96), `locked`, and `missingPermissions: ["accessibility"]` without AT-SPI. The desk meta adds `busy`.                                                                                                                                                                                                                                                            |

A window is also a ref: `w<window id>`, as `highlight` returns it in its window match (for a window target, a window ref or a point). It works as a target once such a result has handed it out, until the window closes (the desk remembers the last 1,024 window refs it handed out). Any other `w<id>` is refused `TARGET_NOT_FOUND` "ref w<id> is unknown; take a snapshot first", exactly as before desk contract v3, so a version 2 caller, which never receives a window ref, sees no change.

**`open_app`.** `app` is a desktop file id (`org.gnome.TextEditor`, `.desktop` optional; an entry in a sub-folder such as `kde/konsole.desktop` is `kde-konsole`), the entry's `StartupWMClass`, or the last part of a reverse-DNS id (`TextEditor`), compared without case. Entries are looked up in the XDG folders (`$XDG_DATA_HOME/applications`, each `$XDG_DATA_DIRS/applications`, Flatpak and Snap exports, whose entries are symlinks), the first folder winning. An entry that is hidden, `NoDisplay`, runs in a terminal, has a missing `TryExec` program, or an `Exec` line that breaks the specification's quoting rules is not an app here. A name that more than one entry answers to is refused with `TARGET_NOT_FOUND` and `detail.matches`. The `Exec` line becomes an argument vector and runs without a shell, detached, with the desk environment. `args` (at most 16 of 1,024 characters) go only where the entry takes files or URLs (`%f`, `%F`, `%u`, `%U`); an argument may not start with `-` or `+`, and an entry that starts a shell, an interpreter, a terminal or a launcher wrapper (`nice`, `setsid`, `firejail` and the like; a leading `env NAME=value` is looked past, as Snap entries use it) takes none. With an app scope, the name asked for must itself be on the allow list, checked before any lookup, so the answer never tells which other apps are installed. With an app scope, entries are also looked up only outside the person's home folder and `XDG_DATA_HOME` (not `~/.local/share/applications` or the per-user Flatpak exports, also through symlinks), the program is resolved on `PATH` to its real path and started by that path, and an entry that starts a shell, an interpreter, a terminal or a launcher wrapper (also through a symlink), or a program inside the home folder, is refused with `LOCAL_CONSENT_OFF`: an approved app that can save files could otherwise write a desktop entry that runs any command, and running commands needs the person's separate shell approval in the desk meta. The action waits for a **new** window of the app (matched by process id or WM_CLASS), or for an existing one whose title changed, so an app that is already running does not answer with its old window at once. With `waitForTitle` it waits for a window of the app whose title contains that text, until the action's timeout (`TIMEOUT`). Without it, after 10 seconds it answers the app's current windows (possibly `windows: []`), so give it a `timeoutMs` above that. A launched process that exits with a non-zero code before a window shows is `TARGET_NOT_FOUND`.

**Locked screen.** While the screen is locked, every v3 action answers `DESK_UNAVAILABLE` with `detail.reason: "locked"`, and `sessions()` reports `locked: true`. The screen counts as locked when xscreensaver says `LOCK` in `_SCREENSAVER_STATUS`, or when the top-most window covering the whole screen belongs to a known locker (xscreensaver, light-locker, xfce4-screensaver, i3lock, xsecurelock and others). A blanked screen without a locker is not locked. The version 2 actions keep their behaviour, so a Steward session is unchanged.

**Errors.** A target that resolves to nothing answers `TARGET_NOT_FOUND` with `detail.matches: 0`. The guard removes `detail` and maps the v3 codes for a version 2 caller.

### Clipboard

Copy and paste go through `key` (`Control+c`, `Control+v`), as they would for a person. In-process callers can also use `backend.readClipboard()` and `backend.writeClipboard(text)` (up to 64 KB); the desk keeps serving text it put on the clipboard until something else copies.

### Secret masking

The helper finds secret fields through AT-SPI and masks them before the image leaves the desk (Stewards tech spec §5.8). A secret field is a password field, or a text field, entry, combo box or spin button whose accessible name sounds secret (password, token, API key, one-time code, card number, CVV, PIN and similar); browsers expose a numeric input as a spin button. In a snapshot their value reads `(hidden)`. Without AT-SPI there are no snapshots or refs, and a screenshot is returned with the warning text `secret fields were not masked: ...`, so the gateway runs its own PII pass. The same warning comes back when the accessibility tree is too large to walk in full (more than 100,000 nodes): the fields that were found are still masked, but the frame is flagged because some may have been missed.

## How it works

Starting `import` and `xdotool` for every action costs 194 to 372 ms (spike 1, BOFF-16204). This plugin keeps ONE helper process per desk, `helper/desk_x11_helper.py`, which holds one X connection, the keyboard map and the AT-SPI registry open between actions. A click costs about a millisecond.

- The helper speaks one JSON object per line over stdin and stdout, and accepts only its fixed set of screen operations. It never starts a process or touches a file.
- Input goes through the XTEST extension. Characters that are not on the keyboard are mapped onto a spare keycode for the keystroke and unmapped afterwards.
- A helper that dies, or that stops answering after an action timed out, is replaced on the next action.
- The helper and `shell` commands get only an allow-listed environment (`PATH`, `HOME`, locale, `XAUTHORITY`, the session and accessibility bus addresses) plus `DISPLAY`. Agent secrets never reach them.
- File actions open the confined path with `O_NOFOLLOW`, so a symlink swapped in after the guard checked the path is refused, and with `O_NONBLOCK`, so a FIFO or other special file cannot block the open. Anything that is not a regular file is refused.

## Requirements

- Linux with an X display: Xvfb, Xorg or XWayland. Pure Wayland is not supported.
- Python 3 with python3-xlib, and the XTEST extension on the X server. Pause on input needs XInput 2.0 (every current X server has it); the indicator uses SHAPE when the server has it.
- For snapshots, refs and secret masking: python3-gi, gir1.2-atspi-2.0, at-spi2-core and a session D-Bus.

On Ubuntu or Debian:

```bash
sudo apt-get install xvfb dbus at-spi2-core python3-xlib python3-gi gir1.2-atspi-2.0
```

The Stewards DESKTOP image (`tool-sandbox-images` `profiles/desktop`, Debian 13) carries these packages and brings up the session D-Bus and the accessibility bus for the desk user at start (tool-sandbox-images#50). This plugin does not use xdotool or ImageMagick; the image keeps them for its own start checks. Snapshots report AT-SPI 2.56's `button` role as `push button`, the name older releases use, so roles do not change with the distribution.

The plugin refuses to start when there is no display: `DISPLAY` unset, a display that does not answer, or python3-xlib missing. The error says what is wrong, and no provider is registered.

## Configuration

Set with `vibe config --set <key>=<value>`, for example `vibe config --set desk-x11.display=:99`:

| Key                | Default                                    | Meaning                       |
| ------------------ | ------------------------------------------ | ----------------------------- |
| `desk-x11.display` | `$DISPLAY`                                 | X display name, such as `:99` |
| `desk-x11.python`  | `/usr/bin/python3`, else `python3` on PATH | Interpreter for the helper    |

## Development

```bash
bun install
bun run sanity            # format, lint, type check, build, unit tests
bun run test:x11          # the common desk API against a fresh Xvfb
bun run test:x11 --docker # the same in an Ubuntu 24.04 container (mounts the host's bun binary; pass the real binary, not a shim)
```

`bun run test:x11` starts Xvfb on a free display and a private session D-Bus, runs the helper's Python unit tests, then drives a GTK test window through the desk guard: snapshot refs, clicks, typing, keys, scrolling, the clipboard, masking, files, shell and the refusal to start without a display. It then runs the desk meta's own-machine safety layer (`vibe-plugin-desk`, a dev dependency) on top of the real backend with two plain X windows, and checks that an action runs in the approved app, is refused in another app, and is refused when no app is in front. Last, `controls.x11.test.ts` starts its own TigerVNC `Xvnc` and drives it with a minimal RFB client, as a person reaches the Ubuntu test desk: the indicator's pixels, input over VNC reported within 500 ms while the desk's own XTEST clicks and typing are not, and the kill hotkey (skipped without `Xvnc`, package `tigervnc-standalone-server`). Without `DESK_X11_TEST_DISPLAY`, as in `bun run sanity`, those tests are skipped. CI runs them in the `X11 desk tests (Xvfb)` job.

## License

MIT
