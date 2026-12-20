import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { spawnSync } from "node:child_process";
import { timingSafeEqual, createHmac } from "node:crypto";
import test from "node:test";
import { register } from "node:module";
import assert from "node:assert/strict";
import worker, { INSERT_SQL, READ_SQL } from "./worker.mjs";
import { persistVerifiedReceipt, RegistrationUnavailable } from "./producer-binding.mjs";

// Exercise the actual named and default exports through the deployment module.
const shim = "data:text/javascript," + encodeURIComponent(
  "export class WorkerEntrypoint { constructor(ctx, env) { this.ctx = ctx; this.env = env; } }");
register("data:text/javascript," + encodeURIComponent(`
  export function resolve(specifier, context, next) {
    if (specifier === "cloudflare:workers") return { url: ${JSON.stringify(shim)}, shortCircuit: true };
    return next(specifier, context);
  }`), import.meta.url);
const { default: deployedDefault, VaultVerifiedProvenanceRead } = await import("./entrypoint.mjs");

Object.defineProperty(crypto.subtle, "timingSafeEqual", { value: timingSafeEqual });
const INSTANCE = "a".repeat(32), OBJ = "b".repeat(32), DIGEST = "c".repeat(64);
const PRODUCER = "fixture-producer", KID = "fixture-key";
const R = "R".repeat(43), W = "W".repeat(43);
const READ = "https://hive-vault-provenance.example.invalid/v1/verified-ciphertext-provenance";
const WRITE = "https://hive-vault-provenance-writer.internal/v1/record-verified-ciphertext";
const ROOT = new URL(".", import.meta.url);
const schema = readFileSync(new URL("0001_verified_provenance.sql", ROOT), "utf8");
const sql = `
import json, sqlite3, sys
x=json.load(sys.stdin)
with sqlite3.connect(sys.argv[1]) as conn:
  conn.row_factory=sqlite3.Row
  if "schema" in x:
    conn.executescript(x["schema"])
    row=[]
  else:
    row=[dict(v) for v in conn.execute(x["stmt"],x["args"]).fetchall()]
  print(json.dumps(row))
`;
const compact = (doc) => JSON.stringify(Object.fromEntries(Object.keys(doc).sort().map((k) => [k, doc[k]])));
const b64 = (input) => Buffer.from(input).toString("base64url");
const req = (url, token, input, raw = compact(input)) => new Request(url, { method: "POST",
  headers: { Authorization: "Bearer " + token, "Content-Type": "application/json",
    "Content-Length": String(Buffer.byteLength(raw)) }, body: raw });
const time = () => Math.floor(Date.now() / 1000);
const lookup = { instance: INSTANCE, object_id: OBJ };
const expected = { ...lookup, sha256: DIGEST, size_bytes: 280, status: "verified" };

async function fixture(t) {
  const keys = await crypto.subtle.generateKey("Ed25519", true, ["sign", "verify"]);
  const holder = mkdtempSync(join(tmpdir(), "vault-provenance-fixture-"));
  const path = join(holder, "fixture.sqlite");
  t.after(() => rmSync(holder, { recursive: true, force: true }));
  const calls = [];
  function db(query) {
    const cmd = spawnSync("python3", ["-B", "-c", sql, path], {
      input: JSON.stringify(query), encoding: "utf8", timeout: 4000,
    });
    assert.equal(cmd.status, 0, "synthetic SQLite error");
    return JSON.parse(cmd.stdout);
  }
  db({ schema });
  const binding = () => ({ prepare(stmt) {
    assert.ok(stmt === READ_SQL || stmt === INSERT_SQL);
    return { bind(...args) { return {
      async all() {
        calls.push({stmt, args});
        return {success: true, results: db({ stmt, args })};
      },
    }; } };
  } });
  const env = {
    VAULT_PROVENANCE_ENABLED: "1", VAULT_PROVENANCE_PRIVATE_WRITER_ENABLED: "1",
    VAULT_PROVENANCE_INSTANCE: INSTANCE, VAULT_PROVENANCE_PRODUCER: PRODUCER,
    VAULT_PROVENANCE_SIGNER_KID: KID, VAULT_PROVENANCE_PUBLIC_KEY:
      Buffer.from(await crypto.subtle.exportKey("raw", keys.publicKey)).toString("hex"),
    VAULT_PROVENANCE_READER_TOKEN: R, VAULT_PROVENANCE_WRITER_TOKEN: W,
    VAULT_PROVENANCE_READ_HOST: new URL(READ).host, VAULT_VERIFIED_PROVENANCE: binding(),
  };
  const mint = async (overrides = {}, header = {}, sign = keys.privateKey) => {
    const iat = time() - 1;
    const claims = { iss: "hive-vault-private-crypto", aud: "hive-vault-verified-provenance",
      object_id: OBJ, instance: INSTANCE, sha256: DIGEST, size_bytes: 280, status: "sealed_stored_restored",
      iat, exp: iat + 90, producer: PRODUCER, ...overrides };
    const head = { alg: "EdDSA", kid: KID, typ: "hive-vault-provenance+jwt", ...header };
    const material = b64(compact(head)) + "." + b64(compact(claims));
    const signature = await crypto.subtle.sign("Ed25519", sign, Buffer.from(material));
    return material + "." + b64(signature);
  };
  return {env, calls, mint, binding};
}

