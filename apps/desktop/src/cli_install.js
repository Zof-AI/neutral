"use strict";

/**
 * In-app CLI install. Once zof-neutral is on PyPI, `installCli` runs
 * `uv tool install zof-neutral`; until then it only shows the source steps.
 * Nothing is installed over SSH.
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

/** uv's official installers. */
const UV_INSTALLER = "curl -LsSf https://astral.sh/uv/install.sh | sh";
const UV_INSTALLER_WINDOWS = "irm https://astral.sh/uv/install.ps1 | iex";

/** The published package; its PyPI JSON page answers 404 until the first release. */
const PACKAGE_NAME = "zof-neutral";
const PYPI_JSON_URL = `https://pypi.org/pypi/${PACKAGE_NAME}/json`;
const PACKAGE_INSTALL_COMMAND = `uv tool install ${PACKAGE_NAME}`;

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
        // Windows has no process groups, and detached there opens a console window.
        detached: process.platform !== "win32",
        windowsHide: true,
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
  const platform = deps.platform ?? process.platform;
  const hasUv = deps.hasUv || ((e) => commandExists("uv", e, platform));
  if (hasUv(env)) return { ok: true, env };
  onOutput("Installing uv (required by the Neutral installer)…\n");
  const [shell, shellArgs] =
    platform === "win32"
      ? ["powershell", ["-NoProfile", "-ExecutionPolicy", "ByPass", "-Command", UV_INSTALLER_WINDOWS]]
      : ["sh", ["-c", UV_INSTALLER]];
  const run = await runStreaming(shell, shellArgs, {
    spawn: deps.spawn,
    onOutput,
    env,
    timeoutMs: 5 * 60 * 1000,
  });
  // uv's installer drops the binary in ~/.local/bin (or ~/.cargo/bin) and wires
  // PATH only for future shells; add those dirs to the env we hand to the
  // re-check and the installer.
  const augmented = withUvDirs(env, deps.home ?? os.homedir(), platform);
  if (run.code !== 0 || !hasUv(augmented)) {
    return {
      ok: false,
      error:
        "Couldn't install uv, which the Neutral installer requires. " +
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
function withUvDirs(env, home, platform = process.platform) {
  const p = platform === "win32" ? path.win32 : path.posix;
  const dirs = [p.join(home, ".local", "bin"), p.join(home, ".cargo", "bin")];
  const current = env.PATH ? env.PATH.split(p.delimiter) : [];
  const merged = [...dirs.filter((d) => !current.includes(d)), ...current];
  return { ...env, PATH: merged.join(p.delimiter) };
}

/**
 * True when `name` resolves on PATH, using `env` (so a PATH augmented with uv's
 * install dirs is honored).
 *
 * @param {string} name
 * @param {NodeJS.ProcessEnv} [env]
 * @returns {boolean}
 */
function commandExists(name, env = process.env, platform = process.platform) {
  const [command, args] =
    platform === "win32" ? ["where", [name]] : ["/bin/sh", ["-c", `command -v ${name}`]];
  try {
    require("node:child_process").execFileSync(command, args, {
      stdio: "ignore",
      env,
    });
    return true;
  } catch {
    return false;
  }
}

/** README quick-start source install, from the Neutral repo. */
const INSTALL_DOCS_URL = "https://github.com/Zof-AI/neutral#quick-start";

const SOURCE_INSTALL_COMMAND =
  "git clone https://github.com/Zof-AI/neutral.git && cd neutral && uv sync --extra all --group dev";

/**
 * True when PyPI has published the package. Any network error or non-200 answer
 * counts as "not yet", so the app falls back to the source steps.
 *
 * @param {{ fetch?: typeof fetch, timeoutMs?: number }} [deps]
 * @returns {Promise<boolean>}
 */
async function packageOnPyPI(deps = {}) {
  const fetchFn = deps.fetch ?? globalThis.fetch;
  try {
    const res = await fetchFn(PYPI_JSON_URL, {
      method: "HEAD",
      signal: AbortSignal.timeout(deps.timeoutMs ?? 5000),
    });
    return res.status === 200;
  } catch {
    return false;
  }
}

/** The source steps, shown when the package can't be installed from PyPI. */
function sourceSteps(onOutput, reason) {
  const errorMessage = reason;
  const errorAction =
    `In a terminal, run: ${SOURCE_INSTALL_COMMAND}. ` +
    "Then set the CLI path to neutral/.venv/bin/zof-neutral.";
  onOutput(`${errorMessage}\n${errorAction}\n`);
  return { ok: false, error: `${errorMessage} ${errorAction}`, errorMessage, errorAction };
}

/**
 * Install the Neutral CLI with `uv tool install zof-neutral` when PyPI has it,
 * installing uv first if needed. Before the first release it only shows the
 * source steps and runs nothing.
 *
 * @param {{
 *   onOutput?: (text: string) => void,
 *   isPublished?: () => Promise<boolean>,
 *   spawn?: typeof spawn,
 *   hasUv?: (env: NodeJS.ProcessEnv) => boolean,
 *   env?: NodeJS.ProcessEnv,
 *   home?: string,
 *   platform?: NodeJS.Platform,
 * }} [deps]
 * @returns {Promise<{ ok: boolean, error?: string, errorMessage?: string, errorAction?: string }>}
 */
async function installCli(deps = {}) {
  const onOutput = deps.onOutput || (() => {});
  const isPublished = deps.isPublished ?? (() => packageOnPyPI());
  if (!(await isPublished())) {
    return sourceSteps(onOutput, "Neutral isn't on PyPI yet, so it installs from source.");
  }
  const uv = await ensureUv(deps);
  if (!uv.ok) {
    return { ok: false, error: uv.error, errorMessage: uv.error, errorAction: "" };
  }
  onOutput(`Running: ${PACKAGE_INSTALL_COMMAND}\n`);
  const run = await runStreaming("uv", ["tool", "install", PACKAGE_NAME], {
    spawn: deps.spawn,
    onOutput,
    env: uv.env,
  });
  if (run.code === 0) return { ok: true };
  const errorMessage = run.timedOut
    ? "Installing Neutral took too long and was stopped."
    : "Installing Neutral didn't finish; the output above says why.";
  const errorAction = `In a terminal, run: ${PACKAGE_INSTALL_COMMAND}. Or set the CLI path by hand.`;
  return { ok: false, error: `${errorMessage} ${errorAction}`, errorMessage, errorAction };
}

module.exports = {
  INSTALL_TIMEOUT_MS,
  SOURCE_INSTALL_COMMAND,
  INSTALL_DOCS_URL,
  runStreaming,
  UV_INSTALLER,
  PACKAGE_INSTALL_COMMAND,
  ensureUv,
  installCli,
  packageOnPyPI,
};
