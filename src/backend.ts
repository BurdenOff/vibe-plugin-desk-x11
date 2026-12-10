/**
 * The X11 desk backend (BOFF-16563): a Linux desktop on an X display
 * (Xvfb on a cloud desk), behind the common desk contract
 * (`@vibecontrols/plugin-sdk/desk`).
 *
 * The `vibe-plugin-desk` meta wraps this backend in the SDK desk guard, so
 * fencing, idempotency, workspace-folder confinement, timeouts, `UNTRUSTED`
 * provenance, local consent and the kill switch are not handled here.
 *
 * Screen actions go to ONE long-lived helper process holding one X
 * connection (`helper.ts`). File and shell actions run here, on the paths
 * the guard confined.
 *
 * - `snapshot` lists what is on screen from the AT-SPI accessibility tree,
 *   each element with a ref (`e1`, `e2`, ...). Refs are the default target;
 *   points are the fallback, and `{ by: "window" }` picks a top-level window
 *   by WM_CLASS and title. A ref lives in the helper until the next snapshot,
 *   and is checked again (still showing, still on screen) before each use.
 * - `screenshot` boxes out password fields and fields labelled as secrets,
 *   found through AT-SPI, before the image leaves the helper (spec §5.8).
 *   When AT-SPI is unavailable the image is returned with a warning in
 *   `text`, so the gateway runs its own PII pass.
 * - The clipboard is not an action of the shared vocabulary. Copy and paste
 *   work through `key` (`Control+c`, `Control+v`), and `readClipboard` /
 *   `writeClipboard` give in-process callers direct access.
 *
 * - `activeApp` reports the app in front by WM_CLASS, so the desk meta can
 *   enforce a Steward's app allow list on a person's own machine
 *   (BOFF-16567). Without it the meta refuses every screen action.
 * - `enforcesAppScope` (BOFF-18156): on a person's own machine the meta
 *   passes the approved apps as `context.appScope`, and the helper holds
 *   them itself: a point, ref or window target must land in an approved
 *   app's top window, the app in front is checked again after the click
 *   and before every few keystrokes, an untargeted scroll must be over an
 *   approved app, a snapshot keeps only elements of approved apps that are
 *   not covered by another app, and a screenshot blacks out every other
 *   window and the desktop. Without a scope (a cloud desk) nothing changes.
 * - `showIndicator` (BOFF-16567, S-16567) draws the "Steward in control"
 *   indicator: an orange, click-through border around the screen and a
 *   label at the top naming the Steward and the kill hotkey. The helper
 *   holds the kill hotkey Ctrl+Alt+Shift+K for as long as it runs; a press
 *   arrives as a helper event (`onEvent`) and the plugin presses the meta's
 *   kill switch.
 * - `onUserInput` (S-16567) reports the person's own mouse and keyboard
 *   input (XInput2 raw events, leaving out the XTEST devices that every
 *   injected event comes from), so the meta can pause a session when the
 *   person takes control.
 *
 * Desk contract v3 (P2-05x; fluidgrids-specs
 * `product/specs/rpa/contracts/desk-contract-v3.md`):
 *
 * - `capabilities()` reports the actions below, the `ref`, `point` and
 *   `window` target kinds and no selector platform, so the SDK guard refuses
 *   selector, image and text targets with `UNSUPPORTED_ON_DESK` before this
 *   backend is called.
 * - `list_windows`, `close_app` (`_NET_CLOSE_WINDOW`, never a forced kill)
 *   and `window_state` work on the EWMH client list; `get` reads an
 *   element's or a window's name, text, value, state, bounds or attributes,
 *   never a secret field's value; `highlight` outlines a target on the screen
 *   and never acts; `snapshot` with options answers the `desk-tree-v1`
 *   format. A window is also a ref, `w<window id>`, once a `highlight`
 *   window match handed it out; any other `w<id>` stays unknown, as it
 *   always was for a version 2 caller.
 * - `open_app` starts only a registered desktop entry (`apps.ts`), never a
 *   path or a command line, and with an app scope only an approved app.
 * - `sessions()` reports the one X session: display, size, scale and whether
 *   the screen is locked. While it is locked the v3 actions are refused with
 *   `DESK_UNAVAILABLE`; the version 2 actions keep their behaviour.
 *
 * There is one screen, so every desk id served by one backend shares it.
 */
import { readFile } from "node:fs/promises";

import {
  DESK_V3_LIMITS,
  parseDeskMatchWindow,
  parseDeskPickPointResult,
  parseDeskRecordingState,
  parseDeskWindowBinding,
  type ConfinedPaths,
  type DeskActContext,
  type DeskAction,
  type DeskActionType,
  type DeskBackend,
  type DeskBackendResult,
  type DeskBounds,
  type DeskErrorCode,
  type DeskGetValue,
  type DeskIndicatorMode,
  type DeskMatch,
  type DeskPickPointOptions,
  type DeskPickPointResult,
  type DeskProviderCapabilities,
  type DeskProviderRecordInput,
  type DeskRecordingState,
  type DeskSession,
  type DeskTarget,
  type DeskTargetKind,
  type DeskTreeNode,
  type DeskTreeSnapshot,
  type DeskWindow,
  type DeskWindowBinding,
  type DeskWindowState,
} from "@vibecontrols/plugin-sdk/desk";

import {
  AppRefusal,
  applicationDirs,
  buildArgv,
  scopedApplicationDirs,
  scopedLaunch,
  type DesktopEntry,
  entryNames,
  findApp,
  launch,
} from "./apps.js";
import { deskEnv } from "./display.js";
import { readConfinedFile, runShell, writeConfinedFile } from "./files.js";
import {
  helperScriptPath,
  HelperError,
  type HelperInfo,
  type HelperOptions,
  type HelperEvent,
  type HelperReply,
  X11Helper,
  X11UnavailableError,
} from "./helper.js";

export const X11_ACTIONS = [
  "screenshot",
  "snapshot",
  "click",
  "type",
  "key",
  "scroll",
  "focus_window",
  "shell",
  "read_file",
  "write_file",
  // Desk contract v3 (P2-05x, BOFF-19528), in DESK_ACTION_TYPES order.
  "find",
  "get",
  "list_windows",
  "open_app",
  "close_app",
  "window_state",
  "highlight",
] as const satisfies readonly DeskActionType[];

/** The target kinds this desk resolves. Selector, image and text are not among them. */
export const X11_TARGET_KINDS = [
  "ref",
  "point",
  "window",
] as const satisfies readonly DeskTargetKind[];

/** Mirrors the limits in helper/desk_x11_helper.py. */
export const X11_LIMITS = {
  maxElements: 500,
  maxText: 20_000,
  /** Clipboard text, in UTF-8 bytes. */
  maxClipboardBytes: 64 * 1024,
  /** Pixels per wheel step for `scroll`. */
  scrollStepPixels: 100,
  /** `list_windows` (contract v3 section 5). */
  maxWindows: 200,
  /** `highlight` duration, ms. */
  maxHighlightMs: 3_000,
  /** How often `open_app` looks for the app's window. */
  openPollMs: 200,
  /** How long `open_app` waits for a window when `waitForTitle` is absent. */
  openWaitMs: 10_000,
} as const;

/**
 * The app in front, in the shape the desk meta's `DeskSafetyHooks.activeApp`
 * expects: `name` is the WM_CLASS class (for example "Mousepad"), `bundleId`
 * the WM_CLASS instance when it differs (for example "mousepad").
 */
export interface X11AppInfo {
  name: string;
  bundleId?: string;
}

/** Starts the helper. Tests replace it. */
export type HelperStarter = (options: HelperOptions) => Promise<X11Helper>;

export interface X11DeskOptions {
  /** X display name, e.g. ":99". */
  display: string;
  /** Python interpreter for the helper (default: /usr/bin/python3, else python3 on PATH). */
  python?: string;
  /** Replaces the helper command entirely. Tests only. */
  helperCommand?: readonly string[];
  /** Environment the helper and shell commands start from (default: process.env, filtered). */
  env?: NodeJS.ProcessEnv;
  start?: HelperStarter;
  startTimeoutMs?: number;
  abortGraceMs?: number;
  /** XDG application folders for `open_app` (default: the XDG ones). Tests only. */
  applicationDirs?: readonly string[];
  /** The kill hotkey and notices from the helper (S-16567). */
  onEvent?: (
    event: Exclude<HelperEvent, { event: "input" | "record" }>,
  ) => void;
  /** Least time between two helper restarts (default 5 s). Tests only. */
  restartEveryMs?: number;
}

