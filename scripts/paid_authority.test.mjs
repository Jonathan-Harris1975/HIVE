import assert from "node:assert/strict";
import { generateKeyPairSync, randomBytes, sign, verify } from "node:crypto";
import { once } from "node:events";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { makePaidAttemptCustody } from "./paid_attempt_custody.mjs";
import { request } from "node:http";
import test from "node:test";
import { makePaidAuthority, makePrivateLeaseServer } from "./paid_authority.mjs";

const NOW = Date.UTC(2026, 11, 20);
const owner = generateKeyPairSync("ed25519");
const signer = generateKeyPairSync("ed25519");
const other = generateKeyPairSync("ed25519");
const EPOCH = "bcd1ac99-6a7b-4bd4-b75c-bb7ae4e88888";
const W = "bcd1ac99-6a7b-4bd4-b75c-bb7ae4e88889";
const G = "bcd1ac99-6a7b-4bd4-b75c-bb7ae4e88887";
const H = "c".repeat(64);
const B = "hive-paid-zdr-custody";
const OKEY = "fixture-openrouter-read-only-key-no-value";
const CKEY = "fixture-cloudflare-read-only-key-no-value";
const TOKEN = "fixture-only-authority-relay-no-real-token";
const grant = { account: "a".repeat(32), bucket: B, epoch: EPOCH, slotCount: 1, opensAtMs: NOW - 5000, closesAtMs: NOW + 60000 };
const binding = { aimsRelease: "b".repeat(40), hiveRelease: "a".repeat(40), aimsDeployment: EPOCH,
  hiveDeployment: W, workspaceId: W, r2AccessKeyId: "d".repeat(32), inferenceKeySha256: H };
const permit = { schema: "hive-paid-authority-permit/v1", binding, grant, approvedAtMs: NOW - 10, expiresAtMs: NOW + 20000,
  providerKeyHash: H, guardrailId: G, admission: { privateMeshVerified: true, soloOperator: true, prepaidNoTopUp: true,
    noOverridesOrAddons: true, rolesVerified: true, exclusiveUnrestorableLedger: true, sufficientStorageAllowance: true,
    operationCeilingExternallyEnforced: true, maxPaidAttemptLeases: 1, reviewDigest: H } };
const fork = (purpose = "release", change = {}) => ({ purpose, challenge: randomBytes(32).toString("base64url"), binding, grant, ...change });
const signal = () => new AbortController().signal;
const actual = {
  workspace: { id: W, slug: "hive-redacted-analysis", is_observability_io_logging_enabled: false,
    is_data_discount_logging_enabled: false, is_observability_broadcast_enabled: false },
  keys: [{ hash: H, disabled: false, limit: 1, limit_reset: "monthly" }],
  assignments: [{ key_hash: H, guardrail_id: G }],
  guardrail: { id: G, workspace_id: W, enforce_zdr_openai: true, enforce_zdr_other: true,
    allow_safety_retention_other: false, allowed_models: ["openai/gpt-oss-120b"], allowed_providers: ["amazon-bedrock"] },
  bucket: { name: B, storage_class: "Standard" }, managed: { enabled: false }, custom: { domains: [] },
  lock: { rules: [{ enabled: true, prefix: `hive-paid-zdr/v1/${EPOCH}/`, condition: { type: "Indefinite" } }] },
};

