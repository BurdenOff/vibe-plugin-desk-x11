/**
 * Which X display the desk uses, and the environment its helper and shell
 * commands run with.
 *
 * The plugin refuses to start without an X display: a desk that cannot see
 * or touch a screen is worse than no desk, because a Steward would keep
 * trying. Wayland sessions are not supported (plan §5.5) and get their own
 * message.
 */

/** Variables passed through to the helper and to `shell` commands. Nothing else is. */
export const PASSED_ENV = [
  "PATH",
  "HOME",
  "USER",
  "LOGNAME",
  "SHELL",
  "LANG",
  "LANGUAGE",
  "LC_ALL",
  "LC_CTYPE",
  "TZ",
  "TERM",
  "TMPDIR",
  "XAUTHORITY",
  "XDG_RUNTIME_DIR",
  "DBUS_SESSION_BUS_ADDRESS",
  "AT_SPI_BUS_ADDRESS",
] as const;

/** An X display name: `:99`, `:0.0`, `host:1`, `unix:2`. */
const DISPLAY_NAME = /^[A-Za-z0-9._/-]*:\d+(\.\d+)?$/;

export class NoDisplayError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "NoDisplayError";
  }
}

const HOW_TO =
  "Start an X server (for example `Xvfb :99 -screen 0 1280x800x24`) and set DISPLAY=:99, or set desk-x11.display.";

/**
 * The display to use: the configured one, else `DISPLAY`. Throws
 * NoDisplayError with a message a person can act on when there is none.
 */
export function resolveDisplay(
  configured: string | undefined,
  env: NodeJS.ProcessEnv = process.env,
): string {
  const value = configured?.trim() || env.DISPLAY?.trim();
  if (!value) {
    if (env.WAYLAND_DISPLAY) {
      throw new NoDisplayError(
        `desk-x11 needs an X display, and this is a Wayland session without XWayland (DISPLAY is not set). Wayland is not supported. ${HOW_TO}`,
      );
    }
    throw new NoDisplayError(
      `desk-x11 needs an X display: DISPLAY is not set. ${HOW_TO}`,
    );
  }
  if (!DISPLAY_NAME.test(value)) {
    throw new NoDisplayError(
      `desk-x11: ${JSON.stringify(value.slice(0, 64))} is not an X display name such as :99`,
    );
  }
  return value;
}

/** The allow-listed environment plus DISPLAY. Agent secrets never reach a desk process. */
export function deskEnv(
  display: string,
  env: NodeJS.ProcessEnv = process.env,
): Record<string, string> {
  const out: Record<string, string> = {};
  for (const key of PASSED_ENV) {
    const value = env[key];
    if (value !== undefined) out[key] = value;
  }
  out["DISPLAY"] = display;
  if (!out["PATH"]) out["PATH"] = "/usr/local/bin:/usr/bin:/bin";
  return out;
}
