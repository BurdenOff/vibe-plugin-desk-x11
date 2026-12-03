import { mkdtempSync, realpathSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import type {
  HostServices,
  ProfileContext,
  VibePlugin,
} from "@vibecontrols/plugin-sdk/contract";

import type { HelperStarter } from "../backend.js";
import { X11Helper } from "../helper.js";

/** The fake helper script, run with the Bun that runs the tests. */
export const FAKE_HELPER = [
  process.execPath,
  join(import.meta.dir, "fixtures", "fake-helper.ts"),
] as const;

/** A starter that runs the fake helper in `mode`, whatever command the backend chose. */
export function fakeStarter(
  mode = "ready",
  calls: string[][] = [],
  extraEnv: Record<string, string> = {},
): HelperStarter {
  return (options) => {
    calls.push([...options.command]);
    return X11Helper.start({
      ...options,
      command: FAKE_HELPER,
      env: { ...options.env, ...extraEnv, FAKE_MODE: mode },
    });
  };
}

export function tempDir(prefix = "desk-x11-"): string {
  // realpath: the guard compares real paths.
  return realpathSync(mkdtempSync(join(tmpdir(), prefix)));
}

export const quietLogger = { info() {}, warn() {}, error() {}, debug() {} };

/** A profile with a quiet logger and a fresh data folder. */
export function profile(): ProfileContext {
  return {
    name: "default",
    dataDir: tempDir("desk-x11-profile-"),
    logger: quietLogger,
  };
}

/** An in-memory stand-in for the agent's provider registry and config. */
export function fakeHost(config: Record<string, string> = {}) {
  const providers: Array<{ type: string; name: string; provider: unknown }> =
    [];
  const host: HostServices = {
    serviceRegistry: {
      registerProvider: (type, provider, name) =>
        void providers.push({ type, name, provider }),
    },
    getConfig: async (key) => config[key],
  };
  return { host, providers };
}

/** What `onServerStart` threw, or undefined when it started. */
export async function startError(
  plugin: VibePlugin,
  host: HostServices,
): Promise<unknown> {
  try {
    await plugin.onServerStart?.({}, host);
  } catch (err) {
    return err;
  }
  return undefined;
}
