/**
 * The desk meta's app allow list on a real X display, end to end
 * (BOFF-18150). The real `vibe-plugin-desk` safety layer
 * (`DeskRemote` -> `DeskSafety` -> `DeskManager.activeApp`) runs on top of
 * the real `X11DeskBackend`, the way an agent runs them on a person's own
 * machine, so this proves that x11 reports the app in front in the shape the
 * meta enforces: an action in an approved app runs, an action in any other
 * app is refused, and nothing in front is refused.
 *
 * The second suite (BOFF-18156) checks the app scope the meta hands the
 * provider, with two GTK windows (fixtures/gtk_app.py): a point or ref
 * target in another app's window is refused and nothing reaches that app, a
 * snapshot holds no element of another app or of a covered window, an
 * untargeted scroll over another app is refused, and a screenshot shows
 * only the approved app.
 *
 * Run with `bun run test:x11` (scripts/test-x11.sh sets
 * DESK_X11_TEST_DISPLAY). Without that variable the suites are skipped. The
 * first needs only python3-xlib (plain X windows, fixtures/probe_window.py);
 * the second needs GTK 3 and AT-SPI, as x11.test.ts does.
 */
import { afterAll, beforeAll, describe, expect, test } from "bun:test";
import { spawn, type ChildProcess } from "node:child_process";
import { join } from "node:path";
import { inflateSync } from "node:zlib";

import type { HostServices } from "@vibecontrols/plugin-sdk/contract";
import type { DeskAction } from "@vibecontrols/plugin-sdk/desk";
import {
  ConsentStore,
  DESK_CONFIG,
  DeskManager,
  DeskRemote,
  DeskSafety,
} from "@vibecontrols/vibe-plugin-desk";

import { createDeskX11Plugin, DESK_X11_CONFIG } from "../index.js";
import { profile, tempDir } from "./helpers.js";

const DISPLAY = process.env.DESK_X11_TEST_DISPLAY;
/** Interpreter for the helper when the system python3 lacks python3-xlib (local runs). */
const PYTHON = process.env.DESK_X11_TEST_PYTHON;

type ProbeEvent = { event: string } & Record<string, unknown>;

/** One plain X window with a chosen WM_CLASS that can take the focus. */
class ProbeWindow {
  private readonly events: ProbeEvent[] = [];
  private child: ChildProcess | null = null;

  constructor(
    readonly instance: string,
    readonly klass: string,
  ) {}

  async start(): Promise<void> {
    const child = spawn(
      "python3",
      [
        join(import.meta.dir, "fixtures", "probe_window.py"),
        this.instance,
        this.klass,
      ],
      {
        env: { ...process.env, DISPLAY },
        stdio: ["pipe", "pipe", "inherit"],
      },
    );
    this.child = child;
    let buffered = "";
    child.stdout?.on("data", (chunk: Buffer) => {
      buffered += chunk.toString("utf8");
      let newline = buffered.indexOf("\n");
      while (newline !== -1) {
        this.events.push(JSON.parse(buffered.slice(0, newline)) as ProbeEvent);
        buffered = buffered.slice(newline + 1);
        newline = buffered.indexOf("\n");
      }
    });
    await this.next("ready", 20_000);
  }

  /** Give this window the input focus (no window manager runs under Xvfb). */
  async focus(): Promise<void> {
    this.child?.stdin?.write("focus\n");
    await this.next("focused");
  }

  /** Give the focus back to the pointer root, so no app is in front. */
  async release(): Promise<void> {
    this.child?.stdin?.write("release\n");
    await this.next("released");
  }

  private async next(event: string, timeoutMs = 5_000): Promise<void> {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      const index = this.events.findIndex((e) => e.event === event);
      if (index !== -1) {
        this.events.splice(index, 1);
        return;
      }
      await Bun.sleep(25);
    }
    throw new Error(
      `the ${this.klass} window did not report ${event} in ${timeoutMs}ms`,
    );
  }

  stop(): void {
    this.child?.stdin?.end();
    this.child?.kill("SIGTERM");
  }
}

/** The agent's provider registry, config and audit log, in memory. */
function agentHost() {
  const providers = new Map<string, unknown>();
  const audit: Array<{ event: string; payload?: Record<string, unknown> }> = [];
  const host: HostServices = {
    serviceRegistry: {
      registerProvider: (_type, provider, name) =>
        void providers.set(name, provider),
      getProviderByName: <T>(_type: string, name: string) =>
        providers.get(name) as T | undefined,
      listProvidersForType: () =>
        [...providers.keys()].map((pluginName) => ({
          pluginName,
          isDefault: false,
        })),
      registerService: () => undefined,
      getService: () => undefined,
    },
    getConfig: async (key) => {
      if (key === DESK_CONFIG.remoteControl) return "on";
      if (key === DESK_X11_CONFIG.python) return PYTHON;
      return undefined;
    },
    audit: { emit: (event, payload) => void audit.push({ event, payload }) },
  };
  return { host, providers, audit };
}

