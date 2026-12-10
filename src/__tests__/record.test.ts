/**
 * BOFF-19528 Stage 2b (Linux / X11) tests: native `onRecordInput`,
 * click-swallowing `pickPoint`, `showRecording` / recording indicator mode,
 * `DeskMatch.window` on `find`, atomic `expectedWindow` enforcement, helper
 * crash cleanup, and the SDK's `runDeskRecordContractSuite`.
 */
import { describe, expect, test } from "bun:test";

import {
  createDeskGuard,
  DESK_CONTRACT_VERSION,
  type DeskAction,
  type DeskProviderRecordInput,
  type DeskRecordingState,
  resolveDeskFieldSecret,
} from "@vibecontrols/plugin-sdk/desk";
import { runDeskRecordContractSuite } from "@vibecontrols/plugin-sdk/desk/testing";

import { readMatch, X11DeskBackend } from "../backend.js";
import { type HelperEvent, parseHelperEvent, X11Helper } from "../helper.js";
import { createDeskX11Plugin } from "../index.js";
import {
  FAKE_HELPER,
  fakeHost,
  fakeStarter,
  profile,
  tempDir,
} from "./helpers.js";

type Helperish = {
  request: (op: string, args?: Record<string, unknown>) => Promise<unknown>;
};

const helperOf = (backend: X11DeskBackend) =>
  (backend as unknown as { ensureHelper(): Promise<Helperish> }).ensureHelper();

async function waitUntil(
  predicate: () => boolean,
  timeoutMs = 2_000,
): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  while (!predicate() && Date.now() < deadline) {
    await Bun.sleep(15);
  }
}

function recordingStarter(
  sent: Array<[string, unknown]>,
  starts: number[],
  extraEnv: Record<string, string> = {},
) {
  return async (options: Parameters<typeof X11Helper.start>[0]) => {
    starts.push(1);
    const helper = await X11Helper.start({
      ...options,
      command: FAKE_HELPER,
      env: { ...options.env, FAKE_MODE: "ready", ...extraEnv },
    });
    const original = helper.request.bind(helper);
    helper.request = (op, args, signal) => {
      if (
        op === "indicator" ||
        op === "viewing" ||
        op === "recording" ||
        op === "record_start" ||
        op === "record_stop" ||
        op === "pick_point" ||
        op === "pick_cancel"
      ) {
        sent.push([op, args ?? {}]);
      }
      return original(op, args, signal);
    };
    return helper;
  };
}

describe("SDK native record/pick/indicator contract suite", () => {
  const backends: X11DeskBackend[] = [];
  runDeskRecordContractSuite(
    async () => {
      const backend = new X11DeskBackend({
        display: ":99",
        env: { PATH: process.env.PATH },
        start: fakeStarter(),
      });
      backends.push(backend);
      await backend.connect();
      return {
        backend,
        emitLocalInput: async (event) => {
          // Allow queued record_start / record_stop to settle before emitting.
          await Bun.sleep(20);
          await (
            await helperOf(backend)
          ).request("emit_record", {
            input: event,
          });
        },
        completePick: async (result) => {
          // Wait a tick for pick_point to reach the fake helper.
          await Bun.sleep(20);
          await (
            await helperOf(backend)
          ).request("complete_pick", {
            point: result,
          });
        },
        currentRecordingIndicator: () => backend.recordingState,
        currentIndicator: () => backend.indicatorState,
      };
    },
    (name, fn) =>
      test(name, async () => {
        try {
          await fn();
        } finally {
          while (backends.length > 0) {
            await backends.pop()?.close();
          }
        }
      }),
  );
});

describe("parseHelperEvent BOFF-19528 frames", () => {
  test("accepts valid record frames and fails closed on malformed frames", () => {
    expect(
      parseHelperEvent({
        event: "record",
        input: {
          kind: "pointer",
          x: -50,
          y: 120,
          button: "left",
          count: 2,
          at: "2026-12-09T10:00:00.000Z",
        },
      }),
    ).toEqual({
      event: "record",
      input: {
        kind: "pointer",
        x: -50,
        y: 120,
        button: "left",
        count: 2,
        at: "2026-12-09T10:00:00.000Z",
      },
    });
    expect(
      parseHelperEvent({
        event: "record",
        input: { kind: "key", keys: ["ctrl", "s"] },
      }),
    ).toEqual({
      event: "record",
      input: { kind: "key", keys: ["ctrl", "s"] },
    });
    // Non-plain text frames (secret or unknown) are redacted at the TS boundary (M3).
    expect(
      parseHelperEvent({
        event: "record",
        input: { kind: "text", text: "secret-pass", fieldSecret: "secret" },
      }),
    ).toEqual({
      event: "record",
      input: { kind: "text", text: "\u2022", fieldSecret: "secret" },
    });
    expect(
      parseHelperEvent({
        event: "record",
        input: { kind: "text", text: "ambiguous", fieldSecret: "unknown" },
      }),
    ).toEqual({
      event: "record",
      input: { kind: "text", text: "\u2022", fieldSecret: "unknown" },
    });
    // Explicitly verified plain text preserves its characters.
    expect(
      parseHelperEvent({
        event: "record",
        input: { kind: "text", text: "plain-ok", fieldSecret: "plain" },
      }),
    ).toEqual({
      event: "record",
      input: { kind: "text", text: "plain-ok", fieldSecret: "plain" },
    });
    // Missing fieldSecret on text fails closed to "unknown" with text masked.
    expect(
      parseHelperEvent({
        event: "record",
        input: { kind: "text", text: "abc" },
      }),
    ).toEqual({
      event: "record",
      input: { kind: "text", text: "\u2022", fieldSecret: "unknown" },
    });
    expect(
      parseHelperEvent({
        event: "record",
        input: {
          kind: "window",
          app: "Mousepad",
          title: "Notes",
          processName: "mousepad",
        },
      }),
    ).toEqual({
      event: "record",
      input: {
        kind: "window",
        app: "Mousepad",
        title: "Notes",
        processName: "mousepad",
      },
    });
    // Malformed frames drop fail-closed to null.
    expect(parseHelperEvent({ event: "record", input: null })).toBeNull();
    expect(
      parseHelperEvent({
        event: "record",
        input: { kind: "pointer", x: 999999, y: 0, button: "left" },
      }),
    ).toBeNull();
    expect(
      parseHelperEvent({
        event: "record",
        input: {
          kind: "text",
          text: "x",
          fieldSecret: "secret",
          secret: false,
        },
      }),
    ).toBeNull();
    expect(
      parseHelperEvent({
        event: "record",
        input: { kind: "window", app: "Bad\u202eApp" },
      }),
    ).toBeNull();
    // Invalid generation tag fails closed to null (M4).
    expect(
      parseHelperEvent({
        event: "record",
        generation: 0,
        input: { kind: "key", keys: ["Enter"] },
      }),
    ).toBeNull();
    expect(
      parseHelperEvent({
        event: "record",
        generation: 3,
        input: { kind: "key", keys: ["Enter"] },
      }),
    ).toEqual({
      event: "record",
      generation: 3,
      input: { kind: "key", keys: ["Enter"] },
    });
    // Kill event preserves recording-stop source while defaulting everything else to hotkey.
    expect(
      parseHelperEvent({ event: "kill", source: "recording-stop" }),
    ).toEqual({ event: "kill", source: "recording-stop" });
    expect(parseHelperEvent({ event: "kill", source: "other" })).toEqual({
      event: "kill",
      source: "hotkey",
    });
  });
});

