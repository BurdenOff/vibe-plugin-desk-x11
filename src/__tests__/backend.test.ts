import { describe, expect, test } from "bun:test";
import { spawnSync } from "node:child_process";
import {
  closeSync,
  constants,
  mkdirSync,
  openSync,
  readFileSync,
  statSync,
  symlinkSync,
  writeFileSync,
} from "node:fs";
import { join } from "node:path";

import {
  createDeskGuard,
  type DeskAction,
  type DeskActResult,
} from "@vibecontrols/plugin-sdk/desk";

import {
  readAppScope,
  UNMASKED_WARNING,
  X11_ACTIONS,
  X11DeskBackend,
} from "../backend.js";
import { HelperError } from "../helper.js";
import { fakeStarter, tempDir } from "./helpers.js";

function setup(
  mode = "ready",
  calls: string[][] = [],
  extraEnv: Record<string, string> = {},
) {
  const backend = new X11DeskBackend({
    display: ":99",
    python: "/opt/python3",
    env: { PATH: process.env.PATH, HOME: "/home/desk", SECRET_TOKEN: "s3cr3t" },
    start: fakeStarter(mode, calls, extraEnv),
    abortGraceMs: 100,
  });
  const folder = tempDir();
  const guard = createDeskGuard(backend, { workspaceFolder: folder });
  let n = 0;
  const act = (
    action: DeskAction,
    timeoutMs = 10_000,
  ): Promise<DeskActResult> =>
    guard.act({
      deskId: "desk-1",
      fencingToken: "1",
      idempotencyKey: `k${++n}`,
      timeoutMs,
      action,
    });
  return { backend, guard, folder, act };
}

