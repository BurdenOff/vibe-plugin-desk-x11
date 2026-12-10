/**
 * Desk contract v3 on the X11 backend (P2-05x), against the fake helper:
 * capabilities and routing through the SDK guard, the result readers, tree
 * snapshots, sessions, `open_app` and the shared contract suite.
 */
import { describe, expect, test } from "bun:test";
import { mkdirSync, writeFileSync } from "node:fs";
import { join } from "node:path";

import {
  createDeskGuard,
  DESK_CONTRACT_VERSION,
  type DeskAction,
  type DeskActResult,
  type DeskActionType,
} from "@vibecontrols/plugin-sdk/desk";
import {
  guardContractSubject,
  isDeskTreeSnapshot,
  runDeskContractSuite,
} from "@vibecontrols/plugin-sdk/desk/testing";

import {
  processName,
  readBounds,
  readGetValue,
  readMatch,
  readWindow,
  X11_ACTIONS,
  X11_TARGET_KINDS,
  X11DeskBackend,
} from "../backend.js";
import { HelperError, X11Helper } from "../helper.js";
import { FAKE_HELPER, fakeStarter, tempDir } from "./helpers.js";

function setup(
  extraEnv: Record<string, string> = {},
  applicationDirs: readonly string[] = [],
  mode = "ready",
) {
  const backend = new X11DeskBackend({
    display: ":99",
    env: { PATH: process.env.PATH, HOME: tempDir("desk-x11-home-") },
    start: fakeStarter(mode, [], extraEnv),
    abortGraceMs: 100,
    applicationDirs,
  });
  const guard = createDeskGuard(backend, { workspaceFolder: tempDir() });
  let n = 0;
  const act = (
    action: DeskAction,
    timeoutMs = 10_000,
    context: { appScope?: { apps: string[] } } = {},
  ): Promise<DeskActResult> => {
    if (context.appScope) {
      // The desk meta passes the scope in act's context (the SDK type does
      // not declare it); call the backend directly the way the meta does.
      const scopedContext = {
        deskId: "desk-1",
        signal: AbortSignal.timeout(timeoutMs),
        paths: {},
        appScope: context.appScope,
      };
      return backend
        .act(action, scopedContext)
        .then((r) => ({ ...r, provenance: "UNTRUSTED" as const }));
    }
    return guard.act({
      deskId: "desk-1",
      fencingToken: "1",
      idempotencyKey: `v3-${++n}`,
      timeoutMs,
      action,
      deskContractVersion: DESK_CONTRACT_VERSION,
    });
  };
  return { backend, act };
}

describe("capabilities", () => {
  test("reports the v3 actions, the v2 target kinds and no selector platform", () => {
    const { backend } = setup();
    const caps = backend.capabilities();
    expect(caps.actions).toEqual([...X11_ACTIONS]);
    expect(caps.targetKinds).toEqual([...X11_TARGET_KINDS]);
    expect(caps.selectorPlatforms).toEqual([]);
    expect(caps.nativeRecordInput).toBe(true);
    expect(caps.nativePickPoint).toBe(true);
    expect(caps.recordingIndicator).toBe(true);
    expect(caps.enforcesExpectedWindow).toBe(true);
    const v3: DeskActionType[] = [
      "find",
      "get",
      "list_windows",
      "open_app",
      "close_app",
      "window_state",
      "highlight",
    ];
    for (const a of v3) expect(caps.actions).toContain(a);
    const absent: DeskActionType[] = [
      "invoke",
      "set_value",
      "navigate",
      "secret_fill",
    ];
    for (const a of absent) expect(caps.actions).not.toContain(a);
  });

  test("the guard refuses selector, image and text targets before the backend", async () => {
    const { act } = setup();
    const selector = await act({
      type: "click",
      target: {
        by: "selector",
        platform: "atspi",
        path: [{ role: "push button", name: "OK" }],
      },
    });
    expect(selector.error?.code).toBe("UNSUPPORTED_ON_DESK");
    const text = await act({
      type: "get",
      target: { by: "text", text: "OK" },
      what: "name",
    });
    expect(text.error?.code).toBe("UNSUPPORTED_ON_DESK");
    const invoke = await act({
      type: "invoke",
      target: { by: "ref", ref: "e1" },
    });
    expect(invoke.error?.code).toBe("UNSUPPORTED_ON_DESK");
  });
});

