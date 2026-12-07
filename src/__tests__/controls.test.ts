/**
 * Own-machine safety in the X11 backend (BOFF-16567, S-16567): the
 * indicator, the person's input and the kill hotkey, against the fake
 * helper. The real X server checks are in controls.x11.test.ts.
 */
import { describe, expect, test } from "bun:test";

import { X11DeskBackend } from "../backend.js";
import { type HelperEvent, parseHelperEvent, X11Helper } from "../helper.js";
import createPlugin, { createDeskX11Plugin } from "../index.js";
import { FAKE_HELPER, fakeHost, fakeStarter, profile } from "./helpers.js";

type Helperish = {
  request: (op: string, args?: Record<string, unknown>) => Promise<unknown>;
};

/** A starter whose helpers record every request. */
function recordingStarter(sent: Array<[string, unknown]>, starts: number[]) {
  return async (options: Parameters<typeof X11Helper.start>[0]) => {
    starts.push(1);
    const helper = await X11Helper.start({
      ...options,
      command: FAKE_HELPER,
      env: { ...options.env, FAKE_MODE: "ready" },
    });
    const original = helper.request.bind(helper);
    helper.request = (op, args, signal) => {
      if (op === "indicator") sent.push([op, args?.["state"]]);
      if (op === "viewing") sent.push([op, args?.["state"]]);
      if (op === "watch_input") sent.push([op, args?.["on"]]);
      return original(op, args, signal);
    };
    return helper;
  };
}

const helperOf = (backend: X11DeskBackend) =>
  (backend as unknown as { ensureHelper(): Promise<Helperish> }).ensureHelper();

describe("parseHelperEvent", () => {
  test("reads kill, input and notice lines only", () => {
    expect(parseHelperEvent({ event: "kill", source: "anything" })).toEqual({
      event: "kill",
      source: "hotkey",
    });
    expect(parseHelperEvent({ event: "input", kind: "pointer" })).toEqual({
      event: "input",
      kind: "pointer",
    });
    expect(parseHelperEvent({ event: "input", kind: "touch" })).toBeNull();
    expect(
      parseHelperEvent({ event: "notice", message: "x".repeat(600) }),
    ).toEqual({ event: "notice", message: "x".repeat(500) });
    expect(parseHelperEvent({ event: "notice", message: 1 })).toBeNull();
    expect(parseHelperEvent({ id: 3, event: "kill" })).toBeNull();
    expect(parseHelperEvent({ ok: true })).toBeNull();
  });
});