/** What the desk meta asks the indicator to show; null hides it. */
export interface X11IndicatorState {
  stewardId: string;
  stewardName: string;
  since: string;
  /**
   * Set for a FluidGrids session (BOFF-18662): `stewardName` is then the
   * whole label, "FluidGrids workflow Invoices".
   */
  holderKind?: "workflow";
  /** Optional indicator mode (BOFF-19528); defaults to `"control"` when omitted. */
  mode?: DeskIndicatorMode;
}

/** What the desk meta asks the recording indicator to show; null hides it (BOFF-19528). */
export type X11RecordingState = DeskRecordingState;

/** Holder kind of a live-view viewer (S-16552a, BOFF-19327). */
export type X11ViewerKind = "workflow" | "steward" | "person";

/**
 * Who is watching this screen over the live-view bridge stream (BOFF-19327,
 * DR12); null hides the "being viewed" state. Holder kinds only: never who
 * the viewer is by name.
 */
export interface X11ViewingState {
  since: string;
  viewers: readonly X11ViewerKind[];
}

const VIEWER_KINDS: ReadonlySet<X11ViewerKind> = new Set([
  "workflow",
  "steward",
  "person",
]);

function sanitizeViewing(state: X11ViewingState): {
  since: string;
  viewers: X11ViewerKind[];
} {
  const viewers: X11ViewerKind[] = [];
  const seen = new Set<X11ViewerKind>();
  if (Array.isArray(state.viewers)) {
    for (const kind of state.viewers) {
      if (VIEWER_KINDS.has(kind) && !seen.has(kind)) {
        seen.add(kind);
        viewers.push(kind);
      }
    }
  }
  return {
    since: typeof state.since === "string" ? state.since : "",
    viewers,
  };
}

/** The person's own input, as the desk meta's `onUserInput` hook reports it. */
export interface X11UserInput {
  kind: "pointer" | "keyboard";
}

const fail = (
  code: DeskErrorCode,
  message: string,
  detail?: Record<string, unknown>,
): DeskBackendResult => ({
  ok: false,
  error: { code, message, ...(detail ? { detail } : {}) },
});

/** Most approved apps a scope may hold (the meta accepts 64). */
const MAX_SCOPE_APPS = 64;
/** Longest app name in a scope (the desk meta accepts 256). */
const MAX_SCOPE_APP = 256;

/** The app scope as the helper takes it: `{ apps: [...] }`, lower-cased. */
type HelperScope = { apps: string[] };

/**
 * Read `context.appScope` (the desk meta's `DeskAppScope`). Undefined when
 * there is none, null when it is malformed: a malformed scope must refuse
 * the action, never run it unscoped.
 */
export function readAppScope(context: object): HelperScope | undefined | null {
  // The SDK's act() context does not declare `appScope` (the desk meta adds
  // it), so it is read as unknown and checked field by field below.
  const scope = (context as { appScope?: unknown }).appScope;
  if (scope === undefined) return undefined;
  if (typeof scope !== "object" || scope === null) return null;
  // Narrowed to a non-null object above; `apps` is still checked as unknown.
  const apps = (scope as { apps?: unknown }).apps;
  if (!Array.isArray(apps) || apps.length > MAX_SCOPE_APPS) return null;
  const names: string[] = [];
  for (const app of apps) {
    if (typeof app !== "string" || app.length > MAX_SCOPE_APP) return null;
    const name = app.trim().toLowerCase();
    if (name) names.push(name);
  }
  return { apps: names };
}

/**
 * The helper's form of a target. Selector, image and text targets never get
 * here (the guard refuses them from `capabilities()`); if one does, the
 * helper answers UNSUPPORTED_ON_DESK.
 */
function targetArg(target: DeskTarget): Record<string, unknown> {
  switch (target.by) {
    case "ref":
      return { by: "ref", ref: target.ref };
    case "point":
      return { by: "point", x: target.x, y: target.y };
    case "window":
      return target.title === undefined
        ? { by: "window", app: target.app }
        : { by: "window", app: target.app, title: target.title };
    default:
      return { by: target.by };
  }
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);

const isInt = (value: unknown): value is number =>
  typeof value === "number" && Number.isInteger(value);

/** `{x, y, w, h}` from the helper, or null when it is not one. */
export function readBounds(value: unknown): DeskBounds | null {
  if (!isRecord(value)) return null;
  const { x, y, w, h } = value;
  return isInt(x) && isInt(y) && isInt(w) && isInt(h) ? { x, y, w, h } : null;
}

const WINDOW_STATES: readonly DeskWindowState[] = [
  "normal",
  "minimized",
  "maximized",
];

/** One window from the helper as a DeskWindow, or null when malformed. */
export function readWindow(value: unknown): DeskWindow | null {
  if (!isRecord(value)) return null;
  const bounds = readBounds(value["bounds"]);
  const { app, title, state, focused, pid } = value;
  if (
    typeof app !== "string" ||
    typeof title !== "string" ||
    bounds === null ||
    typeof state !== "string" ||
    !WINDOW_STATES.some((s) => s === state)
  ) {
    return null;
  }
  return {
    app,
    title,
    bounds,
    // Checked against WINDOW_STATES just above.
    state: state as DeskWindowState,
    focused: focused === true,
    ...(isInt(pid) && pid > 0 ? { pid } : {}),
  };
}

/** One element (or window) match from the helper, or null when malformed. */
export function readMatch(value: unknown): DeskMatch | null {
  if (!isRecord(value)) return null;
  const bounds = readBounds(value["bounds"]);
  const { ref, role, name, className, value: text, enabled, visible } = value;
  if (typeof ref !== "string" || typeof role !== "string" || bounds === null)
    return null;
  const rawWindow = value["window"];
  const parsedWindow =
    rawWindow !== undefined ? parseDeskMatchWindow(rawWindow) : undefined;
  const window =
    parsedWindow?.ok && Object.keys(parsedWindow.value).length > 0
      ? parsedWindow.value
      : undefined;
  return {
    ref,
    role,
    ...(typeof name === "string" ? { name } : {}),
    ...(typeof className === "string" ? { className } : {}),
    ...(typeof text === "string" ? { value: text } : {}),
    enabled: enabled === true,
    visible: visible === true,
    bounds,
    ...(window ? { window } : {}),
  };
}

/** A `get` value from the helper, or undefined when it is not a DeskGetValue. */
export function readGetValue(value: unknown): DeskGetValue | undefined {
  if (value === null || typeof value === "string" || typeof value === "boolean")
    return value;
  if (typeof value === "number")
    return Number.isFinite(value) ? value : undefined;
  const bounds = readBounds(value);
  if (bounds) return bounds;
  if (!isRecord(value)) return undefined;
  const out: Record<string, string> = {};
  for (const [k, v] of Object.entries(value)) {
    if (typeof v === "string") out[k] = v;
  }
  return out;
}

/** The process name of `pid` (`/proc/<pid>/comm`), or undefined. */
export async function processName(pid: number): Promise<string | undefined> {
  try {
    const name = (await readFile(`/proc/${pid}/comm`, "utf8")).trim();
    return name ? name.slice(0, 64) : undefined;
  } catch {
    return undefined;
  }
}

/** Does a window belong to the app `entry` started (by pid or by WM_CLASS)? */
function windowOfEntry(
  window: DeskWindow & { instance?: string },
  entry: DesktopEntry,
  pid: number | undefined,
): boolean {
  if (pid !== undefined && window.pid === pid) return true;
  const names = entryNames(entry);
  const program = entry.exec[0]?.split("/").pop()?.toLowerCase();
  const own = [
    window.app.toLowerCase(),
    ...(window.instance ? [window.instance.toLowerCase()] : []),
  ];
  return own.some((n) => names.includes(n) || n === program);
}

/** Wait `ms`, or less when `signal` aborts. */
const sleep = (ms: number, signal: AbortSignal): Promise<void> =>
  new Promise<void>((resolve) => {
    if (signal.aborted) {
      resolve();
      return;
    }
    const done = (): void => {
      clearTimeout(timer);
      signal.removeEventListener("abort", done);
      resolve();
    };
    const timer = setTimeout(done, ms);
    signal.addEventListener("abort", done, { once: true });
  });

/**
 * The start of the `screenshot` warning when secret fields could not all be
 * masked (AT-SPI is unavailable, or the accessibility tree was too large to
 * walk in full). The helper's reason follows it.
 */
export const UNMASKED_WARNING = "secret fields were not masked";

