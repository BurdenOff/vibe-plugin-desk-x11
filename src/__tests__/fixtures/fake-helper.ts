/**
 * A stand-in for helper/desk_x11_helper.py that speaks the same line
 * protocol, for the unit tests. FAKE_MODE picks its behaviour:
 *
 *   ready (default)  answers every request (see below)
 *   no-atspi         like ready, but without AT-SPI
 *   fatal            prints a fatal line and exits 2
 *   silent           never says it is ready
 *   exit             exits at once without a word
 *   not-ready        sends a first line that is neither ready nor fatal
 *   truncated        like ready, but screenshots report a truncated mask walk
 *   blank-unmasked   like ready, but screenshots report an empty unmasked reason
 *   notice-first     like ready, but sends a notice event before the ready line
 *
 * Requests: `fail` answers TARGET_NOT_FOUND, `deny` LOCAL_CONSENT_OFF (an
 * app-scope refusal), `weird` answers an unknown
 * code, `hang` never answers, `die` exits, `noise` sends junk lines before
 * answering; every other op echoes its request back. `screenshot` returns
 * a PNG signature, unmasked in no-atspi mode. `active_app` answers the JSON
 * in FAKE_ACTIVE_APP (default: Mousepad, instance mousepad).
 *
 * Desk contract v3 (P2-05x): a request whose target is the ref `missing`
 * answers TARGET_NOT_FOUND with `detail.matches = 0`. `session` reports
 * FAKE_LOCKED ("1": locked). `list_windows` answers the JSON array in
 * FAKE_WINDOWS (default: one Mousepad window; none on the first call with
 * FAKE_NEW_WINDOW=1), `tree` up to `maxNodes` of
 * three nodes, `get` "OK" (or FAKE_GET_VALUE as JSON), `highlight` one
 * match, `window_state` one window in the asked state, `close_app` closed 1,
 * and `locked` answers DESK_UNAVAILABLE.
 *
 * Own-machine safety (S-16567): `indicator` records its state on stderr,
 * `watch_input` answers `watching`, and `events` sends event lines (the kill
 * hotkey, the person's pointer and keyboard input, a notice, and lines that
 * are not events) before answering.
 */
const mode = process.env.FAKE_MODE ?? "ready";

const write = (value: unknown) =>
  process.stdout.write(`${JSON.stringify(value)}\n`);

if (mode === "fatal") {
  write({ fatal: "no X display: DISPLAY is not set" });
  process.exit(2);
}
if (mode === "exit") {
  process.stderr.write("Traceback: boom\n");
  process.exit(3);
}
if (mode === "not-ready") {
  write({ hello: true });
}
const UNMASKED: Record<string, string> = {
  "no-atspi": "AT-SPI is unavailable",
  truncated:
    "the accessibility tree has more than 100000 nodes, so some secret fields may not be masked",
  "blank-unmasked": "  ",
};

if (mode === "notice-first") {
  // The controls thread can speak before the main thread says it is ready.
  write({ event: "notice", message: "the kill hotkey is taken" });
}
if (mode === "ready" || mode === "notice-first" || mode in UNMASKED) {
  write({
    ready: true,
    width: 1280,
    height: 800,
    atspi: mode !== "no-atspi",
    ...(mode === "no-atspi"
      ? { atspiError: "AT-SPI bindings are not installed" }
      : {}),
  });
}

const PNG = Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]).toString("base64");
let clipboard = "";
let buffer = "";
let listCalls = 0;

const BOUNDS = { x: 10, y: 20, w: 300, h: 200 };
const DEFAULT_MATCH_WINDOW = {
  app: "Mousepad",
  title: "Untitled 1 - Mousepad",
  processName: "mousepad",
  className: "Mousepad",
};
let recordingInput = false;
let recordGen: number | null = null;
const completedPickIds = new Set<number>();
let pendingPick: {
  id: number;
  pickId: number | null;
  timer: ReturnType<typeof setTimeout>;
} | null = null;
const DEFAULT_WINDOWS = [
  {
    ref: "w4194305",
    app: "Mousepad",
    instance: "mousepad",
    title: "Untitled 1 - Mousepad",
    pid: process.pid,
    bounds: BOUNDS,
    state: "normal",
    focused: true,
  },
];
const TREE = [
  {
    ref: "e1",
    role: "frame",
    name: "Untitled 1",
    enabled: true,
    visible: true,
    bounds: BOUNDS,
    depth: 0,
  },
  {
    ref: "e2",
    role: "text",
    value: "hello",
    enabled: true,
    visible: true,
    bounds: BOUNDS,
    depth: 1,
    parentRef: "e1",
  },
  {
    ref: "e3",
    role: "push button",
    name: "OK",
    enabled: true,
    visible: true,
    bounds: BOUNDS,
    depth: 1,
    parentRef: "e1",
  },
];

