/**
 * `open_app` for the X11 desk (desk contract v3 section 5, P2-05x).
 *
 * The contract allows only an application **registered on the machine**,
 * never a path or a command line. On Linux that is a desktop entry: a
 * `.desktop` file in the XDG application folders (freedesktop.org Desktop
 * Entry Specification 1.5). The app is named by its desktop file id
 * (`org.gnome.TextEditor`, `.desktop` optional), by its `StartupWMClass`, or
 * by the last part of a reverse-DNS id (`TextEditor`), case-insensitively.
 *
 * The entry's `Exec` line is split into an argument vector by the
 * specification's quoting rules and started without a shell. Arguments go
 * only where the entry takes files or URLs (`%f`, `%F`, `%u`, `%U`), and an
 * argument may not start with `-`, so a caller cannot add options such as a
 * browser's remote-debugging port. Entries that are hidden, not shown in
 * menus, run in a terminal, or whose `TryExec` program is missing are not
 * registered apps for this purpose.
 */
import { spawn } from "node:child_process";
import { constants, realpathSync } from "node:fs";
import { access, open, readdir, stat } from "node:fs/promises";
import {
  basename,
  delimiter,
  isAbsolute,
  join,
  relative,
  sep,
} from "node:path";

export const APP_LIMITS = {
  /** Arguments of one `open_app` (contract v3 section 13). */
  maxArgs: 16,
  maxArgLength: 1_024,
  /** Longest app name accepted (the desk meta accepts 256). */
  maxAppLength: 256,
  /** Desktop entries read while looking for an app. */
  maxEntries: 5_000,
  /** Largest desktop entry read. */
  maxEntryBytes: 64 * 1024,
  /** Sub-folders below an applications folder (desktop ids with `-`). */
  maxDepth: 2,
} as const;

/** A registered app name: a desktop file id or a WM_CLASS, nothing that looks like a path. */
const APP_NAME = /^[A-Za-z0-9][A-Za-z0-9._+-]*$/;

/** Programs that would run whatever an argument says: never given arguments. */
const INTERPRETERS =
  /^(sh|bash|dash|zsh|ksh|mksh|fish|csh|tcsh|env|sudo|pkexec|su|doas|xargs|nice|ionice|nohup|setsid|timeout|stdbuf|chrt|taskset|systemd-run|dbus-launch|dbus-run-session|firejail|bwrap|flatpak-spawn|python[0-9.]*|perl[0-9.]*|ruby[0-9.]*|node|nodejs|bun|deno|php[0-9.]*|lua[0-9.]*|tclsh|wish|osascript|xterm|x-terminal-emulator|gnome-terminal|konsole|xfce4-terminal|lxterminal|mate-terminal|tilix|kitty|alacritty|wezterm|terminator|urxvt|st)$/;

/** Characters the specification requires to be quoted in `Exec`. */
const RESERVED = new Set([
  "\t",
  "\n",
  "'",
  "`",
  ">",
  "<",
  "~",
  "|",
  "&",
  ";",
  "$",
  "*",
  "?",
  "#",
  "(",
  ")",
]);

export class AppRefusal extends Error {
  constructor(
    readonly code: "TARGET_NOT_FOUND" | "LOCAL_CONSENT_OFF",
    message: string,
    readonly detail?: Record<string, unknown>,
  ) {
    super(message);
    this.name = "AppRefusal";
  }
}

export interface DesktopEntry {
  /** Desktop file id, e.g. "org.gnome.TextEditor" (without `.desktop`). */
  id: string;
  path: string;
  name: string;
  /** `Exec` split into tokens, field codes still in place. */
  exec: string[];
  startupWMClass?: string;
  /** Working folder (`Path`), when the entry sets one. */
  cwd?: string;
}

/** The XDG application folders, most important first. */
export function applicationDirs(
  env: Record<string, string | undefined>,
): string[] {
  const home = env["HOME"];
  const dataHome =
    env["XDG_DATA_HOME"] || (home ? join(home, ".local", "share") : undefined);
  const dataDirs = (env["XDG_DATA_DIRS"] || "/usr/local/share:/usr/share")
    .split(":")
    .filter((d) => d !== "" && isAbsolute(d));
  const roots = [
    ...(dataHome && isAbsolute(dataHome) ? [dataHome] : []),
    ...dataDirs,
    ...(home
      ? [join(home, ".local", "share", "flatpak", "exports", "share")]
      : []),
    "/var/lib/flatpak/exports/share",
    "/var/lib/snapd/desktop",
  ];
  return [...new Set(roots.map((r) => join(r, "applications")))];
}

