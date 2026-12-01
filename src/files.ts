/**
 * `read_file`, `write_file` and `shell` for the X11 desk.
 *
 * The SDK desk guard has already confined every path to the workspace
 * folder after resolving symlinks, and hands the result over in
 * `ConfinedPaths`. These functions only use those paths. The last path
 * component is opened with O_NOFOLLOW, so a symlink swapped in after the
 * guard checked the path is refused instead of followed. Files are also
 * opened with O_NONBLOCK, so a FIFO (or other special file) in the folder
 * cannot block the open forever; anything that is not a regular file is
 * refused before it is read or written.
 */
import { spawn } from "node:child_process";
import { constants } from "node:fs";
import { mkdir, open } from "node:fs/promises";
import { dirname } from "node:path";

import type {
  DeskBackendResult,
  DeskErrorCode,
} from "@vibecontrols/plugin-sdk/desk";

export const FILE_LIMITS = {
  /** Output of one `shell` command kept for the result (stdout and stderr together). */
  maxShellOutput: 64 * 1024,
  /** Grace between SIGTERM and SIGKILL for a command that is stopped. */
  killGraceMs: 1_000,
} as const;

const fail = (code: DeskErrorCode, message: string): DeskBackendResult => ({
  ok: false,
  error: { code, message },
});

function errnoOf(err: unknown): string | undefined {
  return typeof err === "object" && err !== null && "code" in err
    ? String((err as { code: unknown }).code)
    : undefined;
}

const notRegular = (verb: string): DeskBackendResult =>
  fail("TARGET_NOT_FOUND", `cannot ${verb}: not a regular file`);

function fileFailure(err: unknown, verb: string): DeskBackendResult {
  switch (errnoOf(err)) {
    case "ENOENT":
      return fail("TARGET_NOT_FOUND", `cannot ${verb}: no such file`);
    case "ELOOP":
      return fail(
        "OUTSIDE_WORKSPACE_FOLDER",
        `cannot ${verb}: the path is a symbolic link`,
      );
    case "EISDIR":
      return fail("TARGET_NOT_FOUND", `cannot ${verb}: the path is a folder`);
    case "ENXIO":
      // O_WRONLY|O_NONBLOCK on a FIFO with no reader.
      return notRegular(verb);
    case "EACCES":
    case "EPERM":
      return fail("TARGET_NOT_FOUND", `cannot ${verb}: permission denied`);
    default:
      return fail(
        "DESK_OFFLINE",
        `cannot ${verb}: ${errnoOf(err) ?? "file error"}`,
      );
  }
}

/** Read up to `maxBytes` of a regular file as UTF-8 text. */
export async function readConfinedFile(
  path: string | undefined,
  maxBytes: number,
): Promise<DeskBackendResult> {
  if (!path)
    return fail("OUTSIDE_WORKSPACE_FOLDER", "no confined path was given");
  let handle;
  try {
    handle = await open(
      path,
      constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK,
    );
  } catch (err) {
    return fileFailure(err, "read the file");
  }
  try {
    const info = await handle.stat();
    if (!info.isFile()) return notRegular("read the file");
    const size = Math.max(0, Math.min(maxBytes, info.size));
    const buffer = Buffer.alloc(size);
    let offset = 0;
    while (offset < size) {
      const { bytesRead } = await handle.read(
        buffer,
        offset,
        size - offset,
        offset,
      );
      if (bytesRead === 0) break;
      offset += bytesRead;
    }
    return {
      ok: true,
      text: new TextDecoder("utf-8").decode(buffer.subarray(0, offset)),
    };
  } catch (err) {
    return fileFailure(err, "read the file");
  } finally {
    await handle.close();
  }
}