describe("X11DeskBackend own-machine safety", () => {
  test("showIndicator sends the state, hides it, and shows it again after a restart", async () => {
    const sent: Array<[string, unknown]> = [];
    const starts: number[] = [];
    const backend = new X11DeskBackend({
      display: ":99",
      env: { PATH: process.env.PATH },
      start: recordingStarter(sent, starts),
    });
    const state = {
      stewardId: "s1",
      stewardName: "Ops Steward",
      since: "2026-12-04T10:00:00.000Z",
    };
    const workflow = {
      stewardId: "workflow:inv",
      stewardName: "FluidGrids workflow Invoices",
      since: "now",
      holderKind: "workflow" as const,
    };
    backend.showIndicator(workflow);
    await Bun.sleep(100);
    expect(sent.splice(0)).toEqual([
      [
        "indicator",
        {
          stewardName: "FluidGrids workflow Invoices",
          since: "now",
          holderKind: "workflow",
        },
      ],
    ]);
    backend.showIndicator(state);
    await Bun.sleep(100);
    expect(sent).toEqual([
      [
        "indicator",
        { stewardName: "Ops Steward", since: "2026-12-04T10:00:00.000Z" },
      ],
    ]);
    // The helper dies; the restarted one shows the indicator again.
    await (await helperOf(backend)).request("die").catch(() => undefined);
    await Bun.sleep(50);
    await helperOf(backend);
    await Bun.sleep(50);
    expect(starts).toHaveLength(2);
    expect(sent).toHaveLength(2);
    backend.showIndicator(null);
    await Bun.sleep(100);
    expect(sent.at(-1)).toEqual(["indicator", null]);
    await backend.close();
    backend.showIndicator(state);
    await Bun.sleep(20);
    expect(sent).toHaveLength(3);
  });

  test("showViewing transitions idle -> viewing -> idle, sanitizes viewers, and replays across restarts", async () => {
    const sent: Array<[string, unknown]> = [];
    const starts: number[] = [];
    const backend = new X11DeskBackend({
      display: ":99",
      env: { PATH: process.env.PATH },
      start: recordingStarter(sent, starts),
      restartEveryMs: 10,
    });
    const viewing = {
      since: "2026-12-07T19:00:00.000Z",
      viewers: ["person", "steward", "person"] as Array<
        "workflow" | "steward" | "person"
      >,
    };
    // Idle -> viewing.
    backend.showViewing(viewing);
    await Bun.sleep(100);
    expect(sent.splice(0)).toEqual([
      [
        "viewing",
        {
          since: "2026-12-07T19:00:00.000Z",
          viewers: ["person", "steward"],
        },
      ],
    ]);
    // Unknown viewer strings (e.g. a leaked name) are dropped before reaching the helper.
    backend.showViewing({
      since: "2026-12-07T19:00:00.000Z",
      viewers: ["alice@example.com", "workflow"] as unknown as Array<
        "workflow" | "steward" | "person"
      >,
    });
    await Bun.sleep(100);
    expect(sent.splice(0)).toEqual([
      [
        "viewing",
        {
          since: "2026-12-07T19:00:00.000Z",
          viewers: ["workflow"],
        },
      ],
    ]);
    // Helper dies while viewing is active: automatically restarts and replays viewing.
    await (await helperOf(backend)).request("die").catch(() => undefined);
    await Bun.sleep(150);
    expect(starts).toHaveLength(2);
    expect(sent.splice(0)).toEqual([
      [
        "viewing",
        {
          since: "2026-12-07T19:00:00.000Z",
          viewers: ["workflow"],
        },
      ],
    ]);
    // Viewing -> idle.
    backend.showViewing(null);
    await Bun.sleep(100);
    expect(sent.splice(0)).toEqual([["viewing", null]]);
    // After close, showViewing does nothing and never throws.
    await backend.close();
    backend.showViewing(viewing);
    await Bun.sleep(30);
    expect(sent).toHaveLength(0);
  });

  test("showViewing and showIndicator compose concurrently and both replay after restart", async () => {
    const sent: Array<[string, unknown]> = [];
    const starts: number[] = [];
    const backend = new X11DeskBackend({
      display: ":99",
      env: { PATH: process.env.PATH },
      start: recordingStarter(sent, starts),
      restartEveryMs: 10,
    });
    const control = {
      stewardId: "workflow:inv",
      stewardName: "FluidGrids workflow Invoices",
      since: "2026-12-07T19:00:00.000Z",
      holderKind: "workflow" as const,
    };
    const viewing = {
      since: "2026-12-07T19:01:00.000Z",
      viewers: ["person"] as const,
    };
    backend.showIndicator(control);
    await Bun.sleep(80);
    backend.showViewing(viewing);
    await Bun.sleep(80);
    expect(sent.splice(0)).toEqual([
      [
        "indicator",
        {
          stewardName: "FluidGrids workflow Invoices",
          since: "2026-12-07T19:00:00.000Z",
          holderKind: "workflow",
        },
      ],
      [
        "viewing",
        {
          since: "2026-12-07T19:01:00.000Z",
          viewers: ["person"],
        },
      ],
    ]);
    // Helper dies while both control and viewing are active: both replay.
    await (await helperOf(backend)).request("die").catch(() => undefined);
    await Bun.sleep(150);
    expect(starts).toHaveLength(2);
    expect(sent).toContainEqual([
      "indicator",
      {
        stewardName: "FluidGrids workflow Invoices",
        since: "2026-12-07T19:00:00.000Z",
        holderKind: "workflow",
      },
    ]);
    expect(sent).toContainEqual([
      "viewing",
      {
        since: "2026-12-07T19:01:00.000Z",
        viewers: ["person"],
      },
    ]);
    sent.length = 0;
    // Clearing viewing sends only viewing: null; control remains active.
    backend.showViewing(null);
    await Bun.sleep(80);
    expect(sent.splice(0)).toEqual([["viewing", null]]);
    // Clearing control sends indicator: null.
    backend.showIndicator(null);
    await Bun.sleep(80);
    expect(sent.splice(0)).toEqual([["indicator", null]]);
    await backend.close();
  });

  test("onUserInput watches while someone listens and gets only input events", async () => {
    const sent: Array<[string, unknown]> = [];
    const starts: number[] = [];
    const events: HelperEvent[] = [];
    const backend = new X11DeskBackend({
      display: ":99",
      env: { PATH: process.env.PATH },
      start: recordingStarter(sent, starts),
      onEvent: (event) => void events.push(event),
    });
    const inputs: string[] = [];
    const failing: string[] = [];
    const stop = backend.onUserInput((input) => void inputs.push(input.kind));
    const stopFailing = backend.onUserInput(() => {
      failing.push("x");
      throw new Error("a listener that fails");
    });
    await Bun.sleep(100);
    expect(sent).toEqual([["watch_input", true]]);
    await (await helperOf(backend)).request("events");
    expect(inputs).toEqual(["pointer", "keyboard"]);
    expect(failing).toHaveLength(2);
    // The kill hotkey and notices go to onEvent, never input.
    expect(events).toEqual([
      { event: "kill", source: "hotkey" },
      { event: "notice", message: "the kill hotkey is taken" },
    ]);
    // A restarted helper watches again.
    await (await helperOf(backend)).request("die").catch(() => undefined);
    await Bun.sleep(50);
    await helperOf(backend);
    await Bun.sleep(50);
    expect(sent).toEqual([
      ["watch_input", true],
      ["watch_input", true],
    ]);
    stop();
    stop();
    await Bun.sleep(30);
    expect(sent).toHaveLength(2);
    stopFailing();
    await Bun.sleep(100);
    expect(sent.at(-1)).toEqual(["watch_input", false]);
    await backend.close();
    backend.onUserInput(() => undefined)();
    await Bun.sleep(20);
    expect(sent).toHaveLength(3);
  });

  test("an event before the ready line does not stop the helper from starting", async () => {
    const events: HelperEvent[] = [];
    const backend = new X11DeskBackend({
      display: ":99",
      env: { PATH: process.env.PATH },
      start: fakeStarter("notice-first"),
      onEvent: (event) => void events.push(event),
    });
    const info = await backend.connect();
    expect(info.width).toBe(1280);
    expect(events).toEqual([
      { event: "notice", message: "the kill hotkey is taken" },
    ]);
    await backend.close();
  });

  test("a listener that throws does not stop the helper", async () => {
    const backend = new X11DeskBackend({
      display: ":99",
      env: { PATH: process.env.PATH },
      start: fakeStarter(),
      onEvent: () => {
        throw new Error("listener failed");
      },
    });
    const helper = await helperOf(backend);
    await helper.request("events");
    expect(await helper.request("watch_input", { on: false })).toEqual({
      watching: false,
    });
    await backend.close();
  });

  test("events without an onEvent listener are dropped quietly", async () => {
    const backend = new X11DeskBackend({
      display: ":99",
      env: { PATH: process.env.PATH },
      start: fakeStarter(),
    });
    await (await helperOf(backend)).request("events");
    await backend.close();
  });

  test("a watch that cannot start is a notice, so the person can see it", async () => {
    const events: HelperEvent[] = [];
    const backend = new X11DeskBackend({
      display: ":99",
      env: { PATH: process.env.PATH },
      start: fakeStarter("fatal"),
      onEvent: (event) => void events.push(event),
    });
    const stop = backend.onUserInput(() => undefined);
    await Bun.sleep(150);
    expect(events).toHaveLength(1);
    expect(events[0]).toMatchObject({ event: "notice" });
    expect((events[0] as { message: string }).message).toStartWith(
      "pause on input is not working:",
    );
    stop(); // turning it off fails quietly
    await Bun.sleep(150);
    expect(events).toHaveLength(1);
    await backend.close();
  });

  test("indicator and input calls do not throw when the helper cannot start", async () => {
    const backend = new X11DeskBackend({
      display: ":99",
      env: { PATH: process.env.PATH },
      start: fakeStarter("fatal"),
    });
    backend.showIndicator({ stewardId: "s", stewardName: "S", since: "now" });
    backend.showViewing({ since: "now", viewers: ["person"] });
    const stop = backend.onUserInput(() => undefined);
    await Bun.sleep(100);
    stop();
    await backend.close();
  });
});

