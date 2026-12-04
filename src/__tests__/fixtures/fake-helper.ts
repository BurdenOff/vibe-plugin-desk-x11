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
 *
 * Requests: `fail` answers TARGET_NOT_FOUND, `deny` LOCAL_CONSENT_OFF (an
 * app-scope refusal), `weird` answers an unknown
 * code, `hang` never answers, `die` exits, `noise` sends junk lines before
 * answering; every other op echoes its request back. `screenshot` returns
 * a PNG signature, unmasked in no-atspi mode. `active_app` answers the JSON
 * in FAKE_ACTIVE_APP (default: Mousepad, instance mousepad).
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

if (mode === "ready" || mode in UNMASKED) {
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
    switch (req.op) {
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
      default:
        write({ id: req.id, ok: true, echo: req });
    }
  }
});
process.stdin.on("end", () => process.exit(0));