test("static Worker SQL exactly matches reviewed separate migration statements", () => {
  assert.equal(INSERT_SQL.trim(), readFileSync(new URL("append_verified_provenance.sql", ROOT), "utf8").trim());
  assert.equal(READ_SQL.trim(), readFileSync(new URL("read_verified_provenance.sql", ROOT), "utf8").trim());
});

test("valid signed success inserts once and reports verified metadata only", async (t) => {
  const {env, calls, mint, binding} = await fixture(t);
  const proof = await mint();
  const result = await worker.fetch(req(WRITE, W, {attestation: proof}), env);
  assert.equal(result.status, 201);
  assert.deepEqual(await result.json(), expected);
  assert.equal(result.headers.get("cache-control"), "no-store");
  assert.notEqual(calls[0].args.includes(proof), true);
  assert.notEqual(calls[0].args.includes(W), true);
  const after = {...env, VAULT_VERIFIED_PROVENANCE: binding()};
  const conflicting = await mint({sha256: "d".repeat(64)});
  assert.equal((await worker.fetch(req(WRITE, W, {attestation: conflicting}), after)).status, 409);
  const read = await worker.fetch(req(READ, R, lookup), after);
  assert.equal(read.status, 200);
  assert.deepEqual(await read.json(), expected);
});

test("wrong, unsigned, expired, planned and owner-mode proofs cannot produce provenance", async (t) => {
  const {env, calls, mint} = await fixture(t);
  const wrongKeys = await crypto.subtle.generateKey("Ed25519", true, ["sign", "verify"]);
  const cases = [
    [await mint({}, {}, wrongKeys.privateKey), 401],
    [await mint({status: "planned"}), 400],
    [await mint({producer: "another-producer"}), 400],
    [await mint({instance: "e".repeat(32)}), 400],
    [await mint({size_bytes: 9437185}), 400],
    [await mint({}, {typ: "hive-vault-approval+jwt"}), 400],
    [await mint({}, {alg: "none"}), 400],
    [await mint({iat: time() - 100, exp: time() - 10}), 409],
  ];
  for (const [proof, status] of cases) {
    assert.equal((await worker.fetch(req(WRITE, W, {attestation: proof}), env)).status, status);
  }
  assert.equal(calls.length, 1);
  assert.equal((await worker.fetch(req(READ, R, lookup), env)).status, 404);
});

test("reader never writes, writer never reads and no public writer route or credential fallback", async (t) => {
  const {env, calls, mint} = await fixture(t);
  const input = {attestation: await mint()};
  assert.equal((await worker.fetch(req(WRITE, R, input), env)).status, 401);
  assert.equal((await worker.fetch(req(READ, W, lookup), env)).status, 401);
  assert.equal((await worker.fetch(req(READ.replace("/v1/verified-ciphertext-provenance","/v1/record-verified-ciphertext"), W, input), env)).status, 404);
  assert.equal((await worker.fetch(req(WRITE, W, input), {...env, VAULT_PROVENANCE_PRIVATE_WRITER_ENABLED:"0"})).status, 503);
  assert.equal((await worker.fetch(req(READ, R, lookup), {...env, VAULT_PROVENANCE_WRITER_TOKEN:R})).status, 503);
  assert.equal((await worker.fetch(req(READ, R, lookup), {...env, VAULT_VERIFIED_PROVENANCE:null})).status, 503);
  assert.deepEqual(calls, []);
});

test("malformed evidence and non-canonical records have no database effects", async (t) => {
  const {env, calls} = await fixture(t);
  for (const [url, token, doc, raw] of [
    [READ, R, lookup, ' {"instance":"a","object_id":"b"}'],
    [READ, R, {...lookup, proof:"do-not-accept"}, undefined],
    [WRITE, W, {attestation:"x"}, '{"attestation":"a","attestation":"x"}'],
  ]) assert.equal((await worker.fetch(req(url, token, doc, raw), env)).status, 400);
  assert.deepEqual(calls, []);
});

