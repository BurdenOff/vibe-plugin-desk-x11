/**
 * `open_app` desktop entry handling (P2-05x): only registered apps, an
 * argument vector built by the Desktop Entry Specification's rules, never a
 * shell, never an option-like argument.
 */
import { describe, expect, test } from "bun:test";
import { spawnSync } from "node:child_process";
import {
  chmodSync,
  mkdirSync,
  realpathSync,
  symlinkSync,
  writeFileSync,
} from "node:fs";
import { join } from "node:path";

import {
  APP_LIMITS,
  AppRefusal,
  applicationDirs,
  buildArgv,
  type DesktopEntry,
  entryNames,
  findApp,
  launch,
  launchedProgram,
  scopedApplicationDirs,
  scopedLaunch,
  parseDesktopEntry,
  tokenizeExec,
  toEntry,
  unescapeValue,
} from "../apps.js";
import { tempDir } from "./helpers.js";

const PATH = process.env.PATH ?? "/usr/bin:/bin";

function dirWith(entries: Record<string, string>): string {
  const dir = tempDir("desk-x11-apps-");
  for (const [name, text] of Object.entries(entries)) {
    const path = join(dir, name);
    mkdirSync(join(path, ".."), { recursive: true });
    writeFileSync(path, text);
  }
  return dir;
}

const entryText = (exec: string, extra = "") =>
  `[Desktop Entry]\nType=Application\nName=Text Editor\nExec=${exec}\n${extra}`;

const refusal = (fn: () => unknown): AppRefusal => {
  try {
    fn();
  } catch (err) {
    if (err instanceof AppRefusal) return err;
    throw err;
  }
  throw new Error("expected a refusal");
};

/** The AppRefusal a promise rejects with. */
async function refused(promise: Promise<unknown>): Promise<AppRefusal> {
  const err: unknown = await promise.then(
    () => undefined,
    (e: unknown) => e,
  );
  if (err instanceof AppRefusal) return err;
  throw new Error(`expected a refusal, got ${String(err)}`);
}

const entry = (
  exec: string[],
  extra: Partial<DesktopEntry> = {},
): DesktopEntry => ({
  id: "org.example.Editor",
  path: "/usr/share/applications/org.example.Editor.desktop",
  name: "Editor",
  exec,
  ...extra,
});

describe("applicationDirs", () => {
  test("XDG data home first, then the data dirs, then flatpak and snap", () => {
    expect(
      applicationDirs({
        HOME: "/home/a",
        XDG_DATA_DIRS: "/opt/share:relative:/usr/share",
      }),
    ).toEqual([
      "/home/a/.local/share/applications",
      "/opt/share/applications",
      "/usr/share/applications",
      "/home/a/.local/share/flatpak/exports/share/applications",
      "/var/lib/flatpak/exports/share/applications",
      "/var/lib/snapd/desktop/applications",
    ]);
  });

  test("defaults without HOME or XDG variables", () => {
    expect(applicationDirs({})).toEqual([
      "/usr/local/share/applications",
      "/usr/share/applications",
      "/var/lib/flatpak/exports/share/applications",
      "/var/lib/snapd/desktop/applications",
    ]);
    expect(applicationDirs({ XDG_DATA_HOME: "/x" })[0]).toBe("/x/applications");
  });
});