/** Undo the Desktop Entry string escapes (`\s`, `\n`, `\t`, `\r`, `\\`). */
export function unescapeValue(value: string): string {
  return value.replace(/\\([sntr\\])/g, (_m, c: string) =>
    c === "s"
      ? " "
      : c === "n"
        ? "\n"
        : c === "t"
          ? "\t"
          : c === "r"
            ? "\r"
            : "\\",
  );
}

/** The unlocalised keys of the `[Desktop Entry]` group. */
export function parseDesktopEntry(text: string): Map<string, string> {
  const keys = new Map<string, string>();
  let inMain = false;
  for (const raw of text.split(/\r?\n/)) {
    const line = raw.trim();
    if (line === "" || line.startsWith("#")) continue;
    if (line.startsWith("[")) {
      inMain = line === "[Desktop Entry]";
      continue;
    }
    if (!inMain) continue;
    const eq = line.indexOf("=");
    if (eq <= 0) continue;
    const key = line.slice(0, eq).trim();
    if (key.includes("[")) continue; // a localised value
    if (!keys.has(key)) keys.set(key, line.slice(eq + 1).trim());
  }
  return keys;
}

/**
 * Split an `Exec` value into tokens (Desktop Entry Specification, "The Exec
 * key"). Returns null when the value breaks the quoting rules, uses a
 * reserved character unquoted, or puts a field code inside quotes.
 */
export function tokenizeExec(exec: string): string[] | null {
  const tokens: string[] = [];
  let current = "";
  let inToken = false;
  let quoted = false;
  for (let i = 0; i < exec.length; i++) {
    const c = exec[i]!;
    if (quoted) {
      if (c === "\\") {
        const next = exec[i + 1];
        if (next === '"' || next === "`" || next === "$" || next === "\\") {
          current += next;
          i++;
          continue;
        }
        return null;
      }
      if (c === '"') {
        quoted = false;
        continue;
      }
      if (c === "%") return null; // field codes are not allowed inside quotes
      current += c;
      continue;
    }
    if (c === " ") {
      if (inToken) tokens.push(current);
      current = "";
      inToken = false;
      continue;
    }
    if (c === '"') {
      quoted = true;
      inToken = true;
      continue;
    }
    if (RESERVED.has(c) || c === "\\") return null;
    current += c;
    inToken = true;
  }
  if (quoted) return null;
  if (inToken) tokens.push(current);
  return tokens.length > 0 ? tokens : null;
}

async function isExecutable(program: string, path: string): Promise<boolean> {
  const candidates = isAbsolute(program)
    ? [program]
    : program.includes("/")
      ? []
      : path
          .split(delimiter)
          .filter((d) => isAbsolute(d))
          .map((d) => join(d, program));
  for (const candidate of candidates) {
    try {
      await access(candidate, constants.X_OK);
      return true;
    } catch {
      /* try the next folder */
    }
  }
  return false;
}

async function readEntry(path: string): Promise<string | null> {
  let handle;
  try {
    // O_NONBLOCK: a FIFO named *.desktop cannot block the read.
    handle = await open(path, constants.O_RDONLY | constants.O_NONBLOCK);
    const info = await handle.stat();
    if (!info.isFile() || info.size > APP_LIMITS.maxEntryBytes) return null;
    const buffer = Buffer.alloc(info.size);
    const { bytesRead } = await handle.read(buffer, 0, info.size, 0);
    return buffer.subarray(0, bytesRead).toString("utf8");
  } catch {
    return null;
  } finally {
    await handle?.close();
  }
}

/** A parsed entry, or null when it is not an app this desk may open. */
export async function toEntry(
  id: string,
  path: string,
  text: string,
  envPath: string,
): Promise<DesktopEntry | null> {
  const keys = parseDesktopEntry(text);
  if (keys.get("Type") !== "Application") return null;
  if (keys.get("Hidden") === "true" || keys.get("NoDisplay") === "true")
    return null;
  if (keys.get("Terminal") === "true") return null;
  const execValue = keys.get("Exec");
  if (!execValue) return null;
  const exec = tokenizeExec(unescapeValue(execValue));
  if (exec === null) return null;
  const tryExec = keys.get("TryExec");
  if (tryExec && !(await isExecutable(unescapeValue(tryExec), envPath)))
    return null;
  const entry: DesktopEntry = {
    id,
    path,
    name: unescapeValue(keys.get("Name") ?? id),
    exec,
  };
  const wmClass = keys.get("StartupWMClass");
  if (wmClass) entry.startupWMClass = unescapeValue(wmClass);
  const cwd = keys.get("Path");
  if (cwd && isAbsolute(unescapeValue(cwd))) entry.cwd = unescapeValue(cwd);
  return entry;
}