const STEWARD = {
  id: "stw-x11",
  name: "Ada",
  grantId: "grant-x11",
  grantVersion: "1",
  apps: ["DeskX11Allowed"],
};

describe.skipIf(!DISPLAY)(
  "desk meta app allow list on a real X display",
  () => {
    const allowed = new ProbeWindow("desk-x11-allowed", "DeskX11Allowed");
    const other = new ProbeWindow("desk-x11-other", "DeskX11Other");
    const agent = agentHost();
    const plugin = createDeskX11Plugin({ env: { ...process.env, DISPLAY } })(
      profile(),
    );
    let safety: DeskSafety;
    let remote: DeskRemote;
    let n = 0;

    const act = (action: DeskAction) =>
      remote.act(
        {
          steward: STEWARD,
          deskId: "desk-x11-meta",
          fencingToken: "1",
          idempotencyKey: `meta-${++n}`,
          timeoutMs: 15_000,
          action,
        },
        { signal: AbortSignal.timeout(20_000) },
      );

    beforeAll(async () => {
      await allowed.start();
      await other.start();
      await plugin.onServerStart?.({}, agent.host);
      expect([...agent.providers.keys()]).toEqual(["desk-x11"]);

      const dataDir = tempDir("desk-x11-meta-");
      const manager = new DeskManager({ dataDir });
      await manager.init(agent.host);
      safety = new DeskSafety({
        store: new ConsentStore(dataDir),
        manager,
        pollMs: 50,
      });
      safety.start(agent.host);
      remote = new DeskRemote(manager, safety);

      // The person approves the Steward's request, for the apps it asked for.
      expect(await act({ type: "screenshot" })).toMatchObject({
        ok: false,
        error: { code: "LOCAL_CONSENT_OFF" },
      });
      safety.approve(STEWARD.id);
    });

    afterAll(async () => {
      safety?.stop();
      await plugin.onServerStop?.({ reason: "shutdown" });
      allowed.stop();
      other.stop();
    });

    test("an action in the approved app runs", async () => {
      await allowed.focus();
      const result = await act({ type: "screenshot" });
      expect(result).toMatchObject({ ok: true });
    });

    test("an action while another app is in front is refused with its WM_CLASS", async () => {
      await other.focus();
      const result = await act({ type: "screenshot" });
      expect(result).toMatchObject({
        ok: false,
        error: {
          code: "LOCAL_CONSENT_OFF",
          message:
            "app 'DeskX11Other (desk-x11-other)' is not on the allow list",
        },
      });
      expect(
        agent.audit.filter((a) => a.event === "desk.app.refused").at(-1)
          ?.payload,
      ).toMatchObject({
        provider: "desk-x11",
        app: "DeskX11Other (desk-x11-other)",
      });
    });

    test("focusing the approved app gets the Steward out of the other one", async () => {
      await other.focus();
      expect(
        await act({ type: "focus_window", app: "DeskX11Allowed" }),
      ).toMatchObject({ ok: true });
      expect(await act({ type: "screenshot" })).toMatchObject({ ok: true });
    });

    test("an action with no app in front is refused", async () => {
      await allowed.release();
      expect(await act({ type: "screenshot" })).toMatchObject({
        ok: false,
        error: {
          code: "LOCAL_CONSENT_OFF",
          message: "no app is in front; focus an allowed app first",
        },
      });
    });

    test("a window that claims the approved WM_CLASS is treated as that app (documented limit)", async () => {
      // WM_CLASS is set by each X client, so the allow list cannot tell two
      // programs with the same WM_CLASS apart (README, "App allow list").
      const lookalike = new ProbeWindow("desk-x11-allowed", "DeskX11Allowed");
      await lookalike.start();
      try {
        await lookalike.focus();
        expect(await act({ type: "screenshot" })).toMatchObject({ ok: true });
      } finally {
        lookalike.stop();
      }
    });
  },
);

type AppEvent = { event: string } & Record<string, unknown>;

/** A GTK window with its own WM_CLASS, title and place (fixtures/gtk_app.py). */
class GtkWindow {
  readonly events: AppEvent[] = [];
  private child: ChildProcess | null = null;

  constructor(
    readonly instance: string,
    readonly klass: string,
    readonly title: string,
    private readonly x: number,
    private readonly y: number,
  ) {}