/** Longest helper reason carried in the unmasked warning. */
const MAX_UNMASKED_REASON = 200;

function unmaskedWarning(reason: string): string {
  const text = reason.trim().slice(0, MAX_UNMASKED_REASON);
  return `${UNMASKED_WARNING}: ${text || "the accessibility tree (AT-SPI) is unavailable"}`;
}

/** Least time between two restarts of a helper that exited on its own (S-16567). */
const RESTART_EVERY_MS = 5_000;

export class X11DeskBackend implements DeskBackend {
  readonly kind = "x11";
  readonly actions: readonly DeskActionType[] = X11_ACTIONS;
  /** XDG application folders `open_app` looks in. Tests replace them. */
  readonly applicationDirs: readonly string[];
  /** Honours the desk meta's `context.appScope` (BOFF-18156). */
  readonly enforcesAppScope = true;

  private helper: X11Helper | null = null;
  private starting: Promise<X11Helper> | null = null;
  private closed = false;
  private readonly env: Record<string, string>;
  // HOME, XDG_DATA_HOME and PATH, for the app scope's launch checks.
  private readonly launchEnv: Record<string, string | undefined>;
  private helperStarts = 0;
  /** When a helper was last restarted by {@link onHelperExit}. */
  private lastRestart = 0;
  /** The pending restart, while one waits out the rate limit (BOFF-18393). */
  private restartTimer: ReturnType<typeof setTimeout> | null = null;
  /** The indicator the meta last asked for; a restarted helper shows it again. */
  private indicator: X11IndicatorState | null = null;
  /** The live-view state the meta last asked for; a restarted helper shows it again. */
  private viewing: X11ViewingState | null = null;
  /** The recording indicator the meta last asked for; independent of indicator and viewing (BOFF-19528). */
  private recording: DeskRecordingState | null = null;
  /** The desk meta's `onUserInput` listeners (S-16567). */
  private readonly inputListeners = new Set<(input: X11UserInput) => void>();
  /** The desk meta's `onRecordInput` listeners keyed by unique subscription token (BOFF-19528, L3). */
  private readonly recordListeners = new Map<
    number,
    (event: DeskProviderRecordInput) => void
  >();
  /** Monotonic token for each `onRecordInput` subscription (L3). */
  private nextRecordListenerId = 0;
  /** Serializes record_start / record_stop transitions to the helper. */
  private recordSync: Promise<void> = Promise.resolve();
  /** Monotonic recording session generation for stale-frame rejection (M4). */
  private recordGen = 0;
  /** Currently active recording generation, or null when not recording. */
  private activeRecordGen: number | null = null;
  /** Exact last-confirmed recording banner payloads per helper (separately for indicator and recording). */
  private readonly confirmedBanners = new WeakMap<
    X11Helper,
    {
      indicator: string | null;
      recording: string | null;
      indicatorMayShowRecording: boolean;
    }
  >();
  /** Monotonic call sequence for `showIndicator` (supersession and scoped error cleanup). */
  private indicatorSeq = 0;
  /** Monotonic call sequence for `showRecording` (supersession and scoped error cleanup). */
  private recordingSeq = 0;
  /** True while a native `pickPoint` pointer grab (or its cleanup) is in flight. */
  private picking = false;
  /** Monotonic pick request id for scoped cancellation (M7). */
  private nextPickId = 0;
  /** Cancels an active `pickPoint` immediately on disposal. */
  private activePickAbort: (() => void) | null = null;

  constructor(private readonly options: X11DeskOptions) {
    this.env = deskEnv(options.display, options.env ?? process.env);
    const sourceEnv = options.env ?? process.env;
    this.launchEnv = {
      HOME: this.env["HOME"],
      XDG_DATA_HOME: sourceEnv["XDG_DATA_HOME"],
      PATH: this.env["PATH"],
    };
    this.applicationDirs =
      options.applicationDirs ??
      applicationDirs({
        HOME: this.env["HOME"],
        XDG_DATA_HOME: sourceEnv["XDG_DATA_HOME"],
        XDG_DATA_DIRS: sourceEnv["XDG_DATA_DIRS"],
      });
  }

  /** Desk contract v3: what this provider resolves (section 6, BOFF-19528). */
  capabilities(): DeskProviderCapabilities {
    return {
      actions: [...X11_ACTIONS],
      targetKinds: [...X11_TARGET_KINDS],
      selectorPlatforms: [],
      nativeRecordInput: true,
      nativePickPoint: true,
      recordingIndicator: true,
      enforcesExpectedWindow: true,
    };
  }

  /** Current unified indicator state, or null when hidden. */
  get indicatorState(): X11IndicatorState | null {
    return this.indicator ? { ...this.indicator } : null;
  }

  /** Current recording indicator state, or null when hidden. */
  get recordingState(): DeskRecordingState | null {
    return this.recording ? { ...this.recording } : null;
  }

  /**
   * Desk contract v3 section 9: the one X session this backend drives. The
   * desk meta adds `busy`. Throws when the helper cannot answer.
   */
  async sessions(signal?: AbortSignal): Promise<DeskSession[]> {
    const reply = await (
      await this.ensureHelper()
    ).request("session", {}, signal);
    const num = (v: unknown, fallback: number) =>
      typeof v === "number" && Number.isFinite(v) && v > 0 ? v : fallback;
    const user = this.env["USER"] ?? this.env["LOGNAME"];
    return [
      {
        sessionKey: "default",
        kind: "x11",
        ...(user ? { user } : {}),
        display:
          typeof reply["display"] === "string" && reply["display"]
            ? reply["display"]
            : this.options.display,
        interactive: true,
        locked: reply["locked"] === true,
        width: num(reply["width"], 0),
        height: num(reply["height"], 0),
        scale: num(reply["scale"], 1),
        busy: null,
        // Without AT-SPI there are no refs, snapshots or secret masking.
        missingPermissions: reply["atspi"] === false ? ["accessibility"] : [],
      },
    ];
  }

  /** The helper command line. */
  get helperCommand(): readonly string[] {
    return (
      this.options.helperCommand ?? [
        this.options.python ?? "python3",
        "-I",
        helperScriptPath(),
      ]
    );
  }

  /**
   * Start the helper now and report the screen. Throws X11UnavailableError
   * when the display cannot be opened; the plugin uses this to refuse to
   * start.
   */
  async connect(): Promise<HelperInfo> {
    const helper = await this.ensureHelper();
    return helper.info;
  }

  async act(
    action: DeskAction,
    context: DeskActContext & { paths: ConfinedPaths },
  ): Promise<DeskBackendResult> {
    if (this.closed) return fail("DESK_OFFLINE", "the X11 desk is stopped");
    try {
      switch (action.type) {
        case "read_file":
          return await readConfinedFile(context.paths.path, action.maxBytes);
        case "write_file":
          return await writeConfinedFile(context.paths.path, action.content);
        case "shell":
          return await runShell({
            command: action.command,
            cwd: context.paths.cwd,
            timeoutMs: action.timeoutMs,
            env: this.env,
            signal: context.signal,
          });
        default: {
          const scope = readAppScope(context);
          if (scope === null) {
            return fail(
              "LOCAL_CONSENT_OFF",
              "the app scope is malformed, so the app allow list cannot be held",
            );
          }
          if (action.type === "open_app") {
            return await this.openApp(action, context.signal, scope);
          }
          return await this.screenAction(
            action,
            context.signal,
            scope,
            context.expectedWindow,
          );
        }
      }
    } catch (err) {
      if (err instanceof HelperError)
        return fail(err.code, err.message, err.detail);
      if (err instanceof AppRefusal)
        return fail(err.code, err.message, err.detail);
      if (err instanceof X11UnavailableError)
        return fail("DESK_OFFLINE", err.message);
      return fail(
        "DESK_OFFLINE",
        (err instanceof Error ? err.message : String(err)).slice(0, 200),
      );
    }
  }

  /**
   * The app in front, for the desk meta's app allow list (BOFF-16567). Null
   * when no window has the focus. Throws when the helper cannot answer, so
   * the meta refuses the action instead of guessing.
   */
  async activeApp(signal: AbortSignal): Promise<X11AppInfo | null> {
    const reply = await (
      await this.ensureHelper()
    ).request("active_app", {}, signal);
    const app = reply["app"];
    if (typeof app !== "object" || app === null) return null;
    const { name, instance } = app as Record<string, unknown>;
    if (typeof name !== "string" || name.trim() === "") return null;
    return {
      name,
      ...(typeof instance === "string" && instance !== ""
        ? { bundleId: instance }
        : {}),
    };
  }