describe("v3 actions through the guard", () => {
  test("list_windows returns DeskWindows with the process name", async () => {
    const { act, backend } = setup();
    const r = await act({ type: "list_windows", app: "Mousepad" });
    expect(r.ok).toBe(true);
    expect(r.windows).toHaveLength(1);
    expect(r.windows![0]).toMatchObject({
      app: "Mousepad",
      title: "Untitled 1 - Mousepad",
      state: "normal",
      focused: true,
      bounds: { x: 10, y: 20, w: 300, h: 200 },
      // The fake helper reports its own process, which Bun runs.
      pid: expect.any(Number),
      processName: "bun",
    });
    expect(r.windows![0]).not.toHaveProperty("ref");
    await backend.close();
  });

  test("list_windows drops malformed windows", async () => {
    const { act, backend } = setup({
      FAKE_WINDOWS: JSON.stringify([
        {
          app: "A",
          title: "t",
          bounds: { x: 0, y: 0, w: 1, h: 1 },
          state: "odd",
        },
        { app: "B", title: "t", bounds: { x: 0, y: 0 }, state: "normal" },
        7,
        {
          app: "C",
          title: "t",
          bounds: { x: 0, y: 0, w: 1, h: 1 },
          state: "minimized",
          pid: -1,
        },
      ]),
    });
    const r = await act({ type: "list_windows" });
    expect(r.windows).toEqual([
      {
        app: "C",
        title: "t",
        bounds: { x: 0, y: 0, w: 1, h: 1 },
        state: "minimized",
        focused: false,
      },
    ]);
    await backend.close();
  });

  test("close_app and window_state pass the app, title and state", async () => {
    const { act, backend } = setup();
    const closed = await act({
      type: "close_app",
      app: "Mousepad",
      title: "Untitled",
    });
    expect(closed.ok).toBe(true);
    const state = await act({
      type: "window_state",
      app: "Mousepad",
      title: "Untitled",
      state: "maximized",
    });
    expect(state.ok).toBe(true);
    expect(state.windows![0]!.state).toBe("maximized");
    const plain = await act({
      type: "window_state",
      app: "Mousepad",
      state: "minimized",
    });
    expect(plain.windows![0]!.state).toBe("minimized");
    expect((await act({ type: "close_app", app: "Mousepad" })).ok).toBe(true);
    await backend.close();
  });

  test("get returns the helper's value, and refuses an unreadable one", async () => {
    const { act, backend } = setup();
    const r = await act({
      type: "get",
      target: { by: "ref", ref: "e1" },
      what: "attributes",
      attributes: ["toolkit"],
    });
    expect(r).toMatchObject({ ok: true, value: "OK" });
    await backend.close();
    const odd = setup({ FAKE_GET_VALUE: "[1,2]" });
    const bad = await odd.act({
      type: "get",
      target: { by: "window", app: "x" },
      what: "name",
    });
    expect(bad.error?.code).toBe("DESK_OFFLINE");
    await odd.backend.close();
  });

  test("get on a missing ref is TARGET_NOT_FOUND with detail.matches = 0 for v3 callers", async () => {
    const { act, backend } = setup();
    const r = await act({
      type: "get",
      target: { by: "ref", ref: "missing" },
      what: "name",
    });
    expect(r.error).toMatchObject({
      code: "TARGET_NOT_FOUND",
      detail: { matches: 0 },
    });
    await backend.close();
  });

  test("highlight returns the well-formed matches and checks the duration", async () => {
    const { act, backend } = setup();
    const r = await act({
      type: "highlight",
      target: { by: "ref", ref: "e3" },
      durationMs: 500,
    });
    expect(r.ok).toBe(true);
    expect(r.matches).toEqual([
      {
        ref: "e3",
        role: "push button",
        name: "OK",
        enabled: true,
        visible: true,
        bounds: { x: 10, y: 20, w: 300, h: 200 },
      },
    ]);
    const long = await act({
      type: "highlight",
      target: { by: "point", x: 1, y: 1 },
      durationMs: 3_001,
    });
    expect(long.error?.code).toBe("TARGET_NOT_FOUND");
    await backend.close();
  });

  test("snapshot without options keeps the version 2 shape", async () => {
    const { act, backend } = setup();
    const r = await act({ type: "snapshot" });
    expect(r.ok).toBe(true);
    expect(isDeskTreeSnapshot(r.snapshot)).toBe(false);
    await backend.close();
  });

  test("snapshot with options answers desk-tree-v1 and passes the options on", async () => {
    const { act, backend } = setup();
    const r = await act({
      type: "snapshot",
      scope: { app: "Mousepad", title: "Untitled" },
      depth: 4,
      attributes: ["toolkit"],
      maxNodes: 2,
    });
    expect(r.ok).toBe(true);
    expect(isDeskTreeSnapshot(r.snapshot)).toBe(true);
    const snap = r.snapshot as {
      nodes: Array<Record<string, unknown>>;
      truncated: boolean;
      window?: Record<string, unknown>;
    };
    expect(snap.nodes).toHaveLength(2);
    expect(snap.nodes[1]).toMatchObject({
      ref: "e2",
      value: "hello",
      depth: 1,
      parentRef: "e1",
    });
    expect(snap.truncated).toBe(true);
    expect(snap.window).toMatchObject({ app: "Mousepad", state: "normal" });
    const target = await act({
      type: "snapshot",
      scope: { target: { by: "window", app: "Mousepad", title: "Untitled" } },
    });
    expect((target.snapshot as { nodes: unknown[] }).nodes).toHaveLength(3);
    await backend.close();
  });

  test("a v3 refusal for a locked screen keeps its code and only short detail values", async () => {
    const helper = await X11Helper.start({
      command: FAKE_HELPER,
      env: { PATH: process.env.PATH ?? "", FAKE_MODE: "ready" },
    });
    // `locked` is a fake op that answers DESK_UNAVAILABLE with a long value.
    const err: unknown = await helper
      .request("locked")
      .catch((e: unknown) => e);
    expect(err).toBeInstanceOf(HelperError);
    if (!(err instanceof HelperError)) return;
    expect(err.code).toBe("DESK_UNAVAILABLE");
    expect(err.detail).toEqual({ reason: "locked" });
    helper.kill();
  });

  test("version 2 callers never see detail", async () => {
    const { backend } = setup();
    const guard = createDeskGuard(backend, { workspaceFolder: tempDir() });
    const r = await guard.act({
      deskId: "d",
      fencingToken: "1",
      idempotencyKey: "v2",
      timeoutMs: 5_000,
      action: { type: "click", target: { by: "ref", ref: "missing" } },
    });
    expect(r.error?.code).toBe("TARGET_NOT_FOUND");
    expect(r.error).not.toHaveProperty("detail");
    await backend.close();
  });
});

