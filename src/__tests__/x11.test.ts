/**
 * The common desk API against a real X server (BOFF-16563 definition of
 * done). Run with `bun run test:x11` (or `bun run test:x11 -- --docker`):
 * the script starts Xvfb and a session D-Bus and sets DESK_X11_TEST_DISPLAY.
 * Without that variable, as in a plain `bun test`, the suite is skipped.
 *
 * The plugin is started the way the agent starts it, the registered backend
 * is wrapped in the SDK desk guard (what `vibe-plugin-desk` does for every
 * provider), and every action goes through the guard against a small GTK
 * window (fixtures/gtk_app.py) that reports what each action did.
 */
import { afterAll, beforeAll, describe, expect, test } from "bun:test";
import { spawn, type ChildProcess } from "node:child_process";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { inflateSync } from "node:zlib";

import type { VibePlugin } from "@vibecontrols/plugin-sdk/contract";
import {
  createDeskGuard,
  type DeskAction,
  type DeskActResult,
  type DeskGuard,
} from "@vibecontrols/plugin-sdk/desk";

import { UNMASKED_WARNING, type X11DeskBackend } from "../backend.js";
import {
  createDeskX11Plugin,
  DESK_PROVIDER_TYPE,
  NoDisplayError,
} from "../index.js";
import { fakeHost, profile, startError, tempDir } from "./helpers.js";

const DISPLAY = process.env.DESK_X11_TEST_DISPLAY;

interface SnapshotElement {
  ref: string;
  role: string;
  name: string;
  bounds: { x: number; y: number; width: number; height: number };
  value?: string;
  checked?: boolean;
}
interface Snapshot {
  screen: { width: number; height: number };
  windows: Array<{ app: string; title: string }>;
  elements: SnapshotElement[];
  truncated: boolean;
}
type AppEvent = { event: string } & Record<string, unknown>;

/** The GTK window, with every event it printed. */
class TestApp {
  readonly events: AppEvent[] = [];
  private child: ChildProcess | null = null;

  async start(): Promise<void> {
    const child = spawn(
      "python3",
      [join(import.meta.dir, "fixtures", "gtk_app.py")],
      {
        env: { ...process.env, DISPLAY },
        stdio: ["ignore", "pipe", "inherit"],
      },
    );
    this.child = child;
    let buffered = "";
    child.stdout?.on("data", (chunk: Buffer) => {
      buffered += chunk.toString("utf8");
      let newline = buffered.indexOf("\n");
      while (newline !== -1) {
        this.events.push(JSON.parse(buffered.slice(0, newline)) as AppEvent);
        buffered = buffered.slice(newline + 1);
        newline = buffered.indexOf("\n");
      }
    });
    await this.waitFor((e) => e.event === "ready", 20_000);
  }

  /** Wait for an event that matches, among those not yet consumed. */
  async waitFor(
    match: (e: AppEvent) => boolean,
    timeoutMs = 5_000,
  ): Promise<AppEvent> {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      const found = this.events.find(match);
      if (found) return found;
      await Bun.sleep(25);
    }
    throw new Error(
      `the test window did not report the event in ${timeoutMs}ms`,
    );
  }

  clear(): void {
    this.events.length = 0;
  }

  stop(): void {
    this.child?.kill("SIGTERM");
  }
}

/** Decode the PNGs the helper writes (8-bit RGB, filter 0 on every row). */
function decodePng(png: Uint8Array): {
  width: number;
  height: number;
  pixel(x: number, y: number): number[];
} {
  const bytes = Buffer.from(png);
  expect([...bytes.subarray(0, 8)]).toEqual([137, 80, 78, 71, 13, 10, 26, 10]);
  let offset = 8;
  let width = 0;
  let height = 0;
  const idat: Buffer[] = [];
  while (offset < bytes.length) {
    const length = bytes.readUInt32BE(offset);
    const kind = bytes.toString("latin1", offset + 4, offset + 8);
    const data = bytes.subarray(offset + 8, offset + 8 + length);
    if (kind === "IHDR") {
      width = data.readUInt32BE(0);
      height = data.readUInt32BE(4);
    } else if (kind === "IDAT") {
      idat.push(data);
    }
    offset += 12 + length;
  }
  const raw = inflateSync(Buffer.concat(idat));
  const stride = width * 3 + 1;
  return {
    width,
    height,
    pixel: (x, y) => [
      ...raw.subarray(y * stride + 1 + x * 3, y * stride + 4 + x * 3),
    ],
  };
}

