/**
 * The indicator, the person's input and the kill hotkey (BOFF-16567,
 * S-16567) on a real X server that has a real input device: TigerVNC's
 * Xvnc, driven by a minimal RFB (VNC) client, the way the person reaches
 * the Ubuntu test desk. RFB pointer and key events enter through Xvnc's own
 * devices, as a person's would; the desk's own clicks go through XTEST and
 * must not count.
 *
 * Run by `bun run test:x11` (scripts/test-x11.sh), which needs Xvnc
 * (tigervnc-standalone-server); skipped when it is missing.
 */
import { afterAll, beforeAll, describe, expect, test } from "bun:test";
import { spawn, type ChildProcess } from "node:child_process";
import { createServer, type Socket, connect } from "node:net";
import { inflateSync } from "node:zlib";

import { X11DeskBackend } from "../backend.js";
import type { HelperEvent } from "../helper.js";

const RUN =
  process.env.DESK_X11_TEST_DISPLAY !== undefined && Bun.which("Xvnc") !== null;

const KEYSYM = {
  a: 0x61,
  k: 0x6b,
  control: 0xffe3,
  alt: 0xffe9,
  shift: 0xffe1,
};

/** A free TCP port on loopback. */
async function freePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const server = createServer();
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      const port = typeof address === "object" && address ? address.port : 0;
      server.close(() => resolve(port));
    });
  });
}

/** The smallest RFB 3.8 client: no authentication, pointer and key events. */
class Rfb {
  private buffer = Buffer.alloc(0);
  private waiting: (() => void) | null = null;

  private constructor(private readonly socket: Socket) {
    socket.on("data", (chunk: Buffer) => {
      this.buffer = Buffer.concat([this.buffer, chunk]);
      this.waiting?.();
    });
  }

  static async connect(port: number): Promise<Rfb> {
    const socket = connect(port, "127.0.0.1");
    await new Promise<void>((resolve, reject) => {
      socket.once("connect", () => resolve());
      socket.once("error", reject);
    });
    const rfb = new Rfb(socket);
    await rfb.read(12); // "RFB 003.008\n"
    socket.write("RFB 003.008\n");
    const count = (await rfb.read(1))[0]!;
    const types = await rfb.read(count);
    if (!types.includes(1)) throw new Error("Xvnc offers no None security");
    socket.write(Buffer.from([1]));
    const result = await rfb.read(4);
    if (result.readUInt32BE(0) !== 0) throw new Error("RFB security failed");
    socket.write(Buffer.from([1])); // shared
    const init = await rfb.read(24);
    await rfb.read(init.readUInt32BE(20)); // the desktop name
    return rfb;
  }

  private async read(n: number): Promise<Buffer> {
    while (this.buffer.length < n) {
      await new Promise<void>((resolve) => {
        this.waiting = resolve;
      });
      this.waiting = null;
    }
    const out = this.buffer.subarray(0, n);
    this.buffer = this.buffer.subarray(n);
    return out;
  }

  pointer(x: number, y: number, buttons = 0): void {
    const msg = Buffer.alloc(6);
    msg.writeUInt8(5, 0);
    msg.writeUInt8(buttons, 1);
    msg.writeUInt16BE(x, 2);
    msg.writeUInt16BE(y, 4);
    this.socket.write(msg);
  }

  key(keysym: number, down: boolean): void {
    const msg = Buffer.alloc(8);
    msg.writeUInt8(4, 0);
    msg.writeUInt8(down ? 1 : 0, 1);
    msg.writeUInt32BE(keysym, 4);
    this.socket.write(msg);
  }

  close(): void {
    this.socket.destroy();
  }
}

