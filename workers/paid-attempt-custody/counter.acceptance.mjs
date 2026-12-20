import assert from "node:assert/strict";
import { randomBytes, randomUUID } from "node:crypto";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { Miniflare } from "miniflare";
import { makePaidAttemptClient } from "../../scripts/paid_attempt_client.mjs";

const CALL = "x".repeat(43), ENROL = "y".repeat(43);
const url = "https://hive-paid-attempts.jonathan-harris.online/v1/attempt-custody/";
const nonce = () => randomBytes(32).toString("base64url");
const fixture = (maxPaidAttemptLeases = 1) => {
  const now = Date.now(), date = new Date(now);
  const monthStart = Date.UTC(date.getUTCFullYear(), date.getUTCMonth());
  const monthEnd = Date.UTC(date.getUTCFullYear(), date.getUTCMonth() + 1);
  return { account: "1".repeat(32), bucket: "hive-paid-zdr-custody", epoch: randomUUID(),
    slotCount: 2, opensAtMs: Math.max(monthStart, now - 1000), closesAtMs: monthEnd, maxPaidAttemptLeases };
};
const options = (persist, counter = "true", enrol = "true") => ({
  scriptPath: fileURLToPath(new URL("./index.mjs", import.meta.url)),
  modules: true, compatibilityDate: "2026-07-30", compatibilityFlags: ["nodejs_compat"],
  durableObjects: { PAID_ATTEMPTS: { className: "PaidAttemptCounter", useSQLite: true } }, durableObjectsPersist: persist,
  bindings: { PAID_ATTEMPT_COUNTER_ENABLED: counter, PAID_ATTEMPT_ENROL_ENABLED: enrol,
    PAID_ATTEMPT_CALL_TOKEN: CALL, PAID_ATTEMPT_ENROL_TOKEN: ENROL },
});
const api = (mf, purpose, data, token = CALL, target = url) => mf.dispatchFetch(target + purpose, {
  method: "POST", headers: { Authorization: "Bearer " + token, "Content-Type": "application/json" },
  body: JSON.stringify(data),
});

test("real SQLite DO commits one concurrent claim and does not reopen on cold restart", async (t) => {
  const storage = await mkdtemp(join(tmpdir(), "hive-counter-do-"));
  let mf = new Miniflare(options(storage));
  t.after(async () => { await mf?.dispose(); await rm(storage, { recursive: true, force: true }); });
  const grant = fixture();
  assert.equal((await api(mf, "claim", { grant, challenge: nonce() })).status, 409);
  assert.equal((await api(mf, "enrol", { grant }, CALL)).status, 404);
  assert.equal((await api(mf, "enrol", { grant }, ENROL)).status, 204);
  assert.equal((await api(mf, "enrol", { grant }, ENROL)).status, 409);
  assert.equal((await api(mf, "enrol", { grant: { ...grant, epoch: randomUUID() } }, ENROL)).status, 409);
  assert.equal((await api(mf, "verify", { grant })).status, 204);
  const hits = await Promise.all(Array.from({ length: 5 }, () => api(mf, "claim", { grant, challenge: nonce() })));
  assert.deepEqual(hits.map((r) => r.status).sort(), [204, 409, 409, 409, 409]);
  for (const r of hits) assert.equal(await r.text(), "");
  await mf.dispose();
  mf = new Miniflare(options(storage, "true", "false"));
  assert.equal((await api(mf, "enrol", { grant }, ENROL)).status, 404);
  assert.equal((await api(mf, "claim", { grant, challenge: nonce() })).status, 409);
  assert.equal((await api(mf, "verify", { grant: { ...grant, maxPaidAttemptLeases: 2 } })).status, 409);
});
test("same challenge cannot spend a second slot; unsigned and content-bearing requests are rejected", async (t) => {
  const mf = new Miniflare(options(false));
  t.after(() => mf.dispose());
  const grant = fixture(2), challenge = nonce();
  assert.equal((await api(mf, "enrol", { grant }, ENROL)).status, 204);
  assert.equal((await api(mf, "claim", { grant, challenge, text: "should never reach custody" })).status, 400);
  assert.equal((await api(mf, "claim", { grant, challenge, text: "x".repeat(2000) })).status, 400);
  assert.equal((await api(mf, "claim", { grant, challenge }, "z".repeat(43))).status, 404);
  assert.equal((await api(mf, "claim", { grant, challenge }, CALL, "https://other.example/v1/attempt-custody/")).status, 404);
  assert.equal((await api(mf, "claim", { grant, challenge })).status, 204);
  assert.equal((await api(mf, "claim", { grant, challenge })).status, 409);
  assert.equal((await api(mf, "claim", { grant, challenge: nonce() })).status, 204);
});
test("counter off switch rejects before enrollment or claiming", async (t) => {
  const mf = new Miniflare(options(false, "false"));
  t.after(() => mf.dispose());
  const grant = fixture();
  assert.equal((await api(mf, "enrol", { grant }, ENROL)).status, 404);
  assert.equal((await api(mf, "claim", { grant, challenge: nonce() })).status, 404);
});

test("exact HIVE client sends only grant metadata and cannot re-use an exhausted claim", async (t) => {
  const mf = new Miniflare(options(false));
  t.after(() => mf.dispose());
  const grant = fixture();
  assert.equal((await api(mf, "enrol", { grant }, ENROL)).status, 204);
  const clientId = "fixture-service-client-id";
  const clientSecret = "fixture-service-client-secret";
  const client = makePaidAttemptClient({ token: CALL, clientId, clientSecret }, async (target, options) => {
    assert.equal(options.redirect, "error");
    assert.equal(options.headers["CF-Access-Client-Id"], clientId);
    assert.equal(options.headers["CF-Access-Client-Secret"], clientSecret);
    const body = JSON.parse(options.body);
    assert.ok(!JSON.stringify(body).includes("not-for-worker"));
    return mf.dispatchFetch(target, options);
  });
  const signal = new AbortController().signal;
  const scoped = { ...grant, text: "not-for-worker" };
  await client("verify", scoped, 1, signal);
  await client("claim", scoped, 1, signal, nonce());
  await assert.rejects(client("claim", scoped, 1, signal, nonce()), /custody unavailable/);
  await assert.rejects(client("enrol", scoped, 1, signal), /custody unavailable/);
});