  /**
   * Show the "Steward in control" indicator, or hide it with null
   * (BOFF-16567, S-16567): an orange border around the screen and a label
   * at the top naming the Steward and the kill hotkey, both click-through.
   * Does not wait for the helper, and starts it if needed.
   */
  showIndicator(state: X11IndicatorState | null): void {
    const wasRecordingMode = this.indicator?.mode === "recording";
    const isRecordingMode = state?.mode === "recording";
    this.indicator = state ? { ...state } : null;
    const seq = ++this.indicatorSeq;
    const snapGen = this.activeRecordGen;
    // Snapshot args at enqueue time so an earlier queued job can never send a later
    // non-recording state ahead of a subsequent record_stop (H2).
    const snapshotArgs = this.indicatorArgs();
    const wantKey = JSON.stringify(snapshotArgs["state"]);
    if (wasRecordingMode && !isRecordingMode && this.recording === null) {
      const hadGen = this.activeRecordGen;
      this.activeRecordGen = null;
      this.recordListeners.clear();
      if (this.closed) return;
      this.enqueueRecordSync(async () => {
        const stopped = await this.stopHelperCapture(hadGen);
        if (this.closed || !stopped) return;
        if (this.indicatorSeq !== seq) {
          return; // superseded by a newer indicator state after stop completed
        }
        const helper =
          state !== null
            ? await this.ensureHelper().catch(() => null)
            : this.helper;
        if (!helper?.alive || this.closed || this.indicatorSeq !== seq) {
          return;
        }
        // Invalidate cached confirmation BEFORE sending hide/replace so a timed-out
        // clear ack can never leave a stale confirmation behind.
        this.recordConfirmedBanner(helper, "indicator", null);
        try {
          await this.boundedRequest(helper, "indicator", snapshotArgs);
          this.recordConfirmedBanner(helper, "indicator", null, false);
        } catch {
          if (
            state !== null &&
            !this.closed &&
            this.indicatorSeq === seq &&
            helper.alive &&
            this.confirmedBanners.get(helper)?.indicatorMayShowRecording ===
              true
          ) {
            await this.boundedRequest(helper, "indicator", { state: null })
              .then(() => {
                this.recordConfirmedBanner(helper, "indicator", null, false);
              })
              .catch(() => undefined);
          }
        }
      });
      return;
    }
    if (this.closed) return;
    this.enqueueRecordSync(async () => {
      if (
        this.closed ||
        JSON.stringify(this.indicatorArgs()["state"]) !== wantKey
      ) {
        return;
      }
      let activeHelper: X11Helper | null = null;
      try {
        const helper = await this.ensureHelper();
        activeHelper = helper;
        if (
          this.closed ||
          JSON.stringify(this.indicatorArgs()["state"]) !== wantKey
        ) {
          return;
        }
        if (
          isRecordingMode &&
          this.confirmedBanners.get(helper)?.indicator === wantKey
        ) {
          return;
        }
        // Invalidate BEFORE sending so a timed-out write cannot preserve an outdated confirmation.
        this.recordConfirmedBanner(
          helper,
          "indicator",
          null,
          isRecordingMode ? true : undefined,
        );
        await this.boundedRequest(helper, "indicator", snapshotArgs);
        this.recordConfirmedBanner(
          helper,
          "indicator",
          isRecordingMode ? wantKey : null,
          isRecordingMode,
        );
      } catch (err: unknown) {
        const newerGen =
          this.activeRecordGen !== null && this.activeRecordGen !== snapGen;
        if (
          isRecordingMode &&
          !this.closed &&
          this.indicatorSeq === seq &&
          !newerGen
        ) {
          this.stopLocalRecording();
          this.options.onEvent?.({
            event: "notice",
            message:
              `recording indicator failed; local capture stopped: ${err instanceof Error ? err.message : String(err)}`.slice(
                0,
                500,
              ),
          });
        } else if (
          !isRecordingMode &&
          state !== null &&
          !this.closed &&
          this.indicatorSeq === seq &&
          activeHelper?.alive &&
          this.confirmedBanners.get(activeHelper)?.indicatorMayShowRecording ===
            true
        ) {
          // Best-effort clear only when a recording overlay may still be displayed on this helper.
          await this.boundedRequest(activeHelper, "indicator", { state: null })
            .then(() => {
              if (activeHelper) {
                this.recordConfirmedBanner(
                  activeHelper,
                  "indicator",
                  null,
                  false,
                );
              }
            })
            .catch(() => undefined);
        }
      }
    });
  }

  private indicatorArgs(): Record<string, unknown> {
    return {
      state: this.indicator
        ? {
            stewardName: this.indicator.stewardName,
            since: this.indicator.since,
            ...(this.indicator.holderKind
              ? { holderKind: this.indicator.holderKind }
              : {}),
            ...(this.indicator.mode ? { mode: this.indicator.mode } : {}),
          }
        : null,
    };
  }

  /**
   * Show the "being recorded" indicator (`"FluidGrids recording — Stop"` with a
   * clickable Stop button wired to the kill switch), or hide it with null
   * (BOFF-19528). Independent of `showIndicator` and `showViewing`.
   */
  showRecording(state: DeskRecordingState | null): void {
    if (state === null) {
      // Stop local capture and wait for acknowledgement or confirmed exit BEFORE clearing banner (H2).
      const hadGen = this.activeRecordGen;
      this.activeRecordGen = null;
      this.recordListeners.clear();
      this.recording = null;
      const seq = ++this.recordingSeq;
      const snapshotArgs = this.recordingArgs();
      if (this.closed) return;
      this.enqueueRecordSync(async () => {
        const stopped = await this.stopHelperCapture(hadGen);
        if (this.closed || !stopped || this.recordingSeq !== seq) return;
        const helper = await this.ensureHelper().catch(() => null);
        if (!helper?.alive || this.closed || this.recordingSeq !== seq) return;
        // Invalidate BEFORE sending clear so a timed-out ack cannot preserve stale confirmation.
        this.recordConfirmedBanner(helper, "recording", null);
        await this.boundedRequest(helper, "recording", snapshotArgs).catch(
          () => undefined,
        );
      });
      return;
    }
    const parsed = parseDeskRecordingState(state);
    if (!parsed.ok) return;
    this.recording = parsed.value;
    const seq = ++this.recordingSeq;
    const snapGen = this.activeRecordGen;
    const snapshotArgs = this.recordingArgs();
    if (this.closed) return;
    const wantKey = JSON.stringify(snapshotArgs["state"]);
    this.enqueueRecordSync(async () => {
      if (
        this.closed ||
        this.recording === null ||
        JSON.stringify(this.recordingArgs()["state"]) !== wantKey
      ) {
        return;
      }
      try {
        const helper = await this.ensureHelper();
        if (
          this.closed ||
          this.recording === null ||
          JSON.stringify(this.recordingArgs()["state"]) !== wantKey
        ) {
          return;
        }
        if (this.confirmedBanners.get(helper)?.recording === wantKey) {
          return;
        }
        // Invalidate BEFORE sending so a timed-out write cannot preserve an outdated confirmation.
        this.recordConfirmedBanner(helper, "recording", null);
        await this.boundedRequest(helper, "recording", snapshotArgs);
        this.recordConfirmedBanner(helper, "recording", wantKey);
      } catch (err: unknown) {
        const newerGen =
          this.activeRecordGen !== null && this.activeRecordGen !== snapGen;
        if (!this.closed && this.recordingSeq === seq && !newerGen) {
          this.stopLocalRecording();
          this.options.onEvent?.({
            event: "notice",
            message:
              `recording indicator failed; local capture stopped: ${err instanceof Error ? err.message : String(err)}`.slice(
                0,
                500,
              ),
          });
        }
      }
    });
  }

  private enqueueRecordSync(task: () => Promise<void>): void {
    this.recordSync = this.recordSync.then(task, task);
  }