describe("the kill hotkey in the plugin", () => {
  async function started(withKillService: boolean) {
    const plugin = createDeskX11Plugin({
      start: fakeStarter(),
      env: { PATH: process.env.PATH, DISPLAY: ":99" },
    })(profile());
    const { host, providers } = fakeHost();
    const kills: string[] = [];
    host.serviceRegistry!.getService = <T>(plugin: string, name: string) =>
      (withKillService && plugin === "desk" && name === "kill"
        ? { kill: (source: string) => void kills.push(source) }
        : undefined) as T | undefined;
    await plugin.onServerStart?.({}, host);
    const backend = providers[0]!.provider as X11DeskBackend;
    return { plugin, backend, kills };
  }

  test("presses the desk meta's kill switch", async () => {
    const t = await started(true);
    await (await helperOf(t.backend)).request("events");
    expect(t.kills).toEqual(["x11-hotkey"]);
    await t.plugin.onServerStop?.();
  });

  test("says so when the desk meta is not loaded", async () => {
    const t = await started(false);
    await (await helperOf(t.backend)).request("events");
    expect(t.kills).toEqual([]);
    await t.plugin.onServerStop?.();
  });

  test("the default plugin factory still builds", () => {
    expect(createPlugin(profile()).name).toBe("desk-x11");
  });
});