describe("onRecordInput native hook", () => {
  test("sends record_start / record_stop, preserves AT-SPI password classification, and drops malformed frames", async () => {
    const sent: Array<[string, unknown]> = [];
    const starts: number[] = [];
    const backend = new X11DeskBackend({
      display: ":99",
      env: { PATH: process.env.PATH },
      start: recordingStarter(sent, starts),
    });
    const received: DeskProviderRecordInput[] = [];
    const unsub1 = backend.onRecordInput((ev) => received.push(ev));
    const unsub2 = backend.onRecordInput(() => {
      throw new Error("listener boom");
    });
    await waitUntil(() => sent.some(([op]) => op === "record_start"));
    expect(sent.map(([op]) => op)).toEqual(["record_start"]);

    const helper = await helperOf(backend);
    await helper.request("emit_record", {
      input: { kind: "text", text: "p", fieldSecret: "secret" },
    });
    await helper.request("emit_record", {
      input: { kind: "text", text: "a", fieldSecret: "unknown" },
    });
    await helper.request("emit_record", {
      input: { kind: "text", text: "b", fieldSecret: "plain" },
    });
    // Malformed frame is dropped fail-closed before reaching listeners.
    await helper.request("emit_record", {
      input: { kind: "bogus", x: 1 },
    });
    // Stale-generation and untagged frames are dropped fail-closed (M4 / M2).
    await helper.request("emit_record", {
      generation: 999,
      input: { kind: "key", keys: ["Escape"] },
    });
    await helper.request("emit_record", {
      omitGeneration: true,
      input: { kind: "key", keys: ["Tab"] },
    });
    expect(received).toHaveLength(3);
    expect(
      resolveDeskFieldSecret(received[0] as { fieldSecret: "secret" }),
    ).toBe("secret");
    expect((received[0] as { text: string }).text).toBe("\u2022");
    expect(
      resolveDeskFieldSecret(received[1] as { fieldSecret: "unknown" }),
    ).toBe("unknown");
    expect((received[1] as { text: string }).text).toBe("\u2022");
    expect(
      resolveDeskFieldSecret(received[2] as { fieldSecret: "plain" }),
    ).toBe("plain");
    expect((received[2] as { text: string }).text).toBe("b");

    // Reusing the same callback after stop: old unsubscribe cannot remove the new token (L3).
    const reused: DeskProviderRecordInput[] = [];
    const cb = (ev: DeskProviderRecordInput) => void reused.push(ev);
    const oldUnsub = backend.onRecordInput(cb);
    backend.stopLocalRecording();
    const newUnsub = backend.onRecordInput(cb);
    oldUnsub(); // must not affect newUnsub
    await waitUntil(
      () => sent.filter(([op]) => op === "record_start").length >= 2,
    );
    await (
      await helperOf(backend)
    ).request("emit_record", {
      input: { kind: "text", text: "ok", fieldSecret: "plain" },
    });
    expect(reused).toHaveLength(1);
    newUnsub();
    unsub1();
    unsub1(); // idempotent
    unsub2();
    await waitUntil(() => sent.some(([op]) => op === "record_stop"));
    await backend.close();
  });

  test("handles record_start failure with notice, crash restart replay, and close cleanup", async () => {
    const notices: HelperEvent[] = [];
    const failingBackend = new X11DeskBackend({
      display: ":99",
      env: { PATH: process.env.PATH },
      start: fakeStarter("ready", [], { FAKE_RECORD_FAIL: "1" }),
      onEvent: (ev) => void notices.push(ev),
    });
    const stopFail = failingBackend.onRecordInput(() => undefined);
    await waitUntil(() => notices.length > 0);
    expect(notices).toHaveLength(1);
    expect(notices[0]).toMatchObject({ event: "notice" });
    stopFail();
    await failingBackend.close();

    // Crash while recording -> restarts and replays record_start; close() cleans up.
    const sent: Array<[string, unknown]> = [];
    const starts: number[] = [];
    const backend = new X11DeskBackend({
      display: ":99",
      env: { PATH: process.env.PATH },
      start: recordingStarter(sent, starts),
      restartEveryMs: 10,
    });
    const unsub = backend.onRecordInput(() => undefined);
    await waitUntil(
      () => sent.filter(([op]) => op === "record_start").length >= 1,
    );
    expect(starts).toHaveLength(1);
    expect(sent.filter(([op]) => op === "record_start")).toHaveLength(1);
    await (await helperOf(backend)).request("die").catch(() => undefined);
    await waitUntil(
      () =>
        starts.length >= 2 &&
        sent.filter(([op]) => op === "record_start").length >= 2,
    );
    expect(starts).toHaveLength(2);
    expect(sent.filter(([op]) => op === "record_start")).toHaveLength(2);
    await backend.close();
    expect(sent.some(([op]) => op === "record_stop")).toBe(true);
    unsub(); // safe after close
    // Subscribing after close is a no-op.
    const noop = backend.onRecordInput(() => undefined);
    noop();
  });

  test("stops recording cleanly if unsubscribed while helper startup is in flight", async () => {
    const sent: Array<[string, unknown]> = [];
    const starts: number[] = [];
    const backend = new X11DeskBackend({
      display: ":99",
      env: { PATH: process.env.PATH },
      start: recordingStarter(sent, starts),
    });
    const unsub = backend.onRecordInput(() => undefined);
    unsub();
    await Bun.sleep(100);
    expect(sent.some(([op]) => op === "record_start")).toBe(false);
    await backend.close();
  });
});

describe("pickPoint native click-swallowing hook", () => {
  test("returns validated coordinates, sends pick_cancel on abort, and fails closed on bad frames or crash", async () => {
    const sent: Array<[string, unknown]> = [];
    const starts: number[] = [];
    const backend = new X11DeskBackend({
      display: ":99",
      env: { PATH: process.env.PATH },
      start: recordingStarter(sent, starts),
    });
    await backend.connect();

    // Non-positive / NaN timeout returns null without calling helper.
    expect(await backend.pickPoint({ timeoutMs: 0 })).toBeNull();
    expect(await backend.pickPoint({ timeoutMs: Number.NaN })).toBeNull();

    // Concurrent pick fails closed to null while first pick is active.
    const ac = new AbortController();
    const first = backend.pickPoint({ timeoutMs: 2_000, signal: ac.signal });
    await Bun.sleep(20);
    expect(await backend.pickPoint({ timeoutMs: 500 })).toBeNull();
    // Automated input ops are refused with DESK_UNAVAILABLE while picking (M8).
    const blockedClick = await backend.act(
      { type: "click", target: { by: "point", x: 10, y: 10 } },
      { deskId: "d", signal: new AbortController().signal, paths: {} },
    );
    expect(blockedClick.ok).toBe(false);
    expect(blockedClick.error?.code).toBe("DESK_UNAVAILABLE");
    await (
      await helperOf(backend)
    ).request("complete_pick", {
      point: { x: -120, y: 340, button: "right" },
    });
    expect(await first).toEqual({ x: -120, y: 340, button: "right" });

    // Abort sends pick_cancel and resolves null.
    const ac2 = new AbortController();
    const aborted = backend.pickPoint({ timeoutMs: 2_000, signal: ac2.signal });
    await Bun.sleep(30);
    ac2.abort();
    expect(await aborted).toBeNull();
    await Bun.sleep(30);
    expect(sent.some(([op]) => op === "pick_cancel")).toBe(true);

    // Helper crash during pick resolves null cleanly without throwing.
    const crashing = backend.pickPoint({ timeoutMs: 2_000 });
    await Bun.sleep(30);
    await (await helperOf(backend)).request("die").catch(() => undefined);
    expect(await crashing).toBeNull();
    await backend.close();

    // Unacknowledged pick_cancel kills the helper cleanly so grabs cannot leak (M8, L4).
    const stuck = new X11DeskBackend({
      display: ":99",
      env: { PATH: process.env.PATH },
      start: fakeStarter("ready", [], { FAKE_PICK_CANCEL_FAIL: "1" }),
    });
    const acStuck = new AbortController();
    const stuckPick = stuck.pickPoint({
      timeoutMs: 2_000,
      signal: acStuck.signal,
    });
    await Bun.sleep(30);
    acStuck.abort();
    expect(await stuckPick).toBeNull();
    await stuck.close();

    // Malformed point frame fails closed to null.
    const bad = new X11DeskBackend({
      display: ":99",
      env: { PATH: process.env.PATH },
      start: fakeStarter("ready", [], {
        FAKE_PICK_RESULT: JSON.stringify({ x: "oops", y: 10 }),
      }),
    });
    expect(await bad.pickPoint({ timeoutMs: 1_000 })).toBeNull();
    await bad.close();
  });
});