describe("sessions", () => {
  test("reports the X session", async () => {
    const { backend } = setup();
    const [session, ...rest] = await backend.sessions();
    expect(rest).toHaveLength(0);
    expect(session).toEqual({
      sessionKey: "default",
      kind: "x11",
      display: ":99",
      interactive: true,
      locked: false,
      width: 1280,
      height: 800,
      scale: 1.5,
      busy: null,
      missingPermissions: [],
    });
    await backend.close();
  });

  test("reports a locked screen and a missing accessibility bus", async () => {
    const { backend } = setup({ FAKE_LOCKED: "1" }, [], "no-atspi");
    const [session] = await backend.sessions(AbortSignal.timeout(5_000));
    expect(session).toMatchObject({
      locked: true,
      missingPermissions: ["accessibility"],
    });
    await backend.close();
  });

  test("names the user from the desk environment", async () => {
    const backend = new X11DeskBackend({
      display: ":5",
      env: { PATH: process.env.PATH, USER: "rpatest" },
      start: fakeStarter(),
    });
    const [session] = await backend.sessions();
    expect(session?.user).toBe("rpatest");
    await backend.close();
  });
});

describe("open_app", () => {
  function appsDir(entries: Record<string, string>): string {
    const dir = tempDir("desk-x11-apps-");
    for (const [name, text] of Object.entries(entries)) {
      const path = join(dir, name);
      mkdirSync(join(path, ".."), { recursive: true });
      writeFileSync(path, text);
    }
    return dir;
  }

  const entry = (exec: string, extra = "") =>
    `[Desktop Entry]\nType=Application\nName=Mouse Pad\nExec=${exec}\n${extra}`;

  test("starts a registered app and returns its windows (matched by StartupWMClass)", async () => {
    const dir = appsDir({
      // The fake helper's window carries the fake helper's pid, not this
      // app's, so StartupWMClass is what matches it.
      "org.xfce.mousepad.desktop": entry(
        "true %F",
        "StartupWMClass=Mousepad\n",
      ),
    });
    const { act, backend } = setup({ FAKE_NEW_WINDOW: "1" }, [dir]);
    const r = await act({
      type: "open_app",
      app: "org.xfce.mousepad",
      args: ["notes.txt"],
    });
    expect(r.ok).toBe(true);
    expect(r.windows).toHaveLength(1);
    expect(r.windows![0]!.app).toBe("Mousepad");
    await backend.close();
  });

  test("waits for waitForTitle", async () => {
    const dir = appsDir({ "mousepad.desktop": entry("true") });
    const { act, backend } = setup({}, [dir]);
    const r = await act({
      type: "open_app",
      app: "mousepad",
      waitForTitle: "untitled 1",
    });
    expect(r.ok).toBe(true);
    expect(r.windows![0]!.title).toBe("Untitled 1 - Mousepad");
    await backend.close();
  });

  test("times out when waitForTitle never shows", async () => {
    const dir = appsDir({ "mousepad.desktop": entry("true") });
    const { act, backend } = setup({}, [dir]);
    const r = await act(
      { type: "open_app", app: "mousepad", waitForTitle: "never" },
      1_000,
    );
    expect(r.error?.code).toBe("TIMEOUT");
    await backend.close();
  });

  test("refuses paths, command lines and unknown apps", async () => {
    const dir = appsDir({ "mousepad.desktop": entry("true") });
    const { act, backend } = setup({}, [dir]);
    for (const app of [
      "/usr/bin/xterm",
      "xterm -e sh",
      "../mousepad",
      "nope",
    ]) {
      const r = await act({ type: "open_app", app });
      expect(r.error).toMatchObject({
        code: "TARGET_NOT_FOUND",
        detail: { matches: 0 },
      });
    }
    await backend.close();
  });

  test("refuses option-like arguments and arguments for an app that takes none", async () => {
    const dir = appsDir({
      "mousepad.desktop": entry("true %U"),
      "plain.desktop": entry("true"),
    });
    const { act, backend } = setup({}, [dir]);
    const option = await act({
      type: "open_app",
      app: "mousepad",
      args: ["--remote-debugging-port=9222"],
    });
    expect(option.error?.code).toBe("TARGET_NOT_FOUND");
    expect(option.error?.message).toContain("may not start with '-'");
    const none = await act({ type: "open_app", app: "plain", args: ["a.txt"] });
    expect(none.error?.message).toContain("takes no files or URLs");
    await backend.close();
  });

  test("with an app scope, opens only an approved app", async () => {
    const dir = appsDir({
      "mousepad.desktop": entry("true", "StartupWMClass=Mousepad\n"),
    });
    const { act, backend } = setup({ FAKE_NEW_WINDOW: "1" }, [dir]);
    const refused = await act({ type: "open_app", app: "mousepad" }, 10_000, {
      appScope: { apps: ["gedit"] },
    });
    expect(refused.error).toMatchObject({
      code: "LOCAL_CONSENT_OFF",
      message: "app 'mousepad' is not on the allow list",
    });
    const allowed = await act({ type: "open_app", app: "mousepad" }, 10_000, {
      appScope: { apps: ["mousepad"] },
    });
    expect(allowed.ok).toBe(true);
    await backend.close();
  });

  test("with an app scope, never starts an entry from the home folder or one that runs commands", async () => {
    const dir = appsDir({
      "shelly.desktop": entry("sh -c id"),
      "envpy.desktop": entry("env A=1 python3"),
      "mousepad.desktop": entry("true", "StartupWMClass=Mousepad\n"),
    });
    const { act, backend } = setup({ FAKE_NEW_WINDOW: "1" }, [dir]);
    for (const app of ["shelly", "envpy"]) {
      const r = await act({ type: "open_app", app }, 10_000, {
        appScope: { apps: [app] },
      });
      expect(r.error).toMatchObject({ code: "LOCAL_CONSENT_OFF" });
      expect(r.error?.message).toContain("runs commands");
    }
    await backend.close();
  });

  test("an app that is already running must show a new window, else answers after the wait", async () => {
    const dir = appsDir({
      "mousepad.desktop": entry("true", "StartupWMClass=Mousepad\n"),
    });
    const { backend } = setup({}, [dir]);
    const started = Date.now();
    const r = await backend.act(
      { type: "open_app", app: "mousepad" },
      { deskId: "d", signal: AbortSignal.timeout(15_000), paths: {} },
    );
    expect(r.ok).toBe(true);
    expect(r.windows).toHaveLength(1);
    expect(Date.now() - started).toBeGreaterThanOrEqual(9_000);
    await backend.close();
  }, 20_000);

  test("an app that exits with an error and shows no window is TARGET_NOT_FOUND", async () => {
    const dir = appsDir({ "broken.desktop": entry("false") });
    const { act, backend } = setup({}, [dir]);
    const r = await act({ type: "open_app", app: "broken", waitForTitle: "x" });
    expect(r.error?.code).toBe("TARGET_NOT_FOUND");
    expect(r.error?.message).toContain("exited with code 1");
    await backend.close();
  });

  test("with an app scope, an unapproved name is refused before any lookup", async () => {
    const dir = appsDir({ "keepass.desktop": entry("true") });
    const { act, backend } = setup({}, [dir]);
    const installed = await act({ type: "open_app", app: "keepass" }, 10_000, {
      appScope: { apps: ["gedit"] },
    });
    const missing = await act({ type: "open_app", app: "nothing" }, 10_000, {
      appScope: { apps: ["gedit"] },
    });
    expect(installed.error?.code).toBe("LOCAL_CONSENT_OFF");
    expect(missing.error?.code).toBe("LOCAL_CONSENT_OFF");
    await backend.close();
  });

  test("is refused while the screen is locked", async () => {
    const dir = appsDir({ "mousepad.desktop": entry("true") });
    const { act, backend } = setup({ FAKE_LOCKED: "1" }, [dir]);
    const r = await act({ type: "open_app", app: "mousepad" });
    expect(r.error).toMatchObject({
      code: "DESK_UNAVAILABLE",
      detail: { reason: "locked" },
    });
    await backend.close();
  });

  test("reports an app whose program is missing", async () => {
    const dir = appsDir({ "ghost.desktop": entry("/nonexistent/ghost-app") });
    const { act, backend } = setup({}, [dir]);
    const r = await act({ type: "open_app", app: "ghost" });
    expect(r.error?.code).toBe("TARGET_NOT_FOUND");
    expect(r.error?.message).toContain("could not be started");
    await backend.close();
  });

  test("returns no windows when none shows in time without waitForTitle", async () => {
    const dir = appsDir({
      "other.desktop": entry("true", "StartupWMClass=Other\n"),
    });
    const { backend } = setup({}, [dir]);
    const started = Date.now();
    const r = await backend.act(
      { type: "open_app", app: "other" },
      { deskId: "d", signal: AbortSignal.timeout(15_000), paths: {} },
    );
    expect(r).toEqual({ ok: true, windows: [] });
    expect(Date.now() - started).toBeGreaterThanOrEqual(9_000);
    await backend.close();
  }, 20_000);
});

