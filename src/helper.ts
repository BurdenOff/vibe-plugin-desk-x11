/**
 * The persistent X connection: one control-server process per desk
 * (`helper/desk_x11_helper.py`), started once and spoken to over stdin and
 * stdout with one JSON object per line.
 *
 * Spike 1 (BOFF-16204) measured 194-372 ms per action when `import` and
 * `xdotool` were started for every action. The helper keeps the X
 * connection, the keyboard map and the AT-SPI registry open between actions,
 * so a click costs about a millisecond.
 *
 * The helper also sends event lines of its own, without an id (S-16567):
 * the kill hotkey, the person's own input while `watch_input` is on, and
 * notices (see {@link HelperEvent}).
 *
 * Requests run one at a time, in order. A request whose signal aborts is
 * answered at once with an error; if the helper has not answered it within
 * `abortGraceMs` either, the helper is presumed stuck and is killed, and the
 * backend starts a fresh one on the next action.
 */
import { spawn, type ChildProcess } from "node:child_process";
import { existsSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import {
  type DeskProviderRecordInput,
  parseDeskProviderRecordInput,
  resolveDeskFieldSecret,
} from "@vibecontrols/plugin-sdk/desk";

/**
 * Error codes the helper may answer with. Anything else reads as
 * DESK_OFFLINE. LOCAL_CONSENT_OFF is an app-scope refusal (BOFF-18156).
 * DESK_UNAVAILABLE (a locked screen) and UNSUPPORTED_ON_DESK come only from
 * the desk contract v3 operations (P2-05x), so a version 2 caller of the
 * version 2 operations never sees them.
 */
export type HelperErrorCode =
  | "TARGET_NOT_FOUND"
  | "LOCAL_CONSENT_OFF"
  | "DESK_OFFLINE"
  | "DESK_UNAVAILABLE"
  | "UNSUPPORTED_ON_DESK"
  | "UNEXPECTED_WINDOW";

const HELPER_ERROR_CODES: ReadonlySet<string> = new Set<HelperErrorCode>([
  "TARGET_NOT_FOUND",
  "LOCAL_CONSENT_OFF",
  "DESK_UNAVAILABLE",
  "UNSUPPORTED_ON_DESK",
  "UNEXPECTED_WINDOW",
]);

/** Longest `detail` the backend passes on (keys and values are the helper's). */
const MAX_DETAIL_KEYS = 8;

/** A failed request, with the code the desk result should carry. */
export class HelperError extends Error {
  constructor(
    readonly code: HelperErrorCode,
    message: string,
    /** Contract v3 `error.detail`, e.g. `{ matches: 0 }`. */
    readonly detail?: Record<string, unknown>,
  ) {
    super(message);
    this.name = "HelperError";
  }
}

/**
 * The helper's `detail`: only numbers, booleans and short strings, at most
 * {@link MAX_DETAIL_KEYS} keys, so a reply cannot smuggle a large value
 * into a result.
 */
export function readDetail(
  value: unknown,
): Record<string, unknown> | undefined {
  if (!isRecord(value)) return undefined;
  const out: Record<string, unknown> = {};
  for (const [key, item] of Object.entries(value).slice(0, MAX_DETAIL_KEYS)) {
    if (
      typeof item === "number" ||
      typeof item === "boolean" ||
      (typeof item === "string" && item.length <= 64)
    ) {
      out[key] = item;
    }
  }
  return Object.keys(out).length > 0 ? out : undefined;
}

/** The helper could not start: no display, no python3-xlib, no XTEST. */
export class X11UnavailableError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "X11UnavailableError";
  }
}

export interface HelperInfo {
  width: number;
  height: number;
  /** True when snapshots, refs and secret masking are available. */
  atspi: boolean;
  /** Why AT-SPI is unavailable, when it is. */
  atspiError?: string;
}

export type HelperReply = Record<string, unknown>;

/** A line the helper sends on its own, not as an answer (S-16567, BOFF-19528). */
export type HelperEvent =
  | {
      /** The person pressed the kill hotkey Ctrl+Alt+Shift+K or the recording Stop button. */
      event: "kill";
      source: "hotkey" | "recording-stop";
    }
  | {
      /**
       * The person's own input while `watch_input` is on. Input from the
       * XTEST devices (every injected event, this helper's own included) is
       * never reported.
       */
      event: "input";
      kind: "pointer" | "keyboard";
    }
  | {
      /**
       * Detailed local user input while native recording (`record_start`) is on
       * (BOFF-19528). Always validated via `parseDeskProviderRecordInput`.
       */
      event: "record";
      input: DeskProviderRecordInput;
      /** Optional recording session generation used to drop stale buffered frames. */
      generation?: number;
    }
  | {
      /** Something the person should know, for example a taken kill hotkey. */
      event: "notice";
      message: string;
    };