  async start(): Promise<void> {
    const child = spawn(
      "python3",
      [
        join(import.meta.dir, "fixtures", "gtk_app.py"),
        this.instance,
        this.klass,
        this.title,
        String(this.x),
        String(this.y),
      ],
      {
        env: { ...process.env, DISPLAY },
        stdio: ["pipe", "pipe", "inherit"],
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
    await this.take("ready", 20_000);
  }

  /** Send `move x y` or `raise` and wait until the window did it. */
  async command(line: string, answer: string): Promise<void> {
    this.child?.stdin?.write(`${line}\n`);
    await this.take(answer);
  }

  /** Wait for an event and consume it. */
  async take(event: string, timeoutMs = 5_000): Promise<AppEvent> {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      const index = this.events.findIndex((e) => e.event === event);
      if (index !== -1) return this.events.splice(index, 1)[0]!;
      await Bun.sleep(25);
    }
    throw new Error(`the ${this.klass} window did not report ${event}`);
  }

  stop(): void {
    this.child?.stdin?.end();
    this.child?.kill("SIGTERM");
  }
}

interface SnapshotElement {
  ref: string;
  role: string;
  name: string;
  window: string;
  bounds: { x: number; y: number; width: number; height: number };
}
interface Snapshot {
  windows: Array<{ app: string; title: string }>;
  elements: SnapshotElement[];
}

/** One pixel of a PNG the helper wrote (8-bit RGB, filter 0 on every row). */
function pixelOf(png: Uint8Array, x: number, y: number): number[] {
  const bytes = Buffer.from(png);
  let offset = 8;
  let width = 0;
  const idat: Buffer[] = [];
  while (offset < bytes.length) {
    const length = bytes.readUInt32BE(offset);
    const kind = bytes.toString("latin1", offset + 4, offset + 8);
    const data = bytes.subarray(offset + 8, offset + 8 + length);
    if (kind === "IHDR") width = data.readUInt32BE(0);
    if (kind === "IDAT") idat.push(data);
    offset += 12 + length;
  }
  const raw = inflateSync(Buffer.concat(idat));
  const at = y * (width * 3 + 1) + 1 + x * 3;
  return [...raw.subarray(at, at + 3)];
}

const SCOPED_STEWARD = {
  id: "stw-x11-scope",
  name: "Grace",
  grantId: "grant-x11-scope",
  grantVersion: "1",
  apps: ["DeskX11Allowed"],
};

describe.skipIf(!DISPLAY)(
  "desk meta app scope on a real X display (BOFF-18156)",
  () => {
    // Side by side: the approved app at 40,40 and another app at 600,40,
    // both 480x360 with the same widgets.
    const allowed = new GtkWindow(
      "desk-x11-allowed",
      "DeskX11Allowed",
      "Desk X11 Allowed",
      40,
      40,
    );
    const other = new GtkWindow(
      "desk-x11-other",
      "DeskX11Other",
      "Desk X11 Other",
      600,
      40,
    );
    const OTHER_REFUSED =
      "app 'DeskX11Other (desk-x11-other)' is not on the allow list";
    const agent = agentHost();
    const plugin = createDeskX11Plugin({ env: { ...process.env, DISPLAY } })(
      profile(),
    );
    let safety: DeskSafety;
    let remote: DeskRemote;
    let n = 0;

    // The bridge's wire form: the screenshot is `screenshotPngBase64`.
    const act = (action: DeskAction): Promise<Record<string, unknown>> =>
      remote.act(
        {
          steward: SCOPED_STEWARD,
          deskId: "desk-x11-scope",
          fencingToken: "1",
          idempotencyKey: `scope-${++n}`,
          timeoutMs: 15_000,
          action,
        },
        { signal: AbortSignal.timeout(20_000) },
      );

    const snapshot = async (): Promise<Snapshot> => {
      const result = await act({ type: "snapshot" });
      expect(result).toMatchObject({ ok: true });
      return result["snapshot"] as Snapshot;
    };

    const lastRefusal = () =>
      agent.audit.filter((a) => a.event === "desk.app.refused").at(-1)?.payload;

    beforeAll(async () => {
      await allowed.start();
      await other.start();
      await plugin.onServerStart?.({}, agent.host);
      const dataDir = tempDir("desk-x11-scope-");
      const manager = new DeskManager({ dataDir });
      await manager.init(agent.host);
      safety = new DeskSafety({
        store: new ConsentStore(dataDir),
        manager,
        pollMs: 50,
      });
      safety.start(agent.host);
      remote = new DeskRemote(manager, safety);
      expect(await act({ type: "screenshot" })).toMatchObject({
        ok: false,
        error: { code: "LOCAL_CONSENT_OFF" },
      });
      safety.approve(SCOPED_STEWARD.id);
      // No window manager runs under Xvfb: the desk gives the focus itself.
      expect(
        await act({ type: "focus_window", app: "DeskX11Allowed" }),
      ).toMatchObject({ ok: true });
    });

    afterAll(async () => {
      safety?.stop();
      await plugin.onServerStop?.({ reason: "shutdown" });
      allowed.stop();
      other.stop();
    });

    test("a point target in another app's window is refused and types nothing there", async () => {
      // The approved app is in front, so only the target tells them apart.
      const result = await act({
        type: "type",
        target: { by: "point", x: 840, y: 80 },
        text: "echo pwned\n",
      });
      expect(result).toMatchObject({
        ok: false,
        error: { code: "LOCAL_CONSENT_OFF", message: OTHER_REFUSED },
      });
      expect(lastRefusal()).toMatchObject({
        provider: "desk-x11",
        action: "type",
        app: "DeskX11Other (desk-x11-other)",
        by: "provider",
      });
      expect(
        await act({ type: "click", target: { by: "point", x: 840, y: 80 } }),
      ).toMatchObject({ ok: false, error: { message: OTHER_REFUSED } });
      await Bun.sleep(300);
      expect(other.events.filter((e) => e.event === "entry")).toEqual([]);
    });

    test("a system shortcut is refused before any key is pressed (BOFF-18641)", async () => {
      // The meta refuses it first once it knows the list; the helper refuses
      // it on its own as well, so either answer carries the same reason. A
      // refused action presses nothing, not even the keys before the chord.
      const typed = () =>
        allowed.events.filter((e) => e.event === "entry").length;
      const before = typed();
      for (const keys of [["Super+t"], ["a", "Control+Alt+t"], ["Alt+Tab"]]) {
        const result = await act({ type: "key", keys });
        expect(result).toMatchObject({
          ok: false,
          error: { code: "LOCAL_CONSENT_OFF" },
        });
        expect(
          (result as { error: { message: string } }).error.message,
        ).toContain("that the system handles, not the app in front");
      }
      await Bun.sleep(200);
      expect(typed()).toBe(before);
      // App-local keys still go to the approved app.
      expect(await act({ type: "key", keys: ["Control+a"] })).toMatchObject({
        ok: true,
      });
      await Bun.sleep(200);
      expect(other.events.filter((e) => e.event === "entry")).toEqual([]);
    });

    test("a snapshot holds only the approved app's elements", async () => {
      const snap = await snapshot();
      expect(snap.elements.length).toBeGreaterThan(0);
      expect(snap.elements.map((e) => e.window)).not.toContain(
        "Desk X11 Other",
      );
      expect(snap.windows.map((w) => w.title)).toEqual(["Desk X11 Allowed"]);
      expect(
        snap.elements.some(
          (e) => e.role === "push button" && e.name === "Greet",
        ),
      ).toBe(true);
    });

    test("a ref target in the approved app types there", async () => {
      const snap = await snapshot();
      const name = snap.elements.find(
        (e) => e.name === "Name" && e.window === "Desk X11 Allowed",
      );
      expect(name).toBeDefined();
      expect(
        await act({
          type: "type",
          target: { by: "ref", ref: name!.ref },
          text: "hi",
        }),
      ).toMatchObject({ ok: true });
      const typed = await allowed.take("entry");
      expect(typed["text"]).toBe("h");
      expect(other.events.filter((e) => e.event === "entry")).toEqual([]);
    });

    test("a screenshot shows the approved app and blacks out the rest", async () => {
      const shot = await act({ type: "screenshot" });
      expect(shot).toMatchObject({ ok: true });
      const png = Buffer.from(String(shot["screenshotPngBase64"]), "base64");
      // Inside the other app's window, and the bare desktop.
      expect(pixelOf(png, 840, 200)).toEqual([0, 0, 0]);
      expect(pixelOf(png, 1200, 700)).toEqual([0, 0, 0]);
      // The approved window's background is drawn.
      expect(pixelOf(png, 45, 45)).not.toEqual([0, 0, 0]);
    });

    test("a covered window is left out, and a ref into it or a scroll over it is refused", async () => {
      const before = await snapshot();
      const greet = before.elements.find(
        (e) => e.role === "push button" && e.name === "Greet",
      );
      expect(greet).toBeDefined();
      // The other app now lies on top of the approved one; the approved app
      // keeps the focus.
      await other.command("move 40 40", "moved");
      await other.command("raise", "raised");
      try {
        expect(
          await act({ type: "click", target: { by: "ref", ref: greet!.ref } }),
        ).toMatchObject({ ok: false, error: { message: OTHER_REFUSED } });
        // The pointer was left on the approved window's Name field, which
        // the other app now covers.
        expect(await act({ type: "scroll", dx: 0, dy: 300 })).toMatchObject({
          ok: false,
          error: { message: OTHER_REFUSED },
        });
        const covered = await snapshot();
        expect(covered.elements).toEqual([]);
        expect(covered.windows).toEqual([]);
        expect(other.events.filter((e) => e.event === "scrolled")).toEqual([]);
      } finally {
        await other.command("move 600 40", "moved");
      }
    });
  },
);
