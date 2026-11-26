import { describe, expect, test } from "bun:test";

import {
  deskEnv,
  NoDisplayError,
  PASSED_ENV,
  resolveDisplay,
} from "../display.js";

describe("resolveDisplay", () => {
  test("uses the configured display, then DISPLAY", () => {
    expect(resolveDisplay(" :5 ", { DISPLAY: ":1" })).toBe(":5");
    expect(resolveDisplay(undefined, { DISPLAY: ":1.0" })).toBe(":1.0");
    expect(resolveDisplay("", { DISPLAY: "unix:2" })).toBe("unix:2");
    expect(resolveDisplay(undefined, { DISPLAY: "host.example:10" })).toBe(
      "host.example:10",
    );
  });

  test("refuses with a clear error when there is no display", () => {
    const err = (() => {
      try {
        resolveDisplay(undefined, {});
      } catch (e) {
        return e;
      }
      return undefined;
    })();
    expect(err).toBeInstanceOf(NoDisplayError);
    expect((err as Error).name).toBe("NoDisplayError");
    expect((err as Error).message).toContain("DISPLAY is not set");
    expect((err as Error).message).toContain("Xvfb :99");
  });

  test("names Wayland when that is why", () => {
    expect(() =>
      resolveDisplay(undefined, { WAYLAND_DISPLAY: "wayland-0" }),
    ).toThrow("Wayland is not supported");
  });

  test("refuses a value that is not a display name", () => {
    expect(() => resolveDisplay("$(reboot)", {})).toThrow(
      "is not an X display name",
    );
    expect(() => resolveDisplay(undefined, { DISPLAY: "nonsense" })).toThrow(
      NoDisplayError,
    );
  });
});

describe("deskEnv", () => {
  test("passes only the allow-listed variables plus DISPLAY", () => {
    const env = deskEnv(":3", {
      PATH: "/bin",
      HOME: "/home/desk",
      DBUS_SESSION_BUS_ADDRESS: "unix:path=/run/bus",
      AWS_SECRET_ACCESS_KEY: "nope",
      NPM_TOKEN: "nope",
      DISPLAY: ":9",
    });
    expect(env).toEqual({
      PATH: "/bin",
      HOME: "/home/desk",
      DBUS_SESSION_BUS_ADDRESS: "unix:path=/run/bus",
      DISPLAY: ":3",
    });
    expect(PASSED_ENV).not.toContain("DISPLAY");
  });

  test("falls back to a standard PATH", () => {
    expect(deskEnv(":0", {})).toEqual({
      DISPLAY: ":0",
      PATH: "/usr/local/bin:/usr/bin:/bin",
    });
  });
});