/** Every desktop file id under the folders, first folder wins (XDG precedence). */
async function listEntries(
  dirs: readonly string[],
): Promise<Map<string, string>> {
  const found = new Map<string, string>();
  let count = 0;
  const walk = async (
    dir: string,
    prefix: string,
    depth: number,
  ): Promise<void> => {
    let names;
    try {
      names = await readdir(dir, { withFileTypes: true });
    } catch {
      return;
    }
    names.sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0));
    for (const entry of names) {
      if (count >= APP_LIMITS.maxEntries) return;
      const path = join(dir, entry.name);
      let isDir = entry.isDirectory();
      let isFile = entry.isFile();
      if (entry.isSymbolicLink()) {
        // Flatpak and Snap export their entries as symlinks into the app.
        try {
          const target = await stat(path);
          isDir = target.isDirectory();
          isFile = target.isFile();
        } catch {
          continue; // a dangling link
        }
      }
      if (isDir && depth < APP_LIMITS.maxDepth) {
        await walk(path, `${prefix}${entry.name}-`, depth + 1);
      } else if (isFile && entry.name.endsWith(".desktop")) {
        count++;
        const id = `${prefix}${entry.name.slice(0, -".desktop".length)}`;
        if (!found.has(id)) found.set(id, path);
      }
    }
  };
  for (const dir of dirs) await walk(dir, "", 0);
  return found;
}

/** Names an entry answers to, lower-cased: id, StartupWMClass, last part of the id. */
export function entryNames(entry: DesktopEntry): string[] {
  const names = [entry.id, entry.id.split(".").pop() ?? entry.id];
  if (entry.startupWMClass) names.push(entry.startupWMClass);
  return [...new Set(names.map((n) => n.toLowerCase()))];
}

/**
 * The registered app called `app`. Refuses names that are not app names,
 * apps that are not registered, and names that more than one app answers to.
 */
export async function findApp(
  app: string,
  dirs: readonly string[],
  envPath: string,
): Promise<DesktopEntry> {
  const wanted = app.replace(/\.desktop$/i, "");
  if (
    wanted.length === 0 ||
    wanted.length > APP_LIMITS.maxAppLength ||
    !APP_NAME.test(wanted)
  ) {
    throw new AppRefusal(
      "TARGET_NOT_FOUND",
      "open_app takes a registered app name (a desktop file id or WM_CLASS), never a path or a command line",
      { matches: 0 },
    );
  }
  const ids = await listEntries(dirs);
  const exact = ids.get(wanted);
  if (exact) {
    const text = await readEntry(exact);
    const entry =
      text === null ? null : await toEntry(wanted, exact, text, envPath);
    if (entry) return entry;
  }
  const lower = wanted.toLowerCase();
  const matches: DesktopEntry[] = [];
  for (const [id, path] of ids) {
    const text = await readEntry(path);
    if (text === null) continue;
    const entry = await toEntry(id, path, text, envPath);
    if (entry && entryNames(entry).includes(lower)) matches.push(entry);
  }
  if (matches.length === 1) return matches[0]!;
  if (matches.length === 0) {
    throw new AppRefusal(
      "TARGET_NOT_FOUND",
      `no registered app called ${JSON.stringify(app)}`,
      {
        matches: 0,
      },
    );
  }
  throw new AppRefusal(
    "TARGET_NOT_FOUND",
    `${matches.length} registered apps answer to ${JSON.stringify(app)}: ${matches
      .slice(0, 5)
      .map((m) => m.id)
      .join(", ")}; name one by its desktop file id`,
    { matches: matches.length },
  );
}

/**
 * The program an `Exec` line really starts: past a leading `env` and its
 * `NAME=value` settings (Snap entries start with `env BAMF_DESKTOP_FILE_HINT=…`).
 * An `env` option such as `-u` is returned as is, so it counts as `env`.
 */
