import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { spawnSync } from "node:child_process";
import { timingSafeEqual } from "node:crypto";
import { test } from "node:test";
import assert from "node:assert/strict";
import worker, { CLAIM_SQL } from "./worker.mjs";

Object.defineProperty(crypto.subtle, "timingSafeEqual", { value: timingSafeEqual });
const A = "a".repeat(32);
const B = "b".repeat(32);
const C = "c".repeat(32);
const D = "d".repeat(64);
const token = "A".repeat(43);
const host = "vault-claims.example.invalid";
const at = Math.floor(Date.now() / 1000);
const data = { expires_at: at + 590, grant: B, instance: A, issued_at: at - 2,
  object_id: C, sha256: D, size_bytes: 315 };
const migration = readFileSync(new URL("./0001_export_claims.sql", import.meta.url), "utf8");

const sql = `
import json, sqlite3, sys
job = json.load(sys.stdin)
with sqlite3.connect(sys.argv[1]) as conn:
    conn.row_factory = sqlite3.Row
    if "migration" in job:
        conn.executescript(job["migration"])
        conn.execute("CREATE TABLE unaffected (k INTEGER NOT NULL)")
        conn.execute("INSERT INTO unaffected VALUES (99)")
        rows = []
    else:
        rows = [dict(x) for x in conn.execute(job["sql"], job["params"]).fetchall()]
    print(json.dumps(rows))
`;

function setup(t) {
  const base = mkdtempSync(join(tmpdir(), "hive-export-claims-"));
  t.after(() => rmSync(base, { recursive: true, force: true }));
  const path = join(base, "isolated.db");
  const calls = [];
  function exec(dbInput) {
    const result = spawnSync("python3", ["-B", "-c", sql, path], {
      input: JSON.stringify(dbInput), encoding: "utf8", timeout: 3000,
    });
    assert.equal(result.status, 0, "SQLite fixture call failed");
    return JSON.parse(result.stdout);
  }
  exec({ migration });
  const bindNew = () => ({ prepare(stmt) {
    assert.equal(stmt, CLAIM_SQL);
    return { bind(...params) {
      calls.push(params);
      return { async all() { return { success: true, results: exec({ sql: stmt, params }) }; } };
    } };
  } });
  return {
    env: {
      VAULT_EXPORT_CLAIMS_ENABLED: "1", VAULT_EXPORT_CLAIM_HOST: host,
      VAULT_EXPORT_INSTANCE_ID: A, VAULT_EXPORT_CALLER_TOKEN: token,
      VAULT_EXPORT_LEDGER: bindNew(),
    }, exec, calls, bindNew,
  };
}

function req({ meta = data, raw = JSON.stringify(meta), auth = `Bearer ${token}`,
  url = `https://${host}/v1/export-claims`, method = "POST", headers = {} } = {}) {
  return new Request(url, {
    method,
    headers: { "authorization": auth, "content-type": "application/json",
      "content-length": String(Buffer.byteLength(raw)), ...headers },
    ...(method !== "GET" && { body: raw }),
  });
}

test("fixed Worker statement is the checked-in protected query", () => {
  assert.equal(CLAIM_SQL.trim(), readFileSync(new URL("./claim_export.sql", import.meta.url), "utf8").trim());
});

test("exact metadata claim; durable replay denied after binding restart; no other table touched", async (t) => {
  const { env, exec, calls, bindNew } = setup(t);
  const result = await worker.fetch(req(), env);
  assert.equal(result.status, 201);
  assert.equal(result.headers.get("Cache-Control"), "no-store");
  assert.equal(result.headers.has("access-control-allow-origin"), false);
  const receipt = await result.json();
  assert.ok(receipt.claimed_at >= data.issued_at && receipt.claimed_at < data.expires_at);
  assert.deepEqual(receipt, {
    claimed_at: receipt.claimed_at, grant: B, instance: A,
    object_id: C, sha256: D, size_bytes: 315,
  });
  assert.deepEqual(calls[0], [A, B, C, D, 315, data.issued_at, data.expires_at]);
  assert.equal((await worker.fetch(req(), { ...env, VAULT_EXPORT_LEDGER: bindNew() })).status, 409);
  assert.equal((await worker.fetch(req({ meta: { ...data, object_id: "f".repeat(32) } }), env)).status, 409);
  assert.deepEqual(exec({ sql: "SELECT k FROM unaffected", params: [] }), [{ k: 99 }]);
});

