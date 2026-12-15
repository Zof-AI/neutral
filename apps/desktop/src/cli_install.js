"use strict";

/**
 * In-app CLI install. Zof Neutral installs from source, so `installCli` only shows
 * the steps, and nothing is installed over SSH either.
 *
 * The login-shell PATH is already merged into process.env.PATH at startup (see
 * main.js), so spawned children see ~/.local/bin, Homebrew, etc. This module is
 * main-process-free: the spawn is injected so it's unit-testable without a real
 * shell or network.
 */

const { spawn } = require("node:child_process");
const os = require("node:os");
const path = require("node:path");

/** Installing pulls uv + a Python toolchain + the package; give it minutes. */
const INSTALL_TIMEOUT_MS = 10 * 60 * 1000;

/** uv's official installer. */
const UV_INSTALLER = "curl -LsSf https://astral.sh/uv/install.sh | sh";

/**
 * Run a command to completion, streaming combined output line-ish chunks to
 * `onOutput`. Never rejects — resolves `{ code }` (null on signal/timeout).
 *
 * @param {string} command
 * @param {string[]} args
 * @param {{
 *   spawn?: typeof spawn,
 *   onOutput?: (text: string) => void,
 *   timeoutMs?: number,
 * }} [deps]
 * @returns {Promise<{ code: number | null, timedOut: boolean }>}
 */
function runStreaming(command, args, deps = {}) {
  const spawnFn = deps.spawn || spawn;
  const onOutput = deps.onOutput || (() => {});
  const timeoutMs = deps.timeoutMs ?? INSTALL_TIMEOUT_MS;
  // Grace between SIGTERM and the hard SIGKILL escalation on timeout.
  const killGraceMs = deps.killGraceMs ?? 5000;
  return new Promise((resolve) => {
    let child;
    try {
      // `detached` puts the child in its own process group so we can signal the
      // whole tree (kill(-pid)) — the installer spawns uv/curl subprocesses that
      // a bare child.kill() would leave running past a timeout.
      child = spawnFn(command, args, {
        stdio: ["ignore", "pipe", "pipe"],
        detached: true,
        env: deps.env ?? process.env,
      });
    } catch (error) {
      onOutput(`Failed to start: ${error.message}\n`);
      resolve({ code: null, timedOut: false });
      return;
    }
    let settled = false;
    const settle = (result) => {
      if (settled) return;
      settled = true;
      resolve(result);
    };
    // Signal the child's whole process group; fall back to the lone child if the
    // group send fails (e.g. no pid, or the injected fake in tests).
    const killTree = (signal) => {
      try {
        if (typeof child.pid === "number") process.kill(-child.pid, signal);
        else child.kill(signal);
      } catch {
        try {
          child.kill(signal);
        } catch {
          // Already gone.
        }
      }
    };
    let timedOut = false;
    let killTimer;
    const timer = setTimeout(() => {
      timedOut = true;
      killTree("SIGTERM");
      // A signal-resistant process must not keep the operation pending: escalate
      // to SIGKILL, then settle regardless so the caller isn't stuck past the
      // deadline even if no exit event ever arrives.
      // Not unref'd: this timer must fire to escalate + settle a wedged child.
      killTimer = setTimeout(() => {
        killTree("SIGKILL");
        settle({ code: null, timedOut: true });
      }, killGraceMs);
    }, timeoutMs);
    const finish = (result) => {
      clearTimeout(timer);
      clearTimeout(killTimer);
      settle(result);
    };
    child.stdout?.on("data", (chunk) => onOutput(String(chunk)));
    child.stderr?.on("data", (chunk) => onOutput(String(chunk)));
    child.on("error", (error) => {
      onOutput(`Error: ${error.message}\n`);
      finish({ code: null, timedOut });
    });
    child.on("exit", (code) => finish({ code, timedOut }));
  });
}

/**
 * Ensure `uv` is available, installing it via the official one-liner when
 * missing.
 *
 * @param {{
 *   spawn?: typeof spawn,
 *   onOutput?: (text: string) => void,
 *   hasUv?: () => boolean,
 * }} [deps]
 * @returns {Promise<{ ok: boolean, error?: string }>}
 */