describe("showRecording and recording Stop button", () => {
  test("showRecording sets, replays across crash, clears cleanly, and ignores invalid states", async () => {
    const sent: Array<[string, unknown]> = [];
    const starts: number[] = [];
    const backend = new X11DeskBackend({
      display: ":99",
      env: { PATH: process.env.PATH },
      start: recordingStarter(sent, starts),
      restartEveryMs: 10,
    });
    const rec: DeskRecordingState = {
      recordingId: "rec-1",
      label: "FluidGrids recording — Stop",
      since: "2026-12-09T12:00:00.000Z",
      holderKind: "workflow",
    };
    // Invalid state is ignored without throwing.
    backend.showRecording({
      recordingId: "",
      label: "Bad\u0007",
      since: "not-iso",
      holderKind: "workflow",
    });
    expect(backend.recordingState).toBeNull();

    backend.showRecording(rec);
    expect(backend.recordingState).toEqual(rec);
    await waitUntil(
      () => sent.filter(([op]) => op === "recording").length >= 1,
    );
    expect(sent.filter(([op]) => op === "recording")).toEqual([
      ["recording", { state: rec }],
    ]);

    // Helper crash replays recording indicator.
    await (await helperOf(backend)).request("die").catch(() => undefined);
    await waitUntil(
      () =>
        starts.length >= 2 &&
        sent.filter(([op]) => op === "recording").length >= 2,
    );
    expect(starts).toHaveLength(2);
    expect(sent.filter(([op]) => op === "recording")).toHaveLength(2);

    backend.showRecording(null);
    expect(backend.recordingState).toBeNull();
    await waitUntil(
      () => sent.filter(([op]) => op === "recording").length >= 3,
    );
    expect(sent.at(-1)).toEqual(["recording", { state: null }]);
    // Clearing showRecording stops any active native recording capture first.
    const unsubCap = backend.onRecordInput(() => undefined);
    await waitUntil(() => sent.some(([op]) => op === "record_start"));
    backend.showRecording(rec);
    await waitUntil(
      () => sent.filter(([op]) => op === "recording").length >= 4,
    );
    backend.showRecording(null);
    await waitUntil(() => sent.some(([op]) => op === "record_stop"));
    const stopIdx = sent.findIndex(([op]) => op === "record_stop");
    const clearRecIdx = sent.findLastIndex(
      ([op, args]) =>
        op === "recording" && (args as { state: unknown }).state === null,
    );
    expect(stopIdx).toBeGreaterThan(-1);
    expect(stopIdx).toBeLessThan(clearRecIdx);
    unsubCap();

    // Replacing unified recording-mode indicator with non-null control indicator stops capture first (H4).
    sent.length = 0;
    backend.showIndicator({
      stewardId: "s-1",
      stewardName: "FluidGrids",
      since: "2026-12-09T12:00:00.000Z",
      mode: "recording",
    });
    const unsubUnified = backend.onRecordInput(() => undefined);
    await waitUntil(() => sent.some(([op]) => op === "record_start"));
    backend.showIndicator({
      stewardId: "s-1",
      stewardName: "Steward",
      since: "2026-12-09T12:01:00.000Z",
      mode: "control",
    });
    await waitUntil(
      () =>
        sent.some(([op]) => op === "record_stop") &&
        sent.some(
          ([op, args]) =>
            op === "indicator" &&
            (args as { state?: { mode?: string } }).state?.mode === "control",
        ),
    );
    const uStopIdx = sent.findIndex(([op]) => op === "record_stop");
    const uCtrlIdx = sent.findLastIndex(
      ([op, args]) =>
        op === "indicator" &&
        (args as { state?: { mode?: string } }).state?.mode === "control",
    );
    expect(uStopIdx).toBeGreaterThan(-1);
    expect(uStopIdx).toBeLessThan(uCtrlIdx);
    unsubUnified();
    await backend.close();

    // Recording indicator failure stops active local recording and emits notice (M5).
    const notices: HelperEvent[] = [];
    const failing = new X11DeskBackend({
      display: ":99",
      env: { PATH: process.env.PATH },
      start: fakeStarter("ready", [], { FAKE_RECORDING_FAIL: "1" }),
      onEvent: (ev) => void notices.push(ev),
    });
    const stopRec = failing.onRecordInput(() => undefined);
    failing.showRecording(rec);
    await waitUntil(() => notices.length > 0);
    expect(notices[0]).toMatchObject({ event: "notice" });
    expect(failing.recordingState).toBeNull();
    stopRec();
    await failing.close();
  });

  test("recording Stop button kill event triggers the desk meta kill switch", async () => {
    const plugin = createDeskX11Plugin({
      start: fakeStarter(),
      env: { PATH: process.env.PATH, DISPLAY: ":99" },
    })(profile());
    const { host, providers } = fakeHost();
    const kills: string[] = [];
    host.serviceRegistry!.getService = <T>(p: string, name: string) =>
      (p === "desk" && name === "kill"
        ? { kill: (source: string) => void kills.push(source) }
        : undefined) as T | undefined;
    await plugin.onServerStart?.({}, host);
    const backend = providers[0]!.provider as X11DeskBackend;
    await (
      await helperOf(backend)
    ).request("emit_kill", {
      source: "recording-stop",
    });
    expect(kills).toEqual(["x11-recording-stop"]);
    await plugin.onServerStop?.();
  });
});

describe("DeskMatch.window on find and atomic expectedWindow on type", () => {
  function setupGuard(extraEnv: Record<string, string> = {}) {
    const backend = new X11DeskBackend({
      display: ":99",
      env: { PATH: process.env.PATH },
      start: fakeStarter("ready", [], extraEnv),
    });
    const guard = createDeskGuard(backend, { workspaceFolder: tempDir() });
    let n = 0;
    const act = (action: DeskAction) =>
      guard.act({
        deskId: "desk-1",
        fencingToken: "1",
        idempotencyKey: `rec-${++n}`,
        timeoutMs: 10_000,
        action,
        deskContractVersion: DESK_CONTRACT_VERSION,
      });
    return { backend, act };
  }

  test("find returns DeskMatch.window metadata and drops malformed window fields", async () => {
    const { backend, act } = setupGuard();
    const res = await act({
      type: "find",
      target: { by: "point", x: 50, y: 60 },
      max: 5,
    });
    expect(res.ok).toBe(true);
    expect(res.matches).toHaveLength(1);
    expect(res.matches![0]!.window).toEqual({
      app: "Mousepad",
      title: "Untitled 1 - Mousepad",
      processName: "mousepad",
      className: "Mousepad",
    });
    // Missing ref returns ok with empty matches.
    const empty = await act({
      type: "find",
      target: { by: "ref", ref: "missing" },
    });
    expect(empty.ok).toBe(true);
    expect(empty.matches).toEqual([]);
    await backend.close();

    // readMatch strips malformed window metadata cleanly.
    const clean = readMatch({
      ref: "e1",
      role: "text",
      enabled: true,
      visible: true,
      bounds: { x: 0, y: 0, w: 10, h: 10 },
      window: { app: "Bad\u202eApp" },
    });
    expect(clean).not.toBeNull();
    expect(clean?.window).toBeUndefined();
  });

  test("type enforces expectedWindow match and refuses mismatches or lock with UNEXPECTED_WINDOW", async () => {
    const { backend, act } = setupGuard();
    const okRes = await act({
      type: "type",
      target: { by: "ref", ref: "e1" },
      text: "hello",
      expectedWindow: {
        app: "Mousepad",
        processName: "mousepad",
        windowTitle: "Untitled 1 - Mousepad",
      },
    });
    expect(okRes.ok).toBe(true);

    const wrongApp = await act({
      type: "type",
      text: "secret",
      expectedWindow: {
        app: "Firefox",
        processName: "firefox",
      },
    });
    expect(wrongApp.ok).toBe(false);
    expect(wrongApp.error?.code).toBe("UNEXPECTED_WINDOW");

    const wrongTitle = await act({
      type: "type",
      text: "secret",
      expectedWindow: {
        app: "Mousepad",
        processName: "mousepad",
        windowTitle: "Different Title",
      },
    });
    expect(wrongTitle.ok).toBe(false);
    expect(wrongTitle.error?.code).toBe("UNEXPECTED_WINDOW");

    // Malformed or conflicting expectedWindow fails closed before helper.
    const badBinding = await backend.act(
      {
        type: "type",
        text: "x",
        expectedWindow: { app: "../bad", processName: "mousepad" },
      },
      { deskId: "d", signal: new AbortController().signal, paths: {} },
    );
    expect(badBinding.ok).toBe(false);
    expect(badBinding.error?.code).toBe("UNEXPECTED_WINDOW");

    const conflict = await backend.act(
      {
        type: "type",
        text: "x",
        expectedWindow: { app: "Mousepad", processName: "mousepad" },
      },
      {
        deskId: "d",
        signal: new AbortController().signal,
        paths: {},
        expectedWindow: { app: "Other", processName: "other" },
      },
    );
    expect(conflict.ok).toBe(false);
    expect(conflict.error?.code).toBe("UNEXPECTED_WINDOW");
    await backend.close();

    // Locked screen refuses expectedWindow with UNEXPECTED_WINDOW.
    const locked = setupGuard({ FAKE_LOCKED: "1" });
    const lockedRes = await locked.act({
      type: "type",
      text: "secret",
      expectedWindow: { app: "Mousepad", processName: "mousepad" },
    });
    expect(lockedRes.ok).toBe(false);
    expect(lockedRes.error?.code).toBe("UNEXPECTED_WINDOW");
    await locked.backend.close();
  });
});