describe("an aborted input action stops at once (S-16567)", () => {
  test("the helper is stopped right away instead of after the grace period", async () => {
    const starts: number[] = [];
    const backend = new X11DeskBackend({
      display: ":99",
      env: { PATH: process.env.PATH },
      abortGraceMs: 10_000,
      start: async (options) => {
        starts.push(1);
        return X11Helper.start({
          ...options,
          command: FAKE_HELPER,
          env: { ...options.env, FAKE_MODE: "ready", FAKE_HANG_INPUT: "1" },
        });
      },
    });
    const helper = await helperOf(backend);
    const abort = new AbortController();
    const typing = backend.act(
      { type: "type", text: "a long text" },
      { deskId: "d", signal: abort.signal, paths: {} },
    );
    await Bun.sleep(50);
    const aborted = Date.now();
    abort.abort();
    const result = await typing;
    expect(result.ok).toBe(false);
    expect(Date.now() - aborted).toBeLessThan(500);
    expect((helper as unknown as X11Helper).alive).toBe(false);
    // Nothing was showing: no restart until the next action.
    await Bun.sleep(100);
    expect(starts).toHaveLength(1);
    expect(
      (
        await backend.act(
          { type: "screenshot" },
          { deskId: "d", signal: new AbortController().signal, paths: {} },
        )
      ).ok,
    ).toBe(true);
    expect(starts).toHaveLength(2);
    await backend.close();
  });

  test("a non-input request keeps the grace period", async () => {
    const backend = new X11DeskBackend({
      display: ":99",
      env: { PATH: process.env.PATH },
      abortGraceMs: 10_000,
      start: fakeStarter(),
    });
    const helper = (await helperOf(backend)) as unknown as X11Helper;
    const abort = new AbortController();
    const hung = helper
      .request("hang", {}, abort.signal)
      .catch((e: unknown) => e);
    abort.abort();
    expect(await hung).toBeInstanceOf(Error);
    await Bun.sleep(100);
    expect(helper.alive).toBe(true);
    await backend.close();
  });

  test("while the indicator is up, a helper that exits is restarted at once, then after the rate limit", async () => {
    const sent: Array<[string, unknown]> = [];
    const starts: number[] = [];
    const backend = new X11DeskBackend({
      display: ":99",
      env: { PATH: process.env.PATH },
      start: recordingStarter(sent, starts),
      restartEveryMs: 600,
    });
    backend.showIndicator({ stewardId: "s", stewardName: "Ops", since: "now" });
    await Bun.sleep(100);
    expect(starts).toHaveLength(1);
    await (await helperOf(backend)).request("die").catch(() => undefined);
    await Bun.sleep(200);
    // Restarted without an action, and the indicator is shown again.
    expect(starts).toHaveLength(2);
    expect(sent.filter(([op]) => op === "indicator")).toHaveLength(2);
    // A second exit right away waits out the rate limit, then is restarted
    // without another action (BOFF-18393).
    await (await helperOf(backend)).request("die").catch(() => undefined);
    await Bun.sleep(200);
    expect(starts).toHaveLength(2);
    await Bun.sleep(700);
    expect(starts).toHaveLength(3);
    expect(sent.filter(([op]) => op === "indicator")).toHaveLength(3);
    await backend.close();
  });
});
