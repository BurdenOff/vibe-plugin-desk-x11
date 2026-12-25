/**
 * Prerequisite protocol implementation for `@vibecontrols/vibe-plugin-desk-x11` (BOFF-33917).
 *
 * Exposes the standard VibeControls plugin prerequisite routes under
 * `<apiPrefix>/prereqs/{status,install,uninstall}` so the agent's prereq
 * runner reports `python3-xlib` as unsatisfied (rather than `noProtocol/satisfied`)
 * when the system Python cannot import `Xlib`, and surfaces an actionable,
 * distro-appropriate install command.
 */
import { spawnSync } from "node:child_process";
import { existsSync } from "node:fs";
import { Elysia } from "elysia";

import type { Prerequisite } from "@vibecontrols/plugin-sdk/contract";

export interface DeskX11Prerequisite extends Prerequisite {
  description?: string;
}

export interface PrereqMissingItem extends DeskX11Prerequisite {
  detected?: string;
}

export type SpawnSyncLike = (
  command: string,
  args: readonly string[],
  options: { encoding: "utf8"; timeout: number },
) => {
  status: number | null;
  stderr: string;
  error?: Error;
};

export interface PrereqStatusResponse {
  satisfied: boolean;
  missing: PrereqMissingItem[];
}

export interface PrereqInstallResponse {
  ok: boolean;
  installed: string[];
  pendingSudo: Array<{ name: string; command: string; reason: string }>;
  errors: Array<{ name: string; message: string }>;
}

export type PythonXlibCheckResult =
  { ok: true; python: string } | { ok: false; python: string; reason: string };

export type PythonXlibChecker = (python: string) => PythonXlibCheckResult;

const PYTHON_XLIB_PROBE = "import Xlib; from Xlib.ext import xtest";
const PROBE_TIMEOUT_MS = 5_000;

export const PYTHON3_XLIB_PREREQ: DeskX11Prerequisite = {
  name: "python3-xlib",
  kind: "manual",
  requiresSudo: true,
  description:
    "Python Xlib bindings required for Linux X11 desktop automation (e.g. `sudo apt install python3-xlib`, `sudo dnf install python3-xlib`, or `sudo pacman -S python-xlib`)",
};

const PACKAGE_MANAGER_COMMANDS: ReadonlyArray<{
  bin: string;
  command: string;
}> = [
  { bin: "apt-get", command: "sudo apt install -y python3-xlib" },
  { bin: "dnf", command: "sudo dnf install -y python3-xlib" },
  { bin: "pacman", command: "sudo pacman -S --noconfirm python-xlib" },
  { bin: "zypper", command: "sudo zypper install -y python3-python-xlib" },
  { bin: "apk", command: "sudo apk add py3-xlib" },
];

const DEFAULT_INSTALL_COMMAND = "sudo apt install -y python3-xlib";

function defaultWhich(bin: string): string | null {
  if (typeof Bun !== "undefined" && typeof Bun.which === "function") {
    return Bun.which(bin, { PATH: process.env["PATH"] });
  }
  const probe = spawnSync("which", [bin], {
    encoding: "utf8",
    timeout: 2_000,
  });
  return probe.status === 0 ? probe.stdout.trim() || bin : null;
}

/**
 * Pick the most relevant Linux package-manager install command for
 * `python3-xlib` based on tools present on PATH.
 */
export function detectLinuxInstallCommand(
  which: (bin: string) => string | null = defaultWhich,
): string {
  for (const entry of PACKAGE_MANAGER_COMMANDS) {
    try {
      if (which(entry.bin)) return entry.command;
    } catch {
      /* try next package manager */
    }
  }
  return DEFAULT_INSTALL_COMMAND;
}

/**
 * Build a clear, actionable installation message for missing `python3-xlib`
 * including distro equivalents.
 */
export function formatPythonXlibInstallMessage(
  primaryCommand: string = DEFAULT_INSTALL_COMMAND,
  reason?: string,
): string {
  const prefix = reason ? `${reason}. ` : "";
  return (
    `${prefix}Install python3-xlib with \`${primaryCommand}\` ` +
    "(Debian/Ubuntu: `sudo apt install python3-xlib`; " +
    "Fedora/RHEL: `sudo dnf install python3-xlib`; " +
    "Arch: `sudo pacman -S python-xlib`; " +
    "openSUSE: `sudo zypper install python3-python-xlib`), " +
    "then restart the VibeControls agent."
  );
}

/**
 * Probe whether `python` can import `Xlib` and `Xlib.ext.xtest` under the same
 * `-I` (isolated) flag used by `desk_x11_helper.py`.
 */
export function checkPythonXlib(
  python: string,
  run: SpawnSyncLike = (command, args, opts) => {
    const res = spawnSync(command, args, opts);
    return {
      status: res.status,
      stderr: typeof res.stderr === "string" ? res.stderr : "",
      ...(res.error ? { error: res.error } : {}),
    };
  },
): PythonXlibCheckResult {
  const res = run(python, ["-I", "-c", PYTHON_XLIB_PROBE], {
    encoding: "utf8",
    timeout: PROBE_TIMEOUT_MS,
  });
  if (res.error) {
    return {
      ok: false,
      python,
      reason: `Cannot run Python interpreter '${python}': ${res.error.message}`,
    };
  }
  if (res.status === 0) {
    return { ok: true, python };
  }
  const stderr = res.stderr.trim();
  const lastLine = stderr
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean)
    .pop();
  const detail = lastLine || `exit code ${res.status ?? "unknown"}`;
  return {
    ok: false,
    python,
    reason: `python3-xlib is not available in ${python} (${detail})`,
  };
}

export interface DeskX11PrereqsOptions {
  /** Resolves which Python 3 interpreter to probe. */
  getPython?: () => string;
  /** Replaces the python3-xlib probe (tests). */
  checkXlib?: PythonXlibChecker;
  /** Replaces package-manager detection (tests). */
  detectInstallCommand?: () => string;
}

function defaultPythonPath(): string {
  return existsSync("/usr/bin/python3") ? "/usr/bin/python3" : "python3";
}

/**
 * Mount `/prereqs/{status,install,uninstall}` for `@vibecontrols/vibe-plugin-desk-x11`.
 */
export function createPrereqsRoutes(options: DeskX11PrereqsOptions = {}) {
  const getPython = options.getPython ?? defaultPythonPath;
  const checkXlib = options.checkXlib ?? checkPythonXlib;
  const detectInstallCommand =
    options.detectInstallCommand ?? detectLinuxInstallCommand;

  return new Elysia({ prefix: "/prereqs" })
    .get("/status", (): PrereqStatusResponse => {
      const check = checkXlib(getPython());
      if (check.ok) {
        return { satisfied: true, missing: [] };
      }
      const command = detectInstallCommand();
      return {
        satisfied: false,
        missing: [
          {
            ...PYTHON3_XLIB_PREREQ,
            description: formatPythonXlibInstallMessage(command),
            detected: check.reason,
          },
        ],
      };
    })
    .post("/install", (): PrereqInstallResponse => {
      const check = checkXlib(getPython());
      if (check.ok) {
        return { ok: true, installed: [], pendingSudo: [], errors: [] };
      }
      const command = detectInstallCommand();
      const message = formatPythonXlibInstallMessage(command, check.reason);
      return {
        ok: false,
        installed: [],
        pendingSudo: [
          {
            name: PYTHON3_XLIB_PREREQ.name,
            command,
            reason: message,
          },
        ],
        errors: [
          {
            name: PYTHON3_XLIB_PREREQ.name,
            message,
          },
        ],
      };
    })
    .post("/uninstall", () => ({ ok: true }));
}