export function launchedProgram(exec: readonly string[]): string {
  let i = 0;
  if (basename(exec[0] ?? "") === "env") {
    i = 1;
    while (i < exec.length && /^[A-Za-z_][A-Za-z0-9_]*=/.test(exec[i]!)) i++;
    // No program after the settings, an env option, or a field code there.
    if (i >= exec.length || /^[-%]/.test(exec[i]!)) return "env";
  }
  return basename(exec[i] ?? "");
}

/** Whether `path` is `dir` or inside it. */
function inside(path: string, dir: string): boolean {
  const rel = relative(dir, path);
  return (
    rel === "" ||
    (rel !== ".." && !rel.startsWith(`..${sep}`) && !isAbsolute(rel))
  );
}

/**
 * The folders the person (or any app running as them) can write: the home
 * folder and `XDG_DATA_HOME`, wherever it points. Real paths, so a symlink
 * cannot hide one.
 */
function userRoots(env: Record<string, string | undefined>): string[] {
  const roots: string[] = [];
  for (const dir of [env["HOME"], env["XDG_DATA_HOME"]]) {
    if (!dir || !isAbsolute(dir)) continue;
    roots.push(dir);
    try {
      roots.push(realpathSync(dir));
    } catch {
      // Not there: the path itself is enough.
    }
  }
  return roots;
}

const inUserRoot = (path: string, roots: readonly string[]) =>
  roots.some((root) => inside(path, root));

/**
 * The application folders an app scope may start entries from: none inside
 * the person's home folder or `XDG_DATA_HOME`. A Steward approved for an app
 * that can save files could otherwise write
 * `~/.local/share/applications/<app>.desktop` with any `Exec` line and
 * start it with `open_app` (BOFF-18156 post-fix scan). Entries installed for
 * the system, Flatpak and Snap stay.
 */
export function scopedApplicationDirs(
  dirs: readonly string[],
  env: Record<string, string | undefined>,
): string[] {
  const roots = userRoots(env);
  return dirs.filter((dir) => !inUserRoot(dir, roots));
}

/**
 * Under an app scope: the real path of the program `entry` starts, or why
 * a Steward may not start it. An entry that starts a shell, an interpreter,
 * a terminal or a launcher wrapper runs commands, which needs the person's
 * separate shell approval; so does a desktop entry file or a program in a
 * folder the person's apps can write. The program is resolved the way the
 * launch would find it (`PATH`, symlinks), and the launch then uses this
 * path, so nothing is searched again.
 */
export function scopedLaunch(
  entry: DesktopEntry,
  env: Record<string, string | undefined>,
): { ok: true; program: string } | { ok: false; message: string } {
  const refuse = (why: string) => ({
    ok: false as const,
    message: `${entry.id} ${why}; a Steward with an app allow list may not start it`,
  });
  const roots = userRoots(env);
  let entryFile: string;
  try {
    entryFile = realpathSync(entry.path);
  } catch {
    return refuse("has no readable desktop entry");
  }
  if (inUserRoot(entryFile, roots)) {
    return refuse("is a desktop entry in the home folder");
  }
  const token = entry.exec[0] ?? "";
  if (token === "" || token.startsWith("%")) {
    return refuse("does not name its program first");
  }
  const program = launchedProgram(entry.exec);
  if (INTERPRETERS.test(program)) {
    return refuse(`starts ${program}, which runs commands`);
  }
  const found = isAbsolute(token)
    ? token
    : token.includes("/")
      ? null
      : Bun.which(token, { PATH: env["PATH"] ?? "" });
  if (!found) return refuse("names a program that is not on the PATH");
  let real: string;
  try {
    real = realpathSync(found);
  } catch {
    return refuse("names a program that is not there");
  }
  if (inUserRoot(real, roots) || inUserRoot(found, roots)) {
    return refuse("starts a program in the home folder");
  }
  if (INTERPRETERS.test(basename(real))) {
    return refuse(`starts ${basename(real)}, which runs commands`);
  }
  return { ok: true, program: real };
}

/** Check one argument: present, bounded, not an option, no NUL. */
function checkArg(arg: unknown): string {
  if (
    typeof arg !== "string" ||
    arg.length === 0 ||
    arg.length > APP_LIMITS.maxArgLength ||
    arg.includes("\0")
  ) {
    throw new AppRefusal(
      "TARGET_NOT_FOUND",
      `each argument must be 1 to ${APP_LIMITS.maxArgLength} characters`,
    );
  }
  // `+cmd` is an option too for some editors (vi, gvim, less).
  if (arg.startsWith("-") || arg.startsWith("+")) {
    throw new AppRefusal(
      "TARGET_NOT_FOUND",
      "an argument may not start with '-' or '+': open_app passes files and URLs, never options",
    );
  }
  return arg;
}