function setup({ patch = {}, overrides = {}, privateKey = owner.privateKey, clock = NOW, custody } = {}) {
  const bytes = Buffer.from(JSON.stringify({ ...permit, ...patch }), "utf8");
  const cfg = { payload: bytes.toString("base64url"), signature: sign(null, bytes, privateKey).toString("base64url"),
    ownerKey: owner.publicKey.export({ type: "spki", format: "pem" }),
    signer: signer.privateKey.export({ type: "pkcs8", format: "pem" }), hiveRelease: binding.hiveRelease,
    openRouterRead: OKEY, cloudflareRead: CKEY };
  const calls = [];
  let claims = 0;
  const attemptCustody = custody ?? { verify: () => {}, claim: () => ++claims === 1 };
  const issue = makePaidAuthority(cfg, { attemptCustody, now: () => clock, fetchOnce: async (url, init) => {
    calls.push(url);
    const path = new URL(url).pathname;
    const isOpenRouter = url.startsWith("https://openrouter.ai/api/v1/");
    assert.equal(init.redirect, "error");
    assert.equal(init.method, "GET");
    assert.equal(init.headers.Authorization, "Bearer " + (isOpenRouter ? OKEY : CKEY));
    const key = path.endsWith("/assignments/keys") ? "assignments" : path.endsWith("/keys") ? "keys"
      : path.includes("/workspaces/") ? "workspace" : path.includes("/guardrails/") ? "guardrail"
      : path.endsWith("/domains/managed") ? "managed" : path.endsWith("/domains/custom") ? "custom"
      : path.endsWith("/lock") ? "lock" : "bucket";
    const value = Object.hasOwn(overrides, key) ? overrides[key] : actual[key];
    return Response.json(isOpenRouter ? { data: value, total_count: Array.isArray(value) ? value.length : undefined } : { success: true, result: value });
  } });
  return { issue, calls };
}

function unsigned(envelope) {
  const raw = Buffer.from(envelope.payload, "base64url");
  assert.ok(verify(null, raw, signer.publicKey, Buffer.from(envelope.signature, "base64url")));
  return JSON.parse(raw.toString("utf8"));
}

test("authentic scope and both providers' live proofs yield a content-free, challenge-bound lease", async () => {
  const f = setup();
  const req = fork();
  const one = unsigned(await f.issue(req, signal()));
  assert.equal(one.challenge, req.challenge);
  assert.deepEqual(one.binding, binding);
  assert.equal(one.evidence.approvedDedicatedKeyOnly, true);
  assert.equal(one.evidence.checkedAtMs, NOW);
  const two = unsigned(await f.issue(fork("custody"), signal()));
  assert.equal(two.evidence.prefix, `hive-paid-zdr/v1/${EPOCH}/`);
  assert.equal(two.evidence.indefiniteExactPrefixLock, true);
  assert.deepEqual(two.grant, grant);
  assert.ok(!JSON.stringify([one, two]).includes(OKEY));
  assert.equal(f.calls.length, 16);
  await assert.rejects(f.issue(fork("custody"), signal()), /lease unavailable/);
  assert.equal(f.calls.length, 16);
});

test("forged, expired, unmetered and mismatched permits cannot authorize or trigger provider reads", async () => {
  assert.throws(() => setup({ privateKey: other.privateKey }), /lease unavailable/);
  assert.throws(() => setup({ patch: { admission: { ...permit.admission, operationCeilingExternallyEnforced: false } } }), /lease unavailable/);
  const expired = setup({ clock: permit.expiresAtMs });
  await assert.rejects(expired.issue(fork(), signal()), /lease unavailable/);
  assert.deepEqual(expired.calls, []);
  const f = setup();
  for (const bad of [fork(undefined, { text: "must not sign" }), fork("new"), fork("release", { binding: { ...binding, hiveRelease: "f".repeat(40) } }),
    fork("custody", { grant: { ...grant, slotCount: 2 } })]) await assert.rejects(f.issue(bad, signal()), /lease unavailable/);
  assert.deepEqual(f.calls, []);
});