test("a missing/malformed durable receipt cannot invent success", async (t) => {
  const {env, mint} = await fixture(t);
  const readonly = {...env, VAULT_VERIFIED_PROVENANCE:{prepare:()=>({bind:()=>({all:()=>({success:true,results:[{...expected, sha256:"wrong"}]})})})}};
  assert.equal((await worker.fetch(req(READ,R,lookup), readonly)).status, 503);
  assert.equal((await worker.fetch(req(WRITE,W,{attestation:await mint()}),readonly)).status, 503);
});

test("deployment template has no bindings/routes and both stages default off", () => {
  const raw = readFileSync(new URL("wrangler.jsonc", ROOT), "utf8");
  const cfg = JSON.parse(raw.split("\n").filter((l) => !l.trim().startsWith("//")).join("\n"));
  assert.equal(cfg.workers_dev, false);
  assert.equal(cfg.preview_urls, false);
  assert.equal(cfg.vars.VAULT_PROVENANCE_ENABLED, "0");
  assert.equal(cfg.vars.VAULT_PROVENANCE_PRIVATE_WRITER_ENABLED, "0");
  assert.equal(cfg.vars.VAULT_PROVENANCE_PRIVATE_READER_ENABLED, "0");
  assert.equal(cfg.main, "entrypoint.mjs");
  assert.equal(cfg.services, undefined);
  assert.equal(cfg.routes, undefined);
  assert.equal(cfg.d1_databases, undefined);
});


test("actual private Python/OpenSSL attestor interoperates with the Web Crypto writer", async (t) => {
  const {env} = await fixture(t);
  const py = `
import json, subprocess, time
from provenance_attestation import Attestor, openssl_with_memory
key = subprocess.check_output(["/usr/bin/openssl","genpkey","-algorithm","ED25519","-outform","DER"],timeout=5)
public = openssl_with_memory(key)[-32:].hex()
fixture = Attestor(key, "${INSTANCE}", "${PRODUCER}", "${KID}")
proof = fixture.attest({"object_id":"${OBJ}","sha256":"${DIGEST}","size_bytes":280,"status":"sealed_stored_restored"},int(time.time()))
print(json.dumps({"public":public,"proof":proof}))
`;
  const child = spawnSync("python3", ["-B","-c",py], {cwd:fileURLToPath(new URL("../../", ROOT)),
      encoding:"utf8", timeout:10000});
  assert.equal(child.status, 0, "disposable cross-process Ed25519 fixture failed");
  const output = JSON.parse(child.stdout);
  const bound = {...env, VAULT_PROVENANCE_PUBLIC_KEY:output.public};
  const response = await worker.fetch(req(WRITE,W,{attestation:output.proof}),bound);
  assert.equal(response.status,201);
  assert.deepEqual(await response.json(),expected);
});


const producerKey = "12".repeat(32), requestProof = "91".repeat(32);
async function producerFixture(t) {
  const { env: server, calls, mint } = await fixture(t);
  const binding = { calls: [], fetch(request) {
    this.calls.push({ url: request.url, method: request.method, redirect: request.redirect });
    return worker.fetch(request, server);
  } };
  const env = { VAULT_PRODUCER_PROVENANCE_ENABLED: "1", VAULT_PRODUCER_INSTANCE: INSTANCE,
    VAULT_PRODUCER_RESPONSE_HMAC_HEX: producerKey, VAULT_PRODUCER_PROVENANCE_WRITER_TOKEN: W,
    VAULT_PRODUCER_PROVENANCE_WRITER: binding };
  const respond = async ({ proof, mutateBody = {}, mutateHeaders = {}, status = 201 } = {}) => {
    const raw = compact({ object_id: OBJ, sha256: DIGEST, size_bytes: 280, status: "sealed_stored_restored", ...mutateBody });
    const signature = createHmac("sha256", Buffer.from(producerKey, "hex"))
      .update("hive-vault/private-seal/response/v1\n" + OBJ + "\n" + requestProof + "\n" + raw).digest("hex");
    return new Response(raw, { status, headers: { "content-type": "application/json", "cache-control": "no-store",
      "content-length": String(Buffer.byteLength(raw)), "x-vault-receipt-proof": signature,
      "x-vault-provenance-proof": proof ?? await mint(), ...mutateHeaders } });
  };
  return { env, calls, binding, mint, respond };
}