/**
 * The argument vector to start `entry` with `args` (field codes expanded).
 * Arguments only replace `%f`, `%F`, `%u` or `%U`; an entry without one of
 * them takes no arguments.
 */
export function buildArgv(
  entry: DesktopEntry,
  args: readonly string[] = [],
): string[] {
  if (args.length > APP_LIMITS.maxArgs) {
    throw new AppRefusal(
      "TARGET_NOT_FOUND",
      `at most ${APP_LIMITS.maxArgs} arguments`,
    );
  }
  // The program must be fixed by the entry: a field code (%f, %u, ...) in the
  // executable position would let a caller's file or URL become the program
  // that runs (BOFF-18393).
  const executable = entry.exec[0];
  // `%%` is the escape for a literal percent sign; any other field code is refused.
  if (
    executable === undefined ||
    /%[A-Za-z]/.test(executable.replace(/%%/g, ""))
  ) {
    throw new AppRefusal(
      "TARGET_NOT_FOUND",
      `${entry.id} has no fixed program to start`,
    );
  }
  const checked = args.map(checkArg);
  const program = launchedProgram(entry.exec);
  if (checked.length > 0 && INTERPRETERS.test(program)) {
    throw new AppRefusal(
      "TARGET_NOT_FOUND",
      `${entry.id} starts ${program}, which is never given arguments`,
    );
  }
  const argv: string[] = [];
  let used = false;
  for (const token of entry.exec) {
    if (token === "%f" || token === "%u") {
      if (checked.length > 1) {
        throw new AppRefusal(
          "TARGET_NOT_FOUND",
          `${entry.id} opens one file or URL at a time`,
        );
      }
      if (checked.length === 1) argv.push(checked[0]!);
      used = true;
      continue;
    }
    if (token === "%F" || token === "%U") {
      argv.push(...checked);
      used = true;
      continue;
    }
    if (token === "%i" || /^%[dDnNvm]$/.test(token)) continue; // icon and deprecated codes
    if (token === "%c") {
      argv.push(entry.name);
      continue;
    }
    if (token === "%k") {
      argv.push(entry.path);
      continue;
    }
    // Remaining field codes inside a token: %% is a literal %, any other is invalid.
    const expanded = token.replace(/%(.)/g, (_m, c: string) => {
      if (c === "%") return "%";
      throw new AppRefusal(
        "TARGET_NOT_FOUND",
        `${entry.id} has an Exec line this desk cannot read`,
      );
    });
    argv.push(expanded);
  }
  if (checked.length > 0 && !used) {
    throw new AppRefusal(
      "TARGET_NOT_FOUND",
      `${entry.id} takes no files or URLs`,
    );
  }
  if (argv.length === 0) {
    throw new AppRefusal(
      "TARGET_NOT_FOUND",
      `${entry.id} has an empty Exec line`,
    );
  }
  return argv;
}

export interface LaunchOptions {
  argv: readonly string[];
  env: Record<string, string>;
  cwd?: string;
}

export interface Launched {
  pid: number | undefined;
  /** The exit code once the process has exited (a launcher may exit 0 on purpose), else null. */
  exitCode(): number | null;
}

/**
 * Start the app detached, without a shell, with the desk environment. The
 * app outlives the action and the agent. Resolves once it started; rejects
 * when it could not be started.
 */
export function launch({ argv, env, cwd }: LaunchOptions): Promise<Launched> {
  return new Promise((resolve, reject) => {
    const child = spawn(argv[0]!, argv.slice(1), {
      env,
      cwd: cwd ?? env["HOME"] ?? "/",
      detached: true,
      stdio: "ignore",
      shell: false,
    });
    child.once("error", (err) => {
      reject(
        new AppRefusal(
          "TARGET_NOT_FOUND",
          `the app could not be started: ${err.message.slice(0, 160)}`,
        ),
      );
    });
    let code: number | null = null;
    child.once("exit", (exitCode, signalName) => {
      code = exitCode ?? (signalName ? 128 : 0);
    });
    child.once("spawn", () => {
      child.unref();
      resolve({ pid: child.pid, exitCode: () => code });
    });
  });
}