test("db clock rejects expired/future grants", async (t) => {
  const { env, calls } = setup(t);
  for (const [issued_at, expires_at] of [[at - 510, at - 2], [at + 50, at + 60]]) {
    assert.equal((await worker.fetch(req({ meta: { ...data, issued_at, expires_at } }), env)).status, 409);
  }
  assert.equal(calls.length, 2);
});

test("disabled, alternate host, forgeable Access header, wrong roles and wrong routes do not touch D1", async (t) => {
  const { env, calls } = setup(t);
  for (const [request, config, status] of [
    [req(), { ...env, VAULT_EXPORT_CLAIMS_ENABLED: "0" }, 503],
    [req(), { ...env, VAULT_EXPORT_LEDGER: null }, 503],
    [req(), { ...env, VAULT_EXPORT_CLAIM_HOST: "fake.workers.dev" }, 503],
    [req({ auth: "Bearer fixture-transport-role" }), env, 401],
    [req({ auth: "", headers: { "cf-access-authenticated-user-email": "trusted@example.invalid" } }), env, 401],
    [req({ url: "https://vault-claims.example.invalid.evil.invalid/v1/export-claims" }), env, 404],
    [req({ url: `https://${host}/v1/export-claims?object=other` }), env, 404],
    [req({ url: `https://${host}/v1/ingestion-claims` }), env, 404],
    [req({ method: "GET" }), env, 404],
  ]) assert.equal((await worker.fetch(request, config)).status, status);
  assert.deepEqual(calls, []);
});

test("malformed, duplicate, overlong, wrong-instance or unsupported metadata never touches D1", async (t) => {
  const { env, calls } = setup(t);
  const duplicate = JSON.stringify(data).replace('"grant":', `"grant":"${B}","grant":`);
  for (const [request, status] of [
    [req({ raw: duplicate }), 400],
    [req({ raw: " " + JSON.stringify(data) }), 400],
    [req({ meta: { ...data, permit: "not-allowed" } }), 400],
    [req({ meta: { ...data, instance: "5".repeat(32) } }), 400],
    [req({ meta: { ...data, sha256: "g".repeat(64) } }), 400],
    [req({ meta: { ...data, size_bytes: 34603009 } }), 400],
    [req({ meta: { ...data, expires_at: data.issued_at + 601 } }), 400],
    [req({ headers: { "content-length": "1" } }), 413],
    [req({ headers: { "content-length": "9999" } }), 413],
    [req({ headers: { "Content-Type": "text/plain" } }), 400],
    [req({ headers: { "Content-Encoding": "gzip" } }), 400],
  ]) assert.equal((await worker.fetch(request, env)).status, status);
  assert.deepEqual(calls, []);
});

test("ambiguous or mismatched D1 responses deny without leaking particulars", async (t) => {
  const { env } = setup(t);
  const row = { instance_id: A, grant_id: B, object_id: C, ciphertext_sha256: D,
    ciphertext_bytes: 315, claimed_at: at };
  let result;
  let attempts = 0;
  env.VAULT_EXPORT_LEDGER = {
    prepare() { return { bind() { return { async all() { attempts++;
      if (result instanceof Error) throw result;
      return result;
    } }; } }; },
  };
  for (result of [{ success: false, results: [row] }, { success: true, results: [row, row] },
    { success: true, results: [{ ...row, object_id: "5".repeat(32) }] },
    { success: true, results: [{ ...row, claimed_at: data.expires_at }] },
    new Error("no credential or full receipt should be visible")]) {
    const response = await worker.fetch(req(), env);
    assert.equal(response.status, 503);
    assert.deepEqual(await response.json(), { error: "claim-unavailable" });
  }
  assert.equal(attempts, 5);
});

test("deployment template is default off, has no route/binding and disables every preview URL", () => {
  const raw = readFileSync(new URL("./wrangler.jsonc", import.meta.url), "utf8");
  const cfg = JSON.parse(raw.split("\n").filter((line) => !line.trim().startsWith("//")).join("\n"));
  assert.equal(cfg.workers_dev, false);
  assert.equal(cfg.preview_urls, false);
  assert.equal(cfg.vars.VAULT_EXPORT_CLAIMS_ENABLED, "0");
  assert.equal(cfg.routes, undefined);
  assert.equal(cfg.d1_databases, undefined);
});
