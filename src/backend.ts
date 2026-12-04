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
 *
 * There is one screen, so every desk id served by one backend shares it.
 */
import type {
  DeskAction,
  DeskActionType,
  DeskBackend,
  DeskBackendResult,
  DeskErrorCode,
  ConfinedPaths,
  DeskTarget,
} from "@vibecontrols/plugin-sdk/desk";

import { deskEnv } from "./display.js";
import { readConfinedFile, runShell, writeConfinedFile } from "./files.js";
import {
  helperScriptPath,
  HelperError,
  type HelperInfo,
  type HelperOptions,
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
] as const satisfies readonly DeskActionType[];

/** Mirrors the limits in helper/desk_x11_helper.py. */
export const X11_LIMITS = {
  maxElements: 500,
  maxText: 20_000,
  /** Clipboard text, in UTF-8 bytes. */
  maxClipboardBytes: 64 * 1024,
  /** Pixels per wheel step for `scroll`. */
  scrollStepPixels: 100,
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
}

const fail = (code: DeskErrorCode, message: string): DeskBackendResult => ({
  ok: false,
  error: { code, message },
});

/** Most approved apps a scope may hold (the meta accepts 64). */
const MAX_SCOPE_APPS = 64;
/** Longest app name in a scope. */
const MAX_SCOPE_APP = 200;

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
  }
}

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

export class X11DeskBackend implements DeskBackend {
  readonly kind = "x11";
  readonly actions: readonly DeskActionType[] = X11_ACTIONS;
  /** Honours the desk meta's `context.appScope` (BOFF-18156). */
  readonly enforcesAppScope = true;

  private helper: X11Helper | null = null;
  private starting: Promise<X11Helper> | null = null;
  private closed = false;
  private readonly env: Record<string, string>;

  constructor(private readonly options: X11DeskOptions) {
    this.env = deskEnv(options.display, options.env ?? process.env);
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
    context: { deskId: string; signal: AbortSignal; paths: ConfinedPaths },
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
          return await this.screenAction(action, context.signal, scope);
        }
      }
    } catch (err) {
      if (err instanceof HelperError) return fail(err.code, err.message);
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
    const starting = this.starting;
    this.starting = null;
    this.helper?.kill();
    this.helper = null;
    if (starting) {
      try {
        (await starting).kill();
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
      })
        .then((helper) => {
          if (this.closed) {
            helper.kill();
            throw new X11UnavailableError("the X11 desk is stopped");
          }
          this.helper = helper;
          return helper;
        })
        .finally(() => {
          this.starting = null;
        });
    }
    return this.starting;
  }

  private async screenAction(
    action: Exclude<DeskAction, { type: "read_file" | "write_file" | "shell" }>,
    signal: AbortSignal,
    scope: HelperScope | undefined,
  ): Promise<DeskBackendResult> {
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
        await call("type", {
          text: action.text,
          ...(action.target ? { target: targetArg(action.target) } : {}),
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

      default:
        return fail("DESK_OFFLINE", `an X11 desk cannot ${action.type}`);
    }
  }
}