/** One pixel of the helper's PNG (filter 0 rows, RGB). */
function pixel(png: Uint8Array, x: number, y: number): number[] {
  const buf = Buffer.from(png);
  let offset = 8;
  let width = 0;
  const idat: Buffer[] = [];
  while (offset < buf.length) {
    const length = buf.readUInt32BE(offset);
    const kind = buf.toString("ascii", offset + 4, offset + 8);
    const data = buf.subarray(offset + 8, offset + 8 + length);
    if (kind === "IHDR") width = data.readUInt32BE(0);
    if (kind === "IDAT") idat.push(data);
    offset += 12 + length;
  }
  const raw = inflateSync(Buffer.concat(idat));
  const at = y * (1 + width * 3) + 1 + x * 3;
  return [raw[at]!, raw[at + 1]!, raw[at + 2]!];
}

const ORANGE = [255, 140, 0];
const PURPLE = [124, 58, 237];

/**
 * The grab status a keyboard grabber prints once it holds the keyboard.
 * Bounded: a grabber that fails or stalls fails the test instead of hanging
 * it, and the caller's finally block still ends the child.
 */
function grabberReady(grabber: ChildProcess): Promise<string> {
  return new Promise<string>((resolve, reject) => {
    const timer = setTimeout(
      () => reject(new Error("the keyboard grabber did not start")),
      10_000,
    );
    grabber.stdout?.once("data", (chunk: Buffer) => {
      clearTimeout(timer);
      resolve(chunk.toString("utf8").trim());
    });
    grabber.once("error", (error) => {
      clearTimeout(timer);
      reject(error);
    });
    grabber.once("exit", (code) => {
      clearTimeout(timer);
      reject(new Error(`the keyboard grabber exited early (${code})`));
    });
  });
}