/** The event in a protocol line, or null when the line is not one. */
export function parseHelperEvent(
  line: Record<string, unknown>,
): HelperEvent | null {
  if ("id" in line) return null;
  if (line["event"] === "kill") {
    return {
      event: "kill",
      source: line["source"] === "recording-stop" ? "recording-stop" : "hotkey",
    };
  }
  if (
    line["event"] === "input" &&
    (line["kind"] === "pointer" || line["kind"] === "keyboard")
  ) {
    return { event: "input", kind: line["kind"] };
  }
  if (line["event"] === "record") {
    const rawGen = line["generation"];
    if (
      rawGen !== undefined &&
      (typeof rawGen !== "number" ||
        !Number.isSafeInteger(rawGen) ||
        rawGen < 1)
    ) {
      return null;
    }
    const parsed = parseDeskProviderRecordInput(line["input"]);
    if (!parsed.ok) return null;
    let input: DeskProviderRecordInput = parsed.value;
    if (input.kind === "text") {
      const secret = resolveDeskFieldSecret(input);
      if (secret !== "plain") {
        // Enforce boundary invariant: never forward unredacted text unless explicitly verified "plain" (M3).
        input = { ...input, text: "\u2022", fieldSecret: secret };
      }
    }
    return {
      event: "record",
      input,
      ...(rawGen !== undefined ? { generation: rawGen } : {}),
    };
  }
  if (line["event"] === "notice" && typeof line["message"] === "string") {
    return { event: "notice", message: line["message"].slice(0, 500) };
  }
  return null;
}

export interface HelperOptions {
  /** The command that starts the helper, e.g. ["/usr/bin/python3", "-I", "<script>"]. */
  command: readonly string[];
  /** Environment of the helper process (DISPLAY at least). */
  env: Record<string, string>;
  /** How long the helper may take to connect and say it is ready. */
  startTimeoutMs?: number;
  /** After an abort, how long to wait for the late answer before killing the helper. */
  abortGraceMs?: number;
  /** Called for every event line (kill hotkey, the person's input, notices). */
  onEvent?: (event: HelperEvent) => void;
  /**
   * Called once when a helper that had started exits, for whatever reason
   * (stopped after an aborted input action, crashed, killed as stuck). Not
   * called for a helper that never became ready.
   */
  onExit?: () => void;
}

/**
 * Operations that send input to the screen. When one is aborted the helper is
 * stopped at once instead of after `abortGraceMs` (S-16567).
 */
export const INPUT_OPS: ReadonlySet<string> = new Set([
  "click",
  "type",
  "key",
  "scroll",
]);

export const HELPER_LIMITS = {
  startTimeoutMs: 15_000,
  abortGraceMs: 2_000,
  /** Longest stderr kept for an error message. */
  maxStderr: 2_000,
  /** Longest reply line accepted (a 4K screenshot is about 12 MB of base64). */
  maxLineBytes: 64 * 1024 * 1024,
} as const;

/** Where the packaged helper script is, from `src/` and from `dist/`. */
export function helperScriptPath(
  from: string = dirname(fileURLToPath(import.meta.url)),
): string {
  const candidates = [
    join(from, "..", "helper", "desk_x11_helper.py"),
    join(from, "helper", "desk_x11_helper.py"),
  ];
  return candidates.find((p) => existsSync(p)) ?? candidates[0]!;
}

interface Pending {
  resolve: (reply: HelperReply) => void;
  reject: (err: Error) => void;
  settled: boolean;
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);

export class X11Helper {
  private child: ChildProcess | null = null;
  private nextId = 1;
  private readonly pending = new Map<number, Pending>();
  private buffered: Buffer[] = [];
  private bufferedBytes = 0;
  private stderr = "";
  private exited = false;
  private exitWaiters: Array<() => void> = [];
  private infoValue: HelperInfo | null = null;
  private onReady: ((line: Record<string, unknown>) => void) | null = null;

  private constructor(private readonly options: HelperOptions) {}

  /** Start the helper and wait until it holds an X connection. */
  static async start(options: HelperOptions): Promise<X11Helper> {
    const helper = new X11Helper(options);
    await helper.launch();
    return helper;
  }

  get info(): HelperInfo {
    if (!this.infoValue) throw new Error("the helper has not started");
    return this.infoValue;
  }

  /** False once the process exited or was stopped. */
  get alive(): boolean {
    return !this.exited;
  }