test("logging drift, key mismatch, missing role or modified R2 scope never produce a signature", async () => {
  for (const overrides of [
    { workspace: { ...actual.workspace, is_observability_io_logging_enabled: true } },
    { keys: [{ ...actual.keys[0], limit: 1.1 }] },
    { guardrail: { ...actual.guardrail, enforce_zdr_other: false, enforce_zdr: true } },
    { guardrail: { ...actual.guardrail, enforce_zdr_openai: false } },
    { guardrail: { ...actual.guardrail, allow_safety_retention_other: true } },
    { guardrail: { ...actual.guardrail, allow_safety_retention_other: undefined } },
    { guardrail: { ...actual.guardrail, allow_safety_retention_openai: true } },
    { guardrail: { ...actual.guardrail, enforce_zdr_other: undefined, enforce_zdr_openai: undefined, enforce_zdr: true } },
    { assignments: [] }, { custom: { domains: [{ name: "unapproved.example" }] } },
    { managed: { enabled: true } }, { lock: { rules: [] } }, { bucket: { ...actual.bucket, storage_class: "InfrequentAccess" } },
  ]) await assert.rejects(setup({ overrides }).issue(fork(), signal()), /lease unavailable/);
});

test("more than one key or assignment across the complete listing fails closed even when the first page looks exclusive", async () => {
  const manyKeys = [{ ...actual.keys[0], hash: "a".repeat(64) }, { ...actual.keys[0], hash: "b".repeat(64) }];
  await assert.rejects(setup({ overrides: { keys: manyKeys } }).issue(fork(), signal()), /lease unavailable/);
  const manyAssignments = [{ ...actual.assignments[0] }, { ...actual.assignments[0] }];
  await assert.rejects(setup({ overrides: { assignments: manyAssignments } }).issue(fork(), signal()), /lease unavailable/);
});

test("private HTTP route denies wrong host, wrong bearer and public-like paths before reading evidence", async (t) => {
  const f = setup();
  const server = makePrivateLeaseServer({ issue: f.issue, token: TOKEN, bind: "127.0.0.1", peer: "127.0.0.1" });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(() => { server.closeAllConnections(); server.close(); });
  const send = ({ auth = TOKEN, path = "/ops/redacted-analysis/paid/lease", host = "hive.liable-loreen.internal:18769" } = {}) =>
    new Promise((resolve, reject) => {
      const content = JSON.stringify(fork());
      const req = request({ hostname: "127.0.0.1", port: server.address().port, path, method: "POST",
        headers: { Host: host, Authorization: "Bearer " + auth, "Content-Type": "application/json", "Content-Length": Buffer.byteLength(content) },
      }, (res) => {
        const chunks = [];
        res.on("data", (chunk) => chunks.push(chunk));
        res.on("end", () => resolve({ status: res.statusCode, body: Buffer.concat(chunks).toString() }));
        res.on("error", reject);
      });
      req.on("error", reject);
      req.end(content);
    });
  for (const mismatch of [{ auth: "bad" }, { host: "other" }, { path: "/public" }]) assert.equal((await send(mismatch)).status, 404);
  assert.deepEqual(f.calls, []);
  const accepted = await send();
  assert.equal(accepted.status, 200);
  assert.equal(unsigned(JSON.parse(accepted.body)).purpose, "release");
});

test("real durable exhaustion denies a new authority and does not affect release checks", async (t) => {
  const root = mkdtempSync(join(tmpdir(), "hive-authority-restart-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const epoch = join(root, grant.epoch);
  mkdirSync(epoch, { mode: 0o700 });
  writeFileSync(join(epoch, "grant.json"), JSON.stringify({ ...grant, maxPaidAttemptLeases: 1 }) + "\n", { mode: 0o600 });
  const first = setup({ custody: makePaidAttemptCustody(root, () => true) });
  assert.equal(unsigned(await first.issue(fork("custody"), signal())).purpose, "custody");
  const restarted = setup({ custody: makePaidAttemptCustody(root, () => true) });
  await assert.rejects(restarted.issue(fork("custody"), signal()), /lease unavailable/);
  assert.equal(unsigned(await restarted.issue(fork("release"), signal())).purpose, "release");
  assert.throws(() => setup({ custody: makePaidAttemptCustody(root, () => false) }));
});