describe.skipIf(!RUN)("own-machine safety on a real X server (Xvnc)", () => {
  let xvnc: ChildProcess;
  let display = "";
  let port = 0;
  let rfb: Rfb;
  let backend: X11DeskBackend;
  const events: HelperEvent[] = [];
  const context = () => ({
    deskId: "desk-1",
    signal: AbortSignal.timeout(20_000),
    paths: {},
  });

  beforeAll(async () => {
    port = await freePort();
    xvnc = spawn(
      "Xvnc",
      [
        "-displayfd",
        "3",
        "-geometry",
        "800x600",
        "-depth",
        "24",
        "-SecurityTypes",
        "None",
        "-rfbport",
        String(port),
        "-localhost",
        "-nolisten",
        "tcp",
      ],
      { stdio: ["ignore", "ignore", "ignore", "pipe"] },
    );
    display = await new Promise<string>((resolve, reject) => {
      const timer = setTimeout(
        () => reject(new Error("Xvnc did not start")),
        20_000,
      );
      xvnc.stdio[3]?.on("data", (chunk: Buffer) => {
        clearTimeout(timer);
        resolve(`:${chunk.toString("utf8").trim()}`);
      });
    });
    rfb = await Rfb.connect(port);
    backend = new X11DeskBackend({
      display,
      python: "python3",
      env: process.env,
      onEvent: (event) => void events.push(event),
    });
    await backend.connect();
  }, 60_000);

  afterAll(async () => {
    await backend?.close();
    rfb?.close();
    xvnc?.kill("SIGTERM");
  });

  test("the indicator draws an orange border and label, and goes away", async () => {
    backend.showIndicator({
      stewardId: "s1",
      stewardName: "Desk test Steward",
      since: new Date().toISOString(),
    });
    await Bun.sleep(700);
    const shown = await backend.act({ type: "screenshot" }, context());
    expect(shown.ok).toBe(true);
    expect(pixel(shown.screenshotPng!, 1, 300)).toEqual(ORANGE); // left border
    expect(pixel(shown.screenshotPng!, 400, 10)).toEqual(ORANGE); // the label
    // Click-through: a click at the border reaches the screen below, and is
    // not refused as a covered point.
    const clicked = await backend.act(
      { type: "click", target: { by: "point", x: 2, y: 300 } },
      context(),
    );
    expect(clicked.ok).toBe(true);
    backend.showIndicator(null);
    await Bun.sleep(700);
    const hidden = await backend.act({ type: "screenshot" }, context());
    expect(pixel(hidden.screenshotPng!, 1, 300)).not.toEqual(ORANGE);
  }, 60_000);

  test("showViewing draws a purple border, composes with control, and cleans up", async () => {
    // Idle -> viewing.
    backend.showViewing({
      since: new Date().toISOString(),
      viewers: ["person"],
    });
    await Bun.sleep(700);
    const viewingOnly = await backend.act({ type: "screenshot" }, context());
    expect(viewingOnly.ok).toBe(true);
    expect(pixel(viewingOnly.screenshotPng!, 1, 300)).toEqual(PURPLE);
    expect(pixel(viewingOnly.screenshotPng!, 400, 10)).toEqual(PURPLE);
    // Click-through still works while viewing.
    const clicked = await backend.act(
      { type: "click", target: { by: "point", x: 2, y: 300 } },
      context(),
    );
    expect(clicked.ok).toBe(true);
    // Concurrent control + viewing keeps purple border.
    backend.showIndicator({
      stewardId: "s1",
      stewardName: "Desk test Steward",
      since: new Date().toISOString(),
    });
    await Bun.sleep(700);
    const both = await backend.act({ type: "screenshot" }, context());
    expect(pixel(both.screenshotPng!, 1, 300)).toEqual(PURPLE);
    // Stopping viewing reverts to orange control indicator.
    backend.showViewing(null);
    await Bun.sleep(700);
    const controlOnly = await backend.act({ type: "screenshot" }, context());
    expect(pixel(controlOnly.screenshotPng!, 1, 300)).toEqual(ORANGE);
    // Stopping control hides the overlay completely.
    backend.showIndicator(null);
    await Bun.sleep(700);
    const idle = await backend.act({ type: "screenshot" }, context());
    expect(pixel(idle.screenshotPng!, 1, 300)).not.toEqual(ORANGE);
    expect(pixel(idle.screenshotPng!, 1, 300)).not.toEqual(PURPLE);
  }, 60_000);

  test("reports the person's input and ignores the desk's own (XTEST)", async () => {
    const inputs: string[] = [];
    const stop = backend.onUserInput((input) => void inputs.push(input.kind));
    await Bun.sleep(500); // the helper selects the raw events

    // The desk's own actions go through XTEST: not the person.
    expect(
      (
        await backend.act(
          { type: "click", target: { by: "point", x: 300, y: 300 } },
          context(),
        )
      ).ok,
    ).toBe(true);
    expect(
      (await backend.act({ type: "type", text: "abc" }, context())).ok,
    ).toBe(true);
    await Bun.sleep(400);
    expect(inputs).toEqual([]);

    // The person moves the mouse over VNC: reported within 500 ms.
    const moved = Date.now();
    rfb.pointer(100, 100);
    while (!inputs.includes("pointer") && Date.now() - moved < 2_000) {
      await Bun.sleep(10);
    }
    expect(inputs).toContain("pointer");
    expect(Date.now() - moved).toBeLessThan(500);

    rfb.key(KEYSYM.a, true);
    rfb.key(KEYSYM.a, false);
    await Bun.sleep(300);
    expect(inputs).toContain("keyboard");

    // Another client holds a pointer and keyboard grab (an open menu, a
    // drag): the person's input is still seen (XI 2.1 raw events).
    const grabber = spawn(
      "python3",
      [
        "-c",
        [
          "import sys, time",
          "from Xlib import X, display",
          "d = display.Display()",
          "w = d.screen().root",
          "p = w.grab_pointer(False, X.PointerMotionMask | X.ButtonPressMask, X.GrabModeAsync, X.GrabModeAsync, X.NONE, X.NONE, X.CurrentTime)",
          "k = w.grab_keyboard(False, X.GrabModeAsync, X.GrabModeAsync, X.CurrentTime)",
          "d.sync()",
          "print(p, k, flush=True)",
          "time.sleep(30)",
        ].join("\n"),
      ],
      {
        env: { ...process.env, DISPLAY: display },
        stdio: ["ignore", "pipe", "inherit"],
      },
    );
    try {
      const grabbed = await grabberReady(grabber);
      expect(grabbed).toBe("0 0"); // GrabSuccess for both
      inputs.length = 0;
      rfb.pointer(150, 150);
      rfb.key(KEYSYM.a, true);
      rfb.key(KEYSYM.a, false);
      await Bun.sleep(400);
      expect(inputs).toContain("pointer");
      expect(inputs).toContain("keyboard");
    } finally {
      grabber.kill("SIGTERM");
    }
    await Bun.sleep(200);

    // Nobody listens any more: the watch stops.
    stop();
    await Bun.sleep(300);
    const before = inputs.length;
    rfb.pointer(200, 200);
    await Bun.sleep(300);
    expect(inputs).toHaveLength(before);
  }, 60_000);

  test("the kill hotkey Ctrl+Alt+Shift+K reaches the plugin", async () => {
    events.length = 0;
    const pressed = Date.now();
    for (const sym of [KEYSYM.control, KEYSYM.alt, KEYSYM.shift, KEYSYM.k]) {
      rfb.key(sym, true);
    }
    for (const sym of [KEYSYM.k, KEYSYM.shift, KEYSYM.alt, KEYSYM.control]) {
      rfb.key(sym, false);
    }
    while (
      !events.some((e) => e.event === "kill") &&
      Date.now() - pressed < 2_000
    ) {
      await Bun.sleep(10);
    }
    expect(events).toContainEqual({ event: "kill", source: "hotkey" });
    expect(Date.now() - pressed).toBeLessThan(1_000);
  }, 30_000);

  test("the kill hotkey works while another client grabs the keyboard", async () => {
    // BOFF-18819: an open menu or a full-screen program holds an active
    // keyboard grab, so the passive hotkey grab never fires. The raw key
    // events still reach the helper (XI 2.1).
    const grabber = spawn(
      "python3",
      [
        "-c",
        [
          "import time",
          "from Xlib import X, display",
          "d = display.Display()",
          "w = d.screen().root",
          "k = w.grab_keyboard(False, X.GrabModeAsync, X.GrabModeAsync, X.CurrentTime)",
          "d.sync()",
          "print(k, flush=True)",
          "time.sleep(30)",
        ].join("\n"),
      ],
      {
        env: { ...process.env, DISPLAY: display },
        stdio: ["ignore", "pipe", "inherit"],
      },
    );
    try {
      const grabbed = await grabberReady(grabber);
      expect(grabbed).toBe("0"); // GrabSuccess
      await Bun.sleep(600); // past KILL_REPEAT_S of the previous test
      events.length = 0;
      const pressed = Date.now();
      for (const sym of [KEYSYM.control, KEYSYM.alt, KEYSYM.shift, KEYSYM.k]) {
        rfb.key(sym, true);
      }
      for (const sym of [KEYSYM.k, KEYSYM.shift, KEYSYM.alt, KEYSYM.control]) {
        rfb.key(sym, false);
      }
      while (
        !events.some((e) => e.event === "kill") &&
        Date.now() - pressed < 2_000
      ) {
        await Bun.sleep(10);
      }
      expect(events).toContainEqual({ event: "kill", source: "hotkey" });
      expect(Date.now() - pressed).toBeLessThan(1_000);
      // One press, one kill.
      await Bun.sleep(300);
      expect(events.filter((e) => e.event === "kill")).toHaveLength(1);

      // Ctrl+Alt+K without Shift is not the hotkey.
      await Bun.sleep(600);
      events.length = 0;
      for (const sym of [KEYSYM.control, KEYSYM.alt, KEYSYM.k]) {
        rfb.key(sym, true);
      }
      for (const sym of [KEYSYM.k, KEYSYM.alt, KEYSYM.control]) {
        rfb.key(sym, false);
      }
      await Bun.sleep(400);
      expect(events.some((e) => e.event === "kill")).toBe(false);
    } finally {
      grabber.kill("SIGTERM");
    }
  }, 30_000);
});
