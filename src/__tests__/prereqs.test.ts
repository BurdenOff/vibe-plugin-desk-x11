import { describe, expect, test } from "bun:test";
import { Elysia } from "elysia";

import createPlugin, {
  checkPythonXlib,
  createDeskX11Plugin,
  detectLinuxInstallCommand,
  formatPythonXlibInstallMessage,
  DESK_X11_CONFIG,
  PYTHON3_XLIB_PREREQ,
  stripHelperInstallHint,
  type PrereqInstallResponse,
  type PrereqStatusResponse,
  type SpawnSyncLike,
} from "../index.js";
import { fakeHost, profile, startError } from "./helpers.js";

function mountPrereqs(plugin: ReturnType<typeof createPlugin>) {
  const routes = plugin.createRoutes?.();
  if (!(routes instanceof Elysia)) {
    throw new Error("createRoutes must return an Elysia instance");
  }
  return new Elysia({ prefix: plugin.apiPrefix }).use(routes);
}

describe("desk-x11 prerequisites (BOFF-33917)", () => {
  test("declares apiPrefix and python3-xlib in plugin metadata", () => {
    const plugin = createPlugin(profile());
    expect(plugin.apiPrefix).toBe("/api/desk-x11");
    expect(plugin.prerequisites).toEqual([PYTHON3_XLIB_PREREQ]);
    expect(typeof plugin.createRoutes).toBe("function");
  });

  test("GET /prereqs/status reports unsatisfied with actionable install guidance when python3-xlib is missing", async () => {
    const plugin = createDeskX11Plugin({
      checkXlib: (python) => ({
        ok: false,
        python,
        reason:
          "python3-xlib is not available in /usr/bin/python3 (ModuleNotFoundError: No module named 'Xlib')",
      }),
      detectInstallCommand: () => "sudo apt install -y python3-xlib",
    })(profile());

    const app = mountPrereqs(plugin);
    const res = await app.handle(
      new Request("http://agent.local/api/desk-x11/prereqs/status"),
    );
    expect(res.status).toBe(200);
    const body = (await res.json()) as PrereqStatusResponse;
    expect(body.satisfied).toBe(false);
    expect(body.missing).toHaveLength(1);
    expect(body.missing[0]?.name).toBe("python3-xlib");
    expect(body.missing[0]?.kind).toBe("manual");
    expect(body.missing[0]?.requiresSudo).toBe(true);
    expect(body.missing[0]?.description).toContain("sudo apt install");
    expect(body.missing[0]?.description).toContain("sudo dnf install");
    expect(body.missing[0]?.description).toContain("sudo pacman -S");
    expect(body.missing[0]?.detected).toContain("No module named 'Xlib'");
  });

  test("GET /prereqs/status reports satisfied when python3-xlib is importable", async () => {
    const plugin = createDeskX11Plugin({
      checkXlib: (python) => ({ ok: true, python }),
    })(profile());

    const app = mountPrereqs(plugin);
    const res = await app.handle(
      new Request("http://agent.local/api/desk-x11/prereqs/status"),
    );
    expect(res.status).toBe(200);
    const body = (await res.json()) as PrereqStatusResponse;
    expect(body).toEqual({ satisfied: true, missing: [] });
  });

  test("POST /prereqs/install returns pendingSudo and structured errors when python3-xlib is missing", async () => {
    const plugin = createDeskX11Plugin({
      checkXlib: (python) => ({
        ok: false,
        python,
        reason:
          "python3-xlib is not available in /usr/bin/python3 (No module named 'Xlib')",
      }),
      detectInstallCommand: () => "sudo dnf install -y python3-xlib",
    })(profile());

    const app = mountPrereqs(plugin);
    const res = await app.handle(
      new Request("http://agent.local/api/desk-x11/prereqs/install", {
        method: "POST",
      }),
    );
    expect(res.status).toBe(200);
    const body = (await res.json()) as PrereqInstallResponse;
    expect(body.ok).toBe(false);
    expect(body.installed).toEqual([]);
    expect(body.pendingSudo).toHaveLength(1);
    expect(body.pendingSudo[0]?.name).toBe("python3-xlib");
    expect(body.pendingSudo[0]?.command).toBe(
      "sudo dnf install -y python3-xlib",
    );
    expect(body.pendingSudo[0]?.reason).toContain("sudo apt install");
    expect(body.errors).toHaveLength(1);
    expect(body.errors[0]?.name).toBe("python3-xlib");
    expect(body.errors[0]?.message).toContain(
      "sudo dnf install -y python3-xlib",
    );
  });

  test("POST /prereqs/install succeeds as a no-op when python3-xlib is already installed", async () => {
    const plugin = createDeskX11Plugin({
      checkXlib: (python) => ({ ok: true, python }),
    })(profile());

    const app = mountPrereqs(plugin);
    const res = await app.handle(
      new Request("http://agent.local/api/desk-x11/prereqs/install", {
        method: "POST",
      }),
    );
    expect(res.status).toBe(200);
    const body = (await res.json()) as PrereqInstallResponse;
    expect(body).toEqual({
      ok: true,
      installed: [],
      pendingSudo: [],
      errors: [],
    });
  });

  test("POST /prereqs/uninstall returns ok", async () => {
    const plugin = createDeskX11Plugin({
      checkXlib: (python) => ({ ok: true, python }),
    })(profile());

    const app = mountPrereqs(plugin);
    const res = await app.handle(
      new Request("http://agent.local/api/desk-x11/prereqs/uninstall", {
        method: "POST",
      }),
    );
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ ok: true });
  });

  test("startup failure mentioning python3-xlib appends actionable install instructions", async () => {
    const plugin = createDeskX11Plugin({
      start: () =>
        Promise.reject(
          new Error("python3-xlib is not installed (No module named 'Xlib')"),
        ),
      env: { PATH: process.env["PATH"], DISPLAY: ":99" },
      detectInstallCommand: () => "sudo apt install -y python3-xlib",
    })(profile());

    const err = await startError(plugin, fakeHost().host);
    expect(err).toBeInstanceOf(Error);
    expect((err as Error).message).toContain(
      "sudo apt install -y python3-xlib",
    );
    expect((err as Error).message).toContain("sudo dnf install python3-xlib");
  });

  test("startup failure gives the install hint once, without the helper's shorter copy", async () => {
    const plugin = createDeskX11Plugin({
      start: () =>
        Promise.reject(
          new Error(
            "python3-xlib is not installed (No module named 'Xlib'). Install it with `sudo apt install python3-xlib` (Debian/Ubuntu), `sudo dnf install python3-xlib` (Fedora/RHEL), or `sudo pacman -S python-xlib` (Arch)",
          ),
        ),
      env: { PATH: process.env["PATH"], DISPLAY: ":99" },
      detectInstallCommand: () => "sudo apt install -y python3-xlib",
    })(profile());

    const message = ((await startError(plugin, fakeHost().host)) as Error)
      .message;
    expect(message).toContain(
      "python3-xlib is not installed (No module named 'Xlib'). Install python3-xlib with `sudo apt install -y python3-xlib`",
    );
    expect(message).not.toContain("Install it with");
    expect(message.split("sudo dnf install python3-xlib")).toHaveLength(2);
  });

  test("stripHelperInstallHint keeps the cause and leaves other messages alone", () => {
    expect(
      stripHelperInstallHint(
        "python3-xlib is not installed (x). Install it with `sudo apt install python3-xlib`",
      ),
    ).toBe("python3-xlib is not installed (x)");
    expect(stripHelperInstallHint("XTEST is not available")).toBe(
      "XTEST is not available",
    );
  });

  test("prereqs status checks the configured interpreter even when no display is set", async () => {
    const checked: string[] = [];
    const plugin = createDeskX11Plugin({
      env: { PATH: process.env["PATH"] },
      checkXlib: (python) => {
        checked.push(python);
        return {
          ok: false,
          python,
          reason: `python3-xlib is not available in ${python}`,
        };
      },
      detectInstallCommand: () => "sudo apt install -y python3-xlib",
    })(profile());

    const err = await startError(
      plugin,
      fakeHost({ [DESK_X11_CONFIG.python]: "/opt/venv/bin/python3" }).host,
    );
    expect((err as Error).message).toContain("DISPLAY");

    const res = await mountPrereqs(plugin).handle(
      new Request("http://agent.local/api/desk-x11/prereqs/status"),
    );
    const body = (await res.json()) as PrereqStatusResponse;
    expect(checked).toEqual(["/opt/venv/bin/python3"]);
    expect(body.satisfied).toBe(false);
    expect(body.missing[0]?.detected).toContain("/opt/venv/bin/python3");
  });

  test("detectLinuxInstallCommand chooses the available package manager or falls back to apt", () => {
    expect(
      detectLinuxInstallCommand((b) =>
        b === "apt-get" ? "/usr/bin/apt-get" : null,
      ),
    ).toBe("sudo apt install -y python3-xlib");
    expect(
      detectLinuxInstallCommand((b) => (b === "dnf" ? "/usr/bin/dnf" : null)),
    ).toBe("sudo dnf install -y python3-xlib");
    expect(
      detectLinuxInstallCommand((b) =>
        b === "pacman" ? "/usr/bin/pacman" : null,
      ),
    ).toBe("sudo pacman -S --noconfirm python-xlib");
    expect(
      detectLinuxInstallCommand((b) =>
        b === "zypper" ? "/usr/bin/zypper" : null,
      ),
    ).toBe("sudo zypper install -y python3-python-xlib");
    expect(
      detectLinuxInstallCommand((b) => (b === "apk" ? "/sbin/apk" : null)),
    ).toBe("sudo apk add py3-xlib");
    expect(detectLinuxInstallCommand(() => null)).toBe(
      "sudo apt install -y python3-xlib",
    );
  });

  test("checkPythonXlib handles success, missing module, and missing interpreter", () => {
    const okRun: SpawnSyncLike = () => ({ status: 0, stderr: "" });
    expect(checkPythonXlib("/usr/bin/python3", okRun)).toEqual({
      ok: true,
      python: "/usr/bin/python3",
    });

    const missingModRun: SpawnSyncLike = () => ({
      status: 1,
      stderr:
        "Traceback (most recent call last):\nModuleNotFoundError: No module named 'Xlib'\n",
    });
    const modRes = checkPythonXlib("/usr/bin/python3", missingModRun);
    expect(modRes.ok).toBe(false);
    if (!modRes.ok) {
      expect(modRes.reason).toContain("No module named 'Xlib'");
    }

    const missingBinRun: SpawnSyncLike = () => ({
      status: null,
      stderr: "",
      error: new Error("spawnSync /no/python ENOENT"),
    });
    const binRes = checkPythonXlib("/no/python", missingBinRun);
    expect(binRes.ok).toBe(false);
    if (!binRes.ok) {
      expect(binRes.reason).toContain("ENOENT");
    }
  });

  test("formatPythonXlibInstallMessage includes primary command and distro equivalents", () => {
    const msg = formatPythonXlibInstallMessage(
      "sudo pacman -S --noconfirm python-xlib",
      "missing Xlib",
    );
    expect(msg).toContain("missing Xlib");
    expect(msg).toContain("sudo pacman -S --noconfirm python-xlib");
    expect(msg).toContain("sudo apt install python3-xlib");
    expect(msg).toContain("sudo dnf install python3-xlib");
  });
});