describe("recording banner convergence and stale-update guards", () => {
  const flushSync = async (backend: X11DeskBackend): Promise<void> => {
    // Access internal serialization chain to deterministically await queued ops.
    const chain = backend as unknown as { recordSync: Promise<void> };
    for (;;) {
      const current = chain.recordSync;
      await current;
      if (current === chain.recordSync) return;
    }
  };

  test("stops local recording and emits notice when banner churn exhausts retries", async () => {
    const trace: Array<[string, unknown]> = [];
    const notices: string[] = [];
    let sendCount = 0;
    let backendRef: X11DeskBackend | null = null;
    const makeHelper = (): X11Helper => {
      const fake = {
        alive: true,
        async request(
          op: string,
          args: Record<string, unknown> = {},
        ): Promise<Record<string, unknown>> {
          const st = args["state"] as { label?: string } | null | undefined;
          trace.push([op, st?.label ?? null]);
          if (op === "recording" && st && sendCount < 5) {
            sendCount += 1;
            backendRef?.showRecording({
              recordingId: `rec-${sendCount}`,
              since: `2026-12-10T00:00:0${sendCount}Z`,
              label: `Step ${sendCount}`,
              holderKind: "workflow",
            });
          }
          return {};
        },
        kill(): void {
          fake.alive = false;
        },
        async killAndWait(): Promise<boolean> {
          fake.alive = false;
          return true;
        },
      };
      // In-memory stub matching the subset of X11Helper used by X11DeskBackend.
      return fake as unknown as X11Helper;
    };

    const backend = new X11DeskBackend({
      display: ":99",
      start: async () => makeHelper(),
      onEvent: (ev) => {
        if (ev.event === "notice") notices.push(ev.message);
      },
    });
    backendRef = backend;
    backend.showRecording({
      recordingId: "rec-0",
      since: "2026-12-10T00:00:00Z",
      label: "Init",
      holderKind: "workflow",
    });
    backend.onRecordInput(() => undefined);
    await flushSync(backend);

    expect(trace.filter(([op]) => op === "record_start")).toHaveLength(0);
    expect(notices.some((m) => m.includes("did not settle"))).toBe(true);
    // Subsequent clean recording start works after exhaustion cleared the stuck gen.
    sendCount = 99;
    backend.showRecording({
      recordingId: "rec-clean",
      since: "2026-12-10T00:01:00Z",
      label: "Clean",
      holderKind: "workflow",
    });
    const stop = backend.onRecordInput(() => undefined);
    await flushSync(backend);
    expect(trace.filter(([op]) => op === "record_start")).toHaveLength(1);
    stop();
    await backend.close();
  });

  test("stale control indicator update does not overwrite newer recording indicator", async () => {
    const trace: Array<[string, unknown]> = [];
    let releaseStart!: () => void;
    const startGate = new Promise<void>((r) => {
      releaseStart = r;
    });
    const fake = {
      alive: true,
      async request(
        op: string,
        args: Record<string, unknown> = {},
      ): Promise<Record<string, unknown>> {
        trace.push([op, args["state"] ?? null]);
        return {};
      },
      kill(): void {
        fake.alive = false;
      },
      async killAndWait(): Promise<boolean> {
        fake.alive = false;
        return true;
      },
    };
    const backend = new X11DeskBackend({
      display: ":99",
      start: async () => {
        await startGate;
        // In-memory stub matching the subset of X11Helper used by X11DeskBackend.
        return fake as unknown as X11Helper;
      },
    });

    backend.showRecording({
      recordingId: "rec-1",
      since: "2026-12-10T00:00:00Z",
      label: "Rec",
      holderKind: "workflow",
    });
    backend.showIndicator({
      stewardId: "s-1",
      stewardName: "Old Control",
      since: "2026-12-10T00:00:00Z",
    });
    backend.showIndicator({
      stewardId: "s-1",
      stewardName: "Active Recording",
      since: "2026-12-10T00:00:01Z",
      mode: "recording",
    });
    const stop = backend.onRecordInput(() => undefined);
    releaseStart();
    await flushSync(backend);

    const indicatorStates = trace
      .filter(([op]) => op === "indicator")
      .map(([, st]) => (st as { stewardName?: string } | null)?.stewardName);
    expect(indicatorStates).toEqual(["Active Recording"]);
    stop();
    await backend.close();
  });

  test("mutating caller indicator object after showIndicator does not drop the update", async () => {
    const trace: Array<[string, unknown]> = [];
    const fake = {
      alive: true,
      async request(
        op: string,
        args: Record<string, unknown> = {},
      ): Promise<Record<string, unknown>> {
        trace.push([op, args["state"] ?? null]);
        return {};
      },
      kill(): void {
        fake.alive = false;
      },
      async killAndWait(): Promise<boolean> {
        fake.alive = false;
        return true;
      },
    };
    const backend = new X11DeskBackend({
      display: ":99",
      // In-memory stub matching the subset of X11Helper used by X11DeskBackend.
      start: async () => fake as unknown as X11Helper,
    });

    const callerObj = {
      stewardId: "s-1",
      stewardName: "Original",
      since: "2026-12-10T00:00:00Z",
      mode: "recording" as const,
    };
    backend.showIndicator(callerObj);
    callerObj.stewardName = "Mutated";
    await flushSync(backend);

    const indicatorStates = trace
      .filter(([op]) => op === "indicator")
      .map(([, st]) => (st as { stewardName?: string } | null)?.stewardName);
    expect(indicatorStates).toEqual(["Original"]);
    await backend.close();
  });

  test("superseded generation A exhaustion does not cancel newer generation B", async () => {
    const trace: Array<[string, unknown]> = [];
    const notices: string[] = [];
    let sendCount = 0;
    let backendRef: X11DeskBackend | null = null;
    let stopA: (() => void) | null = null;
    const stopBList: Array<() => void> = [];
    const fake = {
      alive: true,
      async request(
        op: string,
        args: Record<string, unknown> = {},
      ): Promise<Record<string, unknown>> {
        const st = args["state"] as { label?: string } | null | undefined;
        trace.push([
          op,
          op === "record_start" ? args["generation"] : (st?.label ?? null),
        ]);
        if (op === "recording" && st) {
          sendCount += 1;
          // Sends 1..4 are A's 4 coalesced convergence sends before retry exhaustion.
          if (sendCount < 4) {
            backendRef?.showRecording({
              recordingId: `rec-a-${sendCount}`,
              since: `2026-12-10T00:00:0${sendCount}Z`,
              label: `A-${sendCount}`,
              holderKind: "workflow",
            });
          } else if (sendCount === 4) {
            // On A's 4th banner send, A unsubscribes and B starts with B-1 (resetting retry budget).
            stopA?.();
            backendRef?.showRecording({
              recordingId: "rec-b-1",
              since: "2026-12-10T00:00:10Z",
              label: "B-1",
              holderKind: "workflow",
            });
            const unsubB = backendRef?.onRecordInput(() => undefined);
            if (unsubB) stopBList.push(unsubB);
          }
        }
        return {};
      },
      kill(): void {
        fake.alive = false;
      },
      async killAndWait(): Promise<boolean> {
        fake.alive = false;
        return true;
      },
    };
    const backend = new X11DeskBackend({
      display: ":99",
      // In-memory stub matching the subset of X11Helper used by X11DeskBackend.
      start: async () => fake as unknown as X11Helper,
      onEvent: (ev) => {
        if (ev.event === "notice") notices.push(ev.message);
      },
    });
    backendRef = backend;
    backend.showRecording({
      recordingId: "rec-a-0",
      since: "2026-12-10T00:00:00Z",
      label: "A-0",
      holderKind: "workflow",
    });
    stopA = backend.onRecordInput(() => undefined);
    await flushSync(backend);

    expect(notices).toEqual([]);
    const starts = trace.filter(([op]) => op === "record_start");
    expect(starts).toEqual([["record_start", 2]]);
    expect(backend.recordingState?.label).toBe("B-1");
    for (const unsub of stopBList) unsub();
    await backend.close();
  });

  test("superseded standalone showRecording rejection invalidates confirmation without canceling B", async () => {
    const trace: Array<[string, unknown]> = [];
    const notices: string[] = [];
    let backendRef: X11DeskBackend | null = null;
    const stopBList: Array<() => void> = [];
    let failYOnce = true;
    const fake = {
      alive: true,
      async request(
        op: string,
        args: Record<string, unknown> = {},
      ): Promise<Record<string, unknown>> {
        const st = args["state"] as { label?: string } | null | undefined;
        trace.push([
          op,
          op === "record_start" ? args["generation"] : (st?.label ?? null),
        ]);
        if (op === "recording" && st?.label === "Y" && failYOnce) {
          failYOnce = false;
          // While Y is in flight, B requests X again and starts recording; then Y rejects.
          backendRef?.showRecording({
            recordingId: "rec-x",
            since: "2026-12-10T00:00:00Z",
            label: "X",
            holderKind: "workflow",
          });
          const unsub = backendRef?.onRecordInput(() => undefined);
          if (unsub) stopBList.push(unsub);
          throw new Error("timed out writing Y");
        }
        return {};
      },
      kill(): void {
        fake.alive = false;
      },
      async killAndWait(): Promise<boolean> {
        fake.alive = false;
        return true;
      },
    };
    const backend = new X11DeskBackend({
      display: ":99",
      // In-memory stub matching the subset of X11Helper used by X11DeskBackend.
      start: async () => fake as unknown as X11Helper,
      onEvent: (ev) => {
        if (ev.event === "notice") notices.push(ev.message);
      },
    });
    backendRef = backend;
    // Confirm X first, then attempt Y which rejects after B re-requests X.
    backend.showRecording({
      recordingId: "rec-x",
      since: "2026-12-10T00:00:00Z",
      label: "X",
      holderKind: "workflow",
    });
    await flushSync(backend);
    backend.showRecording({
      recordingId: "rec-y",
      since: "2026-12-10T00:00:01Z",
      label: "Y",
      holderKind: "workflow",
    });
    await flushSync(backend);

    expect(notices).toEqual([]);
    // X must be resent after Y failed (not skipped via stale cached confirmation), then record_start runs.
    const recLabels = trace
      .filter(([op]) => op === "recording")
      .map(([, v]) => v);
    expect(recLabels).toEqual(["X", "Y", "X"]);
    expect(trace.filter(([op]) => op === "record_start")).toEqual([
      ["record_start", 1],
    ]);
    for (const unsub of stopBList) unsub();
    await backend.close();
  });

  test("stop-before-replace skips stale control send and clears overlay if replacement fails", async () => {
    const trace: Array<[string, unknown]> = [];
    let releaseStop!: () => void;
    const stopGate = new Promise<void>((r) => {
      releaseStop = r;
    });
    let failControl = false;
    const fake = {
      alive: true,
      async request(
        op: string,
        args: Record<string, unknown> = {},
      ): Promise<Record<string, unknown>> {
        const st = args["state"] as
          { stewardName?: string; mode?: string } | null | undefined;
        trace.push([
          op,
          st ? `${st.stewardName}:${st.mode ?? "control"}` : null,
        ]);
        if (op === "record_stop") {
          await stopGate;
        }
        if (
          op === "indicator" &&
          st?.stewardName === "Broken Control" &&
          failControl
        ) {
          throw new Error("control redraw failed");
        }
        return {};
      },
      kill(): void {
        fake.alive = false;
      },
      async killAndWait(): Promise<boolean> {
        fake.alive = false;
        return true;
      },
    };
    const backend = new X11DeskBackend({
      display: ":99",
      // In-memory stub matching the subset of X11Helper used by X11DeskBackend.
      start: async () => fake as unknown as X11Helper,
    });

    backend.showIndicator({
      stewardId: "s-1",
      stewardName: "RecA",
      since: "2026-12-10T00:00:00Z",
      mode: "recording",
    });
    const unsub = backend.onRecordInput(() => undefined);
    await flushSync(backend);

    // Trigger stop-before-replace with null, then supersede with a failing control redraw.
    failControl = true;
    backend.showIndicator(null);
    backend.showIndicator({
      stewardId: "s-1",
      stewardName: "Broken Control",
      since: "2026-12-10T00:00:02Z",
    });
    releaseStop();
    await flushSync(backend);

    const indTrace = trace
      .filter(([op]) => op === "indicator")
      .map(([, v]) => v);
    // RecA confirmed -> Broken Control attempted (null was skipped) -> fallback null sent on failure.
    expect(indTrace).toEqual([
      "RecA:recording",
      "Broken Control:control",
      null,
    ]);
    unsub();
    await backend.close();
  });

  test("covers all 5 handoff/stop/refresh edge cases cleanly", async () => {
    const rec: DeskRecordingState = {
      recordingId: "rec-1",
      label: "Rec 1",
      since: "2026-12-10T00:00:00Z",
      holderKind: "workflow",
    };
    const recInd = {
      stewardId: "s-1",
      stewardName: "Rec",
      since: "2026-12-10T00:00:00Z",
      mode: "recording" as const,
    };
    const control1 = {
      stewardId: "s-1",
      stewardName: "Control 1",
      since: "2026-12-10T00:00:00Z",
    };
    const control2 = {
      stewardId: "s-1",
      stewardName: "Control 2",
      since: "2026-12-10T00:00:01Z",
    };

    // 1. Duplicate stopLocalRecording does not cancel the queued banner hide.
    {
      let visibleRec = false;
      const fake = {
        alive: true,
        async request(
          op: string,
          args: Record<string, unknown> = {},
        ): Promise<Record<string, unknown>> {
          if (op === "recording") visibleRec = args["state"] !== null;
          return {};
        },
        kill(): void {
          fake.alive = false;
        },
        async killAndWait(): Promise<boolean> {
          fake.alive = false;
          return true;
        },
      };
      const b = new X11DeskBackend({
        display: ":99",
        // In-memory stub matching the subset of X11Helper used by X11DeskBackend.
        start: async () => fake as unknown as X11Helper,
      });
      b.showRecording(rec);
      b.onRecordInput(() => undefined);
      await flushSync(b);
      expect(visibleRec).toBe(true);
      b.stopLocalRecording();
      b.stopLocalRecording();
      await flushSync(b);
      expect(visibleRec).toBe(false);
      await b.close();
    }

    // 2. Native recording-stop clears helper overlays; restarting with same payload redraws banner.
    {
      let visibleRec = false;
      const startBannerStates: boolean[] = [];
      let onHelperEv: ((ev: HelperEvent) => void) | undefined;
      const fake = {
        alive: true,
        async request(
          op: string,
          args: Record<string, unknown> = {},
        ): Promise<Record<string, unknown>> {
          if (op === "recording") visibleRec = args["state"] !== null;
          if (op === "record_start") startBannerStates.push(visibleRec);
          return {};
        },
        kill(): void {
          fake.alive = false;
        },
        async killAndWait(): Promise<boolean> {
          fake.alive = false;
          return true;
        },
      };
      const b = new X11DeskBackend({
        display: ":99",
        start: async (opts) => {
          onHelperEv = opts.onEvent;
          // In-memory stub matching the subset of X11Helper used by X11DeskBackend.
          return fake as unknown as X11Helper;
        },
      });
      b.showRecording(rec);
      b.onRecordInput(() => undefined);
      await flushSync(b);
      // Native helper clears its own overlays before emitting kill(recording-stop).
      visibleRec = false;
      onHelperEv?.({ event: "kill", source: "recording-stop" });
      b.showRecording(rec);
      const stop2 = b.onRecordInput(() => undefined);
      await flushSync(b);
      expect(startBannerStates).toEqual([true, true]);
      stop2();
      await b.close();
    }

    // 3. Same-payload handoff never leaves active capture briefly unannounced.
    {
      let visibleIndRec = false;
      let visibleRec = false;
      let capturing = false;
      let unannounced = false;
      const fake = {
        alive: true,
        async request(
          op: string,
          args: Record<string, unknown> = {},
        ): Promise<Record<string, unknown>> {
          const st = args["state"] as { mode?: string } | null | undefined;
          if (op === "indicator") visibleIndRec = st?.mode === "recording";
          if (op === "recording") visibleRec = st !== null;
          if (op === "record_start") capturing = true;
          if (op === "record_stop") capturing = false;
          if (capturing && !visibleIndRec && !visibleRec) unannounced = true;
          return {};
        },
        kill(): void {
          fake.alive = false;
        },
        async killAndWait(): Promise<boolean> {
          fake.alive = false;
          return true;
        },
      };
      const b = new X11DeskBackend({
        display: ":99",
        // In-memory stub matching the subset of X11Helper used by X11DeskBackend.
        start: async () => fake as unknown as X11Helper,
      });
      b.showIndicator(recInd);
      const stop = b.onRecordInput(() => undefined);
      await flushSync(b);
      b.showRecording(rec);
      b.showIndicator(control1);
      b.showRecording(rec);
      await flushSync(b);
      expect(unannounced).toBe(false);
      expect(visibleRec).toBe(true);
      stop();
      await b.close();
    }

    // 4. Failed ordinary control indicator refresh preserves existing control warning.
    {
      const observed: { visibleInd: string | null } = { visibleInd: null };
      const fake = {
        alive: true,
        async request(
          op: string,
          args: Record<string, unknown> = {},
        ): Promise<Record<string, unknown>> {
          if (op === "indicator") {
            const st = args["state"] as
              { stewardName?: string } | null | undefined;
            if (st?.stewardName === "Control 2") {
              throw new Error("refresh failed");
            }
            observed.visibleInd = st?.stewardName ?? null;
          }
          return {};
        },
        kill(): void {
          fake.alive = false;
        },
        async killAndWait(): Promise<boolean> {
          fake.alive = false;
          return true;
        },
      };
      const b = new X11DeskBackend({
        display: ":99",
        // In-memory stub matching the subset of X11Helper used by X11DeskBackend.
        start: async () => fake as unknown as X11Helper,
      });
      b.showIndicator(control1);
      await flushSync(b);
      b.showIndicator(control2);
      await flushSync(b);
      expect(observed.visibleInd).toBe("Control 1");
      await b.close();
    }

    // 5. Generation-only handoff: standalone banner write failure for gen 1 does not cancel gen 2.
    {
      const notices: string[] = [];
      const starts: number[] = [];
      let failOnce = true;
      let bRef: X11DeskBackend | null = null;
      let stop1: (() => void) | null = null;
      const stop2List: Array<() => void> = [];
      const fake = {
        alive: true,
        async request(
          op: string,
          args: Record<string, unknown> = {},
        ): Promise<Record<string, unknown>> {
          if (op === "recording" && args["state"] !== null && failOnce) {
            failOnce = false;
            stop1?.();
            const unsub = bRef?.onRecordInput(() => undefined);
            if (unsub) stop2List.push(unsub);
            throw new Error("transient failure");
          }
          if (op === "record_start") {
            starts.push(Number(args["generation"]));
          }
          return {};
        },
        kill(): void {
          fake.alive = false;
        },
        async killAndWait(): Promise<boolean> {
          fake.alive = false;
          return true;
        },
      };
      const b = new X11DeskBackend({
        display: ":99",
        // In-memory stub matching the subset of X11Helper used by X11DeskBackend.
        start: async () => fake as unknown as X11Helper,
        onEvent: (ev) => {
          if (ev.event === "notice") notices.push(ev.message);
        },
      });
      bRef = b;
      b.showRecording(rec);
      stop1 = b.onRecordInput(() => undefined);
      await flushSync(b);
      expect(notices).toEqual([]);
      expect(starts).toEqual([2]);
      for (const unsub of stop2List) unsub();
      await b.close();
    }

    // 6. Late draw ACK dispatched in same tick as native recording-stop does not undo invalidation.
    {
      let visibleRec = false;
      const startBannerStates: boolean[] = [];
      let onHelperEv: ((ev: HelperEvent) => void) | undefined;
      let injectSameTickStop = true;
      let bRef: X11DeskBackend | null = null;
      const stop2List: Array<() => void> = [];
      const fake = {
        alive: true,
        async request(
          op: string,
          args: Record<string, unknown> = {},
        ): Promise<Record<string, unknown>> {
          if (op === "recording") {
            visibleRec = args["state"] !== null;
            if (visibleRec && injectSameTickStop) {
              injectSameTickStop = false;
              // Helper clears overlays and emits Stop synchronously BEFORE the draw await resumes.
              visibleRec = false;
              onHelperEv?.({ event: "kill", source: "recording-stop" });
              bRef?.showRecording(rec);
              const unsub = bRef?.onRecordInput(() => undefined);
              if (unsub) stop2List.push(unsub);
            }
          }
          if (op === "record_start") startBannerStates.push(visibleRec);
          return {};
        },
        kill(): void {
          fake.alive = false;
        },
        async killAndWait(): Promise<boolean> {
          fake.alive = false;
          return true;
        },
      };
      const b = new X11DeskBackend({
        display: ":99",
        start: async (opts) => {
          onHelperEv = opts.onEvent;
          // In-memory stub matching the subset of X11Helper used by X11DeskBackend.
          return fake as unknown as X11Helper;
        },
      });
      bRef = b;
      b.showRecording(rec);
      b.onRecordInput(() => undefined);
      await flushSync(b);
      expect(startBannerStates).toEqual([true]);
      for (const unsub of stop2List) unsub();
      await b.close();
    }

    // 7. Mid-handoff A -> control -> B -> control never removes unified recording warning before B is confirmed.
    {
      let visibleIndRec = false;
      const observed: { visibleRec: string | null } = { visibleRec: null };
      let capturing = false;
      let unannounced = false;
      const fake = {
        alive: true,
        async request(
          op: string,
          args: Record<string, unknown> = {},
        ): Promise<Record<string, unknown>> {
          const st = args["state"] as
            { mode?: string; label?: string } | null | undefined;
          if (op === "indicator") visibleIndRec = st?.mode === "recording";
          if (op === "recording") observed.visibleRec = st?.label ?? null;
          if (op === "record_start") capturing = true;
          if (op === "record_stop") capturing = false;
          if (capturing && !visibleIndRec && observed.visibleRec === null) {
            unannounced = true;
          }
          return {};
        },
        kill(): void {
          fake.alive = false;
        },
        async killAndWait(): Promise<boolean> {
          fake.alive = false;
          return true;
        },
      };
      const b = new X11DeskBackend({
        display: ":99",
        // In-memory stub matching the subset of X11Helper used by X11DeskBackend.
        start: async () => fake as unknown as X11Helper,
      });
      b.showIndicator(recInd);
      const stop = b.onRecordInput(() => undefined);
      await flushSync(b);
      b.showRecording({ ...rec, recordingId: "rec-a", label: "A" });
      b.showIndicator(control1);
      b.showRecording({ ...rec, recordingId: "rec-b", label: "B" });
      b.showIndicator(control1);
      await flushSync(b);
      expect(unannounced).toBe(false);
      expect(observed.visibleRec).toBe("B");
      stop();
      await b.close();
    }

    // 8. Definite rejection of recording draw followed by failed control refresh preserves existing control warning.
    {
      const observed: { visibleInd: string | null } = { visibleInd: null };
      let bRef: X11DeskBackend | null = null;
      const fake = {
        alive: true,
        async request(
          op: string,
          args: Record<string, unknown> = {},
        ): Promise<Record<string, unknown>> {
          if (op === "indicator") {
            const st = args["state"] as
              { stewardName?: string; mode?: string } | null | undefined;
            if (st?.mode === "recording") {
              // Superseded by control2 while in flight, then definitively rejected by helper.
              bRef?.showIndicator(control2);
              throw new Error("recording draw rejected");
            }
            if (st?.stewardName === "Control 2") {
              throw new Error("control2 rejected");
            }
            observed.visibleInd = st?.stewardName ?? null;
          }
          return {};
        },
        kill(): void {
          fake.alive = false;
        },
        async killAndWait(): Promise<boolean> {
          fake.alive = false;
          return true;
        },
      };
      const b = new X11DeskBackend({
        display: ":99",
        // In-memory stub matching the subset of X11Helper used by X11DeskBackend.
        start: async () => fake as unknown as X11Helper,
      });
      bRef = b;
      b.showIndicator(control1);
      await flushSync(b);
      b.showIndicator(recInd);
      await flushSync(b);
      expect(observed.visibleInd).toBe("Control 1");
      await b.close();
    }

    // 9. Burst of identical control refreshes coalesces to zero redundant sends and never delays record_stop.
    {
      const ops: string[] = [];
      const fake = {
        alive: true,
        async request(op: string): Promise<Record<string, unknown>> {
          ops.push(op);
          return {};
        },
        kill(): void {
          fake.alive = false;
        },
        async killAndWait(): Promise<boolean> {
          fake.alive = false;
          return true;
        },
      };
      const b = new X11DeskBackend({
        display: ":99",
        // In-memory stub matching the subset of X11Helper used by X11DeskBackend.
        start: async () => fake as unknown as X11Helper,
      });
      b.showIndicator(control1);
      b.showRecording(rec);
      b.onRecordInput(() => undefined);
      await flushSync(b);
      ops.length = 0;
      for (let i = 0; i < 10; i++) {
        b.showIndicator(control1);
      }
      b.stopLocalRecording();
      await flushSync(b);
      expect(ops).toEqual(["record_stop", "recording"]);
      await b.close();
    }

    // 10. Unsubscribing while ensureHelper() is pending never sends record_start.
    {
      let releaseStart!: () => void;
      const gate = new Promise<void>((r) => {
        releaseStart = r;
      });
      const ops: string[] = [];
      const fake = {
        alive: true,
        async request(op: string): Promise<Record<string, unknown>> {
          ops.push(op);
          return {};
        },
        kill(): void {
          fake.alive = false;
        },
        async killAndWait(): Promise<boolean> {
          fake.alive = false;
          return true;
        },
      };
      const b = new X11DeskBackend({
        display: ":99",
        start: async () => {
          await gate;
          // In-memory stub matching the subset of X11Helper used by X11DeskBackend.
          return fake as unknown as X11Helper;
        },
      });
      const stop = b.onRecordInput(() => undefined);
      await Bun.sleep(5); // let reconcile enter await ensureHelper()
      stop();
      releaseStart();
      await flushSync(b);
      expect(ops).toEqual([]);
      await b.close();
    }

    // 11. Late recording-stop from retired helper does not stop or corrupt replacement helper.
    {
      const events: Array<(ev: HelperEvent) => void> = [];
      const opsByHelper: string[][] = [];
      const helpers: Array<{ alive: boolean }> = [];
      const b = new X11DeskBackend({
        display: ":99",
        start: async (opts) => {
          const ops: string[] = [];
          opsByHelper.push(ops);
          if (opts.onEvent) events.push(opts.onEvent);
          const fake = {
            alive: true,
            async request(op: string): Promise<Record<string, unknown>> {
              ops.push(op);
              return {};
            },
            kill(): void {
              fake.alive = false;
            },
            async killAndWait(): Promise<boolean> {
              fake.alive = false;
              return true;
            },
          };
          helpers.push(fake);
          // In-memory stub matching the subset of X11Helper used by X11DeskBackend.
          return fake as unknown as X11Helper;
        },
      });
      b.showRecording(rec);
      const stop = b.onRecordInput(() => undefined);
      await flushSync(b);
      // Crash helper 0 and bring up helper 1.
      helpers[0]!.alive = false;
      await helperOf(b);
      await flushSync(b);
      expect(opsByHelper[1]).toEqual(["recording", "record_start"]);
      // Late recording-stop from retired helper 0 must be ignored by helper 1.
      events[0]?.({ event: "kill", source: "recording-stop" });
      await flushSync(b);
      expect(b.recordingState?.label).toBe("Rec 1");
      expect(opsByHelper[1]).toEqual(["recording", "record_start"]);
      // Stopping cleanly now still sends record_stop to helper 1.
      stop();
      await flushSync(b);
      expect(opsByHelper[1]).toEqual([
        "recording",
        "record_start",
        "record_stop",
      ]);
      await b.close();
    }

    // 12. Rejected dedicated-banner clear during handoff to unified indicator emits notice and still starts capture.
    {
      const notices: string[] = [];
      const ops: string[] = [];
      const fake = {
        alive: true,
        async request(
          op: string,
          args: Record<string, unknown> = {},
        ): Promise<Record<string, unknown>> {
          ops.push(op);
          if (op === "recording" && args["state"] === null) {
            throw new Error("clear failed");
          }
          return {};
        },
        kill(): void {
          fake.alive = false;
        },
        async killAndWait(): Promise<boolean> {
          fake.alive = false;
          return true;
        },
      };
      const b = new X11DeskBackend({
        display: ":99",
        // In-memory stub matching the subset of X11Helper used by X11DeskBackend.
        start: async () => fake as unknown as X11Helper,
        onEvent: (ev) => {
          if (ev.event === "notice") notices.push(ev.message);
        },
      });
      b.showRecording(rec);
      await flushSync(b);
      b.showIndicator(recInd);
      b.showRecording(null);
      const stop = b.onRecordInput(() => undefined);
      await flushSync(b);
      expect(notices.some((m) => m.includes("failed to hide recording"))).toBe(
        true,
      );
      expect(ops).toContain("record_start");
      stop();
      await b.close();
    }

    // 13. Throwing onEvent callback does not wedge future reconciliation.
    {
      const ops: string[] = [];
      let failFirst = true;
      const fake = {
        alive: true,
        async request(op: string): Promise<Record<string, unknown>> {
          ops.push(op);
          if (op === "recording" && failFirst) {
            failFirst = false;
            throw new Error("boom");
          }
          return {};
        },
        kill(): void {
          fake.alive = false;
        },
        async killAndWait(): Promise<boolean> {
          fake.alive = false;
          return true;
        },
      };
      const b = new X11DeskBackend({
        display: ":99",
        // In-memory stub matching the subset of X11Helper used by X11DeskBackend.
        start: async () => fake as unknown as X11Helper,
        onEvent: () => {
          throw new Error("observer crashed");
        },
      });
      b.showRecording(rec);
      await flushSync(b);
      b.showIndicator(control1);
      await flushSync(b);
      expect(ops).toContain("indicator");
      await b.close();
    }

    // 14. Helper-side record_start error still triggers record_stop cleanup before clearing banner.
    {
      const ops: string[] = [];
      const fake = {
        alive: true,
        async request(op: string): Promise<Record<string, unknown>> {
          ops.push(op);
          if (op === "record_start") {
            throw new Error("helper-side timeout");
          }
          return {};
        },
        kill(): void {
          fake.alive = false;
        },
        async killAndWait(): Promise<boolean> {
          fake.alive = false;
          return true;
        },
      };
      const b = new X11DeskBackend({
        display: ":99",
        // In-memory stub matching the subset of X11Helper used by X11DeskBackend.
        start: async () => fake as unknown as X11Helper,
      });
      b.showRecording(rec);
      const stop = b.onRecordInput(() => undefined);
      await flushSync(b);
      expect(ops).toContain("record_stop");
      stop();
      b.showRecording(null);
      await flushSync(b);
      expect(ops.indexOf("record_stop")).toBeLessThan(
        ops.lastIndexOf("recording"),
      );
      await b.close();
    }

    // 15. Retired helper still forwards global emergency kill(hotkey) events.
    {
      const events: Array<(ev: HelperEvent) => void> = [];
      const killed: string[] = [];
      const helpers: Array<{ alive: boolean }> = [];
      const b = new X11DeskBackend({
        display: ":99",
        start: async (opts) => {
          if (opts.onEvent) events.push(opts.onEvent);
          const fake = {
            alive: true,
            async request(): Promise<Record<string, unknown>> {
              return {};
            },
            kill(): void {
              fake.alive = false;
            },
            async killAndWait(): Promise<boolean> {
              fake.alive = false;
              return true;
            },
          };
          helpers.push(fake);
          // In-memory stub matching the subset of X11Helper used by X11DeskBackend.
          return fake as unknown as X11Helper;
        },
        onEvent: (ev) => {
          if (ev.event === "kill") killed.push(ev.source);
        },
      });
      b.showIndicator(control1);
      await flushSync(b);
      helpers[0]!.alive = false;
      await helperOf(b);
      await flushSync(b);
      events[0]?.({ event: "kill", source: "hotkey" });
      expect(killed).toEqual(["hotkey"]);
      await b.close();
    }

    // 16. Transient control refresh or banner clear failure recovers on explicit retry.
    {
      let failControlOnce = true;
      let failClearOnce = true;
      const observed: { visibleInd: string | null; visibleRec: boolean } = {
        visibleInd: null,
        visibleRec: false,
      };
      const fake = {
        alive: true,
        async request(
          op: string,
          args: Record<string, unknown> = {},
        ): Promise<Record<string, unknown>> {
          if (op === "indicator") {
            const st = args["state"] as
              { stewardName?: string } | null | undefined;
            if (st?.stewardName === "Control 2" && failControlOnce) {
              failControlOnce = false;
              throw new Error("transient control error");
            }
            observed.visibleInd = st?.stewardName ?? null;
          }
          if (op === "recording") {
            if (args["state"] === null && failClearOnce) {
              failClearOnce = false;
              throw new Error("transient clear error");
            }
            observed.visibleRec = args["state"] !== null;
          }
          return {};
        },
        kill(): void {
          fake.alive = false;
        },
        async killAndWait(): Promise<boolean> {
          fake.alive = false;
          return true;
        },
      };
      const b = new X11DeskBackend({
        display: ":99",
        // In-memory stub matching the subset of X11Helper used by X11DeskBackend.
        start: async () => fake as unknown as X11Helper,
      });
      b.showIndicator(control2);
      await flushSync(b);
      expect(observed.visibleInd).toBeNull();
      b.showIndicator(control2);
      await flushSync(b);
      expect(observed.visibleInd).toBe("Control 2");

      b.showRecording(rec);
      await flushSync(b);
      expect(observed.visibleRec).toBe(true);
      b.showRecording(null);
      await flushSync(b);
      expect(observed.visibleRec).toBe(true);
      b.showRecording(null);
      await flushSync(b);
      expect(observed.visibleRec).toBe(false);
      await b.close();
    }

    // 17. Timed-out/failed fallback clear invalidates recording indicator confirmation so reuse redraws.
    {
      let visibleIndRec = false;
      const startBannerStates: boolean[] = [];
      let failControl = true;
      let failFallbackClear = true;
      const fake = {
        alive: true,
        async request(
          op: string,
          args: Record<string, unknown> = {},
        ): Promise<Record<string, unknown>> {
          if (op === "indicator") {
            const st = args["state"] as
              { stewardName?: string; mode?: string } | null | undefined;
            if (st?.stewardName === "Control 2" && failControl) {
              failControl = false;
              throw new Error("control rejected");
            }
            if (st === null && failFallbackClear) {
              failFallbackClear = false;
              // Helper actually applied the clear before the reply timed out/failed.
              visibleIndRec = false;
              throw new Error("fallback clear timed out");
            }
            visibleIndRec = st?.mode === "recording";
          }
          if (op === "record_start") {
            startBannerStates.push(visibleIndRec);
          }
          return {};
        },
        kill(): void {
          fake.alive = false;
        },
        async killAndWait(): Promise<boolean> {
          fake.alive = false;
          return true;
        },
      };
      const b = new X11DeskBackend({
        display: ":99",
        // In-memory stub matching the subset of X11Helper used by X11DeskBackend.
        start: async () => fake as unknown as X11Helper,
      });
      b.showIndicator(recInd);
      const stop1 = b.onRecordInput(() => undefined);
      await flushSync(b);
      b.showIndicator(control2);
      await flushSync(b);
      stop1();
      // Reusing exact same recInd payload must redraw it before record_start.
      b.showIndicator(recInd);
      const stop2 = b.onRecordInput(() => undefined);
      await flushSync(b);
      expect(startBannerStates).toEqual([true, true]);
      stop2();
      await b.close();
    }

    // 18. Repeated banner-draw crashes respect the restart cooldown instead of spinning.
    {
      let startCalls = 0;
      const b = new X11DeskBackend({
        display: ":99",
        restartEveryMs: 60_000,
        start: async () => {
          startCalls += 1;
          const fake = {
            alive: true,
            async request(op: string): Promise<Record<string, unknown>> {
              if (op === "recording") {
                fake.alive = false;
                throw new Error("helper crashed");
              }
              return {};
            },
            kill(): void {
              fake.alive = false;
            },
            async killAndWait(): Promise<boolean> {
              fake.alive = false;
              return true;
            },
          };
          // In-memory stub matching the subset of X11Helper used by X11DeskBackend.
          return fake as unknown as X11Helper;
        },
      });
      b.showRecording(rec);
      await flushSync(b);
      // Cold start + at most 1 immediate crash retry; 2nd crash must wait for cooldown.
      expect(startCalls).toBeLessThanOrEqual(2);
      await b.close();
    }

    // 19. Explicit showRecording(null) invoked from clear-failure notice retries immediately in same run.
    {
      let clearAttempts = 0;
      const observed = { visibleRec: false };
      let bRef: X11DeskBackend | null = null;
      const fake = {
        alive: true,
        async request(
          op: string,
          args: Record<string, unknown> = {},
        ): Promise<Record<string, unknown>> {
          if (op === "recording") {
            if (args["state"] === null) {
              clearAttempts += 1;
              if (clearAttempts === 1) throw new Error("clear failed once");
            }
            observed.visibleRec = args["state"] !== null;
          }
          return {};
        },
        kill(): void {
          fake.alive = false;
        },
        async killAndWait(): Promise<boolean> {
          fake.alive = false;
          return true;
        },
      };
      const b = new X11DeskBackend({
        display: ":99",
        // In-memory stub matching the subset of X11Helper used by X11DeskBackend.
        start: async () => fake as unknown as X11Helper,
        onEvent: (ev) => {
          if (ev.event === "notice" && ev.message.includes("failed to hide")) {
            bRef?.showRecording(null);
          }
        },
      });
      bRef = b;
      b.showRecording(rec);
      await flushSync(b);
      b.showRecording(null);
      await flushSync(b);
      expect(clearAttempts).toBe(2);
      expect(observed.visibleRec).toBe(false);
      await b.close();
    }

    // 20. Repeated clear retries from failure notice are bounded (never livelock).
    {
      let clearAttempts = 0;
      let bRef: X11DeskBackend | null = null;
      const fake = {
        alive: true,
        async request(
          op: string,
          args: Record<string, unknown> = {},
        ): Promise<Record<string, unknown>> {
          if (op === "recording" && args["state"] === null) {
            clearAttempts += 1;
            throw new Error("always fails");
          }
          return {};
        },
        kill(): void {
          fake.alive = false;
        },
        async killAndWait(): Promise<boolean> {
          fake.alive = false;
          return true;
        },
      };
      const b = new X11DeskBackend({
        display: ":99",
        // In-memory stub matching the subset of X11Helper used by X11DeskBackend.
        start: async () => fake as unknown as X11Helper,
        onEvent: (ev) => {
          if (ev.event === "notice" && ev.message.includes("failed to hide")) {
            bRef?.stopLocalRecording();
          }
        },
      });
      bRef = b;
      b.showRecording(rec);
      await flushSync(b);
      b.showRecording(null);
      await flushSync(b);
      expect(clearAttempts).toBe(4);
      await b.close();
    }

    // 21. Native Stop during fallback clear does not poison standalone capture.
    {
      const ops: string[] = [];
      let onHelperEv: ((ev: HelperEvent) => void) | undefined;
      let failControl = true;
      let injectStopOnFallback = true;
      const fake = {
        alive: true,
        async request(
          op: string,
          args: Record<string, unknown> = {},
        ): Promise<Record<string, unknown>> {
          ops.push(op);
          if (op === "indicator") {
            const st = args["state"] as
              { stewardName?: string } | null | undefined;
            if (st?.stewardName === "Control 2" && failControl) {
              failControl = false;
              throw new Error("control rejected");
            }
            if (st === null && injectStopOnFallback) {
              injectStopOnFallback = false;
              onHelperEv?.({ event: "kill", source: "recording-stop" });
            }
          }
          return {};
        },
        kill(): void {
          fake.alive = false;
        },
        async killAndWait(): Promise<boolean> {
          fake.alive = false;
          return true;
        },
      };
      const b = new X11DeskBackend({
        display: ":99",
        start: async (opts) => {
          onHelperEv = opts.onEvent;
          // In-memory stub matching the subset of X11Helper used by X11DeskBackend.
          return fake as unknown as X11Helper;
        },
      });
      b.showIndicator(recInd);
      await flushSync(b);
      b.showIndicator(control2);
      await flushSync(b);
      b.showIndicator(null);
      await flushSync(b);
      ops.length = 0;
      const stop = b.onRecordInput(() => undefined);
      await flushSync(b);
      expect(ops).toEqual(["record_start"]);
      stop();
      await b.close();
    }
  });
});
