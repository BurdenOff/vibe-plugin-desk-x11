import { describe, expect, test } from "bun:test";

import createPlugin, {
  createDeskX11Plugin,
  defaultPython,
  DESK_PROVIDER_TYPE,
  DESK_X11_CONFIG,
  NoDisplayError,
  X11DeskBackend,
} from "../index.js";
import { fakeHost, fakeStarter, profile, startError } from "./helpers.js";

const env = { PATH: process.env.PATH, DISPLAY: ":99" };

describe("plugin", () => {
  test("default export is the factory and describes the provider", () => {
    const plugin = createPlugin(profile());
    expect(plugin.name).toBe("desk-x11");
    expect(plugin.tags).toContain("provider");
    expect(plugin.version).toMatch(/^\d+\.\d+\.\d+$/);
    expect(typeof plugin.onServerStart).toBe("function");
    expect(typeof plugin.onServerStop).toBe("function");
  });

  test("registers an X11 DeskBackend under the desk type and stops it", async () => {
    const calls: string[][] = [];
    const plugin = createDeskX11Plugin({
      start: fakeStarter("ready", calls),
      env,
    })(profile());
    const { host, providers } = fakeHost({
      [DESK_X11_CONFIG.python]: " /opt/py3 ",
    });
    await plugin.onServerStart?.({}, host);
    expect(providers).toHaveLength(1);
    expect(providers[0]!.type).toBe(DESK_PROVIDER_TYPE);
    expect(providers[0]!.name).toBe("desk-x11");
    const backend = providers[0]!.provider as X11DeskBackend;
    expect(backend).toBeInstanceOf(X11DeskBackend);
    expect(backend.kind).toBe("x11");
    expect(calls).toHaveLength(1);
    expect(calls[0]![0]).toBe("/opt/py3");
    await plugin.onServerStop?.({ reason: "shutdown" });
    const after = await backend.act(
      { type: "screenshot" },
      { deskId: "d", signal: new AbortController().signal, paths: {} },
    );
    expect(after.error?.message).toBe("the X11 desk is stopped");
    await plugin.onServerStop?.();
  });

  test("the configured display wins over DISPLAY", async () => {
    const plugin = createDeskX11Plugin({ start: fakeStarter("no-atspi"), env })(
      profile(),
    );
    const { host, providers } = fakeHost({ [DESK_X11_CONFIG.display]: ":7" });
    await plugin.onServerStart?.({}, host);
    const shot = await (providers[0]!.provider as X11DeskBackend).act(
      { type: "shell", command: "echo $DISPLAY", timeoutMs: 5_000 },
      {
        deskId: "d",
        signal: new AbortController().signal,
        paths: { cwd: process.cwd() },
      },
    );
    expect(shot.text).toBe("exit 0\n:7\n");
    await plugin.onServerStop?.();
  });

  test("refuses to start without an X display and registers nothing", async () => {
    const plugin = createDeskX11Plugin({
      start: fakeStarter(),
      env: { PATH: "/usr/bin" },
    })(profile());
    const { host, providers } = fakeHost();
    const err = await startError(plugin, host);
    expect(err).toBeInstanceOf(NoDisplayError);
    expect((err as Error).message).toContain("DISPLAY is not set");
    expect(providers).toHaveLength(0);
  });

  test("refuses to start when the display cannot be opened", async () => {
    const plugin = createDeskX11Plugin({ start: fakeStarter("fatal"), env })(
      profile(),
    );
    const { host, providers } = fakeHost();
    const err = await startError(plugin, host);
    expect((err as Error).message).toBe(
      "desk-x11 cannot use X display :99: no X display: DISPLAY is not set",
    );
    expect(providers).toHaveLength(0);
  });

  test("a non-Error start failure is reported too", async () => {
    const plugin = createDeskX11Plugin({
      start: () => Promise.reject("plain failure"),
      env,
    })(profile());
    const { host } = fakeHost();
    const err = await startError(plugin, host);
    expect((err as Error).message).toBe(
      "desk-x11 cannot use X display :99: plain failure",
    );
  });

  test("the helper command can be replaced", async () => {
    const calls: string[][] = [];
    const plugin = createDeskX11Plugin({
      start: fakeStarter("ready", calls),
      helperCommand: ["/bin/helper", "--flag"],
      env,
    })(profile());
    await plugin.onServerStart?.({}, fakeHost().host);
    expect(calls[0]).toEqual(["/bin/helper", "--flag"]);
    await plugin.onServerStop?.();
  });

  test("defaultPython prefers the system interpreter", () => {
    expect(defaultPython(() => true)).toBe("/usr/bin/python3");
    expect(defaultPython(() => false)).toBe("python3");
    expect(typeof defaultPython()).toBe("string");
  });
});
