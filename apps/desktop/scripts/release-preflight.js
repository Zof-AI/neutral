#!/usr/bin/env node
// Gate for the release workflow: says which signing is configured (names only,
// never values) and stops a release that would ship unsigned or mis-tagged.
//   node scripts/release-preflight.js --plan --ref <github.ref>
//   node scripts/release-preflight.js --platform mac|win|linux --ref <ref> [--require-signing]
//   node scripts/release-preflight.js --feed

const fs = require("node:fs");
const {
  FEED_ENV,
  isPublishRef,
  missingEnv,
  releaseProblems,
  signingStatus,
} = require("../build/releaseConfig");
const { version } = require("../package.json");

function parseArgs(argv) {
  const args = { plan: false, feed: false, requireSigning: false, platform: null, ref: "" };
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === "--plan") args.plan = true;
    else if (arg === "--feed") args.feed = true;
    else if (arg === "--require-signing") args.requireSigning = true;
    else if (arg === "--platform") args.platform = argv[++i];
    else if (arg === "--ref") args.ref = argv[++i] ?? "";
    else throw new Error(`Unknown argument ${arg}`);
  }
  return args;
}

function run(argv, env, out = console) {
  const args = parseArgs(argv);
  const outputs = {};
  let problems;
  if (args.feed) {
    const missing = missingEnv(FEED_ENV, env);
    problems = missing.length
      ? [`The update feed is not configured; missing ${missing.join(", ")}.`]
      : [];
  } else if (args.plan) {
    problems = releaseProblems({ ref: args.ref, version });
    outputs.publish = String(isPublishRef(args.ref));
    outputs.version = version;
    out.log(
      `Version ${version}; ${outputs.publish === "true" ? "publishes to the update feed" : "builds only, publishes nothing"}.`,
    );
  } else {
    problems = releaseProblems({ ...args, env, version });
    const status = signingStatus(args.platform, env);
    outputs.signed = String(status.signed);
    out.log(`${args.platform}: ${status.signed ? "signing configured" : "unsigned"}.`);
    if (!status.signed && !status.partial && status.missing.length && problems.length === 0) {
      out.log(
        `::warning::${args.platform} build is unsigned (not a release); missing ${status.missing.join(", ")}.`,
      );
    }
  }
  for (const problem of problems) out.log(`::error::${problem}`);
  return { ok: problems.length === 0, outputs };
}

if (require.main === module) {
  let result;
  try {
    result = run(process.argv.slice(2), process.env);
  } catch (error) {
    console.log(`::error::${error.message}`);
    process.exit(1);
  }
  if (process.env.GITHUB_OUTPUT) {
    const lines = Object.entries(result.outputs).map(([key, value]) => `${key}=${value}\n`);
    fs.appendFileSync(process.env.GITHUB_OUTPUT, lines.join(""));
  }
  process.exit(result.ok ? 0 : 1);
}

module.exports = { parseArgs, run };