  private launch(): Promise<void> {
    const [command, ...args] = this.options.command;
    if (!command) {
      return Promise.reject(new X11UnavailableError("no helper command"));
    }
    return new Promise<void>((resolve, reject) => {
      let done = false;
      const finish = (err?: Error) => {
        if (done) return;
        done = true;
        clearTimeout(timer);
        this.onReady = null;
        if (err) {
          this.kill();
          reject(err);
        } else {
          resolve();
        }
      };
      const timer = setTimeout(
        () =>
          finish(
            new X11UnavailableError(
              `the X11 desk helper did not start within ${this.options.startTimeoutMs ?? HELPER_LIMITS.startTimeoutMs}ms`,
            ),
          ),
        this.options.startTimeoutMs ?? HELPER_LIMITS.startTimeoutMs,
      );

      this.onReady = (line) => {
        if (typeof line["fatal"] === "string") {
          finish(new X11UnavailableError(line["fatal"]));
          return;
        }
        if (line["ready"] !== true) {
          finish(
            new X11UnavailableError("the X11 desk helper sent no ready line"),
          );
          return;
        }
        this.infoValue = {
          width: Number(line["width"]),
          height: Number(line["height"]),
          atspi: line["atspi"] === true,
          ...(typeof line["atspiError"] === "string"
            ? { atspiError: line["atspiError"] }
            : {}),
        };
        finish();
      };

      let child: ChildProcess;
      try {
        child = spawn(command, args, {
          env: this.options.env,
          stdio: ["pipe", "pipe", "pipe"],
        });
      } catch (err) {
        finish(
          new X11UnavailableError(
            `cannot start the X11 desk helper: ${err instanceof Error ? err.message : String(err)}`,
          ),
        );
        return;
      }
      this.child = child;
      child.stdout?.on("data", (chunk: Buffer) => this.onData(chunk));
      child.stderr?.on("data", (chunk: Buffer) => {
        this.stderr = (this.stderr + chunk.toString("utf8")).slice(
          -HELPER_LIMITS.maxStderr,
        );
      });
      child.stdin?.on("error", () => {
        /* reported through the exit handler */
      });
      child.on("error", (err) => {
        this.exited = true;
        finish(
          new X11UnavailableError(
            `cannot start the X11 desk helper (${command}): ${err.message}`,
          ),
        );
        this.failAll("the X11 desk helper failed");
      });
      child.on("exit", (code, signal) => {
        this.exited = true;
        this.notifyExitWaiters();
        const reason = this.stderr.trim().split("\n").pop()?.slice(0, 300);
        finish(
          new X11UnavailableError(
            `the X11 desk helper exited (${signal ?? `code ${code}`})${reason ? `: ${reason}` : ""}`,
          ),
        );
        this.failAll(
          "the X11 desk helper stopped; it restarts on the next action",
        );
        if (this.infoValue) {
          try {
            this.options.onExit?.();
          } catch {
            // The listener's failure must not hide the exit.
          }
        }
      });
    });
  }

  private onData(chunk: Buffer): void {
    let start = 0;
    let newline = chunk.indexOf(10);
    while (newline !== -1) {
      const part = chunk.subarray(start, newline);
      if (this.bufferedBytes + part.length > HELPER_LIMITS.maxLineBytes) {
        this.buffered = [];
        this.bufferedBytes = 0;
        this.failAll("the X11 desk helper sent an oversized reply");
        this.kill();
        return;
      }
      this.buffered.push(part);
      const line = Buffer.concat(this.buffered).toString("utf8");
      this.buffered = [];
      this.bufferedBytes = 0;
      this.onLine(line);
      start = newline + 1;
      newline = chunk.indexOf(10, start);
    }
    if (start < chunk.length) {
      this.buffered.push(chunk.subarray(start));
      this.bufferedBytes += chunk.length - start;
      if (this.bufferedBytes > HELPER_LIMITS.maxLineBytes) {
        this.buffered = [];
        this.bufferedBytes = 0;
        this.failAll("the X11 desk helper sent an oversized reply");
        this.kill();
      }
    }
  }

  private onLine(line: string): void {
    if (!line.trim()) return;
    let parsed: unknown;
    try {
      parsed = JSON.parse(line);
    } catch {
      return; // not protocol output; ignored
    }
    if (!isRecord(parsed)) return;
    // Events can come before the ready line too (a notice that the kill
    // hotkey is taken, from the controls thread).
    const event = parseHelperEvent(parsed);
    if (event) {
      try {
        this.options.onEvent?.(event);
      } catch {
        // A listener's failure must not stop the helper's replies.
      }
      return;
    }
    if (this.onReady) {
      this.onReady(parsed);
      return;
    }
    const id = parsed["id"];
    if (typeof id !== "number") return;
    const entry = this.pending.get(id);
    if (!entry) return;
    this.pending.delete(id);
    if (entry.settled) return;
    entry.settled = true;
    if (parsed["ok"] === true) {
      const reply: HelperReply = { ...parsed };
      delete reply["id"];
      delete reply["ok"];
      entry.resolve(reply);
      return;
    }
    const raw = parsed["code"];
    const code: HelperErrorCode =
      typeof raw === "string" && HELPER_ERROR_CODES.has(raw)
        ? (raw as HelperErrorCode) // checked against the set just above
        : "DESK_OFFLINE";
    const message =
      typeof parsed["message"] === "string"
        ? parsed["message"]
        : "the X11 desk helper refused the request";
    entry.reject(new HelperError(code, message, readDetail(parsed["detail"])));
  }