/** Create or replace a file (mode 0600), creating missing folders (mode 0700). */
export async function writeConfinedFile(
  path: string | undefined,
  content: string,
): Promise<DeskBackendResult> {
  if (!path)
    return fail("OUTSIDE_WORKSPACE_FOLDER", "no confined path was given");
  let handle;
  try {
    await mkdir(dirname(path), { recursive: true, mode: 0o700 });
    handle = await open(
      path,
      constants.O_WRONLY |
        constants.O_CREAT |
        constants.O_TRUNC |
        constants.O_NOFOLLOW |
        constants.O_NONBLOCK,
      0o600,
    );
  } catch (err) {
    return fileFailure(err, "write the file");
  }
  try {
    if (!(await handle.stat()).isFile()) return notRegular("write the file");
    const data = Buffer.from(content, "utf8");
    await handle.writeFile(data);
    return { ok: true, text: `${data.length} bytes written` };
  } catch (err) {
    return fileFailure(err, "write the file");
  } finally {
    await handle.close();
  }
}

export interface ShellRequest {
  command: string;
  /** Confined working folder. */
  cwd: string | undefined;
  timeoutMs: number;
  env: Record<string, string>;
  signal: AbortSignal;
}

/**
 * Run `command` with /bin/sh in its own process group. The result text is
 * `exit <code>` (or `signal <name>`) on the first line, then the combined
 * output. `ok` is true only for exit code 0. A command that outlives
 * `timeoutMs` is killed with its whole group and returns TIMEOUT.
 */
export function runShell(request: ShellRequest): Promise<DeskBackendResult> {
  if (!request.cwd) {
    return Promise.resolve(
      fail("OUTSIDE_WORKSPACE_FOLDER", "no confined working folder was given"),
    );
  }
  if (request.signal.aborted) {
    return Promise.resolve(
      fail("TIMEOUT", "the action was aborted before it started"),
    );
  }
  return new Promise<DeskBackendResult>((resolve) => {
    const chunks: Buffer[] = [];
    let kept = 0;
    let truncated = false;
    let timedOut = false;
    let settled = false;

    const child = spawn("/bin/sh", ["-c", request.command], {
      cwd: request.cwd,
      env: request.env,
      detached: true,
      stdio: ["ignore", "pipe", "pipe"],
    });

    const killGroup = (sig: NodeJS.Signals) => {
      if (child.pid === undefined) return;
      try {
        process.kill(-child.pid, sig);
      } catch {
        /* the group is already gone */
      }
    };
    const stop = () => {
      killGroup("SIGTERM");
      const hard = setTimeout(
        () => killGroup("SIGKILL"),
        FILE_LIMITS.killGraceMs,
      );
      hard.unref?.();
    };
    const collect = (chunk: Buffer) => {
      if (kept >= FILE_LIMITS.maxShellOutput) {
        truncated = true;
        return;
      }
      const room = FILE_LIMITS.maxShellOutput - kept;
      if (chunk.length > room) truncated = true;
      const part = chunk.subarray(0, room);
      chunks.push(part);
      kept += part.length;
    };
    child.stdout?.on("data", collect);
    child.stderr?.on("data", collect);

    const timer = setTimeout(() => {
      timedOut = true;
      stop();
    }, request.timeoutMs);
    const onAbort = () => stop();
    request.signal.addEventListener("abort", onAbort, { once: true });

    const finish = (result: DeskBackendResult) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      request.signal.removeEventListener("abort", onAbort);
      resolve(result);
    };

    child.on("error", (err) => {
      finish(fail("DESK_OFFLINE", `cannot run the command: ${err.message}`));
    });
    child.on("close", (code, signal) => {
      if (timedOut) {
        finish(
          fail(
            "TIMEOUT",
            `the command did not finish in ${request.timeoutMs}ms`,
          ),
        );
        return;
      }
      if (request.signal.aborted) {
        finish(fail("TIMEOUT", "the command was stopped"));
        return;
      }
      const output = Buffer.concat(chunks).toString("utf8");
      const status =
        code !== null ? `exit ${code}` : `signal ${signal ?? "unknown"}`;
      finish({
        ok: code === 0,
        text: `${status}\n${output}${truncated ? "\n[output truncated]" : ""}`,
      });
    });
  });
}