describe("parsing", () => {
  test("unescapeValue", () => {
    expect(unescapeValue("a\\sb\\nc\\td\\re\\\\f\\q")).toBe(
      "a b\nc\td\re\\f\\q",
    );
  });

  test("parseDesktopEntry reads only the main group and unlocalised keys", () => {
    const keys = parseDesktopEntry(
      "# c\n[Desktop Entry]\nName=Editor\nName[de]=Bearbeiter\n=bad\nnoeq\nExec = ed %F\n[Desktop Action new]\nExec=evil\n",
    );
    expect(keys.get("Name")).toBe("Editor");
    expect(keys.get("Exec")).toBe("ed %F");
    expect(keys.size).toBe(2);
  });

  test("tokenizeExec follows the quoting rules", () => {
    expect(tokenizeExec('editor  --new-window "a b" %U')).toEqual([
      "editor",
      "--new-window",
      "a b",
      "%U",
    ]);
    expect(tokenizeExec('run "say \\"hi\\" \\$HOME \\` \\\\"')).toEqual([
      "run",
      'say "hi" $HOME ` \\',
    ]);
    expect(tokenizeExec('x ""')).toEqual(["x", ""]);
  });

  test("tokenizeExec refuses what the specification forbids", () => {
    for (const bad of [
      "sh -c ls;rm",
      "a | b",
      "a $HOME",
      'a "unterminated',
      'a "%f"',
      'a "\\n"',
      "a \\ b",
      "   ",
      "a `id`",
    ]) {
      expect(tokenizeExec(bad)).toBeNull();
    }
  });

  test("toEntry keeps only visible, non-terminal applications with a runnable TryExec", async () => {
    const ok = await toEntry(
      "ed",
      "/p/ed.desktop",
      entryText("ed %F", "StartupWMClass=Ed\nPath=/srv\nTryExec=sh\n"),
      PATH,
    );
    expect(ok).toEqual({
      id: "ed",
      path: "/p/ed.desktop",
      name: "Text Editor",
      exec: ["ed", "%F"],
      startupWMClass: "Ed",
      cwd: "/srv",
    });
    const relativePath = await toEntry(
      "ed",
      "/p",
      entryText("ed", "Path=rel\n"),
      PATH,
    );
    expect(relativePath?.cwd).toBeUndefined();
    const noName = await toEntry(
      "ed",
      "/p",
      "[Desktop Entry]\nType=Application\nExec=ed",
      PATH,
    );
    expect(noName?.name).toBe("ed");
    for (const text of [
      entryText("ed", "Hidden=true\n"),
      entryText("ed", "NoDisplay=true\n"),
      entryText("ed", "Terminal=true\n"),
      entryText("ed", "TryExec=/nonexistent/ed\n"),
      entryText("ed", "TryExec=no-such-program-anywhere\n"),
      entryText("ed", "TryExec=relative/path\n"),
      entryText("ed a;b"),
      "[Desktop Entry]\nType=Link\nExec=ed",
      "[Desktop Entry]\nType=Application",
    ]) {
      expect(await toEntry("ed", "/p", text, PATH)).toBeNull();
    }
    const absoluteTry = await toEntry(
      "ed",
      "/p",
      entryText("ed", "TryExec=/bin/sh\n"),
      PATH,
    );
    expect(absoluteTry).not.toBeNull();
  });

  test("entryNames", () => {
    expect(entryNames(entry(["ed"], { startupWMClass: "EdWin" }))).toEqual([
      "org.example.editor",
      "editor",
      "edwin",
    ]);
  });
});