async function ensureUv(deps = {}) {
  const onOutput = deps.onOutput || (() => {});
  // Resolve uv against the env we'll actually use (PATH may have been augmented
  // with uv's install dirs after a fresh install — the app's own PATH won't
  // pick those up mid-run).
  const env = deps.env ?? process.env;
  const hasUv = deps.hasUv || ((e) => commandExists("uv", e));
  if (hasUv(env)) return { ok: true, env };
  onOutput("Installing uv (required by the Zof Neutral installer)…\n");
  const run = await runStreaming("sh", ["-c", UV_INSTALLER], {
    spawn: deps.spawn,
    onOutput,
    env,
    timeoutMs: 5 * 60 * 1000,
  });
  // uv's installer drops the binary in ~/.local/bin (or ~/.cargo/bin) and wires
  // PATH only for future shells; add those dirs to the env we hand to the
  // re-check and the installer.
  const augmented = withUvDirs(env, deps.home ?? os.homedir());
  if (run.code !== 0 || !hasUv(augmented)) {
    return {
      ok: false,
      error:
        "Couldn't install uv, which the Zof Neutral installer requires. " +
        "Install it from https://docs.astral.sh/uv/getting-started/installation/ and try again.",
    };
  }
  return { ok: true, env: augmented };
}

/**
 * A copy of `env` with uv's well-known install dirs prepended to PATH, so a
 * just-installed uv (and the zof-neutral binaries it later drops) resolve for the
 * rest of this run even if the app's launch PATH omitted them.
 *
 * @param {NodeJS.ProcessEnv} env
 * @param {string} home
 * @returns {NodeJS.ProcessEnv}
 */
function withUvDirs(env, home) {
  const dirs = [path.join(home, ".local", "bin"), path.join(home, ".cargo", "bin")];
  const current = env.PATH ? env.PATH.split(":") : [];
  const merged = [...dirs.filter((d) => !current.includes(d)), ...current];
  return { ...env, PATH: merged.join(":") };
}

/**
 * True when `name` resolves on PATH, using `env` (so a PATH augmented with uv's
 * install dirs is honored).
 *
 * @param {string} name
 * @param {NodeJS.ProcessEnv} [env]
 * @returns {boolean}
 */
function commandExists(name, env = process.env) {
  try {
    require("node:child_process").execFileSync("/bin/sh", ["-c", `command -v ${name}`], {
      stdio: "ignore",
      env,
    });
    return true;
  } catch {
    return false;
  }
}

/** README quick-start source install, from the Zof Neutral repo. */
const INSTALL_DOCS_URL = "https://github.com/Zof-AI/zof-neutral#quick-start";

const SOURCE_INSTALL_COMMAND =
  "git clone https://github.com/Zof-AI/zof-neutral.git && cd zof-neutral && uv sync --extra all --group dev";

/**
 * Show how to install the Zof Neutral CLI. It installs from source, so nothing is
 * run here; resolves a non-ok result whose message carries the steps.
 *
 * @param {{ onOutput?: (text: string) => void }} [deps]
 * @returns {Promise<{ ok: boolean, error: string, errorMessage: string, errorAction: string }>}
 */
async function installCli(deps = {}) {
  const onOutput = deps.onOutput || (() => {});
  const errorMessage = "Zof Neutral installs from source, so the app doesn't run an installer.";
  const errorAction =
    `In a terminal, run: ${SOURCE_INSTALL_COMMAND}. ` +
    "Then set the CLI path to zof-neutral/.venv/bin/zof-neutral.";
  onOutput(`${errorMessage}\n${errorAction}\n`);
  return { ok: false, error: `${errorMessage} ${errorAction}`, errorMessage, errorAction };
}

module.exports = {
  INSTALL_TIMEOUT_MS,
  SOURCE_INSTALL_COMMAND,
  INSTALL_DOCS_URL,
  runStreaming,
  UV_INSTALLER,
  ensureUv,
  installCli,
};
