/**
 * Desk contract v3 on a real X server (P2-05x). Run with `bun run test:x11`
 * (or `bun run test:x11 -- --docker`), which starts Xvfb (no window
 * manager) and a session D-Bus and sets DESK_X11_TEST_DISPLAY. Without that
 * variable the suite is skipped.
 *
 * Every action goes through the SDK desk guard as a v3 caller, against GTK
 * windows from fixtures/gtk_app.py.
 */
import { afterAll, beforeAll, describe, expect, test } from "bun:test";
import { spawn, spawnSync, type ChildProcess } from "node:child_process";
import { writeFileSync } from "node:fs";
import { join } from "node:path";
import { inflateSync } from "node:zlib";

import {
  createDeskGuard,
  DESK_CONTRACT_VERSION,
  type DeskAction,
  type DeskActResult,
  type DeskGuard,
  type DeskTreeSnapshot,
} from "@vibecontrols/plugin-sdk/desk";

import { X11DeskBackend } from "../backend.js";
import { tempDir } from "./helpers.js";

const DISPLAY = process.env.DESK_X11_TEST_DISPLAY;
const FIXTURES = join(import.meta.dir, "fixtures");
const PYTHON = "/usr/bin/python3";

type AppEvent = { event: string } & Record<string, unknown>;

/** One GTK window with its own WM_CLASS, title and place. */
class GtkWindow {
  readonly events: AppEvent[] = [];
  readonly child: ChildProcess;
  exited = false;

  constructor(
    instance: string,
    klass: string,
    title: string,
    x: number,
    y: number,
  ) {
    this.child = spawn(
      PYTHON,
      [
        join(FIXTURES, "gtk_app.py"),
        instance,
        klass,
        title,
        String(x),
        String(y),
      ],
      { env: { ...process.env, DISPLAY }, stdio: ["pipe", "pipe", "inherit"] },
    );
    this.child.on("exit", () => {
      this.exited = true;
    });
    let buffered = "";
    this.child.stdout?.on("data", (chunk: Buffer) => {
      buffered += chunk.toString("utf8");
      let newline = buffered.indexOf("\n");
      while (newline !== -1) {
        this.events.push(JSON.parse(buffered.slice(0, newline)) as AppEvent);
        buffered = buffered.slice(newline + 1);
        newline = buffered.indexOf("\n");
      }
    });
  }

  async waitFor(
    match: (e: AppEvent) => boolean,
    timeoutMs = 10_000,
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

  async waitForExit(timeoutMs = 10_000): Promise<void> {
    const deadline = Date.now() + timeoutMs;
    while (!this.exited && Date.now() < deadline) await Bun.sleep(25);
    if (!this.exited) throw new Error("the test window did not close");
  }

  stop(): void {
    if (!this.exited) this.child.kill("SIGTERM");
  }
}

/** The RGB pixel at (x, y) of a PNG the helper wrote (8-bit RGB, filter 0). */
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
  const stride = width * 3 + 1;
  return [...raw.subarray(y * stride + 1 + x * 3, y * stride + 4 + x * 3)];
}

function screensaver(state: "lock" | "unlock"): void {
  const r = spawnSync(PYTHON, [join(FIXTURES, "screensaver_lock.py"), state], {
    env: { ...process.env, DISPLAY },
  });
  expect(r.status).toBe(0);
}