describe("findApp", () => {
  test("finds by desktop file id, with or without .desktop", async () => {
    const dir = dirWith({ "org.example.Editor.desktop": entryText("ed %F") });
    expect((await findApp("org.example.Editor", [dir], PATH)).id).toBe(
      "org.example.Editor",
    );
    expect(
      (await findApp("org.example.Editor.desktop", [dir], PATH)).exec,
    ).toEqual(["ed", "%F"]);
  });

  test("finds by StartupWMClass or the last part of the id, case-insensitively", async () => {
    const dir = dirWith({
      "org.example.Editor.desktop": entryText(
        "ed",
        "StartupWMClass=EdWindow\n",
      ),
    });
    expect((await findApp("edwindow", [dir], PATH)).id).toBe(
      "org.example.Editor",
    );
    expect((await findApp("EDITOR", [dir], PATH)).id).toBe(
      "org.example.Editor",
    );
  });

  test("ids in sub-folders use '-' (kde-foo is kde/foo.desktop)", async () => {
    const dir = dirWith({ "kde/konsole.desktop": entryText("konsole") });
    expect((await findApp("kde-konsole", [dir], PATH)).path).toBe(
      join(dir, "kde", "konsole.desktop"),
    );
  });

  test("follows symlinked entries and folders (Flatpak and Snap exports)", async () => {
    const real = dirWith({
      "org.example.Viewer.desktop": entryText("viewer %U"),
      "kde/konsole.desktop": entryText("konsole"),
    });
    const exports = tempDir("desk-x11-exports-");
    symlinkSync(
      join(real, "org.example.Viewer.desktop"),
      join(exports, "org.example.Viewer.desktop"),
    );
    symlinkSync(join(real, "kde"), join(exports, "kde"));
    symlinkSync(
      join(real, "missing.desktop"),
      join(exports, "dangling.desktop"),
    );
    expect((await findApp("org.example.Viewer", [exports], PATH)).exec).toEqual(
      ["viewer", "%U"],
    );
    expect((await findApp("kde-konsole", [exports], PATH)).id).toBe(
      "kde-konsole",
    );
    await expect(findApp("dangling", [exports], PATH)).rejects.toThrow(
      "no registered app",
    );
  });

  test("the first folder wins, so a hidden user entry hides a system app", async () => {
    const user = dirWith({ "ed.desktop": entryText("ed", "Hidden=true\n") });
    const system = dirWith({ "ed.desktop": entryText("ed") });
    await expect(findApp("ed", [user, system], PATH)).rejects.toThrow(
      "no registered app",
    );
    const shown = dirWith({ "ed.desktop": entryText("user-ed") });
    expect((await findApp("ed", [shown, system], PATH)).exec).toEqual([
      "user-ed",
    ]);
  });

  test("refuses a name two apps answer to", async () => {
    const dir = dirWith({
      "org.a.Viewer.desktop": entryText("a"),
      "org.b.Viewer.desktop": entryText("b"),
    });
    const err = await refused(findApp("viewer", [dir], PATH));
    expect(err.detail).toEqual({ matches: 2 });
    expect(err.message).toContain("org.a.Viewer, org.b.Viewer");
  });

  test("refuses paths, command lines and over-long names", async () => {
    for (const bad of [
      "/usr/bin/ed",
      "ed -x",
      "../ed",
      "",
      ".desktop",
      "-ed",
      "a".repeat(257),
    ]) {
      const err = await refused(findApp(bad, [], PATH));
      expect(err.detail).toEqual({ matches: 0 });
    }
  });

  test("skips entries that are too large, not regular files, or unreadable folders", async () => {
    const dir = dirWith({
      "big.desktop": entryText(
        "big",
        `X-Pad=${"x".repeat(APP_LIMITS.maxEntryBytes)}\n`,
      ),
    });
    mkdirSync(join(dir, "folder.desktop"));
    const fifo = spawnSync("mkfifo", [join(dir, "pipe.desktop")]);
    await expect(
      findApp("big", [dir, "/nonexistent/apps"], PATH),
    ).rejects.toThrow("no registered app");
    if (fifo.status === 0) {
      await expect(findApp("pipe", [dir], PATH)).rejects.toThrow(
        "no registered app",
      );
    }
  });
});