describe.skipIf(!DISPLAY)("X11 desk on a real display", () => {
  const app = new TestApp();
  let plugin: VibePlugin;
  let backend: X11DeskBackend;
  let guard: DeskGuard;
  let folder: string;
  let n = 0;

  const act = (
    action: DeskAction,
    timeoutMs = 15_000,
  ): Promise<DeskActResult> =>
    guard.act({
      deskId: "desk-x11-test",
      fencingToken: "1",
      idempotencyKey: `x11-${++n}`,
      timeoutMs,
      action,
    });

  const snapshot = async (): Promise<Snapshot> => {
    const result = await act({ type: "snapshot" });
    expect(result.ok).toBe(true);
    expect(result.provenance).toBe("UNTRUSTED");
    return result.snapshot as Snapshot;
  };

  const element = (
    snap: Snapshot,
    role: string,
    name: string,
  ): SnapshotElement => {
    const found = snap.elements.find((e) => e.role === role && e.name === name);
    if (!found) throw new Error(`no ${role} named ${name} in the snapshot`);
    return found;
  };

  beforeAll(async () => {
    await app.start();
    const { host, providers } = fakeHost();
    plugin = createDeskX11Plugin({ env: { ...process.env, DISPLAY } })(
      profile(),
    );
    await plugin.onServerStart?.({}, host);
    expect(providers).toHaveLength(1);
    expect(providers[0]!.type).toBe(DESK_PROVIDER_TYPE);
    backend = providers[0]!.provider as X11DeskBackend;
    folder = tempDir("desk-x11-ws-");
    guard = createDeskGuard(backend, { workspaceFolder: folder });
  });

  afterAll(async () => {
    await plugin?.onServerStop?.({ reason: "shutdown" });
    app.stop();
  });

  test("the plugin holds one helper with AT-SPI on", async () => {
    const info = await backend.connect();
    expect(info).toMatchObject({ width: 1280, height: 800, atspi: true });
  });

  test("snapshot lists the window's elements with refs", async () => {
    const snap = await snapshot();
    expect(snap.screen).toEqual({ width: 1280, height: 800 });
    expect(snap.windows).toContainEqual(
      expect.objectContaining({ title: "Desk X11 Test" }),
    );
    expect(snap.truncated).toBe(false);
    const name = element(snap, "text", "Name");
    expect(name.ref).toMatch(/^e\d+$/);
    expect(element(snap, "push button", "Greet").ref).toMatch(/^e\d+$/);
    expect(element(snap, "check box", "Remember me").checked).toBe(false);
    expect(element(snap, "password text", "Password").ref).toMatch(/^e\d+$/);
    expect(new Set(snap.elements.map((e) => e.ref)).size).toBe(
      snap.elements.length,
    );
  });

  test("click by ref and type reach the right widgets", async () => {
    app.clear();
    let snap = await snapshot();
    expect(
      (
        await act({
          type: "click",
          target: { by: "ref", ref: element(snap, "text", "Name").ref },
        })
      ).ok,
    ).toBe(true);
    expect((await act({ type: "type", text: "Ada" })).ok).toBe(true);
    await app.waitFor((e) => e.event === "entry" && e["text"] === "Ada");
    const greet = element(snap, "push button", "Greet");
    expect(
      (await act({ type: "click", target: { by: "ref", ref: greet.ref } })).ok,
    ).toBe(true);
    await app.waitFor((e) => e.event === "greeted" && e["text"] === "Ada");
    snap = await snapshot();
    expect(element(snap, "label", "Hello, Ada")).toBeDefined();
    expect(element(snap, "text", "Name").value).toBe("Ada");
  });

  test("type with a target focuses it first, and types non-ASCII text", async () => {
    app.clear();
    const snap = await snapshot();
    const name = element(snap, "text", "Name");
    await act({ type: "key", keys: ["Control+a", "BackSpace"] });
    const typed = await act({
      type: "type",
      target: { by: "ref", ref: name.ref },
      text: "Zoë ✓",
    });
    expect(typed.ok).toBe(true);
    await app.waitFor((e) => e.event === "entry" && e["text"] === "Zoë ✓");
  });

  test("key presses combinations and named keys", async () => {
    app.clear();
    const snap = await snapshot();
    await act({
      type: "click",
      target: { by: "ref", ref: element(snap, "text", "Name").ref },
    });
    expect((await act({ type: "key", keys: ["Control+a", "Delete"] })).ok).toBe(
      true,
    );
    await app.waitFor((e) => e.event === "entry" && e["text"] === "");
    await act({ type: "type", text: "Bob" });
    expect((await act({ type: "key", keys: ["Enter"] })).ok).toBe(true);
    await app.waitFor((e) => e.event === "activated" && e["text"] === "Bob");
    const bad = await act({ type: "key", keys: ["NoSuchKey"] });
    expect(bad.error?.code).toBe("TARGET_NOT_FOUND");
  });

  test("click toggles a check box, and the snapshot shows it", async () => {
    app.clear();
    let snap = await snapshot();
    const box = element(snap, "check box", "Remember me");
    await act({ type: "click", target: { by: "ref", ref: box.ref } });
    await app.waitFor((e) => e.event === "checked" && e["value"] === true);
    snap = await snapshot();
    expect(element(snap, "check box", "Remember me").checked).toBe(true);
  });

  test("click by point works as the fallback", async () => {
    app.clear();
    const snap = await snapshot();
    const box = element(snap, "check box", "Remember me").bounds;
    const r = await act({
      type: "click",
      target: {
        by: "point",
        x: box.x + 8,
        y: box.y + Math.floor(box.height / 2),
      },
    });
    expect(r.ok).toBe(true);
    await app.waitFor((e) => e.event === "checked" && e["value"] === false);
    const outside = await act({
      type: "click",
      target: { by: "point", x: 5000, y: 5 },
    });
    expect(outside.error?.code).toBe("TARGET_NOT_FOUND");
  });

  test("scroll over a target scrolls it", async () => {
    app.clear();
    const snap = await snapshot();
    const bar = snap.elements.find((e) => e.role === "scroll bar");
    expect(bar).toBeDefined();
    const r = await act({
      type: "scroll",
      target: { by: "ref", ref: bar!.ref },
      dx: 0,
      dy: 300,
    });
    expect(r.ok).toBe(true);
    const scrolled = await app.waitFor((e) => e.event === "scrolled");
    expect(Number(scrolled["value"])).toBeGreaterThan(0);
  });

  test("a stale or unknown ref is TARGET_NOT_FOUND", async () => {
    await snapshot();
    const r = await act({ type: "click", target: { by: "ref", ref: "e9999" } });
    expect(r.error?.code).toBe("TARGET_NOT_FOUND");
    expect(r.error?.message).toContain("take a snapshot");
  });

  test("screenshot is a full-screen PNG with the password field masked", async () => {
    let snap = await snapshot();
    await act({
      type: "type",
      target: {
        by: "ref",
        ref: element(snap, "password text", "Password").ref,
      },
      text: "hunter2",
    });
    snap = await snapshot();
    expect(element(snap, "password text", "Password").value).toBe("(hidden)");
    const shot = await act({ type: "screenshot" });
    expect(shot.ok).toBe(true);
    expect(shot.text ?? "").not.toContain(UNMASKED_WARNING);
    const image = decodePng(shot.screenshotPng!);
    expect([image.width, image.height]).toEqual([1280, 800]);
    const password = element(snap, "password text", "Password").bounds;
    const name = element(snap, "text", "Name").bounds;
    const blackIn = (b: SnapshotElement["bounds"]) => {
      let black = 0;
      let total = 0;
      for (let y = b.y; y < b.y + b.height; y += 3) {
        for (let x = b.x; x < b.x + b.width; x += 3) {
          total++;
          if (image.pixel(x, y).every((c) => c === 0)) black++;
        }
      }
      return black / total;
    };
    expect(blackIn(password)).toBe(1);
    expect(blackIn(name)).toBeLessThan(0.5);
  });

  test("focus_window and window targets find the window by WM_CLASS and title", async () => {
    const focus = await act({
      type: "focus_window",
      app: "desk-x11-test",
      title: "X11 Test",
    });
    expect(focus).toMatchObject({ ok: true, text: "Desk X11 Test" });
    const click = await act({
      type: "click",
      target: { by: "window", app: "DeskX11Test" },
    });
    expect(click.ok).toBe(true);
    const missing = await act({ type: "focus_window", app: "no-such-app" });
    expect(missing.error?.code).toBe("TARGET_NOT_FOUND");
  });

  test("activeApp reports the focused window's WM_CLASS", async () => {
    await act({ type: "focus_window", app: "desk-x11-test" });
    expect(await backend.activeApp(AbortSignal.timeout(5_000))).toEqual({
      name: "DeskX11Test",
      bundleId: "desk-x11-test",
    });
  });

  test("clipboard: the desk's copy pastes into an app, and an app's copy reads back", async () => {
    app.clear();
    await backend.writeClipboard("from the desk ✓");
    expect(await backend.readClipboard()).toBe("from the desk ✓");
    const snap = await snapshot();
    await act({
      type: "click",
      target: { by: "ref", ref: element(snap, "text", "Name").ref },
    });
    await act({ type: "key", keys: ["Control+a", "Delete", "Control+v"] });
    await app.waitFor(
      (e) => e.event === "entry" && e["text"] === "from the desk ✓",
    );
    await act({ type: "key", keys: ["Control+a", "Delete"] });
    await act({ type: "type", text: "copied by GTK" });
    await act({ type: "key", keys: ["Control+a", "Control+c"] });
    // The GTK window owns the clipboard now; the helper asks it for the text.
    const deadline = Date.now() + 5_000;
    let text = "";
    while (Date.now() < deadline && text !== "copied by GTK") {
      text = await backend.readClipboard();
      if (text !== "copied by GTK") await Bun.sleep(50);
    }
    expect(text).toBe("copied by GTK");
  });

  test("files and shell stay in the workspace folder and see the display", async () => {
    const w = await act({
      type: "write_file",
      path: "out/report.txt",
      content: "desk ok",
    });
    expect(w.ok).toBe(true);
    expect(readFileSync(join(folder, "out/report.txt"), "utf8")).toBe(
      "desk ok",
    );
    expect(
      (await act({ type: "read_file", path: "out/report.txt", maxBytes: 100 }))
        .text,
    ).toBe("desk ok");
    const sh = await act({
      type: "shell",
      command: 'echo "$DISPLAY"; cat out/report.txt',
      timeoutMs: 10_000,
    });
    expect(sh).toMatchObject({ ok: true, text: `exit 0\n${DISPLAY}\ndesk ok` });
    const escape = await act({
      type: "read_file",
      path: "/etc/passwd",
      maxBytes: 10,
    });
    expect(escape.error?.code).toBe("OUTSIDE_WORKSPACE_FOLDER");
  });

  test("actions reuse one X connection: a click costs milliseconds, not a process start", async () => {
    // Spike 1 measured 194-372 ms per action with a process per action.
    const times: number[] = [];
    for (let i = 0; i < 20; i++) {
      const started = performance.now();
      const r = await act({
        type: "click",
        target: { by: "point", x: 1000, y: 700 },
      });
      times.push(performance.now() - started);
      expect(r.ok).toBe(true);
    }
    times.sort((a, b) => a - b);
    const median = times[Math.floor(times.length / 2)]!;
    expect(median).toBeLessThan(50);
  });

  test("a screenshot-and-click loop", async () => {
    app.clear();
    for (let i = 0; i < 3; i++) {
      const shot = await act({ type: "screenshot" });
      expect(shot.ok).toBe(true);
      const snap = await snapshot();
      await act({
        type: "click",
        target: { by: "ref", ref: element(snap, "push button", "Greet").ref },
      });
      await app.waitFor(
        (e) =>
          e.event === "greeted" &&
          app.events.filter((x) => x.event === "greeted").length === i + 1,
      );
    }
  });

  test("the plugin refuses to start on a display that does not answer", async () => {
    const { host, providers } = fakeHost({ "desk-x11.display": ":4242" });
    const other = createDeskX11Plugin({ env: { ...process.env, DISPLAY } })(
      profile(),
    );
    const err = (await startError(other, host)) as Error;
    expect(err.message).toStartWith(
      "desk-x11 cannot use X display :4242: cannot open X display :4242",
    );
    expect(providers).toHaveLength(0);
  });

  test("the plugin refuses to start without DISPLAY", async () => {
    const { host, providers } = fakeHost();
    const env = { ...process.env };
    delete env.DISPLAY;
    delete env.WAYLAND_DISPLAY;
    const other = createDeskX11Plugin({ env })(profile());
    const err = await startError(other, host);
    expect(err).toBeInstanceOf(NoDisplayError);
    expect(providers).toHaveLength(0);
  });
});