describe("X11DeskBackend screen actions", () => {
  test("describes itself", () => {
    const { backend } = setup();
    expect(backend.kind).toBe("x11");
    expect(backend.actions).toEqual(X11_ACTIONS);
    expect(backend.actions).not.toContain("navigate");
    expect(backend.actions).not.toContain("secret_fill");
    expect(backend.helperCommand[0]).toBe("/opt/python3");
    expect(backend.helperCommand[1]).toBe("-I");
    expect(backend.helperCommand[2]).toEndWith("desk_x11_helper.py");
  });

  test("starts one helper and reuses it", async () => {
    const calls: string[][] = [];
    const { backend, act } = setup("ready", calls);
    expect(await backend.connect()).toMatchObject({ width: 1280, atspi: true });
    await act({ type: "click", target: { by: "point", x: 1, y: 2 } });
    await act({ type: "key", keys: ["Enter"] });
    expect(calls.length).toBe(1);
    await backend.close();
  });

  test("screenshot returns PNG bytes, and warns when unmasked", async () => {
    const masked = setup("ready");
    const shot = await masked.act({ type: "screenshot" });
    expect(shot.ok).toBe(true);
    expect([...(shot.screenshotPng ?? [])].slice(0, 4)).toEqual([
      137, 80, 78, 71,
    ]);
    expect(shot.text).toBeUndefined();
    expect(shot.provenance).toBe("UNTRUSTED");
    await masked.backend.close();

    const unmasked = setup("no-atspi");
    const raw = await unmasked.act({ type: "screenshot" });
    expect(raw.ok).toBe(true);
    expect(raw.text).toBe(`${UNMASKED_WARNING}: AT-SPI is unavailable`);
    await unmasked.backend.close();
  });

  test("screenshot warns when the mask walk was cut short", async () => {
    const truncated = setup("truncated");
    const shot = await truncated.act({ type: "screenshot" });
    expect(shot.ok).toBe(true);
    expect(shot.text).toBe(
      `${UNMASKED_WARNING}: the accessibility tree has more than 100000 nodes, so some secret fields may not be masked`,
    );
    await truncated.backend.close();

    const blank = setup("blank-unmasked");
    const raw = await blank.act({ type: "screenshot" });
    expect(raw.text).toBe(
      `${UNMASKED_WARNING}: the accessibility tree (AT-SPI) is unavailable`,
    );
    await blank.backend.close();
  });

  test("snapshot passes the tree and its text through", async () => {
    const { backend, act } = setup();
    const snap = await act({ type: "snapshot" });
    expect(snap).toMatchObject({
      ok: true,
      text: "OK",
      snapshot: { elements: [{ ref: "e1", role: "push button", name: "OK" }] },
    });
    await backend.close();
  });

  test("click, type, key, scroll and focus_window send the right requests", async () => {
    const { backend } = setup();
    const ctx = {
      deskId: "d",
      signal: new AbortController().signal,
      paths: {},
    };
    // Through the backend directly, to see the echoed requests.
    const sent: Array<Record<string, unknown>> = [];
    const helper = await (
      backend as unknown as {
        ensureHelper(): Promise<{
          request: (
            op: string,
            args: Record<string, unknown>,
          ) => Promise<Record<string, unknown>>;
        }>;
      }
    ).ensureHelper();
    const original = helper.request.bind(helper);
    helper.request = async (op, args) => {
      sent.push({ op, ...args });
      return original(op, args);
    };
    expect(
      (
        await backend.act(
          { type: "click", target: { by: "ref", ref: "e3" } },
          ctx,
        )
      ).ok,
    ).toBe(true);
    await backend.act(
      {
        type: "click",
        target: { by: "point", x: 5, y: 6 },
        button: "right",
        count: 2,
      },
      ctx,
    );
    await backend.act({ type: "type", text: "hello" }, ctx);
    await backend.act(
      { type: "type", text: "hi", target: { by: "window", app: "xterm" } },
      ctx,
    );
    await backend.act({ type: "key", keys: ["Control+a", "Delete"] }, ctx);
    await backend.act({ type: "scroll", dx: 0, dy: 300 }, ctx);
    await backend.act(
      {
        type: "scroll",
        dx: -100,
        dy: 0,
        target: { by: "window", app: "xterm", title: "logs" },
      },
      ctx,
    );
    const focus = await backend.act(
      { type: "focus_window", app: "xterm", title: "logs" },
      ctx,
    );
    await backend.act({ type: "focus_window", app: "gedit" }, ctx);
    expect(focus.text).toBe("xterm window");
    expect(sent).toEqual([
      {
        op: "click",
        target: { by: "ref", ref: "e3" },
        button: "left",
        count: 1,
      },
      {
        op: "click",
        target: { by: "point", x: 5, y: 6 },
        button: "right",
        count: 2,
      },
      { op: "type", text: "hello" },
      { op: "type", text: "hi", target: { by: "window", app: "xterm" } },
      { op: "key", keys: ["Control+a", "Delete"] },
      { op: "scroll", dx: 0, dy: 300 },
      {
        op: "scroll",
        dx: -100,
        dy: 0,
        target: { by: "window", app: "xterm", title: "logs" },
      },
      { op: "focus_window", app: "xterm", title: "logs" },
      { op: "focus_window", app: "gedit" },
    ]);
    await backend.close();
  });

  test("an app scope goes with every screen request (BOFF-18156)", async () => {
    const { backend } = setup();
    expect(backend.enforcesAppScope).toBe(true);
    const ctx = {
      deskId: "d",
      signal: new AbortController().signal,
      paths: {},
      appScope: { apps: ["Mousepad", " gedit "] },
    };
    const sent: Array<Record<string, unknown>> = [];
    const helper = await (
      backend as unknown as {
        ensureHelper(): Promise<{
          request: (
            op: string,
            args: Record<string, unknown>,
          ) => Promise<Record<string, unknown>>;
        }>;
      }
    ).ensureHelper();
    const original = helper.request.bind(helper);
    helper.request = async (op, args) => {
      sent.push({ op, ...args });
      return original(op, args);
    };
    const scope = { apps: ["mousepad", "gedit"] };
    await backend.act({ type: "screenshot" }, ctx);
    await backend.act({ type: "snapshot" }, ctx);
    await backend.act(
      { type: "click", target: { by: "point", x: 1, y: 2 } },
      ctx,
    );
    await backend.act({ type: "key", keys: ["a"] }, ctx);
    expect(sent.map((r) => [r["op"], r["scope"]])).toEqual([
      ["screenshot", scope],
      ["snapshot", scope],
      ["click", scope],
      ["key", scope],
    ]);
    // Without a scope (a cloud desk) the requests carry none.
    sent.length = 0;
    await backend.act(
      { type: "key", keys: ["a"] },
      { deskId: ctx.deskId, signal: ctx.signal, paths: ctx.paths },
    );
    expect(sent[0]).not.toHaveProperty("scope");
    await backend.close();
  });

  test("a malformed app scope refuses the action without asking the helper", async () => {
    const calls: string[][] = [];
    const { backend } = setup("ready", calls);
    for (const appScope of [null, "x", { apps: "x" }, { apps: [1] }]) {
      const result = await backend.act(
        { type: "click", target: { by: "point", x: 1, y: 2 } },
        {
          deskId: "d",
          signal: new AbortController().signal,
          paths: {},
          appScope,
        } as Parameters<X11DeskBackend["act"]>[1],
      );
      expect(result.error?.code).toBe("LOCAL_CONSENT_OFF");
    }
    expect(calls.length).toBe(0);
    await backend.close();
  });

  test("a helper refusal for an app outside the scope is LOCAL_CONSENT_OFF", async () => {
    const { backend } = setup();
    const helper = await (
      backend as unknown as {
        ensureHelper(): Promise<{ request: (op: string) => Promise<unknown> }>;
      }
    ).ensureHelper();
    helper.request = () =>
      Promise.reject(
        new HelperError(
          "LOCAL_CONSENT_OFF",
          "app 'XTerm' is not on the allow list",
        ),
      );
    expect(
      await backend.act(
        { type: "type", text: "x", target: { by: "point", x: 9, y: 9 } },
        {
          deskId: "d",
          signal: new AbortController().signal,
          paths: {},
          appScope: { apps: ["mousepad"] },
        } as Parameters<X11DeskBackend["act"]>[1],
      ),
    ).toEqual({
      ok: false,
      error: {
        code: "LOCAL_CONSENT_OFF",
        message: "app 'XTerm' is not on the allow list",
      },
    });
    await backend.close();
  });

  test("readAppScope reads, normalises and bounds the scope", () => {
    expect(readAppScope({})).toBeUndefined();
    expect(readAppScope({ appScope: { apps: [" A ", "", "b"] } })).toEqual({
      apps: ["a", "b"],
    });
    expect(readAppScope({ appScope: { apps: [] } })).toEqual({ apps: [] });
    expect(readAppScope({ appScope: null })).toBeNull();
    expect(readAppScope({ appScope: {} })).toBeNull();
    expect(
      readAppScope({
        appScope: { apps: Array.from({ length: 65 }, () => "a") },
      }),
    ).toBeNull();
    expect(readAppScope({ appScope: { apps: ["a".repeat(257)] } })).toBeNull();
    // The desk meta keeps names of up to 256 characters.
    expect(readAppScope({ appScope: { apps: ["a".repeat(256)] } })).toEqual({
      apps: ["a".repeat(256)],
    });
  });

  test("helper refusals become desk errors", async () => {
    const { backend } = setup();
    const ctx = {
      deskId: "d",
      signal: new AbortController().signal,
      paths: {},
    };
    const helper = await (
      backend as unknown as {
        ensureHelper(): Promise<{ request: (op: string) => Promise<unknown> }>;
      }
    ).ensureHelper();
    helper.request = () =>
      Promise.reject(new HelperError("TARGET_NOT_FOUND", "ref e9 is unknown"));
    expect(
      await backend.act(
        { type: "click", target: { by: "ref", ref: "e9" } },
        ctx,
      ),
    ).toEqual({
      ok: false,
      error: { code: "TARGET_NOT_FOUND", message: "ref e9 is unknown" },
    });
    helper.request = () => Promise.reject(new Error("boom"));
    expect(
      (await backend.act({ type: "key", keys: ["a"] }, ctx)).error,
    ).toEqual({
      code: "DESK_OFFLINE",
      message: "boom",
    });
    helper.request = () => Promise.reject("plain");
    expect(
      (await backend.act({ type: "key", keys: ["a"] }, ctx)).error?.message,
    ).toBe("plain");
    helper.request = () => Promise.resolve({ png: "" });
    expect(
      (await backend.act({ type: "screenshot" }, ctx)).error?.message,
    ).toBe("the screenshot was empty");
    helper.request = () => Promise.resolve({});
    expect(await backend.act({ type: "snapshot" }, ctx)).toEqual({
      ok: true,
      snapshot: undefined,
      text: "",
    });
    expect(await backend.act({ type: "focus_window", app: "x" }, ctx)).toEqual({
      ok: true,
    });
    expect(
      (await backend.act({ type: "navigate", url: "https://example.com" }, ctx))
        .error?.message,
    ).toBe("an X11 desk cannot navigate");
    await backend.close();
  });

  test("the guard refuses actions an X11 desk does not have", async () => {
    const { backend, act } = setup();
    const r = await act({ type: "navigate", url: "https://example.com" });
    expect(r.error?.code).toBe("DESK_OFFLINE");
    await backend.close();
  });

  test("a helper that cannot start answers DESK_OFFLINE with the reason", async () => {
    const { backend, act } = setup("fatal");
    const r = await act({ type: "screenshot" });
    expect(r).toMatchObject({
      ok: false,
      error: {
        code: "DESK_OFFLINE",
        message: "no X display: DISPLAY is not set",
      },
    });
    await expect(backend.connect()).rejects.toThrow("DISPLAY is not set");
    await backend.close();
  });

  test("a dead helper is replaced on the next action", async () => {
    const calls: string[][] = [];
    const { backend, act } = setup("ready", calls);
    await backend.connect();
    const helper = await (
      backend as unknown as {
        ensureHelper(): Promise<{ request: (op: string) => Promise<unknown> }>;
      }
    ).ensureHelper();
    await helper.request("die").catch(() => undefined);
    const r = await act({ type: "click", target: { by: "point", x: 1, y: 1 } });
    expect(r.ok).toBe(true);
    expect(calls.length).toBe(2);
    await backend.close();
  });

  test("a stuck action times out and the helper is restarted", async () => {
    const calls: string[][] = [];
    const { backend, guard } = setup("ready", calls);
    const helper = await (
      backend as unknown as {
        ensureHelper(): Promise<{
          request: (
            op: string,
            a: unknown,
            s?: AbortSignal,
          ) => Promise<unknown>;
        }>;
      }
    ).ensureHelper();
    const original = helper.request.bind(helper);
    helper.request = (_op, args, signal) => original("hang", args, signal);
    const r = await guard.act({
      deskId: "desk-1",
      fencingToken: "1",
      idempotencyKey: "slow",
      timeoutMs: 100,
      action: { type: "screenshot" },
    });
    expect(r.error?.code).toBe("TIMEOUT");
    await Bun.sleep(300);
    const next = await guard.act({
      deskId: "desk-1",
      fencingToken: "1",
      idempotencyKey: "next",
      timeoutMs: 5_000,
      action: { type: "key", keys: ["a"] },
    });
    expect(next.ok).toBe(true);
    expect(calls.length).toBe(2);
    await backend.close();
  });

  test("clipboard read and write", async () => {
    const { backend } = setup();
    expect(await backend.readClipboard()).toBe("");
    await backend.writeClipboard("copied ✓");
    expect(await backend.readClipboard()).toBe("copied ✓");
    const tooBig = await backend
      .writeClipboard("x".repeat(64 * 1024 + 1))
      .catch((e: unknown) => e);
    expect((tooBig as HelperError).code).toBe("TARGET_NOT_FOUND");
    await backend.close();
  });

  test("activeApp reports the WM_CLASS of the app in front", async () => {
    const { backend } = setup();
    expect(await backend.activeApp(AbortSignal.timeout(5_000))).toEqual({
      name: "Mousepad",
      bundleId: "mousepad",
    });
    await backend.close();
  });

  test("activeApp leaves out an instance that is missing or empty", async () => {
    for (const app of [{ name: "XTerm" }, { name: "XTerm", instance: "" }]) {
      const { backend } = setup("ready", [], {
        FAKE_ACTIVE_APP: JSON.stringify(app),
      });
      expect(await backend.activeApp(AbortSignal.timeout(5_000))).toEqual({
        name: "XTerm",
      });
      await backend.close();
    }
  });

  test("activeApp is null when nothing usable is in front", async () => {
    for (const app of [null, "Mousepad", { name: "  " }, { name: 7 }, {}]) {
      const { backend } = setup("ready", [], {
        FAKE_ACTIVE_APP: JSON.stringify(app),
      });
      expect(await backend.activeApp(AbortSignal.timeout(5_000))).toBeNull();
      await backend.close();
    }
  });

  test("activeApp throws when the desk cannot answer", async () => {
    const { backend } = setup();
    await backend.close();
    await expect(backend.activeApp(AbortSignal.timeout(5_000))).rejects.toThrow(
      "stopped",
    );
    const aborted = new AbortController();
    aborted.abort();
    const live = setup();
    await live.backend.connect();
    await expect(live.backend.activeApp(aborted.signal)).rejects.toThrow();
    await live.backend.close();
  });

  test("close stops the helper and refuses later actions", async () => {
    const { backend, act } = setup();
    await backend.connect();
    await backend.close();
    await backend.close();
    const r = await act({ type: "screenshot" });
    expect(r.error).toEqual({
      code: "DESK_OFFLINE",
      message: "the X11 desk is stopped",
    });
    await expect(backend.readClipboard()).rejects.toThrow("stopped");
  });

  test("close while the helper is starting stops it", async () => {
    const { backend } = setup();
    const pending = backend.connect();
    await backend.close();
    await expect(pending).rejects.toThrow("stopped");
  });
});