describe("result readers", () => {
  test("readBounds", () => {
    expect(readBounds({ x: 1, y: 2, w: 3, h: 4 })).toEqual({
      x: 1,
      y: 2,
      w: 3,
      h: 4,
    });
    expect(readBounds({ x: 1, y: 2, w: 3 })).toBeNull();
    expect(readBounds({ x: 1.5, y: 2, w: 3, h: 4 })).toBeNull();
    expect(readBounds(null)).toBeNull();
  });

  test("readWindow", () => {
    const base = {
      app: "A",
      title: "T",
      bounds: { x: 0, y: 0, w: 1, h: 1 },
      state: "normal" as const,
    };
    expect(readWindow({ ...base, focused: true, pid: 9, ref: "w1" })).toEqual({
      ...base,
      focused: true,
      pid: 9,
    });
    expect(readWindow({ ...base, app: 3 })).toBeNull();
    expect(readWindow([])).toBeNull();
  });

  test("readMatch", () => {
    const b = { x: 0, y: 0, w: 1, h: 1 };
    expect(
      readMatch({
        ref: "e1",
        role: "text",
        value: "v",
        className: "C",
        bounds: b,
      }),
    ).toEqual({
      ref: "e1",
      role: "text",
      value: "v",
      className: "C",
      enabled: false,
      visible: false,
      bounds: b,
    });
    expect(readMatch({ ref: "e1", bounds: b })).toBeNull();
    expect(readMatch("e1")).toBeNull();
  });

  test("readGetValue", () => {
    expect(readGetValue(null)).toBeNull();
    expect(readGetValue("t")).toBe("t");
    expect(readGetValue(true)).toBe(true);
    expect(readGetValue(2.5)).toBe(2.5);
    expect(readGetValue(Number.NaN)).toBeUndefined();
    expect(readGetValue({ x: 1, y: 2, w: 3, h: 4 })).toEqual({
      x: 1,
      y: 2,
      w: 3,
      h: 4,
    });
    expect(readGetValue({ a: "1", b: 2 })).toEqual({ a: "1" });
    expect(readGetValue([1])).toBeUndefined();
  });

  test("processName", async () => {
    expect(typeof (await processName(process.pid))).toBe("string");
    expect(await processName(2 ** 30)).toBeUndefined();
  });
});

describe("shared desk contract suite (plugin-sdk desk/testing)", () => {
  runDeskContractSuite(
    () => {
      const backend = new X11DeskBackend({
        display: ":99",
        env: { PATH: process.env.PATH, HOME: tempDir("desk-x11-home-") },
        start: fakeStarter(),
        applicationDirs: [],
      });
      return guardContractSubject(backend, {
        workspaceFolder: tempDir(),
        targets: {
          one: { by: "ref", ref: "e1" },
          none: { by: "ref", ref: "missing" },
        },
      });
    },
    (name, fn) => test(name, fn),
  );
});