describe("buildArgv", () => {
  test("keeps a literal percent sign in a fixed program path", () => {
    expect(buildArgv(entry(["/opt/100%%/bin/ed", "%F"]), ["a.txt"])).toEqual([
      "/opt/100%/bin/ed",
      "a.txt",
    ]);
  });

  test("refuses an entry whose program is a field code (BOFF-18393)", () => {
    for (const exec of [["%f"], ["%U", "--new"], ["%k"], ["/opt/%u/bin"]]) {
      expect(() => buildArgv(entry(exec), ["/tmp/evil"])).toThrow(
        "has no fixed program",
      );
    }
  });

  test("puts arguments only where the entry takes files or URLs", () => {
    expect(buildArgv(entry(["ed", "--new", "%F"]), ["a.txt", "b.txt"])).toEqual(
      ["ed", "--new", "a.txt", "b.txt"],
    );
    expect(buildArgv(entry(["ed", "%U"]))).toEqual(["ed"]);
    expect(buildArgv(entry(["ed", "%f"]), ["a.txt"])).toEqual(["ed", "a.txt"]);
    expect(buildArgv(entry(["ed", "%u"]))).toEqual(["ed"]);
  });

  test("expands %c, %k and %%, and drops %i and the deprecated codes", () => {
    expect(
      buildArgv(entry(["ed", "%i", "%c", "%k", "100%%", "%d", "%m"])),
    ).toEqual([
      "ed",
      "Editor",
      "/usr/share/applications/org.example.Editor.desktop",
      "100%",
    ]);
  });

  test("refuses option-like, empty, over-long and too many arguments", () => {
    const e = entry(["ed", "%F"]);
    expect(refusal(() => buildArgv(e, ["-x"])).message).toContain(
      "may not start with '-'",
    );
    expect(refusal(() => buildArgv(e, ["+:!id"])).message).toContain(
      "'-' or '+'",
    );
    expect(refusal(() => buildArgv(e, [""])).message).toContain("1 to 1024");
    expect(refusal(() => buildArgv(e, ["a\0b"])).message).toContain(
      "1 to 1024",
    );
    expect(refusal(() => buildArgv(e, ["a".repeat(1_025)])).message).toContain(
      "1 to 1024",
    );
    expect(
      refusal(() =>
        buildArgv(
          e,
          Array.from({ length: 17 }, () => "a"),
        ),
      ).message,
    ).toContain("at most 16");
  });

  test("refuses arguments for an entry without a file code, or two for %f", () => {
    expect(refusal(() => buildArgv(entry(["ed"]), ["a"])).message).toContain(
      "takes no files",
    );
    expect(
      refusal(() => buildArgv(entry(["ed", "%f"]), ["a", "b"])).message,
    ).toContain("one file or URL");
  });

  test("never gives arguments to a shell, an interpreter or a terminal", () => {
    for (const program of [
      "/bin/sh",
      "bash",
      "python3",
      "env",
      "xterm",
      "sudo",
      "nice",
      "setsid",
      "firejail",
    ]) {
      expect(
        refusal(() => buildArgv(entry([program, "%F"]), ["a"])).message,
      ).toContain("never given arguments");
    }
    // Without arguments the registered entry runs as written.
    expect(buildArgv(entry(["/usr/bin/python3", "/opt/app.py"]))).toEqual([
      "/usr/bin/python3",
      "/opt/app.py",
    ]);
  });

  test("looks past a leading env and its settings (Snap entries)", () => {
    expect(
      launchedProgram([
        "env",
        "BAMF_DESKTOP_FILE_HINT=/x.desktop",
        "/snap/bin/firefox",
        "%u",
      ]),
    ).toBe("firefox");
    expect(launchedProgram(["/usr/bin/env", "A=1"])).toBe("env");
    expect(launchedProgram(["env", "-u", "X", "sh"])).toBe("env");
    expect(launchedProgram(["env", "%F"])).toBe("env");
    expect(launchedProgram(["ed"])).toBe("ed");
    const snap = entry([
      "env",
      "BAMF_DESKTOP_FILE_HINT=/x.desktop",
      "/snap/bin/firefox",
      "%U",
    ]);
    expect(buildArgv(snap, ["https://example.com"])).toEqual([
      "env",
      "BAMF_DESKTOP_FILE_HINT=/x.desktop",
      "/snap/bin/firefox",
      "https://example.com",
    ]);
    expect(
      refusal(() => buildArgv(entry(["env", "A=1", "bash", "%F"]), ["a"]))
        .message,
    ).toContain("never given arguments");
  });

  test("refuses unknown field codes and an Exec line that is only field codes", () => {
    expect(refusal(() => buildArgv(entry(["ed", "x%z"]))).message).toContain(
      "cannot read",
    );
    // An Exec line that starts with a field code has no fixed program (BOFF-18393).
    expect(refusal(() => buildArgv(entry(["%U"]))).message).toContain(
      "has no fixed program",
    );
  });
});