test("producer binding verifies exact crypto HMAC and obtains real writer insertion before confirmation", async (t) => {
  const { env, binding, calls, respond } = await producerFixture(t);
  const f = async () => persistVerifiedReceipt(env, { jobId: OBJ, requestProof, response: await respond() });
  assert.deepEqual(await f(), expected);
  assert.deepEqual(binding.calls, [{url: WRITE, method: "POST", redirect: "manual"}]);
  assert.equal(calls.length, 1);
  await assert.rejects(f, RegistrationUnavailable);
  assert.equal(binding.calls.length, 2, "only the distinct fixture invocation attempted confirmation");
});

test("unsigned, mismatched, disabled, missing, oversized or malformed evidence never touches the binding", async (t) => {
  const { env, binding, calls, mint, respond } = await producerFixture(t);
  const run = async (response, config = env) => persistVerifiedReceipt(config, { jobId: OBJ, requestProof,
    response: await response });
  await assert.rejects(run(respond({ mutateHeaders: {"x-vault-receipt-proof": "00".repeat(32)} })), RegistrationUnavailable);
  await assert.rejects(run(respond({ proof: await mint({sha256: "e".repeat(64)}) })), RegistrationUnavailable);
  await assert.rejects(run(respond({ proof: "" })), RegistrationUnavailable);
  await assert.rejects(run(respond({ status: 503 })), RegistrationUnavailable);
  await assert.rejects(run(respond({ mutateHeaders: {"content-length":"513"} })), RegistrationUnavailable);
  await assert.rejects(run(respond(), {...env,VAULT_PRODUCER_PROVENANCE_ENABLED:"0"}), RegistrationUnavailable);
  await assert.rejects(run(respond(), {...env,VAULT_PRODUCER_PROVENANCE_WRITER:null}), RegistrationUnavailable);
  assert.deepEqual(binding.calls, []);
  assert.deepEqual(calls, []);
});

test("an uncertain writer outcome does not retry, switch routes or report success", async (t) => {
  const { env, binding, calls, respond } = await producerFixture(t);
  const failingBinding = { async fetch(request) {
    const result = await binding.fetch(request);
    assert.equal(result.status, 201);
    throw Error("synthetic response lost after durable commit");
  } };
  await assert.rejects(persistVerifiedReceipt({...env,VAULT_PRODUCER_PROVENANCE_WRITER:failingBinding},
    { jobId: OBJ, requestProof, response: await respond() }), RegistrationUnavailable);
  assert.equal(binding.calls.length, 1);
  assert.equal(calls.length, 1);
});

const PRIVATE_READ = "https://vault-provenance.internal/v1/verified-ciphertext-provenance";
// Request shape constructed by HIVE-UI entry-producer: content type only,
// unencoded JSON projection and browser/Access identity never forwarded.
function reviewRequest({ url = PRIVATE_READ, method = "POST", doc = lookup, raw = compact(doc), headers = {} } = {}) {
  return new Request(url, { method, headers: { "content-type": "application/json", ...headers },
    body: method === "GET" ? undefined : raw, redirect: "error" });
}
function privateReader(env, enable = { VAULT_PROVENANCE_PRIVATE_READER_ENABLED: "1" }) {
  return new VaultVerifiedProvenanceRead({}, { ...env, ...enable });
}
async function assertUnavailable(result, status) {
  assert.equal(result.status, status);
  assert.equal(result.headers.get("cache-control"), "no-store");
  assert.deepEqual(await result.json(), {status: "unavailable"});
}
test("named read returns only verified custody; replay is metadata-only and default replay denied", async (t) => {
  const { env, calls, mint, binding } = await fixture(t);
  assert.equal(deployedDefault, worker);
  const proof = await mint({size_bytes: 9437184});
  assert.equal((await deployedDefault.fetch(req(WRITE,W,{attestation:proof}), env)).status, 201);
  const restarted = {...env, VAULT_VERIFIED_PROVENANCE: binding()};
  for (const current of [env, restarted]) {
    const response = await privateReader(current).fetch(reviewRequest());
    assert.equal(response.status, 200);
    assert.equal(response.headers.get("cache-control"), "no-store");
    assert.deepEqual(await response.json(), {...expected,size_bytes:9437184});
  }
  await assertUnavailable(await deployedDefault.fetch(reviewRequest(), {...env, VAULT_PROVENANCE_PRIVATE_READER_ENABLED:"1"}),404);
  await assertUnavailable(await deployedDefault.fetch(req(PRIVATE_READ,R,lookup),env),404);
  assert.deepEqual(calls.map(({stmt})=>stmt), [INSERT_SQL,READ_SQL,READ_SQL]);
  assert.deepEqual(calls[1].args, [INSTANCE,OBJ]);
  assert.equal((await deployedDefault.fetch(req(WRITE,W,{attestation:proof}), env)).status,409);
});