  private async boundedRequest(
    helper: X11Helper,
    op: string,
    args: Record<string, unknown>,
    timeoutMs = 5_000,
  ): Promise<Record<string, unknown>> {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), timeoutMs);
    timer.unref?.();
    try {
      return await helper.request(op, args, ctrl.signal);
    } finally {
      clearTimeout(timer);
    }
  }

  private async stopHelperCapture(generation: number | null): Promise<boolean> {
    if (generation === null || this.closed) return true;
    const helper = this.helper;
    if (!helper) return true;
    if (!helper.alive) {
      // `alive === false` may still have the OS process winding down after kill(); confirm exit (H2).
      return helper.hasExited() ? true : await helper.killAndWait(1_500);
    }
    // Bounded stop acknowledgement deadline so a wedged helper is terminated instead of stalling the queue (H2, M5).
    try {
      await this.boundedRequest(helper, "record_stop", { generation }, 1_500);
      return true;
    } catch {
      if (helper.hasExited()) return true;
      const exited = await helper.killAndWait(1_500);
      if (!exited && !this.closed) {
        this.options.onEvent?.({
          event: "notice",
          message:
            "failed to confirm native recording stop or helper exit; keeping banner",
        });
      }
      return exited;
    }
  }

  /** Stop local recording capture and clear both recording banners on kill/failure (H2, M4, M5). */
  stopLocalRecording(): void {
    const hadGen = this.activeRecordGen;
    const hadRecording = this.recording !== null;
    const hadRecIndicator = this.indicator?.mode === "recording";
    this.activeRecordGen = null;
    this.recordListeners.clear();
    this.recording = null;
    const recSeq = hadRecording ? ++this.recordingSeq : this.recordingSeq;
    let indSeq = this.indicatorSeq;
    if (hadRecIndicator) {
      this.indicator = null;
      indSeq = ++this.indicatorSeq;
    }
    if (this.helper) {
      if (hadRecording) {
        this.recordConfirmedBanner(this.helper, "recording", null);
      }
      if (hadRecIndicator) {
        this.recordConfirmedBanner(this.helper, "indicator", null);
      }
    }
    if (this.closed) return;
    this.enqueueRecordSync(async () => {
      const stopped = await this.stopHelperCapture(hadGen);
      if (this.closed || !stopped) return;
      const helper = this.helper;
      if (!helper?.alive) return;
      if (hadRecording && this.recordingSeq === recSeq) {
        this.recordConfirmedBanner(helper, "recording", null);
        await this.boundedRequest(helper, "recording", { state: null }).catch(
          () => undefined,
        );
      }
      if (hadRecIndicator && this.indicatorSeq === indSeq) {
        this.recordConfirmedBanner(helper, "indicator", null);
        await this.boundedRequest(helper, "indicator", { state: null })
          .then(() => {
            this.recordConfirmedBanner(helper, "indicator", null, false);
          })
          .catch(() => undefined);
      }
    });
  }

  private recordingArgs(): Record<string, unknown> {
    return {
      state: this.recording ? { ...this.recording } : null,
    };
  }

  /**
   * Show the "being viewed" live-view state, or hide it with null
   * (BOFF-19327, DR12): a distinct purple border and banner while a live-view
   * stream is running. Independent of `showIndicator`: while both are active
   * the overlay shows both states, and hiding one leaves the other visible.
   * Does not wait for the helper, and starts it if needed.
   */
  showViewing(state: X11ViewingState | null): void {
    this.viewing = state ? sanitizeViewing(state) : null;
    if (this.closed) return;
    void this.ensureHelper()
      .then((helper) => helper.request("viewing", this.viewingArgs()))
      .catch(() => {
        /* the helper is down; a restarted one shows the viewing state again */
      });
  }

  private viewingArgs(): Record<string, unknown> {
    return {
      state: this.viewing ? sanitizeViewing(this.viewing) : null,
    };
  }

  /**
   * Hear about the person's own mouse and keyboard input (S-16567). The
   * helper watches XInput2 raw events only while someone listens, and never
   * reports input from the XTEST devices, which is how this desk (and any
   * other program) injects input. Returns the function that stops listening.
   */
  onUserInput(listener: (input: X11UserInput) => void): () => void {
    const first = this.inputListeners.size === 0;
    this.inputListeners.add(listener);
    if (first) this.sendWatch();
    return () => {
      if (!this.inputListeners.delete(listener)) return;
      if (this.inputListeners.size === 0) this.sendWatch();
    };
  }

  private sendWatch(): void {
    if (this.closed) return;
    const on = this.inputListeners.size > 0;
    void this.ensureHelper()
      .then((helper) => helper.request("watch_input", { on }))
      .catch((err: unknown) => {
        // A restarted helper is told again; until then the person should
        // know that their input does not pause anything.
        if (on && !this.closed) {
          this.options.onEvent?.({
            event: "notice",
            message:
              `pause on input is not working: ${err instanceof Error ? err.message : String(err)}`.slice(
                0,
                500,
              ),
          });
        }
      });
  }

  /**
   * A helper that ran exited (stopped after an aborted input action, or it
   * crashed). While the indicator is up or someone watches the person's
   * input, start a new one now: the indicator, the kill hotkey and the input
   * watch live in the helper and must not wait for the next action. At most
   * one restart per {@link RESTART_EVERY_MS}, so a helper that keeps dying
   * cannot spin.
   */
  private onHelperExit(): void {
    this.scheduleRestart();
  }

  /**
   * Subscribe to detailed local user input for the native recorder (BOFF-19528):
   * XInput2 raw events (excluding XTEST devices) + EWMH `_NET_ACTIVE_WINDOW`
   * changes, validated via `parseDeskProviderRecordInput`. Returns an
   * idempotent unsubscribe function that sends `record_stop` once the last
   * listener leaves.
   */
  onRecordInput(
    listener: (event: DeskProviderRecordInput) => void,
  ): () => void {
    if (this.closed) return () => undefined;
    const first = this.recordListeners.size === 0;
    const token = ++this.nextRecordListenerId;
    this.recordListeners.set(token, listener);
    if (first) {
      const gen = ++this.recordGen;
      this.activeRecordGen = gen;
      this.queueRecordOp("start", gen);
    }
    let active = true;
    return () => {
      if (!active) return;
      active = false;
      if (!this.recordListeners.delete(token)) return;
      if (this.recordListeners.size === 0) {
        const gen = this.activeRecordGen;
        this.activeRecordGen = null;
        if (gen !== null) {
          this.queueRecordOp("stop", gen);
        }
      }
    };
  }

  private recordConfirmedBanner(
    helper: X11Helper,
    slot: "indicator" | "recording",
    key: string | null,
    indicatorMayShowRecording?: boolean,
  ): void {
    const entry = this.confirmedBanners.get(helper) ?? {
      indicator: null,
      recording: null,
      indicatorMayShowRecording: false,
    };
    entry[slot] = key;
    if (indicatorMayShowRecording !== undefined) {
      entry.indicatorMayShowRecording = indicatorMayShowRecording;
    }
    this.confirmedBanners.set(helper, entry);
  }

  /**
   * Ensure every currently active recording banner matches the exact payload last
   * confirmed on `helper` before sending `record_start`. Loops until desired and
   * confirmed states converge (handling updates arriving during an await).
   * Returns false if banner display failed, helper exited, or state did not settle.
   */
  private async ensureRecordingBannerOn(
    helper: X11Helper,
    expectedGen: number | null,
    requireSameGen: boolean,
  ): Promise<boolean> {
    const isSuperseded = (): boolean =>
      requireSameGen
        ? this.activeRecordGen !== expectedGen
        : this.activeRecordGen !== null && this.activeRecordGen !== expectedGen;
    const maxSends = 4;
    for (let attempt = 0; attempt <= maxSends; attempt++) {
      if (this.closed || !helper.alive || isSuperseded()) return false;
      const confirmed = this.confirmedBanners.get(helper) ?? {
        indicator: null,
        recording: null,
        indicatorMayShowRecording: false,
      };
      const wantInd =
        this.indicator?.mode === "recording"
          ? JSON.stringify(this.indicatorArgs()["state"])
          : null;
      const wantRec =
        this.recording !== null
          ? JSON.stringify(this.recordingArgs()["state"])
          : null;
      const needInd = wantInd !== null && confirmed.indicator !== wantInd;
      const needRec = wantRec !== null && confirmed.recording !== wantRec;
      if (!needInd && !needRec) {
        return true;
      }
      if (attempt === maxSends) {
        if (
          !this.closed &&
          this.helper === helper &&
          helper.alive &&
          !isSuperseded()
        ) {
          this.stopLocalRecording();
          this.options.onEvent?.({
            event: "notice",
            message:
              "recording indicator did not settle; local capture stopped",
          });
        }
        return false;
      }
      if (needInd) {
        const indArgs = this.indicatorArgs();
        const sentKey = JSON.stringify(indArgs["state"]);
        this.recordConfirmedBanner(helper, "indicator", null, true);
        try {
          await this.boundedRequest(helper, "indicator", indArgs);
          this.recordConfirmedBanner(helper, "indicator", sentKey, true);
        } catch (err: unknown) {
          if (
            !this.closed &&
            this.helper === helper &&
            helper.alive &&
            !isSuperseded()
          ) {
            this.stopLocalRecording();
            this.options.onEvent?.({
              event: "notice",
              message:
                `recording indicator replay failed; local capture stopped: ${err instanceof Error ? err.message : String(err)}`.slice(
                  0,
                  500,
                ),
            });
          }
          return false;
        }
        continue;
      }
      if (needRec) {
        const recArgs = this.recordingArgs();
        const sentKey = JSON.stringify(recArgs["state"]);
        this.recordConfirmedBanner(helper, "recording", null);
        try {
          await this.boundedRequest(helper, "recording", recArgs);
          this.recordConfirmedBanner(helper, "recording", sentKey);
        } catch (err: unknown) {
          if (
            !this.closed &&
            this.helper === helper &&
            helper.alive &&
            !isSuperseded()
          ) {
            this.stopLocalRecording();
            this.options.onEvent?.({
              event: "notice",
              message:
                `recording indicator replay failed; local capture stopped: ${err instanceof Error ? err.message : String(err)}`.slice(
                  0,
                  500,
                ),
            });
          }
          return false;
        }
      }
    }
    return false;
  }

  private queueRecordOp(kind: "start" | "stop", generation: number): void {
    this.enqueueRecordSync(async () => {
      if (this.closed) return;
      if (kind === "stop") {
        await this.stopHelperCapture(generation);
        return;
      }
      if (this.activeRecordGen !== generation) return;
      try {
        const helper = await this.ensureHelper();
        if (this.closed || this.activeRecordGen !== generation) {
          if (helper.alive) {
            await this.boundedRequest(
              helper,
              "record_stop",
              { generation },
              1_500,
            ).catch(() => undefined);
          }
          return;
        }
        // Confirm any active recording banner on this helper BEFORE starting capture.
        if (!(await this.ensureRecordingBannerOn(helper, generation, true))) {
          return;
        }
        if (this.closed || this.activeRecordGen !== generation) return;
        await this.boundedRequest(helper, "record_start", { generation });
      } catch (err: unknown) {
        if (this.activeRecordGen === generation && !this.closed) {
          this.options.onEvent?.({
            event: "notice",
            message:
              `native input recording is not working: ${err instanceof Error ? err.message : String(err)}`.slice(
                0,
                500,
              ),
          });
        }
      }
    });
  }

  /**
   * Intercept and swallow the person's next mouse click using an active X11
   * pointer grab with a crosshair cursor (BOFF-19528). Returns validated
   * `{ x, y, button? }` or `null` on Escape, abort, timeout, or helper failure.
   */
  async pickPoint(
    options: DeskPickPointOptions,
  ): Promise<DeskPickPointResult | null> {
    if (this.closed || this.picking || options.signal?.aborted) return null;
    if (!Number.isFinite(options.timeoutMs) || options.timeoutMs <= 0) {
      return null;
    }
    const timeoutMs = Math.min(
      Math.max(1, Math.floor(options.timeoutMs)),
      DESK_V3_LIMITS.pickTimeoutMaxMs,
    );
    const deadline = performance.now() + timeoutMs;
    this.picking = true;
    const pickId = ++this.nextPickId;
    const controller = new AbortController();
    let activeHelper: X11Helper | null = null;
    let cancelPromise: Promise<void> | null = null;
    const cancel = () => {
      if (controller.signal.aborted) return;
      controller.abort();
      if (activeHelper?.alive) {
        const h = activeHelper;
        const cancelCtrl = new AbortController();
        const cancelTimer = setTimeout(() => cancelCtrl.abort(), 1_500);
        cancelTimer.unref?.();
        cancelPromise = h
          .request("pick_cancel", { pickId }, cancelCtrl.signal)
          .then(
            async (reply) => {
              clearTimeout(cancelTimer);
              // If native ungrab was not confirmed, terminate and wait for confirmed exit (M8).
              if (reply["cancelled"] !== true && h.alive) {
                await h.killAndWait(1_500);
              }
            },
            async () => {
              clearTimeout(cancelTimer);
              if (h.alive) await h.killAndWait(1_500);
            },
          );
      }
    };
    this.activePickAbort = cancel;
    const onExternalAbort = () => cancel();
    options.signal?.addEventListener("abort", onExternalAbort, { once: true });
    // Single end-to-end deadline covering helper startup and the pick itself (M8, M9).
    const timer = setTimeout(cancel, timeoutMs);
    timer.unref?.();
    try {
      const helper = await new Promise<X11Helper | null>((resolve, reject) => {
        if (controller.signal.aborted) {
          resolve(null);
          return;
        }
        const onStartAbort = () => resolve(null);
        controller.signal.addEventListener("abort", onStartAbort, {
          once: true,
        });
        this.ensureHelper().then(
          (h) => {
            controller.signal.removeEventListener("abort", onStartAbort);
            resolve(h);
          },
          (err: unknown) => {
            controller.signal.removeEventListener("abort", onStartAbort);
            reject(err);
          },
        );
      });
      if (!helper || this.closed || controller.signal.aborted) return null;
      activeHelper = helper;
      const remaining = deadline - performance.now();
      if (remaining <= 0) return null;
      const remainingMs = Math.ceil(remaining);
      const reply = await helper.request(
        "pick_point",
        { timeoutMs: remainingMs, pickId },
        controller.signal,
      );
      if (
        this.closed ||
        controller.signal.aborted ||
        performance.now() >= deadline
      ) {
        return null;
      }
      const raw = reply["point"];
      if (raw === null || raw === undefined) return null;
      const parsed = parseDeskPickPointResult(raw);
      return parsed.ok ? parsed.value : null;
    } catch {
      return null;
    } finally {
      clearTimeout(timer);
      options.signal?.removeEventListener("abort", onExternalAbort);
      if (cancelPromise) {
        await cancelPromise;
      }
      if (this.activePickAbort === cancel) this.activePickAbort = null;
      this.picking = false;
    }
  }

  /** Whether the helper must run without an action: an indicator, viewing/recording state or input watch lives there. */
  private helperNeeded(): boolean {
    return (
      !this.closed &&
      (this.indicator !== null ||
        this.viewing !== null ||
        this.recording !== null ||
        this.inputListeners.size > 0 ||
        this.recordListeners.size > 0)
    );
  }

  /**
   * Start a new helper once the rate limit allows, and try again after it
   * when the start fails, for as long as the helper is needed (BOFF-18393).
   * A restart inside the rate limit waits instead of being dropped, so the
   * indicator, the kill hotkey and the input watch always come back.
   */
  private scheduleRestart(): void {
    if (this.restartTimer || !this.helperNeeded()) return;
    const every = this.options.restartEveryMs ?? RESTART_EVERY_MS;
    const wait = Math.max(0, this.lastRestart + every - Date.now());
    this.restartTimer = setTimeout(() => {
      this.restartTimer = null;
      // A desk action may have brought the helper back meanwhile: no restart, no cooldown.
      if (!this.helperNeeded() || this.helper?.alive) return;
      this.lastRestart = Date.now();
      this.ensureHelper().catch(() => this.scheduleRestart());
    }, wait);
    this.restartTimer.unref?.();
  }

  private onHelperEvent(event: HelperEvent): void {
    if (event.event === "input") {
      for (const listener of [...this.inputListeners]) {
        try {
          listener({ kind: event.kind });
        } catch {
          // One listener's failure must not hide the input from another.
        }
      }
      return;
    }
    if (event.event === "record") {
      // Strictly require an exact active session generation match (M2).
      if (
        this.activeRecordGen === null ||
        event.generation !== this.activeRecordGen
      ) {
        return;
      }
      for (const listener of [...this.recordListeners.values()]) {
        try {
          listener(event.input);
        } catch {
          // One listener's failure must not stop other listeners or the helper.
        }
      }
      return;
    }
    if (event.event === "kill" && event.source === "recording-stop") {
      if (this.helper) {
        this.recordConfirmedBanner(this.helper, "recording", null);
        this.recordConfirmedBanner(this.helper, "indicator", null, false);
      }
      this.stopLocalRecording();
    }
    this.options.onEvent?.(event);
  }

  /** The text on the X clipboard ("" when it is empty). */
  async readClipboard(signal?: AbortSignal): Promise<string> {
    const reply = await (
      await this.ensureHelper()
    ).request("clipboard_get", {}, signal);
    return typeof reply["text"] === "string" ? reply["text"] : "";
  }

  /** Put text on the X clipboard. The helper serves it until something else copies. */
  async writeClipboard(text: string, signal?: AbortSignal): Promise<void> {
    if (Buffer.byteLength(text, "utf8") > X11_LIMITS.maxClipboardBytes) {
      throw new HelperError(
        "TARGET_NOT_FOUND",
        `clipboard text is larger than ${X11_LIMITS.maxClipboardBytes} bytes`,
      );
    }
    await (
      await this.ensureHelper()
    ).request("clipboard_set", { text }, signal);
  }

  /** Stop the helper. Safe to call twice; later actions are refused. */
  async close(): Promise<void> {
    this.closed = true;
    this.activePickAbort?.();
    this.activePickAbort = null;
    if (this.restartTimer) {
      clearTimeout(this.restartTimer);
      this.restartTimer = null;
    }
    const hadGen = this.activeRecordGen;
    const hadRecordingIndicator = this.recording !== null;
    this.activeRecordGen = null;
    this.recordListeners.clear();
    this.inputListeners.clear();
    this.recording = null;
    this.indicator = null;
    this.viewing = null;
    const helper = this.helper;
    this.helper = null;
    if (helper?.alive) {
      if (hadGen !== null) {
        void helper
          .request("record_stop", { generation: hadGen })
          .catch(() => undefined);
      }
      if (hadRecordingIndicator) {
        void helper
          .request("recording", { state: null })
          .catch(() => undefined);
      }
    }
    const starting = this.starting;
    this.starting = null;
    if (helper) {
      await helper.killAndWait();
    }
    if (starting) {
      try {
        await (await starting).killAndWait();
      } catch {
        /* it never started */
      }
    }
  }

  // -------------------------------------------------------------------------

  private ensureHelper(): Promise<X11Helper> {
    if (this.closed) {
      return Promise.reject(new X11UnavailableError("the X11 desk is stopped"));
    }
    if (this.helper?.alive) return Promise.resolve(this.helper);
    this.helper = null;
    if (!this.starting) {
      const start = this.options.start ?? X11Helper.start;
      this.starting = start({
        command: this.helperCommand,
        env: this.env,
        ...(this.options.startTimeoutMs !== undefined
          ? { startTimeoutMs: this.options.startTimeoutMs }
          : {}),
        ...(this.options.abortGraceMs !== undefined
          ? { abortGraceMs: this.options.abortGraceMs }
          : {}),
        onEvent: (event) => this.onHelperEvent(event),
        onExit: () => this.onHelperExit(),
      })
        .then((helper) => {
          if (this.closed) {
            helper.kill();
            throw new X11UnavailableError("the X11 desk is stopped");
          }
          this.helper = helper;
          this.helperStarts += 1;
          // A helper that restarted shows the indicator and watches the
          // person's input again before any action.
          if (this.helperStarts > 1) {
            if (this.indicator && this.indicator.mode !== "recording") {
              void helper
                .request("indicator", this.indicatorArgs())
                .catch(() => {
                  /* reported by the next action */
                });
            }
            if (this.viewing) {
              void helper.request("viewing", this.viewingArgs()).catch(() => {
                /* reported by the next action */
              });
            }
            // On helper restart, ALWAYS restore any active recording banner first;
            // only skip replaying `record_start` if generation changed meanwhile (H1).
            const snapGen = this.activeRecordGen;
            if (
              this.recording !== null ||
              this.indicator?.mode === "recording" ||
              snapGen !== null
            ) {
              this.enqueueRecordSync(async () => {
                if (this.closed || !helper.alive) return;
                if (
                  !(await this.ensureRecordingBannerOn(helper, snapGen, false))
                ) {
                  return;
                }
                if (
                  snapGen !== null &&
                  this.activeRecordGen === snapGen &&
                  !this.closed
                ) {
                  try {
                    await this.boundedRequest(helper, "record_start", {
                      generation: snapGen,
                    });
                  } catch (err: unknown) {
                    if (this.activeRecordGen === snapGen && !this.closed) {
                      this.options.onEvent?.({
                        event: "notice",
                        message:
                          `native input recording restart failed: ${err instanceof Error ? err.message : String(err)}`.slice(
                            0,
                            500,
                          ),
                      });
                    }
                  }
                }
              });
            }
            if (this.inputListeners.size > 0) {
              void helper.request("watch_input", { on: true }).catch(() => {
                /* reported by the next action */
              });
            }
          }
          return helper;
        })
        .finally(() => {
          this.starting = null;
        });
    }
    return this.starting;
  }

  private async screenAction(
    action: Exclude<
      DeskAction,
      { type: "read_file" | "write_file" | "shell" | "open_app" }
    >,
    signal: AbortSignal,
    scope: HelperScope | undefined,
    contextExpectedWindow?: DeskWindowBinding,
  ): Promise<DeskBackendResult> {
    if (
      this.picking &&
      (action.type === "click" ||
        action.type === "type" ||
        action.type === "key" ||
        action.type === "scroll")
    ) {
      return fail(
        "DESK_UNAVAILABLE",
        "cannot inject input while pickPoint is active",
        { reason: "picking" },
      );
    }
    const helper = await this.ensureHelper();
    const call = (
      op: string,
      args: Record<string, unknown> = {},
    ): Promise<HelperReply> =>
      helper.request(op, scope ? { ...args, scope } : args, signal);

    switch (action.type) {
      case "screenshot": {
        const reply = await call("screenshot");
        const png = typeof reply["png"] === "string" ? reply["png"] : "";
        if (!png) return fail("DESK_OFFLINE", "the screenshot was empty");
        return {
          ok: true,
          screenshotPng: new Uint8Array(Buffer.from(png, "base64")),
          ...(typeof reply["unmasked"] === "string"
            ? { text: unmaskedWarning(reply["unmasked"]) }
            : {}),
        };
      }

      case "snapshot": {
        const options = {
          // "within": the helper's "scope" is the app scope (BOFF-18156).
          ...(action.scope !== undefined
            ? {
                within:
                  "target" in action.scope
                    ? { target: targetArg(action.scope.target) }
                    : action.scope,
              }
            : {}),
          ...(action.depth !== undefined ? { depth: action.depth } : {}),
          ...(action.attributes !== undefined
            ? { attributes: action.attributes }
            : {}),
          ...(action.maxNodes !== undefined
            ? { maxNodes: action.maxNodes }
            : {}),
        };
        if (Object.keys(options).length > 0) {
          return this.treeSnapshot(await call("tree", options));
        }
        // No option: the version 2 result, unchanged.
        const reply = await call("snapshot");
        return {
          ok: true,
          snapshot: reply["snapshot"],
          text: typeof reply["text"] === "string" ? reply["text"] : "",
        };
      }

      case "click": {
        await call("click", {
          target: targetArg(action.target),
          button: action.button ?? "left",
          count: action.count ?? 1,
        });
        return { ok: true };
      }

      case "type": {
        const rawActionBinding = action.expectedWindow;
        const rawContextBinding = contextExpectedWindow;
        let expectedWindow: DeskWindowBinding | undefined;
        if (rawActionBinding !== undefined || rawContextBinding !== undefined) {
          const parsedAction =
            rawActionBinding !== undefined
              ? parseDeskWindowBinding(rawActionBinding)
              : undefined;
          const parsedContext =
            rawContextBinding !== undefined
              ? parseDeskWindowBinding(rawContextBinding)
              : undefined;
          if (parsedAction && !parsedAction.ok) {
            return fail(
              "UNEXPECTED_WINDOW",
              `malformed expectedWindow: ${parsedAction.error}`,
            );
          }
          if (parsedContext && !parsedContext.ok) {
            return fail(
              "UNEXPECTED_WINDOW",
              `malformed expectedWindow: ${parsedContext.error}`,
            );
          }
          if (
            parsedAction?.ok &&
            parsedContext?.ok &&
            (parsedAction.value.app !== parsedContext.value.app ||
              parsedAction.value.processName !==
                parsedContext.value.processName ||
              parsedAction.value.windowTitle !==
                parsedContext.value.windowTitle)
          ) {
            return fail(
              "UNEXPECTED_WINDOW",
              "conflicting expectedWindow bindings on action and context",
            );
          }
          expectedWindow = parsedAction?.ok
            ? parsedAction.value
            : parsedContext?.ok
              ? parsedContext.value
              : undefined;
        }
        await call("type", {
          text: action.text,
          ...(action.target ? { target: targetArg(action.target) } : {}),
          ...(expectedWindow ? { expectedWindow } : {}),
        });
        return { ok: true };
      }

      case "key": {
        await call("key", { keys: action.keys });
        return { ok: true };
      }

      case "scroll": {
        await call("scroll", {
          dx: action.dx,
          dy: action.dy,
          ...(action.target ? { target: targetArg(action.target) } : {}),
        });
        return { ok: true };
      }

      case "focus_window": {
        const reply = await call("focus_window", {
          app: action.app,
          ...(action.title !== undefined ? { title: action.title } : {}),
        });
        return {
          ok: true,
          ...(typeof reply["title"] === "string"
            ? { text: reply["title"] }
            : {}),
        };
      }

      case "list_windows": {
        const reply = await call(
          "list_windows",
          action.app !== undefined ? { app: action.app } : {},
        );
        return { ok: true, windows: await this.windows(reply["windows"]) };
      }

      case "close_app": {
        await call("close_app", {
          app: action.app,
          ...(action.title !== undefined ? { title: action.title } : {}),
        });
        return { ok: true };
      }

      case "window_state": {
        const reply = await call("window_state", {
          app: action.app,
          state: action.state,
          ...(action.title !== undefined ? { title: action.title } : {}),
        });
        return { ok: true, windows: await this.windows(reply["windows"]) };
      }

      case "find": {
        const reply = await call("find", {
          target: targetArg(action.target),
          ...(action.max !== undefined ? { max: action.max } : {}),
        });
        const matches = Array.isArray(reply["matches"])
          ? reply["matches"]
              .map(readMatch)
              .filter((m): m is DeskMatch => m !== null)
          : [];
        return {
          ok: true,
          matches,
          ...(reply["truncated"] === true ? { truncated: true } : {}),
        };
      }

      case "get": {
        const reply = await call("get", {
          target: targetArg(action.target),
          what: action.what,
          ...(action.attributes !== undefined
            ? { attributes: action.attributes }
            : {}),
        });
        const value = readGetValue(reply["value"]);
        if (value === undefined)
          return fail("DESK_OFFLINE", "the desk answered an unreadable value");
        return { ok: true, value };
      }

      case "highlight": {
        const durationMs = action.durationMs ?? 1_000;
        if (
          !Number.isInteger(durationMs) ||
          durationMs < 1 ||
          durationMs > X11_LIMITS.maxHighlightMs
        ) {
          return fail(
            "TARGET_NOT_FOUND",
            `durationMs must be 1 to ${X11_LIMITS.maxHighlightMs}`,
          );
        }
        const reply = await call("highlight", {
          target: targetArg(action.target),
          durationMs,
        });
        const matches = Array.isArray(reply["matches"])
          ? reply["matches"]
              .map(readMatch)
              .filter((m): m is DeskMatch => m !== null)
          : [];
        return { ok: true, matches };
      }

      default:
        return fail("DESK_OFFLINE", `an X11 desk cannot ${action.type}`);
    }
  }

  /** The helper's windows as DeskWindows, with each process name. */
  private async windows(value: unknown): Promise<DeskWindow[]> {
    if (!Array.isArray(value)) return [];
    const out: DeskWindow[] = [];
    for (const item of value.slice(0, X11_LIMITS.maxWindows)) {
      const window = readWindow(item);
      if (window === null) continue;
      const name =
        window.pid !== undefined ? await processName(window.pid) : undefined;
      out.push(name ? { ...window, processName: name } : window);
    }
    return out;
  }

  private async treeSnapshot(
    reply: Record<string, unknown>,
  ): Promise<DeskBackendResult> {
    const nodes: DeskTreeNode[] = [];
    if (Array.isArray(reply["nodes"])) {
      for (const item of reply["nodes"]) {
        const match = readMatch(item);
        if (match === null || !isRecord(item) || !isInt(item["depth"]))
          continue;
        const parentRef = item["parentRef"];
        const attributes = readGetValue(item["attributes"]);
        nodes.push({
          ...match,
          depth: item["depth"],
          ...(typeof parentRef === "string" ? { parentRef } : {}),
          // Asked-for AT-SPI attributes (`snapshot` option `attributes`).
          ...(isRecord(attributes) ? { attributes } : {}),
        });
      }
    }
    const [window] =
      reply["window"] !== undefined
        ? await this.windows([reply["window"]])
        : [];
    const snapshot: DeskTreeSnapshot = {
      format: "desk-tree-v1",
      nodes,
      truncated: reply["truncated"] === true,
      ...(window ? { window } : {}),
    };
    return { ok: true, snapshot };
  }

  /**
   * `open_app`: a registered desktop entry only, started without a shell,
   * then the app's windows once one shows (or `waitForTitle` does).
   */
  private async openApp(
    action: Extract<DeskAction, { type: "open_app" }>,
    signal: AbortSignal,
    scope: HelperScope | undefined,
  ): Promise<DeskBackendResult> {
    const helper = await this.ensureHelper();
    // Refused on a locked screen, like every v3 action (section 9).
    const session = await helper.request("session", {}, signal);
    if (session["locked"] === true) {
      return fail("DESK_UNAVAILABLE", "the screen is locked", {
        reason: "locked",
      });
    }
    // With an app scope, the name asked for must itself be approved, checked
    // before any lookup: the answer never tells which other apps are
    // installed, and the app's windows are then the scope's own (WM_CLASS).
    const asked = action.app
      .replace(/\.desktop$/i, "")
      .trim()
      .toLowerCase();
    if (scope && !scope.apps.includes(asked)) {
      return fail(
        "LOCAL_CONSENT_OFF",
        `app '${action.app.slice(0, 200)}' is not on the allow list`,
      );
    }
    const entry = await findApp(
      action.app,
      scope
        ? scopedApplicationDirs(this.applicationDirs, this.launchEnv)
        : this.applicationDirs,
      this.env["PATH"] ?? "",
    );
    const checked = scope ? scopedLaunch(entry, this.launchEnv) : null;
    if (checked && !checked.ok) {
      return fail("LOCAL_CONSENT_OFF", checked.message);
    }
    const argv = buildArgv(entry, action.args ?? []);
    // Start exactly the program that was checked, not a new PATH search.
    if (checked?.ok) argv[0] = checked.program;
    const timedOut = () =>
      fail("TIMEOUT", `${entry.id} showed no matching window in time`);
    const listMine = async (pid: number | undefined) => {
      const reply = await helper.request(
        "list_windows",
        scope ? { scope } : {},
        signal,
      );
      const all = Array.isArray(reply["windows"]) ? reply["windows"] : [];
      return all.filter((item) => {
        const w = readWindow(item);
        if (w === null) return false;
        const instance =
          isRecord(item) && typeof item["instance"] === "string"
            ? item["instance"]
            : undefined;
        return windowOfEntry(instance ? { ...w, instance } : w, entry, pid);
      });
    };
    const key = (item: unknown) =>
      isRecord(item) && typeof item["ref"] === "string" ? item["ref"] : "";
    const titleOf = (item: unknown) => readWindow(item)?.title ?? "";
    // The app's windows before the launch, by ref and title: an app that is
    // already running must show a new window (or a changed title) to count.
    const before = new Map(
      (await listMine(undefined)).map((item) => [key(item), titleOf(item)]),
    );
    if (signal.aborted) return timedOut();
    const launched = await launch({
      argv,
      env: this.env,
      ...(entry.cwd ? { cwd: entry.cwd } : {}),
    });
    const wanted = action.waitForTitle?.toLowerCase();
    const deadline = Date.now() + X11_LIMITS.openWaitMs;
    for (;;) {
      let mine: unknown[];
      try {
        mine = await listMine(launched.pid);
      } catch (err) {
        if (signal.aborted) return timedOut();
        throw err;
      }
      const fresh = mine.filter(
        (item) => before.get(key(item)) !== titleOf(item),
      );
      const shown =
        wanted === undefined
          ? fresh.length > 0
          : mine.some((item) => titleOf(item).toLowerCase().includes(wanted));
      if (shown) return { ok: true, windows: await this.windows(mine) };
      const code = launched.exitCode();
      if (code !== null && code !== 0) {
        return fail(
          "TARGET_NOT_FOUND",
          `${entry.id} exited with code ${code} and showed no window`,
        );
      }
      // Without waitForTitle, an app that shows nothing new in time (a
      // single-instance app that only raised its window, or one without a
      // window) answers its current windows.
      if (wanted === undefined && Date.now() >= deadline) {
        return { ok: true, windows: await this.windows(mine) };
      }
      await sleep(X11_LIMITS.openPollMs, signal);
      if (signal.aborted) return timedOut();
    }
  }
}