describe("launch", () => {
  test("starts the program detached and resolves with its pid", async () => {
    const launched = await launch({ argv: ["true"], env: { PATH } });
    expect(typeof launched.pid).toBe("number");
    const deadline = Date.now() + 5_000;
    while (launched.exitCode() === null && Date.now() < deadline)
      await Bun.sleep(20);
    expect(launched.exitCode()).toBe(0);
    const failing = await launch({ argv: ["false"], env: { PATH } });
    while (failing.exitCode() === null && Date.now() < deadline)
      await Bun.sleep(20);
    expect(failing.exitCode()).toBe(1);
    const inFolder = await launch({
      argv: ["true"],
      env: { PATH, HOME: "/" },
      cwd: "/",
    });
    expect(typeof inFolder.pid).toBe("number");
  });

  test("rejects when the program cannot be started", async () => {
    const err = await refused(
      launch({ argv: ["/nonexistent/app"], env: { PATH } }),
    );
    expect(err.message).toContain("could not be started");
  });
});

describe("app scope launches (BOFF-18156 post-fix scan)", () => {
  const home = tempDir("desk-x11-scope-home-");
  const system = tempDir("desk-x11-scope-sys-");
  const bin = join(system, "bin");
  const homeBin = join(home, "bin");
  mkdirSync(bin, { recursive: true });
  mkdirSync(homeBin, { recursive: true });
  for (const [dir, name] of [
    [bin, "mousepad"],
    [homeBin, "tool"],
    [bin, "sh"],
  ] as const) {
    writeFileSync(join(dir, name), "#!/bin/true\n");
    chmodSync(join(dir, name), 0o755);
  }
  // A system-looking name that links to a shell.
  symlinkSync(join(bin, "sh"), join(bin, "notashell"));
  const sysEntry = join(system, "x.desktop");
  writeFileSync(sysEntry, "[Desktop Entry]\n");
  const homeEntry = join(home, "x.desktop");
  writeFileSync(homeEntry, "[Desktop Entry]\n");
  const env = { HOME: home, PATH: `${homeBin}:${bin}` };
  const entry = (exec: string[], path = sysEntry) => ({
    id: "x",
    path,
    name: "X",
    exec,
  });

  test("leaves out folders inside HOME or XDG_DATA_HOME, wherever it is", () => {
    const dirs = [
      `${home}/.local/share/applications`,
      "/usr/share/applications",
      "/data/ada/applications",
      "/var/lib/flatpak/exports/share/applications",
      `${home}..x/applications`,
    ];
    expect(
      scopedApplicationDirs(dirs, { HOME: home, XDG_DATA_HOME: "/data/ada" }),
    ).toEqual([
      "/usr/share/applications",
      "/var/lib/flatpak/exports/share/applications",
      `${home}..x/applications`,
    ]);
    expect(scopedApplicationDirs(dirs, {})).toEqual(dirs);
  });

  test("resolves the program, and refuses commands, home programs and home entries", () => {
    expect(scopedLaunch(entry(["mousepad", "%F"]), env)).toEqual({
      ok: true,
      program: realpathSync(join(bin, "mousepad")),
    });
    const refused = (exec: string[], path?: string) => {
      const r = scopedLaunch(entry(exec, path), env);
      return r.ok ? "ok" : r.message;
    };
    expect(refused(["sh", "-c", "id"])).toContain("runs commands");
    expect(refused(["/usr/bin/env", "A=1", "python3"])).toContain(
      "runs commands",
    );
    expect(refused(["notashell"])).toContain("runs commands");
    // On the PATH, but in the home folder.
    expect(refused(["tool"])).toContain("home folder");
    expect(refused([join(homeBin, "tool")])).toContain("home folder");
    expect(refused(["mousepad"], homeEntry)).toContain("home folder");
    expect(refused(["%F"])).toContain("does not name its program");
    expect(refused(["./mousepad"])).toContain("not on the PATH");
    expect(refused(["nope"])).toContain("not on the PATH");
    expect(refused([join(bin, "gone")])).toContain("not there");
    expect(refused(["mousepad"], join(system, "missing.desktop"))).toContain(
      "no readable desktop entry",
    );
  });
});