test("named read is independently disabled and wrong bindings do no D1 work", async (t) => {
  const { env, calls } = await fixture(t);
  for (const variant of [{}, {VAULT_PROVENANCE_PRIVATE_READER_ENABLED:"true"},
    {VAULT_PROVENANCE_PRIVATE_READER_ENABLED:"0"},
    {VAULT_PROVENANCE_PRIVATE_READER_ENABLED:"1",VAULT_PROVENANCE_ENABLED:"0"},
    {VAULT_PROVENANCE_PRIVATE_READER_ENABLED:"1",VAULT_PROVENANCE_INSTANCE:"broken"},
    {VAULT_PROVENANCE_PRIVATE_READER_ENABLED:"1",VAULT_VERIFIED_PROVENANCE:null}]) {
    await assertUnavailable(await privateReader(env,variant).fetch(reviewRequest()),503);
  }
  assert.deepEqual(calls, []);
});

test("named read rejects other methods, origins, paths, query and public or writer URLs before D1", async (t) => {
  const { env, calls } = await fixture(t);
  const reader = privateReader(env);
  for (const testCase of [{method:"GET"}, {method:"PUT"}, {method:"OPTIONS"},
    {url:PRIVATE_READ+"?unused=1"}, {url:PRIVATE_READ+"#fragment"}, {url:PRIVATE_READ+"/"},
    {url:PRIVATE_READ.replace("https:", "http:")}, {url:PRIVATE_READ.replace(".internal", ".example.invalid")},
    {url:READ}, {url:WRITE}]) {
    await assertUnavailable(await reader.fetch(reviewRequest(testCase)),404);
  }
  assert.deepEqual(calls, []);
});

test("named read rejects forwarding browser headers, other credentials and noncanonical or oversized data", async (t) => {
  const { env, calls } = await fixture(t);
  const reader = privateReader(env);
  for (const testCase of [
    ...Object.entries({"cookie":"sid=synthetic","origin":"https://example.invalid","referer":"https://example.invalid/",
      "authorization":"Bearer fixture","cf-access-jwt-assertion":"fixture","cf-access-client-id":"fixture",
      "cf-access-client-secret":"fixture","range":"bytes=0-1","content-encoding":"gzip",
      "transfer-encoding":"chunked","sec-fetch-mode":"navigate","content-length":"1",
      "content-type":"text/plain"}).map(([k,v])=>({headers:{[k]:v}})),
    {doc:{...lookup,instance:"d".repeat(32)}}, {doc:{...lookup,object_id:"d".repeat(31)+"x"}},
    {doc:{...lookup,approval_proof:"not-a-read"}}, {doc:{attestation:"not-a-read"}},
    {raw:compact(lookup)+" "}, {raw:JSON.stringify({object_id:OBJ,instance:INSTANCE})},
    {raw:" ".repeat(4097)}, {raw:compact(lookup).slice(1)},
    {raw:'{"instance":"'+INSTANCE+'","instance":"'+INSTANCE+'","object_id":"'+OBJ+'"}'},
  ]) {
    await assertUnavailable(await reader.fetch(reviewRequest(testCase)),400);
  }
  assert.deepEqual(calls, []);
});

test("synthetic storage failures and bad rows never invent custody or leak extra fields", async (t) => {
  const { env, calls } = await fixture(t);
  await assertUnavailable(await privateReader(env).fetch(reviewRequest()),404);
  assert.deepEqual(calls,[{stmt:READ_SQL,args:[INSTANCE,OBJ]}]);
  for (const invalid of [{...expected,instance:"d".repeat(32)}, {...expected,object_id:"d".repeat(32)},
    {...expected,sha256:"malformed"}, {...expected,size_bytes:0}, {...expected,size_bytes:9437185}]) {
    const wrong = {prepare:()=>({bind:()=>({all:()=>({success:true,results:[invalid]})})})};
    await assertUnavailable(await privateReader({...env,VAULT_VERIFIED_PROVENANCE:wrong}).fetch(reviewRequest()),503);
  }
  const projected = {prepare:()=>({bind:()=>({all:()=>({success:true,results:[{...expected,private_hint:"not exposed"}]})})})};
  const result = await privateReader({...env,VAULT_VERIFIED_PROVENANCE:projected}).fetch(reviewRequest());
  assert.equal(result.status,200);
  assert.deepEqual(await result.json(),expected);
});