describe("X11DeskBackend files and shell", () => {
  test("write_file then read_file inside the workspace folder", async () => {
    const { backend, act, folder } = setup();
    const w = await act({
      type: "write_file",
      path: "notes/today.txt",
      content: "héllo",
    });
    expect(w).toMatchObject({ ok: true, text: "6 bytes written" });
    expect(readFileSync(join(folder, "notes/today.txt"), "utf8")).toBe("héllo");
    expect(statSync(join(folder, "notes/today.txt")).mode & 0o777).toBe(0o600);
    const r = await act({
      type: "read_file",
      path: "notes/today.txt",
      maxBytes: 100,
    });
    expect(r).toMatchObject({ ok: true, text: "héllo" });
    const cut = await act({
      type: "read_file",
      path: "notes/today.txt",
      maxBytes: 2,
    });
    expect(cut.text).toBe("h�");
    await backend.close();
  });

  test("file errors map to desk codes", async () => {
    const { backend, act, folder } = setup();
    expect(
      (await act({ type: "read_file", path: "missing.txt", maxBytes: 10 }))
        .error?.code,
    ).toBe("TARGET_NOT_FOUND");
    mkdirSync(join(folder, "dir"));
    expect(
      (await act({ type: "read_file", path: "dir", maxBytes: 10 })).error
        ?.message,
    ).toContain("not a regular file");
    expect(
      (await act({ type: "write_file", path: "dir", content: "x" })).error
        ?.message,
    ).toContain("folder");
    expect(
      (await act({ type: "read_file", path: "../etc/passwd", maxBytes: 10 }))
        .error?.code,
    ).toBe("OUTSIDE_WORKSPACE_FOLDER");
    await backend.close();
  });

  test("a FIFO is refused at once instead of blocking the open", async () => {
    const { backend, act, folder } = setup();
    const fifo = join(folder, "pipe");
    expect(spawnSync("mkfifo", [fifo]).status).toBe(0);
    const started = Date.now();
    const read = await act(
      { type: "read_file", path: "pipe", maxBytes: 10 },
      2_000,
    );
    expect(read.error).toEqual({
      code: "TARGET_NOT_FOUND",
      message: "cannot read the file: not a regular file",
    });
    // No reader: O_WRONLY|O_NONBLOCK fails with ENXIO.
    const write = await act(
      { type: "write_file", path: "pipe", content: "x" },
      2_000,
    );
    expect(write.error).toEqual({
      code: "TARGET_NOT_FOUND",
      message: "cannot write the file: not a regular file",
    });
    // With a reader the open succeeds, and the type check refuses it.
    const reader = openSync(fifo, constants.O_RDONLY | constants.O_NONBLOCK);
    try {
      const held = await act(
        { type: "write_file", path: "pipe", content: "x" },
        2_000,
      );
      expect(held.error?.message).toBe(
        "cannot write the file: not a regular file",
      );
    } finally {
      closeSync(reader);
    }
    expect(Date.now() - started).toBeLessThan(2_000);
    await backend.close();
  });

  test("a symlink inside the folder pointing inside is refused at open (no follow)", async () => {
    const { backend, folder } = setup();
    writeFileSync(join(folder, "real.txt"), "data");
    symlinkSync(join(folder, "real.txt"), join(folder, "link.txt"));
    const ctx = { deskId: "d", signal: new AbortController().signal };
    // The guard would have resolved the link; a path that is still a link
    // at open time means it was swapped in afterwards.
    const r = await backend.act(
      { type: "read_file", path: "link.txt", maxBytes: 10 },
      { ...ctx, paths: { path: join(folder, "link.txt") } },
    );
    expect(r.error?.code).toBe("OUTSIDE_WORKSPACE_FOLDER");
    const w = await backend.act(
      { type: "write_file", path: "link.txt", content: "x" },
      { ...ctx, paths: { path: join(folder, "link.txt") } },
    );
    expect(w.error?.code).toBe("OUTSIDE_WORKSPACE_FOLDER");
    const none = await backend.act(
      { type: "read_file", path: "x", maxBytes: 1 },
      { ...ctx, paths: {} },
    );
    expect(none.error?.code).toBe("OUTSIDE_WORKSPACE_FOLDER");
    const noneW = await backend.act(
      { type: "write_file", path: "x", content: "" },
      { ...ctx, paths: {} },
    );
    expect(noneW.error?.code).toBe("OUTSIDE_WORKSPACE_FOLDER");
    await backend.close();
  });

  test("shell runs in the folder with a filtered environment", async () => {
    const { backend, act, folder } = setup();
    const r = await act({
      type: "shell",
      command:
        'pwd; echo "D=$DISPLAY H=$HOME S=${SECRET_TOKEN:-none}"; echo oops >&2',
      timeoutMs: 5_000,
    });
    expect(r.ok).toBe(true);
    expect(r.text).toStartWith("exit 0\n");
    expect(r.text).toContain(folder);
    expect(r.text).toContain("D=:99 H=/home/desk S=none");
    expect(r.text).toContain("oops");
    const sub = await act({
      type: "shell",
      command: "pwd",
      cwd: "sub",
      timeoutMs: 5_000,
    });
    expect(sub.ok).toBe(false); // sub does not exist: spawn fails
    mkdirSync(join(folder, "sub"));
    const inSub = await act({
      type: "shell",
      command: "pwd",
      cwd: "sub",
      timeoutMs: 5_000,
    });
    expect(inSub.text).toContain(join(folder, "sub"));
    const escape = await act({
      type: "shell",
      command: "pwd",
      cwd: "..",
      timeoutMs: 5_000,
    });
    expect(escape.error?.code).toBe("OUTSIDE_WORKSPACE_FOLDER");
    await backend.close();
  });

  test("shell reports exit codes, truncates output and times out", async () => {
    const { backend, act } = setup();
    const failed = await act({
      type: "shell",
      command: "exit 7",
      timeoutMs: 5_000,
    });
    expect(failed).toMatchObject({ ok: false, text: "exit 7\n" });
    expect(failed.error).toBeUndefined();
    const big = await act({
      type: "shell",
      command: "head -c 200000 /dev/zero | tr '\\0' a",
      timeoutMs: 5_000,
    });
    expect(big.text).toEndWith("[output truncated]");
    expect(big.text!.length).toBeLessThan(70_000);
    const slow = await act(
      { type: "shell", command: "sleep 5", timeoutMs: 200 },
      10_000,
    );
    expect(slow.error).toEqual({
      code: "TIMEOUT",
      message: "the command did not finish in 200ms",
    });
    const killed = await act({
      type: "shell",
      command: "kill -9 $$",
      timeoutMs: 5_000,
    });
    expect(killed.text).toStartWith("signal SIGKILL");
    await backend.close();
  });

  test("an aborted shell command is stopped with its process group", async () => {
    const { backend, folder } = setup();
    const controller = new AbortController();
    const started = Date.now();
    const pending = backend.act(
      {
        type: "shell",
        command: "sleep 10 & sleep 10; wait",
        timeoutMs: 20_000,
      },
      { deskId: "d", signal: controller.signal, paths: { cwd: folder } },
    );
    setTimeout(() => controller.abort(), 100);
    const r = await pending;
    expect(r.error).toEqual({
      code: "TIMEOUT",
      message: "the command was stopped",
    });
    expect(Date.now() - started).toBeLessThan(5_000);
    const pre = await backend.act(
      { type: "shell", command: "true", timeoutMs: 1_000 },
      { deskId: "d", signal: controller.signal, paths: { cwd: folder } },
    );
    expect(pre.error?.code).toBe("TIMEOUT");
    const nocwd = await backend.act(
      { type: "shell", command: "true", timeoutMs: 1_000 },
      { deskId: "d", signal: new AbortController().signal, paths: {} },
    );
    expect(nocwd.error?.code).toBe("OUTSIDE_WORKSPACE_FOLDER");
    await backend.close();
  });
});