describe.skipIf(!DISPLAY)("X11 desk contract v3 on a real display", () => {
  let main: GtkWindow;
  let backend: X11DeskBackend;
  let guard: DeskGuard;
  let apps: string;
  let n = 0;

  const act = (
    action: DeskAction,
    timeoutMs = 20_000,
  ): Promise<DeskActResult> =>
    guard.act({
      deskId: "desk-v3",
      fencingToken: "1",
      idempotencyKey: `v3x-${++n}`,
      timeoutMs,
      action,
      deskContractVersion: DESK_CONTRACT_VERSION,
    });

  /** The backend directly with the desk meta's app scope in the context. */
  const scoped = (action: DeskAction, apps: string[]) => {
    // The SDK context does not declare `appScope`; the desk meta adds it.
    const context = {
      deskId: "desk-v3",
      signal: AbortSignal.timeout(20_000),
      paths: {},
      appScope: { apps },
    };
    return backend.act(action, context);
  };

  beforeAll(async () => {
    // Started here, not when the file loads, so the other X11 suites never see it.
    main = new GtkWindow("desk-v3-test", "DeskV3Test", "Desk V3 Test", 60, 60);
    await main.waitFor((e) => e.event === "ready", 30_000);
    apps = tempDir("desk-x11-apps-");
    writeFileSync(
      join(apps, "org.example.DeskOpenTest.desktop"),
      [
        "[Desktop Entry]",
        "Type=Application",
        "Name=Desk Open Test",
        `Exec=${PYTHON} ${join(FIXTURES, "gtk_app.py")} desk-open-test DeskOpenTest "Opened Window" 700 120`,
        "StartupWMClass=DeskOpenTest",
        "",
      ].join("\n"),
    );
    backend = new X11DeskBackend({
      display: DISPLAY ?? "",
      python: PYTHON,
      env: { ...process.env, DISPLAY },
      applicationDirs: [apps],
    });
    await backend.connect();
    guard = createDeskGuard(backend, {
      workspaceFolder: tempDir("desk-x11-ws-"),
    });
  });

  afterAll(async () => {
    screensaver("unlock");
    await backend?.close();
    main?.stop();
  });

  test("sessions reports the X display, unlocked", async () => {
    const [session] = await backend.sessions(AbortSignal.timeout(5_000));
    expect(session).toMatchObject({
      sessionKey: "default",
      kind: "x11",
      display: DISPLAY,
      interactive: true,
      locked: false,
      width: 1280,
      height: 800,
      missingPermissions: [],
    });
  });

  test("list_windows lists the GTK window by WM_CLASS with its process", async () => {
    const r = await act({ type: "list_windows", app: "DeskV3Test" });
    expect(r.ok).toBe(true);
    expect(r.windows).toHaveLength(1);
    const [w] = r.windows!;
    expect(w).toMatchObject({
      app: "DeskV3Test",
      title: "Desk V3 Test",
      state: "normal",
    });
    expect(w!.pid).toBe(main.child.pid);
    expect(w!.processName).toStartWith("python3");
    expect(w!.bounds.w).toBeGreaterThanOrEqual(480);
    const all = await act({ type: "list_windows" });
    expect(all.windows!.length).toBeGreaterThanOrEqual(1);
    const none = await act({ type: "list_windows", app: "NoSuchApp" });
    expect(none).toMatchObject({ ok: true, windows: [] });
  });

  test("get reads a window's title, state and bounds, and an element's name, value and state", async () => {
    const window = { by: "window" as const, app: "DeskV3Test" };
    expect(
      (await act({ type: "get", target: window, what: "name" })).value,
    ).toBe("Desk V3 Test");
    expect(
      (await act({ type: "get", target: window, what: "state" })).value,
    ).toBe("normal");
    const bounds = (await act({ type: "get", target: window, what: "bounds" }))
      .value;
    expect(bounds).toMatchObject({
      w: expect.any(Number),
      h: expect.any(Number),
    });
    const attrs = await act({
      type: "get",
      target: window,
      what: "attributes",
    });
    expect(attrs.value).toMatchObject({
      app: "DeskV3Test",
      instance: "desk-v3-test",
    });

    const tree = await act({
      type: "snapshot",
      scope: { app: "DeskV3Test" },
      maxNodes: 500,
    });
    const snap = tree.snapshot as DeskTreeSnapshot;
    const name = snap.nodes.find((x) => x.role === "text" && x.name === "Name");
    const password = snap.nodes.find((x) => x.role === "password text");
    expect(name).toBeDefined();
    expect(password).toBeDefined();
    await act({ type: "click", target: { by: "ref", ref: name!.ref } });
    await act({ type: "type", text: "Grace" });
    await main.waitFor((e) => e.event === "entry" && e["text"] === "Grace");
    const ref = { by: "ref" as const, ref: name!.ref };
    expect((await act({ type: "get", target: ref, what: "name" })).value).toBe(
      "Name",
    );
    expect((await act({ type: "get", target: ref, what: "value" })).value).toBe(
      "Grace",
    );
    expect((await act({ type: "get", target: ref, what: "text" })).value).toBe(
      "Grace",
    );
    expect(
      (await act({ type: "get", target: ref, what: "state" })).value,
    ).toMatchObject({
      enabled: "true",
      visible: "true",
    });
    await act({
      type: "type",
      target: { by: "ref", ref: password!.ref },
      text: "hunter2",
    });
    const secret = await act({
      type: "get",
      target: { by: "ref", ref: password!.ref },
      what: "value",
    });
    expect(secret).toMatchObject({ ok: true, value: null });
    const secretText = await act({
      type: "get",
      target: { by: "ref", ref: password!.ref },
      what: "text",
    });
    expect(secretText.value).toBeNull();
    const missing = await act({
      type: "get",
      target: { by: "ref", ref: "e99999" },
      what: "name",
    });
    expect(missing.error).toMatchObject({
      code: "TARGET_NOT_FOUND",
      detail: { matches: 0 },
    });
  });

  test("snapshot with options is a desk-tree-v1 tree whose refs act", async () => {
    const r = await act({
      type: "snapshot",
      scope: { app: "DeskV3Test" },
      depth: 64,
    });
    expect(r.error).toBeUndefined();
    const snap = r.snapshot as DeskTreeSnapshot;
    expect(snap.format).toBe("desk-tree-v1");
    expect(snap.window).toMatchObject({
      app: "DeskV3Test",
      title: "Desk V3 Test",
    });
    const root = snap.nodes[0]!;
    expect(root).toMatchObject({ depth: 0 });
    expect(root.parentRef).toBeUndefined();
    const greet = snap.nodes.find(
      (x) => x.role === "push button" && x.name === "Greet",
    );
    expect(greet).toBeDefined();
    expect(greet!.depth).toBeGreaterThan(0);
    expect(snap.nodes.some((x) => x.ref === greet!.parentRef)).toBe(true);
    main.events.length = 0;
    expect(
      (await act({ type: "click", target: { by: "ref", ref: greet!.ref } })).ok,
    ).toBe(true);
    await main.waitFor((e) => e.event === "greeted");
    const small = await act({ type: "snapshot", maxNodes: 3 });
    expect(
      (small.snapshot as DeskTreeSnapshot).nodes.length,
    ).toBeLessThanOrEqual(3);
    expect((small.snapshot as DeskTreeSnapshot).truncated).toBe(true);
    const withAttributes = await act({
      type: "snapshot",
      scope: { app: "DeskV3Test" },
      attributes: ["toolkit"],
      maxNodes: 5,
    });
    const first = (withAttributes.snapshot as DeskTreeSnapshot)
      .nodes[0] as unknown as {
      attributes?: Record<string, string>;
    };
    expect(first.attributes).toEqual({ toolkit: expect.any(String) });
    const missing = await act({
      type: "snapshot",
      scope: { app: "NoSuchApp" },
    });
    expect(missing.error).toMatchObject({
      code: "TARGET_NOT_FOUND",
      detail: { matches: 0 },
    });
    const shallow = await act({
      type: "snapshot",
      scope: { app: "DeskV3Test" },
      depth: 1,
    });
    expect(
      (shallow.snapshot as DeskTreeSnapshot).nodes.every((x) => x.depth === 0),
    ).toBe(true);
  });

  test("highlight outlines the target on the screen for its duration and never acts", async () => {
    const tree = await act({ type: "snapshot", scope: { app: "DeskV3Test" } });
    const greet = (tree.snapshot as DeskTreeSnapshot).nodes.find(
      (x) => x.name === "Greet",
    )!;
    main.events.length = 0;
    const r = await act({
      type: "highlight",
      target: { by: "ref", ref: greet.ref },
      durationMs: 1_500,
    });
    expect(r.ok).toBe(true);
    expect(r.matches).toHaveLength(1);
    expect(r.matches![0]).toMatchObject({
      ref: greet.ref,
      role: "push button",
      name: "Greet",
    });
    const b = greet.bounds;
    const edge = { x: b.x - 2, y: b.y + Math.floor(b.h / 2) };
    const during = await act({ type: "screenshot" });
    // "orange red" is 255, 69, 0.
    expect(pixelOf(during.screenshotPng!, edge.x, edge.y)).toEqual([
      255, 69, 0,
    ]);
    // The outline lets clicks through and goes away on its own.
    await Bun.sleep(2_000);
    const after = await act({ type: "screenshot" });
    expect(pixelOf(after.screenshotPng!, edge.x, edge.y)).not.toEqual([
      255, 69, 0,
    ]);
    expect(main.events.some((e) => e.event === "greeted")).toBe(false);

    const windowed = await act({
      type: "highlight",
      target: { by: "window", app: "DeskV3Test" },
      durationMs: 10,
    });
    const windowRef = windowed.matches![0]!.ref;
    expect(windowRef).toMatch(/^w\d+$/);
    expect(windowed.matches![0]).toMatchObject({
      role: "frame",
      name: "Desk V3 Test",
    });
    // A window ref is a ref target like any other.
    const viaRef = await act({
      type: "get",
      target: { by: "ref", ref: windowRef },
      what: "name",
    });
    expect(viaRef.value).toBe("Desk V3 Test");
    const point = await act({
      type: "highlight",
      target: { by: "point", x: b.x + 2, y: b.y + 2 },
      durationMs: 10,
    });
    expect(point.matches![0]).toMatchObject({ ref: windowRef });
  });

  test("a window ref works only once a result handed it out; version 2 callers see no change", async () => {
    const outlined = await act({
      type: "highlight",
      target: { by: "window", app: "DeskV3Test" },
      durationMs: 10,
    });
    const windowRef = outlined.matches?.[0]?.ref ?? "";
    expect(windowRef).toMatch(/^w\d+$/);

    // A second backend has its own helper, which never handed that ref out.
    const fresh = new X11DeskBackend({
      display: DISPLAY ?? "",
      python: PYTHON,
      env: { ...process.env, DISPLAY },
    });
    try {
      await fresh.connect();
      const freshGuard = createDeskGuard(fresh, {
        workspaceFolder: tempDir("desk-x11-ws-"),
      });
      let k = 0;
      const send = (action: DeskAction, v3: boolean) =>
        freshGuard.act({
          deskId: "desk-v3-fresh",
          fencingToken: "1",
          idempotencyKey: `fresh-${++k}`,
          timeoutMs: 20_000,
          action,
          ...(v3 ? { deskContractVersion: DESK_CONTRACT_VERSION } : {}),
        });
      const greetedBefore = main.events.filter(
        (e) => e.event === "greeted",
      ).length;
      // Version 2: exactly the refusal it got before desk contract v3, and
      // nothing is clicked.
      const target = { by: "ref", ref: windowRef } as const;
      for (const action of [
        { type: "click", target },
        { type: "type", text: "x", target },
        { type: "scroll", dx: 0, dy: 100, target },
      ] satisfies DeskAction[]) {
        const r = await send(action, false);
        expect(r.ok).toBe(false);
        expect(r.error).toEqual({
          code: "TARGET_NOT_FOUND",
          message: `ref ${windowRef} is unknown; take a snapshot first`,
        });
      }
      expect(main.events.filter((e) => e.event === "greeted").length).toBe(
        greetedBefore,
      );
      // Version 3: the same refusal, with detail.matches 0, until a result
      // of this helper hands the ref out. list_windows does not (a
      // DeskWindow carries no ref); a highlight window match does.
      const before = await send({ type: "get", target, what: "name" }, true);
      expect(before.error).toMatchObject({
        code: "TARGET_NOT_FOUND",
        message: `ref ${windowRef} is unknown; take a snapshot first`,
        detail: { matches: 0 },
      });
      await send({ type: "list_windows", app: "DeskV3Test" }, true);
      const stillUnknown = await send(
        { type: "get", target, what: "name" },
        true,
      );
      expect(stillUnknown.error?.code).toBe("TARGET_NOT_FOUND");
      const handed = await send(
        {
          type: "highlight",
          target: { by: "window", app: "DeskV3Test" },
          durationMs: 10,
        },
        true,
      );
      expect(handed.matches?.[0]?.ref).toBe(windowRef);
      const after = await send({ type: "get", target, what: "name" }, true);
      expect(after).toMatchObject({ ok: true, value: "Desk V3 Test" });
    } finally {
      await fresh.close();
    }
  });

  test("window_state maximizes, restores, minimizes and restores again", async () => {
    const other = new GtkWindow(
      "desk-state-test",
      "DeskStateTest",
      "State Window",
      400,
      300,
    );
    try {
      await other.waitFor((e) => e.event === "ready", 30_000);
      const max = await act({
        type: "window_state",
        app: "DeskStateTest",
        state: "maximized",
      });
      expect(max.ok).toBe(true);
      expect(max.windows![0]).toMatchObject({
        state: "maximized",
        bounds: { w: 1280, h: 800 },
      });
      const normal = await act({
        type: "window_state",
        app: "DeskStateTest",
        state: "normal",
      });
      expect(normal.windows![0]!.state).toBe("normal");
      expect(normal.windows![0]!.bounds.w).toBeLessThan(1280);
      const min = await act({
        type: "window_state",
        app: "DeskStateTest",
        state: "minimized",
      });
      expect(min.windows![0]!.state).toBe("minimized");
      const back = await act({
        type: "window_state",
        app: "DeskStateTest",
        state: "normal",
      });
      expect(back.windows![0]!.state).toBe("normal");
      const missing = await act({
        type: "window_state",
        app: "NoSuchApp",
        state: "normal",
      });
      expect(missing.error).toMatchObject({
        code: "TARGET_NOT_FOUND",
        detail: { matches: 0 },
      });
    } finally {
      other.stop();
    }
  });

  test("close_app closes politely (WM_DELETE_WINDOW without a window manager)", async () => {
    const other = new GtkWindow(
      "desk-close-test",
      "DeskCloseTest",
      "Close Me",
      500,
      400,
    );
    try {
      await other.waitFor((e) => e.event === "ready", 30_000);
      const r = await act({
        type: "close_app",
        app: "DeskCloseTest",
        title: "close me",
      });
      expect(r.ok).toBe(true);
      await other.waitForExit();
      const again = await act({ type: "close_app", app: "DeskCloseTest" });
      expect(again.error).toMatchObject({
        code: "TARGET_NOT_FOUND",
        detail: { matches: 0 },
      });
    } finally {
      other.stop();
    }
  });

  test("open_app starts a registered desktop entry and waits for its window", async () => {
    const r = await act(
      { type: "open_app", app: "DeskOpenTest", waitForTitle: "Opened" },
      30_000,
    );
    expect(r.ok).toBe(true);
    expect(r.windows).toHaveLength(1);
    expect(r.windows![0]).toMatchObject({
      app: "DeskOpenTest",
      title: "Opened Window",
    });
    const closed = await act({ type: "close_app", app: "DeskOpenTest" });
    expect(closed.ok).toBe(true);
    const path = await act({ type: "open_app", app: "/usr/bin/xterm" });
    expect(path.error).toMatchObject({
      code: "TARGET_NOT_FOUND",
      detail: { matches: 0 },
    });
  });

  test("with an app scope, other apps' windows are neither listed nor readable", async () => {
    const listed = await scoped({ type: "list_windows" }, ["someotherapp"]);
    expect(listed).toEqual({ ok: true, windows: [] });
    const read = await scoped(
      {
        type: "get",
        target: { by: "window", app: "DeskV3Test" },
        what: "name",
      },
      ["someotherapp"],
    );
    expect(read.error).toMatchObject({
      code: "LOCAL_CONSENT_OFF",
      message: "app 'DeskV3Test' is not on the allow list",
    });
    // Refused before any window is looked up, so no title is confirmed.
    for (const action of [
      { type: "close_app", app: "DeskV3Test", title: "no such title" },
      { type: "window_state", app: "DeskV3Test", state: "maximized" },
      { type: "snapshot", scope: { app: "DeskV3Test" } },
    ] satisfies DeskAction[]) {
      const r = await scoped(action, ["someotherapp"]);
      expect(r.error?.code).toBe("LOCAL_CONSENT_OFF");
    }
    const byTitle = await scoped(
      { type: "snapshot", scope: { title: "Desk V3" } },
      ["someotherapp"],
    );
    // Only approved apps' windows are searched by title: none matches here.
    expect(byTitle.error).toMatchObject({
      code: "TARGET_NOT_FOUND",
      detail: { matches: 0 },
    });
    const opened = await scoped({ type: "open_app", app: "DeskOpenTest" }, [
      "someotherapp",
    ]);
    expect(opened.error?.code).toBe("LOCAL_CONSENT_OFF");
    const allowed = await scoped({ type: "list_windows" }, ["deskv3test"]);
    expect(allowed.windows?.map((w) => w.app)).toEqual(["DeskV3Test"]);
  });

  test("a locked screen refuses v3 actions with DESK_UNAVAILABLE; v2 actions are unchanged", async () => {
    screensaver("lock");
    try {
      const [session] = await backend.sessions();
      expect(session!.locked).toBe(true);
      const listed = await act({ type: "list_windows" });
      expect(listed.error).toMatchObject({
        code: "DESK_UNAVAILABLE",
        detail: { reason: "locked" },
      });
      const opened = await act({ type: "open_app", app: "DeskOpenTest" });
      expect(opened.error?.code).toBe("DESK_UNAVAILABLE");
      const click = await act({
        type: "click",
        target: { by: "point", x: 1200, y: 780 },
      });
      expect(click.ok).toBe(true);
    } finally {
      screensaver("unlock");
    }
    const [session] = await backend.sessions();
    expect(session!.locked).toBe(false);
    expect((await act({ type: "list_windows" })).ok).toBe(true);
  });
});
