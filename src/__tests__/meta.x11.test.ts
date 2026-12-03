/**
 * The desk meta's app allow list on a real X display, end to end
 * (BOFF-18150). The real `vibe-plugin-desk` safety layer
 * (`DeskRemote` -> `DeskSafety` -> `DeskManager.activeApp`) runs on top of
 * the real `X11DeskBackend`, the way an agent runs them on a person's own
 * machine, so this proves that x11 reports the app in front in the shape the
 * meta enforces: an action in an approved app runs, an action in any other
 * app is refused, and nothing in front is refused.
 *
 * Run with `bun run test:x11` (scripts/test-x11.sh sets
 * DESK_X11_TEST_DISPLAY). Without that variable the suite is skipped. It
 * needs only python3-xlib: the windows are plain X windows
 * (fixtures/probe_window.py) and every action is a screenshot.
 */
import { afterAll, beforeAll, describe, expect, test } from "bun:test";
import { spawn, type ChildProcess } from "node:child_process";
import { join } from "node:path";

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
