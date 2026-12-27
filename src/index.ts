/**
 * @vibecontrols/vibe-plugin-desk-x11
 *
 * The Linux desktop provider for BotManor Stewards desks (BOFF-16563;
 * BotManor spec `10-STEWARDS-TECH-SPEC.md` §7, plan §5.5). It registers an
 * X11 `DeskBackend` under the `desk` provider type. Install it next to
 * `@vibecontrols/vibe-plugin-desk`, which routes actions to it and enforces
 * fencing, idempotency, workspace-folder confinement, timeouts, local
 * consent and the kill switch. The cloud DESKTOP image (BOFF-16557) runs it
 * against Xvfb.
 *
 * At start the plugin opens the X display through its helper. With no
 * display (DISPLAY unset, a Wayland-only session, an X server that refuses
 * the connection, or python3-xlib missing) it refuses to start with a clear
 * error and registers nothing.
 *
 * Configuration (`vibe config --set <key>=<value>`):
 *   desk-x11.display   X display name such as :99 (default: $DISPLAY)
 *   desk-x11.python    Python 3 interpreter for the helper
 *                      (default: /usr/bin/python3, else python3 on PATH)
 */
import { existsSync, readFileSync } from "node:fs";
import { dirname, join as joinPath } from "node:path";
import { fileURLToPath } from "node:url";

import type {
  HostServices,
  PluginStopContext,
  ProfileContext,
  VibePlugin,
  VibePluginFactory,
} from "@vibecontrols/plugin-sdk/contract";
import { createLifecycleHooks } from "@vibecontrols/plugin-sdk/lifecycle";
import { BoundLogger } from "@vibecontrols/plugin-sdk/log";

import { type HelperStarter, X11DeskBackend } from "./backend.js";
import type { HelperEvent } from "./helper.js";
import { resolveDisplay } from "./display.js";
import {
  createPrereqsRoutes,
  detectLinuxInstallCommand,
  formatPythonXlibInstallMessage,
  PYTHON3_XLIB_PREREQ,
  type PythonXlibChecker,
} from "./prereqs.js";

const PLUGIN_NAME = "desk-x11";

/** The desk meta's `desk`/`kill` service (vibe-plugin-desk, BOFF-16567). */
interface DeskKillService {
  kill(source: string): void;
}
const PLUGIN_PACKAGE_NAME = "@vibecontrols/vibe-plugin-desk-x11";
const PLUGIN_VERSION = getPluginVersion();

/** The provider type the `vibe-plugin-desk` meta routes to. */
export const DESK_PROVIDER_TYPE = "desk";

export const DESK_X11_CONFIG = {
  display: "desk-x11.display",
  python: "desk-x11.python",
} as const;

function getPluginVersion(): string {
  try {
    let dir = dirname(fileURLToPath(import.meta.url));
    for (let i = 0; i < 10 && dir && dir !== dirname(dir); i++) {
      const pkgPath = joinPath(dir, "package.json");
      if (existsSync(pkgPath)) {
        try {
          const pkg = JSON.parse(readFileSync(pkgPath, "utf8")) as {
            name?: string;
            version?: string;
          };
          if (
            pkg.name === PLUGIN_PACKAGE_NAME &&
            typeof pkg.version === "string"
          ) {
            return pkg.version;
          }
        } catch {
          /* malformed package.json: keep walking up */
        }
      }
      dir = dirname(dir);
    }
  } catch {
    /* fall through */
  }
  return "0.0.0";
}

/**
 * Drops the install hint that the Python helper appends to its python3-xlib
 * error ("... Install it with ..."), keeping the cause.
 */
export function stripHelperInstallHint(reason: string): string {
  const at = reason.search(/\.?\s*Install it with /);
  return at > 0 ? reason.slice(0, at).trim() : reason;
}

/** The default interpreter: the system one, where python3-xlib and gi are installed. */
export function defaultPython(
  exists: (path: string) => boolean = existsSync,
): string {
  return exists("/usr/bin/python3") ? "/usr/bin/python3" : "python3";
}

export interface DeskX11PluginOptions {
  /** Replaces the helper starter. Tests only. */
  start?: HelperStarter;
  /** Replaces the helper command. Tests only. */
  helperCommand?: readonly string[];
  /** Environment to read DISPLAY and the passed-through variables from. Tests only. */
  env?: NodeJS.ProcessEnv;
  /** Replaces the python3-xlib prerequisite check. Tests only. */
  checkXlib?: PythonXlibChecker;
  /** Replaces Linux package-manager detection for install hints. Tests only. */
  detectInstallCommand?: () => string;
}