const targetRef = (req: Record<string, unknown>): unknown => {
  const target = req["target"];
  return typeof target === "object" && target !== null
    ? (target as Record<string, unknown>)["ref"]
    : undefined;
};

process.stdin.on("data", (chunk: Buffer) => {
  buffer += chunk.toString("utf8");
  let newline = buffer.indexOf("\n");
  while (newline !== -1) {
    const line = buffer.slice(0, newline);
    buffer = buffer.slice(newline + 1);
    newline = buffer.indexOf("\n");
    const req = JSON.parse(line) as Record<string, unknown> & {
      id: number;
      op: string;
    };
    if (req.op !== "find" && targetRef(req) === "missing") {
      write({
        id: req.id,
        ok: false,
        code: "TARGET_NOT_FOUND",
        message: "ref missing is unknown; take a snapshot first",
        detail: { matches: 0 },
      });
      continue;
    }
    // FAKE_HANG_INPUT=1: input operations never answer, like a long typing
    // action that is still running (S-16567).
    if (
      process.env.FAKE_HANG_INPUT === "1" &&
      ["click", "type", "key", "scroll"].includes(String(req.op))
    ) {
      continue;
    }
    switch (req.op) {
      case "session":
        write({
          id: req.id,
          ok: true,
          display: ":99",
          width: 1280,
          height: 800,
          scale: 1.5,
          locked: process.env.FAKE_LOCKED === "1",
          atspi: mode !== "no-atspi",
        });
        break;
      case "locked":
        write({
          id: req.id,
          ok: false,
          code: "DESK_UNAVAILABLE",
          message: "the screen is locked (xscreensaver)",
          detail: { reason: "locked", big: "x".repeat(100) },
        });
        break;
      case "list_windows":
        listCalls++;
        write({
          id: req.id,
          ok: true,
          // FAKE_NEW_WINDOW=1: no window on the first call (the app is not running yet).
          windows:
            process.env.FAKE_NEW_WINDOW === "1" && listCalls === 1
              ? []
              : (JSON.parse(
                  process.env.FAKE_WINDOWS ?? JSON.stringify(DEFAULT_WINDOWS),
                ) as unknown),
          truncated: false,
          echo: req,
        });
        break;
      case "tree": {
        const max =
          typeof req["maxNodes"] === "number" ? req["maxNodes"] : 2000;
        write({
          id: req.id,
          ok: true,
          nodes: [...TREE, { ref: "bad" }].slice(0, max),
          truncated: max < TREE.length,
          window: DEFAULT_WINDOWS[0],
          echo: req,
        });
        break;
      }
      case "find":
        if (targetRef(req) === "missing") {
          write({ id: req.id, ok: true, matches: [], truncated: false });
          break;
        }
        write({
          id: req.id,
          ok: true,
          matches: process.env.FAKE_FIND_MATCHES
            ? (JSON.parse(process.env.FAKE_FIND_MATCHES) as unknown)
            : [
                {
                  ref: String(targetRef(req) ?? "e1"),
                  role: "push button",
                  name: "OK",
                  enabled: true,
                  visible: true,
                  bounds: BOUNDS,
                  window: DEFAULT_MATCH_WINDOW,
                },
              ],
          truncated: process.env.FAKE_FIND_TRUNCATED === "1",
          echo: req,
        });
        break;
      case "type": {
        const expected = req["expectedWindow"] as
          | { app?: string; processName?: string; windowTitle?: string }
          | undefined;
        if (expected !== undefined) {
          if (process.env.FAKE_LOCKED === "1") {
            write({
              id: req.id,
              ok: false,
              code: "UNEXPECTED_WINDOW",
              message: "the screen is locked (xscreensaver)",
              detail: { reason: "locked" },
            });
            break;
          }
          const actual = JSON.parse(
            process.env.FAKE_EXPECTED_ACTUAL ??
              JSON.stringify(DEFAULT_MATCH_WINDOW),
          ) as {
            app?: string;
            processName?: string;
            title?: string;
          } | null;
          const appOk =
            actual !== null &&
            typeof actual.app === "string" &&
            actual.app.toLowerCase() === String(expected.app).toLowerCase();
          const procOk =
            actual !== null &&
            typeof actual.processName === "string" &&
            actual.processName.toLowerCase() ===
              String(expected.processName).toLowerCase();
          const titleOk =
            expected.windowTitle === undefined ||
            (actual !== null &&
              typeof actual.title === "string" &&
              actual.title.toLowerCase() ===
                expected.windowTitle.toLowerCase());
          if (!appOk || !procOk || !titleOk) {
            write({
              id: req.id,
              ok: false,
              code: "UNEXPECTED_WINDOW",
              message: `active window mismatch: expected ${expected.app}/${expected.processName}`,
            });
            break;
          }
        }
        write({
          id: req.id,
          ok: true,
          typed: String(req["text"] ?? "").length,
          echo: req,
        });
        break;
      }
      case "get":
        write({
          id: req.id,
          ok: true,
          value: JSON.parse(process.env.FAKE_GET_VALUE ?? '"OK"') as unknown,
        });
        break;
      case "highlight":
        write({
          id: req.id,
          ok: true,
          matches: [
            {
              ref: String(targetRef(req) ?? "w4194305"),
              role: "push button",
              name: "OK",
              enabled: true,
              visible: true,
              bounds: BOUNDS,
            },
            { ref: 7 },
          ],
        });
        break;
      case "window_state":
        write({
          id: req.id,
          ok: true,
          windows: [{ ...DEFAULT_WINDOWS[0], state: req["state"] }],
        });
        break;
      case "close_app":
        write({ id: req.id, ok: true, closed: 1, echo: req });
        break;
      case "hang":
        break;
      case "die":
        process.exit(1);
        break;
      case "noise":
        process.stdout.write("not json\n[1,2]\n\n");
        write({ id: 99_999, ok: true });
        write({ id: "x", ok: true });
        write({ id: req.id, ok: true, noisy: true });
        break;
      case "fail":
        write({
          id: req.id,
          ok: false,
          code: "TARGET_NOT_FOUND",
          message: "ref e9 is unknown",
        });
        break;
      case "deny":
        write({
          id: req.id,
          ok: false,
          code: "LOCAL_CONSENT_OFF",
          message: "app 'XTerm' is not on the allow list",
        });
        break;
      case "weird":
        write({ id: req.id, ok: false, code: "SOMETHING_ELSE" });
        break;
      case "screenshot":
        write({
          id: req.id,
          ok: true,
          png: PNG,
          ...(mode in UNMASKED ? { unmasked: UNMASKED[mode] } : { masked: 0 }),
        });
        break;
      case "snapshot":
        write({
          id: req.id,
          ok: true,
          snapshot: {
            elements: [{ ref: "e1", role: "push button", name: "OK" }],
          },
          text: "OK",
        });
        break;
      case "clipboard_set":
        clipboard = String(req["text"]);
        write({ id: req.id, ok: true, length: clipboard.length });
        break;
      case "clipboard_get":
        write({ id: req.id, ok: true, text: clipboard });
        break;
      case "active_app":
        write({
          id: req.id,
          ok: true,
          app: JSON.parse(
            process.env.FAKE_ACTIVE_APP ??
              '{"name":"Mousepad","instance":"mousepad"}',
          ) as unknown,
        });
        break;
      case "focus_window":
        write({ id: req.id, ok: true, title: `${String(req["app"])} window` });
        break;
      case "indicator":
        process.stderr.write(`indicator ${JSON.stringify(req["state"])}\n`);
        write({ id: req.id, ok: true });
        break;
      case "recording":
        if (process.env.FAKE_RECORDING_FAIL === "1" && req["state"] !== null) {
          write({
            id: req.id,
            ok: false,
            code: "DESK_OFFLINE",
            message: "recording overlay failed",
          });
          break;
        }
        process.stderr.write(`recording ${JSON.stringify(req["state"])}\n`);
        write({ id: req.id, ok: true });
        break;
      case "watch_input":
        write({ id: req.id, ok: true, watching: req["on"] });
        break;
      case "record_start":
        if (process.env.FAKE_RECORD_FAIL === "1") {
          write({
            id: req.id,
            ok: false,
            code: "DESK_OFFLINE",
            message: "XInput2 unavailable",
          });
          break;
        }
        recordingInput = true;
        recordGen =
          typeof req["generation"] === "number" ? req["generation"] : 1;
        write({ id: req.id, ok: true, recording: true });
        break;
      case "record_stop":
        recordingInput = false;
        recordGen = null;
        write({ id: req.id, ok: true, recording: false });
        break;
      case "emit_record":
        if (recordingInput || req["force"] === true) {
          const gen =
            req["omitGeneration"] === true
              ? undefined
              : req["generation"] !== undefined
                ? req["generation"]
                : (recordGen ?? undefined);
          write({
            event: "record",
            input: req["input"],
            ...(gen !== undefined ? { generation: gen } : {}),
          });
        }
        write({ id: req.id, ok: true });
        break;
      case "emit_kill":
        write({
          event: "kill",
          source: req["source"] ?? "hotkey",
        });
        write({ id: req.id, ok: true });
        break;
      case "pick_point": {
        if (process.env.FAKE_PICK_RESULT !== undefined) {
          write({
            id: req.id,
            ok: true,
            point: JSON.parse(process.env.FAKE_PICK_RESULT) as unknown,
          });
          break;
        }
        if (pendingPick) {
          write({ id: req.id, ok: true, point: null });
          break;
        }
        const timeoutMs =
          typeof req["timeoutMs"] === "number" ? req["timeoutMs"] : 5_000;
        const pickId = req.id;
        const clientPickId =
          typeof req["pickId"] === "number" &&
          Number.isSafeInteger(req["pickId"]) &&
          req["pickId"] >= 1
            ? req["pickId"]
            : null;
        const timer = setTimeout(() => {
          if (pendingPick?.id === pickId) {
            if (pendingPick.pickId !== null) {
              completedPickIds.add(pendingPick.pickId);
            }
            pendingPick = null;
            write({ id: pickId, ok: true, point: null });
          }
        }, timeoutMs);
        pendingPick = { id: pickId, pickId: clientPickId, timer };
        break;
      }
      case "pick_cancel": {
        if (process.env.FAKE_PICK_CANCEL_FAIL === "1") {
          write({ id: req.id, ok: true, cancelled: false });
          break;
        }
        const wanted = req["pickId"];
        if (
          typeof wanted !== "number" ||
          !Number.isSafeInteger(wanted) ||
          wanted < 1
        ) {
          write({ id: req.id, ok: true, cancelled: false });
          break;
        }
        if (pendingPick && pendingPick.pickId === wanted) {
          clearTimeout(pendingPick.timer);
          const pickId = pendingPick.id;
          completedPickIds.add(wanted);
          pendingPick = null;
          write({ id: pickId, ok: true, point: null });
          write({ id: req.id, ok: true, cancelled: true });
          break;
        }
        if (completedPickIds.has(wanted)) {
          write({
            id: req.id,
            ok: true,
            cancelled: true,
            alreadyCompleted: true,
          });
          break;
        }
        write({ id: req.id, ok: true, cancelled: false });
        break;
      }
      case "complete_pick":
        if (pendingPick) {
          clearTimeout(pendingPick.timer);
          const pickId = pendingPick.id;
          if (pendingPick.pickId !== null) {
            completedPickIds.add(pendingPick.pickId);
          }
          pendingPick = null;
          write({ id: pickId, ok: true, point: req["point"] ?? null });
        }
        write({ id: req.id, ok: true });
        break;
      case "events":
        write({ event: "kill", source: "hotkey" });
        write({ event: "input", kind: "pointer" });
        write({ event: "input", kind: "keyboard" });
        write({ event: "input", kind: "touch" });
        write({ event: "notice", message: "the kill hotkey is taken" });
        write({ event: "notice" });
        write({ event: "unknown" });
        write({ id: 999_999, event: "kill" });
        write({ id: req.id, ok: true });
        break;
      default:
        write({ id: req.id, ok: true, echo: req });
    }
  }
});
process.stdin.on("end", () => process.exit(0));
