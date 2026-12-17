"use strict";

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const {
  installCli,
  ensureUv,
  packageOnPyPI,
  runStreaming,
  SOURCE_INSTALL_COMMAND,
} = require("../src/cli_install");

/** A fake child: an EventEmitter with stdout/stderr stream stubs. */
function fakeChild() {
  const child = new EventEmitter();
  child.stdout = new EventEmitter();
  child.stderr = new EventEmitter();
  child.kill = () => {};
  return child;
}

/** A spawn stub that records argv/opts and exits each child with `codes.shift()`. */
function spawnStub(codes, calls) {
  return (command, args, opts) => {
    calls.push({ command, args, opts });
    const child = fakeChild();
    queueMicrotask(() => child.emit("exit", codes.shift() ?? 0));
    return child;
  };
}

describe("installCli", () => {
  it("shows the source install and never spawns while PyPI lacks the package", async () => {
    const out = [];
    const res = await installCli({
      onOutput: (t) => out.push(t),
      isPublished: async () => false,
      spawn: () => assert.fail("must not spawn"),
    });
    assert.equal(res.ok, false);
    assert.match(res.errorAction, /git clone https:\/\/github\.com\/Zof-AI\/neutral\.git/);
    assert.match(res.errorAction, /uv sync --extra all --group dev/);
    assert.doesNotMatch(res.error, /install_oss|uv tool install/);
    assert.match(out.join(""), /zof-neutral/);
  });

  it("runs uv tool install zof-neutral once PyPI has the package", async () => {
    const calls = [];
    const res = await installCli({
      isPublished: async () => true,
      hasUv: () => true,
      spawn: spawnStub([0], calls),
    });
    assert.equal(res.ok, true);
    assert.deepEqual(
      calls.map((c) => [c.command, c.args]),
      [["uv", ["tool", "install", "zof-neutral"]]],
    );
  });

  it("reports a failed uv tool install with the manual command", async () => {
    const res = await installCli({
      isPublished: async () => true,
      hasUv: () => true,
      spawn: spawnStub([1], []),
    });
    assert.equal(res.ok, false);
    assert.match(res.errorAction, /uv tool install zof-neutral/);
  });

  it("exposes the same command the CLI-missing text shows", () => {
    assert.match(SOURCE_INSTALL_COMMAND, /^git clone https:\/\/github\.com\/Zof-AI\/neutral\.git/);
  });
});

describe("packageOnPyPI", () => {
  it("is true only for a 200 answer", async () => {
    assert.equal(await packageOnPyPI({ fetch: async () => ({ status: 200 }) }), true);
    assert.equal(await packageOnPyPI({ fetch: async () => ({ status: 404 }) }), false);
  });

  it("is false when the request fails", async () => {
    const fetch = async () => {
      throw new Error("offline");
    };
    assert.equal(await packageOnPyPI({ fetch }), false);
  });
});

describe("ensureUv", () => {
  it("no-ops when uv is present (no spawn)", async () => {
    let spawned = false;
    const res = await ensureUv({
      hasUv: () => true,
      spawn: () => {
        spawned = true;
        return fakeChild();
      },
    });
    assert.equal(res.ok, true);
    assert.equal(spawned, false);
  });

  it("installs uv when missing, then succeeds once it appears", async () => {
    const seen = [false, true]; // absent before install, present after
    const res = await ensureUv({
      hasUv: () => seen.shift(),
      spawn: spawnStub([0], []),
    });
    assert.equal(res.ok, true);
  });

  it("fails when uv is still missing after the installer runs", async () => {
    const res = await ensureUv({
      hasUv: () => false,
      spawn: spawnStub([0], []),
    });
    assert.equal(res.ok, false);
    assert.match(res.error, /uv/);
  });

  it("re-checks with ~/.local/bin added to PATH after installing uv", async () => {
    const paths = [];
    const res = await ensureUv({
      home: "/home/tester",
      env: { PATH: "/usr/bin" },
      // uv only resolves once ~/.local/bin is on PATH (the fresh-install case).
      hasUv: (env) => {
        paths.push(env.PATH);
        return env.PATH.includes("/home/tester/.local/bin");
      },
      spawn: spawnStub([0], []),
    });
    assert.equal(res.ok, true);
    assert.match(res.env.PATH, /\/home\/tester\/\.local\/bin/);
    // First check saw the bare PATH (miss), post-install check saw the augmented one.
    assert.equal(paths[0], "/usr/bin");
  });
});

describe("ensureUv on Windows", () => {
  it("uses uv's PowerShell installer and a ;-separated PATH", async () => {
    const calls = [];
    const seen = [false, true];
    const res = await ensureUv({
      platform: "win32",
      home: "C:\\Users\\tester",
      env: { PATH: "C:\\Windows" },
      hasUv: () => seen.shift(),
      spawn: spawnStub([0], calls),
    });
    assert.equal(res.ok, true);
    assert.equal(calls[0].command, "powershell");
    assert.match(res.env.PATH, /^C:\\Users\\tester\\\.local\\bin;/);
  });
});

describe("runStreaming timeout", () => {
  it("kills the process group and settles even if the child never exits", async () => {
    const signals = [];
    const originalKill = process.kill;
    process.kill = (pid, sig) => signals.push({ pid, sig });
    try {
      // A child that ignores signals and never emits exit.
      const stubborn = fakeChild();
      stubborn.pid = 4242;
      const res = await runStreaming("sh", ["/res/install_oss.sh"], {
        spawn: () => stubborn,
        timeoutMs: 10,
        killGraceMs: 10,
      });
      assert.equal(res.timedOut, true);
      // SIGTERM then SIGKILL, both to the negative pid (the group).
      assert.deepEqual(
        signals.map((s) => s.sig),
        ["SIGTERM", "SIGKILL"],
      );
      assert.ok(signals.every((s) => s.pid === -4242));
    } finally {
      process.kill = originalKill;
    }
  });
});
