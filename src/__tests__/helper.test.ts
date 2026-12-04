import { describe, expect, test } from "bun:test";
import { existsSync } from "node:fs";
import { join } from "node:path";

import {
  HelperError,
  helperScriptPath,
  X11Helper,
  X11UnavailableError,
} from "../helper.js";
import { FAKE_HELPER } from "./helpers.js";

const start = (
  mode: string,
  over: { startTimeoutMs?: number; abortGraceMs?: number } = {},
) =>
  X11Helper.start({
    command: FAKE_HELPER,
    env: { PATH: process.env.PATH ?? "", FAKE_MODE: mode },
    ...over,
  });

describe("X11Helper", () => {
  test("starts, reports the screen and answers requests in order", async () => {
    const helper = await start("ready");
    expect(helper.info).toEqual({ width: 1280, height: 800, atspi: true });
    expect(helper.alive).toBe(true);
    const [a, b] = await Promise.all([
      helper.request("click", { x: 1 }),
      helper.request("type", { text: "hi" }),
    ]);
    expect(a["echo"]).toMatchObject({ op: "click", x: 1 });
    expect(b["echo"]).toMatchObject({ op: "type", text: "hi" });
    expect(a["ok"]).toBeUndefined();
    expect(a["id"]).toBeUndefined();
    helper.kill();
    expect(helper.alive).toBe(false);
  });

  test("reports AT-SPI being unavailable", async () => {
    const helper = await start("no-atspi");
    expect(helper.info).toEqual({
      width: 1280,
      height: 800,
      atspi: false,
      atspiError: "AT-SPI bindings are not installed",
    });
    helper.kill();
  });

  test("maps refusals to HelperError codes", async () => {
    const helper = await start("ready");
    const notFound = await helper.request("fail").catch((e: unknown) => e);
    expect(notFound).toBeInstanceOf(HelperError);
    expect((notFound as HelperError).code).toBe("TARGET_NOT_FOUND");
    expect((notFound as HelperError).message).toBe("ref e9 is unknown");
    const denied = (await helper
      .request("deny")
      .catch((e: unknown) => e)) as HelperError;
    expect(denied.code).toBe("LOCAL_CONSENT_OFF");
    expect(denied.message).toBe("app 'XTerm' is not on the allow list");
    const weird = (await helper
      .request("weird")
      .catch((e: unknown) => e)) as HelperError;
    expect(weird.code).toBe("DESK_OFFLINE");
    expect(weird.message).toContain("refused");
    helper.kill();
  });

  test("ignores lines that are not replies to a pending request", async () => {
    const helper = await start("ready");
    expect(await helper.request("noise")).toEqual({ noisy: true });
    helper.kill();
  });

  test("a fatal start line refuses with its reason", async () => {
    const err = await start("fatal").catch((e: unknown) => e);
    expect(err).toBeInstanceOf(X11UnavailableError);
    expect((err as Error).message).toBe("no X display: DISPLAY is not set");
  });

  test("a helper that exits at start reports its last stderr line", async () => {
    const err = (await start("exit").catch((e: unknown) => e)) as Error;
    expect(err).toBeInstanceOf(X11UnavailableError);
    expect(err.message).toContain("code 3");
    expect(err.message).toContain("Traceback: boom");
  });

  test("a helper that never gets ready times out", async () => {
    const err = (await start("silent", { startTimeoutMs: 300 }).catch(
      (e: unknown) => e,
    )) as Error;
    expect(err.message).toContain("did not start within 300ms");
  });

  test("a first line that is not ready is refused", async () => {
    const err = (await start("not-ready").catch((e: unknown) => e)) as Error;
    expect(err.message).toContain("no ready line");
  });

  test("a missing interpreter is reported", async () => {
    const err = (await X11Helper.start({
      command: ["/nonexistent/python3", "x.py"],
      env: {},
    }).catch((e: unknown) => e)) as Error;
    expect(err).toBeInstanceOf(X11UnavailableError);
    expect(err.message).toContain("/nonexistent/python3");
    const empty = (await X11Helper.start({ command: [], env: {} }).catch(
      (e: unknown) => e,
    )) as Error;
    expect(empty.message).toBe("no helper command");
  });

  test("info stays readable after the helper stops", async () => {
    const helper = await start("ready");
    helper.kill();
    expect(helper.info.width).toBe(1280);
  });

  test("a helper that dies fails pending requests and later ones", async () => {
    const helper = await start("ready");
    const pending = helper.request("hang");
    const died = await helper.request("die").catch((e: unknown) => e);
    expect((died as HelperError).code).toBe("DESK_OFFLINE");
    expect(((await pending.catch((e: unknown) => e)) as HelperError).code).toBe(
      "DESK_OFFLINE",
    );
    expect(helper.alive).toBe(false);
    const later = (await helper
      .request("click")
      .catch((e: unknown) => e)) as HelperError;
    expect(later.message).toContain("not running");
  });

  test("an aborted request fails at once and a stuck helper is killed", async () => {
    const helper = await start("ready", { abortGraceMs: 100 });
    const controller = new AbortController();
    const hung = helper.request("hang", {}, controller.signal);
    controller.abort();
    const err = (await hung.catch((e: unknown) => e)) as HelperError;
    expect(err.message).toBe("the action was aborted");
    await Bun.sleep(400);
    expect(helper.alive).toBe(false);
  });

  test("an abort after the answer changes nothing", async () => {
    const helper = await start("ready", { abortGraceMs: 50 });
    const controller = new AbortController();
    await helper.request("click", {}, controller.signal);
    controller.abort();
    await Bun.sleep(150);
    expect(helper.alive).toBe(true);
    helper.kill();
  });

  test("a request with an already aborted signal is refused", async () => {
    const helper = await start("ready");
    const controller = new AbortController();
    controller.abort();
    const err = (await helper
      .request("click", {}, controller.signal)
      .catch((e: unknown) => e)) as HelperError;
    expect(err.message).toBe("the action was aborted");
    helper.kill();
  });

  test("finds the packaged helper script", () => {
    const path = helperScriptPath();
    expect(path.endsWith(join("helper", "desk_x11_helper.py"))).toBe(true);
    expect(existsSync(path)).toBe(true);
    expect(helperScriptPath("/nowhere/dist")).toBe(
      "/nowhere/helper/desk_x11_helper.py",
    );
  });
});
