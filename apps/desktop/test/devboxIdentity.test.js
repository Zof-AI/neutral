"use strict";

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const {
  devboxTarget,
  readDevboxIdentity,
  createDevboxIdentityStore,
  isDevboxAgentContext,
  IDENTITY_START,
  IDENTITY_END,
} = require("../src/devboxIdentity");

const SERVER = "https://account.databricks.com/omnigent?o=123";
const HOST = "a".repeat(32);
const identity = { serverUrl: devboxTarget(SERVER), hostId: HOST };
const daemon = {
  target: "https://account.databricks.com/api/2.0/omnigent",
  server_url: "https://account.databricks.com/api/2.0/omnigent",
  mode: "server",
  process: "online",
  host_status: "online",
  host_id: HOST,
  error: null,
};
const output = (rows) =>
  `connect output\n${IDENTITY_START}\n${JSON.stringify({ daemons: rows })}\n${IDENTITY_END}\n`;

describe("Cloud workspace daemon identity", () => {
  it("captures the live remote daemon and binds the selected workspace", () => {
    assert.deepEqual(readDevboxIdentity(output([daemon]), SERVER), identity);
    assert.notEqual(devboxTarget(SERVER), devboxTarget(SERVER.replace("123", "456")));
    assert.equal(
      devboxTarget("https://account.databricks.com/api/2.0/omnigent/?o=123"),
      devboxTarget(SERVER),
    );
  });

  it("accepts a daemon the CLI matched to the selected workspace through another URL", () => {
    const workspaceHost = "https://dbc-1.cloud.databricks.com/api/2.0/omnigent";
    const sameWorkspace = {
      ...daemon,
      target: workspaceHost,
      server_url: workspaceHost,
      same_workspace_as: daemon.target,
    };
    assert.deepEqual(readDevboxIdentity(output([sameWorkspace]), SERVER), identity);
  });

  it("accepts a daemon target with the requested or a sign-in-resolved ?o=, never another one", () => {
    const withOrg = (org) => ({ ...daemon, target: `${daemon.target}?o=${org}` });
    assert.deepEqual(readDevboxIdentity(output([withOrg("123")]), SERVER), identity);
    const unscoped = "https://account.databricks.com/omnigent";
    assert.deepEqual(readDevboxIdentity(output([withOrg("999")]), unscoped), {
      serverUrl: devboxTarget(unscoped),
      hostId: HOST,
    });
    assert.equal(readDevboxIdentity(output([withOrg("456")]), SERVER), null);
  });

  it("rejects unknown, ambiguous, mismatched, offline and failed status", () => {
    for (const rows of [
      [],
      [daemon, daemon],
      [{ ...daemon, target: "https://other.databricks.com/api/2.0/omnigent" }],
      [
        {
          ...daemon,
          target: "https://other.databricks.com/api/2.0/omnigent",
          same_workspace_as: "https://another.databricks.com/api/2.0/omnigent",
        },
      ],
      [{ ...daemon, server_url: "https://other.databricks.com/api/2.0/omnigent" }],
      [{ ...daemon, process: "offline" }],
      [{ ...daemon, host_status: "offline" }],
      [{ ...daemon, error: "not authenticated" }],
      [{ ...daemon, mode: "local" }],
      [{ ...daemon, host_id: "arca-looking-hostname" }],
    ]) {
      assert.equal(readDevboxIdentity(output(rows), SERVER), null);
    }
    for (const text of [
      "Host daemon already running",
      JSON.stringify({ daemons: [daemon] }),
      `${IDENTITY_START}bad JSON${IDENTITY_END}`,
    ]) {
      assert.equal(readDevboxIdentity(text, SERVER), null);
    }
  });

  it("reports fixed, bounded reasons without disclosing status fields or output", () => {
    const privateText = "https://private.example/token-secret";
    for (const [text, reason] of [
      [privateText, "status markers missing"],
      [`${IDENTITY_START}${privateText}${IDENTITY_END}`, "status could not be parsed"],
      [output([]), "status must contain exactly one daemon"],
      [output([{ ...daemon, error: privateText }]), "daemon status or target not eligible"],
    ]) {
      const reasons = [];
      assert.equal(
        readDevboxIdentity(text, SERVER, (r) => reasons.push(r)),
        null,
      );
      assert.deepEqual(reasons, [reason]);
      assert.ok(reason.length < 80);
    }
    const reasons = [];
    assert.deepEqual(
      readDevboxIdentity(output([daemon]), SERVER, (r) => reasons.push(r)),
      identity,
    );
    assert.deepEqual(reasons, []);
  });

  it("requires recapture after relaunch and keeps a failed reconnect denied", () => {
    const context = { serverTarget: devboxTarget(SERVER), sourceHostId: HOST };
    const gates = { enabled: true, managed: true, serverTarget: SERVER };
    const first = createDevboxIdentityStore();
    first.begin(SERVER)({ ok: true, alreadyRunning: true, identity });
    assert.equal(isDevboxAgentContext(first.get(SERVER), context, gates), true);
    const relaunched = createDevboxIdentityStore();
    assert.equal(isDevboxAgentContext(relaunched.get(SERVER), context, gates), false);
    relaunched.begin(SERVER)({ ok: false });
    assert.equal(isDevboxAgentContext(relaunched.get(SERVER), context, gates), false);
    relaunched.begin(SERVER)({ ok: true, alreadyRunning: true, identity });
    assert.equal(isDevboxAgentContext(relaunched.get(SERVER), context, gates), true);
  });

  it("does not let a stale connect restore identity after a newer unknown or failed run", () => {
    const store = createDevboxIdentityStore();
    const old = store.begin(SERVER);
    const current = store.begin(SERVER);
    old({ ok: true, identity });
    assert.equal(store.get(SERVER), null);
    current({ ok: true, identity });
    assert.deepEqual(store.get(SERVER), identity);
    const failed = store.begin(SERVER);
    assert.equal(store.get(SERVER), null);
    failed({ ok: false, identity });
    assert.equal(store.get(SERVER), null);
    store.begin(SERVER)({ ok: true });
    assert.equal(store.get(SERVER), null);
  });

  it("isolates workspace targets and refuses a result belonging to another target", () => {
    const store = createDevboxIdentityStore();
    store.begin(SERVER)({ ok: true, identity });
    const other = SERVER.replace("123", "456");
    store.begin(other)({ ok: true, identity });
    assert.equal(store.get(other), null);
    assert.deepEqual(store.get(SERVER), identity);
  });

  it("requires main-owned identity, actual source host, and live feature/server gates", () => {
    const context = { serverTarget: devboxTarget(SERVER), sourceHostId: HOST };
    const gates = { enabled: true, managed: true, serverTarget: SERVER };
    assert.equal(isDevboxAgentContext(identity, context, gates), true);
    for (const [id, ctx, gate] of [
      [null, context, gates],
      [identity, null, gates],
      [identity, { ...context, sourceHostId: null }, gates],
      [identity, { ...context, sourceHostId: "b".repeat(32) }, gates],
      [identity, { ...context, serverTarget: devboxTarget(SERVER.replace("123", "456")) }, gates],
      [identity, context, { ...gates, enabled: false }],
      [identity, context, { ...gates, managed: false }],
      [identity, context, { ...gates, serverTarget: SERVER.replace("123", "456") }],
    ]) {
      assert.equal(isDevboxAgentContext(id, ctx, gate), false);
    }
  });
});