  private failAll(message: string): void {
    for (const [id, entry] of this.pending) {
      this.pending.delete(id);
      if (!entry.settled) {
        entry.settled = true;
        entry.reject(new HelperError("DESK_OFFLINE", message));
      }
    }
  }

  /** Send one request. Rejects with HelperError on a refusal or a dead helper. */
  request(
    op: string,
    args: Record<string, unknown> = {},
    signal?: AbortSignal,
  ): Promise<HelperReply> {
    const child = this.child;
    if (this.exited || !child?.stdin) {
      return Promise.reject(
        new HelperError("DESK_OFFLINE", "the X11 desk helper is not running"),
      );
    }
    if (signal?.aborted) {
      return Promise.reject(
        new HelperError("DESK_OFFLINE", "the action was aborted"),
      );
    }
    const id = this.nextId++;
    return new Promise<HelperReply>((resolve, reject) => {
      const entry: Pending = { resolve, reject, settled: false };
      this.pending.set(id, entry);
      if (signal) {
        const onAbort = () => {
          if (entry.settled) return;
          entry.settled = true;
          reject(new HelperError("DESK_OFFLINE", "the action was aborted"));
          // An aborted input action (the kill switch, the person taking control,
          // a cancelled request) must stop now: the helper runs one request at a
          // time and would keep sending the rest of the keystrokes or clicks
          // until it finished. Stopping the helper stops them at once; the next
          // action starts a fresh one (S-16567).
          if (INPUT_OPS.has(op)) {
            this.failAll(
              "the X11 desk helper was stopped: an input action was aborted",
            );
            this.kill();
            return;
          }
          // A helper that never answers is stuck (a hung AT-SPI call, say).
          const timer = setTimeout(() => {
            if (this.pending.has(id)) {
              this.failAll("the X11 desk helper stopped answering");
              this.kill();
            }
          }, this.options.abortGraceMs ?? HELPER_LIMITS.abortGraceMs);
          timer.unref?.();
        };
        signal.addEventListener("abort", onAbort, { once: true });
      }
      child.stdin?.write(`${JSON.stringify({ ...args, op, id })}\n`);
    });
  }

  private notifyExitWaiters(): void {
    for (const resolve of this.exitWaiters.splice(0)) resolve();
  }

  /** Stop the helper. Pending requests fail with DESK_OFFLINE. */
  kill(): void {
    this.exited = true;
    this.failAll("the X11 desk helper was stopped");
    const child = this.child;
    if (child && child.exitCode === null && child.signalCode === null) {
      child.stdin?.end();
      child.kill("SIGTERM");
      const timer = setTimeout(() => {
        if (child.exitCode === null && child.signalCode === null) {
          child.kill("SIGKILL");
        }
      }, 1_000);
      timer.unref?.();
    } else {
      this.notifyExitWaiters();
    }
  }

  /** True only when the underlying OS child process is confirmed exited (H2). */
  hasExited(): boolean {
    return (
      this.child === null ||
      this.child.exitCode !== null ||
      this.child.signalCode !== null
    );
  }

  /**
   * Stop the helper and wait up to `timeoutMs` for confirmed OS process exit,
   * escalating SIGTERM -> SIGKILL within the deadline. Returns `true` when exit
   * was confirmed before the deadline (M8).
   */
  async killAndWait(timeoutMs = 1_500): Promise<boolean> {
    const child = this.child;
    const isRunning = () =>
      child !== null && child.exitCode === null && child.signalCode === null;
    this.kill();
    if (!isRunning()) return true;
    const killAfterMs = Math.max(50, Math.min(400, Math.floor(timeoutMs / 2)));
    const sigkillTimer = setTimeout(() => {
      if (isRunning()) {
        child?.kill("SIGKILL");
      }
    }, killAfterMs);
    sigkillTimer.unref?.();
    return new Promise<boolean>((resolve) => {
      const done = () => {
        clearTimeout(timer);
        clearTimeout(sigkillTimer);
        resolve(!isRunning());
      };
      const timer = setTimeout(done, timeoutMs);
      timer.unref?.();
      this.exitWaiters.push(done);
    });
  }
}