export function createDeskX11Plugin(
  options: DeskX11PluginOptions = {},
): VibePluginFactory {
  return (ctx: ProfileContext): VibePlugin => {
    const log = new BoundLogger(ctx.logger, PLUGIN_NAME);
    let backend: X11DeskBackend | null = null;
    let configuredPython: string | undefined;

    const lifecycle = createLifecycleHooks({
      name: PLUGIN_NAME,
      telemetryEventName: "desk-x11.ready",
      onInit: async (host: HostServices) => {
        const read = async (key: string) =>
          (await host.getConfig?.(key))?.trim() || undefined;
        const env = options.env ?? process.env;
        // Read the interpreter first, so the prerequisite check uses the
        // configured one even when the display check below refuses to start.
        const python = (await read(DESK_X11_CONFIG.python)) ?? defaultPython();
        configuredPython = python;
        // Throws NoDisplayError: the plugin refuses to start without a display.
        const display = resolveDisplay(
          await read(DESK_X11_CONFIG.display),
          env,
        );
        // The kill hotkey (and recording Stop button) presses the desk meta's
        // kill switch. Only pressing is offered: releasing it stays with the
        // person (`vibe desk resume`).
        const onEvent = (
          event: Exclude<HelperEvent, { event: "input" | "record" }>,
        ) => {
          if (event.event === "notice") {
            log.warn(event.message);
            return;
          }
          backend?.stopLocalRecording();
          const kill = host.serviceRegistry?.getService?.<DeskKillService>(
            "desk",
            "kill",
          );
          if (!kill) {
            log.error(
              "the kill switch was triggered on this machine but the desk plugin is not loaded; run `vibe desk kill`",
            );
            return;
          }
          const source =
            event.source === "recording-stop"
              ? "x11-recording-stop"
              : "x11-hotkey";
          log.warn(`kill switch pressed on this machine (${event.source})`);
          kill.kill(source);
        };
        const candidate = new X11DeskBackend({
          onEvent,
          display,
          python,
          env,
          ...(options.start ? { start: options.start } : {}),
          ...(options.helperCommand
            ? { helperCommand: options.helperCommand }
            : {}),
        });
        let info;
        try {
          info = await candidate.connect();
        } catch (err) {
          await candidate.close();
          const rawReason = err instanceof Error ? err.message : String(err);
          // The helper's own message already carries a short install hint;
          // keep only its cause so the full hint below is not given twice.
          const reason = rawReason.includes("python3-xlib")
            ? formatPythonXlibInstallMessage(
                (options.detectInstallCommand ?? detectLinuxInstallCommand)(),
                stripHelperInstallHint(rawReason),
              )
            : rawReason;
          log.error(`X11 desk not started: ${reason}`);
          throw new Error(
            `desk-x11 cannot use X display ${display}: ${reason}`,
            {
              cause: err,
            },
          );
        }
        backend = candidate;
        host.serviceRegistry?.registerProvider?.(
          DESK_PROVIDER_TYPE,
          candidate,
          PLUGIN_NAME,
        );
        log.info(
          `X11 desk registered on ${display} (${info.width}x${info.height}, accessibility ${info.atspi ? "on" : `off: ${info.atspiError ?? "unavailable"}`})`,
        );
        if (!info.atspi) {
          log.warn(
            "snapshots and refs are unavailable without AT-SPI; screenshots are returned unmasked with a warning",
          );
        }
      },
      onShutdown: async (context?: PluginStopContext) => {
        const current = backend;
        backend = null;
        await current?.close();
        log.info(`X11 desk stopped (${context?.reason ?? "shutdown"})`);
      },
    });

    return {
      name: PLUGIN_NAME,
      version: PLUGIN_VERSION,
      description:
        "Steward desk provider: a Linux X11 desktop driven through the desk API",
      tags: ["backend", "provider"],
      apiPrefix: "/api/desk-x11",
      prerequisites: [PYTHON3_XLIB_PREREQ],
      capabilities: {
        telemetry: true,
      },
      createRoutes: () =>
        createPrereqsRoutes({
          getPython: () => configuredPython ?? defaultPython(),
          ...(options.checkXlib ? { checkXlib: options.checkXlib } : {}),
          ...(options.detectInstallCommand
            ? { detectInstallCommand: options.detectInstallCommand }
            : {}),
        }),
      onServerStart: lifecycle.onServerStart,
      onServerStop: lifecycle.onServerStop,
    };
  };
}

export const createPlugin: VibePluginFactory = createDeskX11Plugin();

export default createPlugin;

export {
  UNMASKED_WARNING,
  X11_ACTIONS,
  type X11AppInfo,
  type X11IndicatorState,
  type X11RecordingState,
  type X11UserInput,
  type X11ViewerKind,
  type X11ViewingState,
  X11_LIMITS,
  X11_TARGET_KINDS,
  X11DeskBackend,
} from "./backend.js";
export { APP_LIMITS, AppRefusal } from "./apps.js";
export {
  deskEnv,
  NoDisplayError,
  PASSED_ENV,
  resolveDisplay,
} from "./display.js";
export {
  HelperError,
  type HelperEvent,
  type HelperInfo,
  parseHelperEvent,
  X11Helper,
  X11UnavailableError,
} from "./helper.js";
export {
  checkPythonXlib,
  createPrereqsRoutes,
  detectLinuxInstallCommand,
  formatPythonXlibInstallMessage,
  PYTHON3_XLIB_PREREQ,
  type DeskX11PrereqsOptions,
  type DeskX11Prerequisite,
  type PrereqInstallResponse,
  type PrereqMissingItem,
  type PrereqStatusResponse,
  type PythonXlibChecker,
  type PythonXlibCheckResult,
  type SpawnSyncLike,
} from "./prereqs.js";
