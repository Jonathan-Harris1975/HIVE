import { createPrivateKey, createPublicKey, sign, timingSafeEqual, verify } from "node:crypto";
import { createServer } from "node:http";
import { isIPv4 } from "node:net";
import { networkInterfaces } from "node:os";
import { fileURLToPath } from "node:url";
import { makePaidAttemptClient } from "./paid_attempt_client.mjs";

const PORT = 18769;
const HOST = "hive.liable-loreen.internal";
const PATH = "/ops/redacted-analysis/paid/lease";
const WORKSPACE = "hive-redacted-analysis";
const BUCKET = "hive-paid-zdr-custody";
const UUID = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;
const HEX = /^[a-f0-9]{64}$/;
const ACCOUNT = /^[a-f0-9]{32}$/;
const SHA = /^[a-f0-9]{40}$/;
const TOKEN = /^[A-Za-z0-9_-]{32,256}$/;
const BASE = /^[A-Za-z0-9_-]+$/;
const APPROVAL = "hive-paid-authority-permit/v2";
const ATTESTATION = "hive-paid-online-attestation/v1";
const MAX_PERMIT_MS = 3_600_000;
const invalid = () => new Error("lease unavailable");
const int = Number.isSafeInteger;
const own = (v, keys) => v && typeof v === "object" && !Array.isArray(v) && Object.keys(v).length === keys.length
  && keys.every((key) => Object.hasOwn(v, key));
function same(value, expected) {
  return own(value, Object.keys(expected)) && Object.keys(expected).every((field) => value[field] === expected[field]);
}
function localRange(ip) {
  if (!isIPv4(ip)) return false;
  const [a, b] = ip.split(".").map(Number);
  return a === 10 || (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168);
}
function canonical(bytes) {
  const raw = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(bytes);
  const value = JSON.parse(raw);
  if (JSON.stringify(value) !== raw) throw invalid();
  return value;
}
function decode(value, max) {
  if (typeof value !== "string" || value.length > Math.ceil(max * 4 / 3) || !BASE.test(value)) throw invalid();
  const bytes = Buffer.from(value, "base64url");
  if (bytes.length > max || bytes.toString("base64url") !== value) throw invalid();
  return bytes;
}

function verifyPermit({ payload, signature, ownerKey }) {
  const publicKey = createPublicKey(ownerKey);
  const raw = decode(payload, 4096);
  const sig = decode(signature, 64);
  if (publicKey.asymmetricKeyType !== "ed25519" || sig.length !== 64 || !verify(null, raw, publicKey, sig)) throw invalid();
  const value = canonical(raw);
  const { binding, grant, admission, approvedAtMs, expiresAtMs, providerKeyHash, guardrailId, budgetGuardrailId } = value ?? {};
  if (!own(value, ["schema", "binding", "grant", "admission", "approvedAtMs", "expiresAtMs", "providerKeyHash", "guardrailId", "budgetGuardrailId"])
    || value.schema !== APPROVAL || !own(binding, ["aimsRelease", "hiveRelease", "aimsDeployment", "hiveDeployment",
      "workspaceId", "r2AccessKeyId", "inferenceKeySha256"])
    || ![binding.aimsRelease, binding.hiveRelease].every((x) => typeof x === "string" && SHA.test(x))
    || ![binding.aimsDeployment, binding.hiveDeployment, binding.workspaceId, grant?.epoch, guardrailId, budgetGuardrailId].every((x) => typeof x === "string" && UUID.test(x))
    || guardrailId === budgetGuardrailId || providerKeyHash !== binding.inferenceKeySha256
    || ![binding.inferenceKeySha256, providerKeyHash, admission?.reviewDigest].every((x) => typeof x === "string" && HEX.test(x))
    || ![binding.r2AccessKeyId, grant?.account].every((x) => typeof x === "string" && ACCOUNT.test(x))
    || !own(grant, ["account", "bucket", "epoch", "slotCount", "opensAtMs", "closesAtMs"])
    || grant.bucket !== BUCKET || !int(grant.slotCount) || grant.slotCount < 1 || grant.slotCount > 9
    || !int(grant.opensAtMs) || !int(grant.closesAtMs) || grant.opensAtMs < 1 || grant.closesAtMs <= grant.opensAtMs
    || grant.closesAtMs > Date.UTC(new Date(grant.opensAtMs).getUTCFullYear(), new Date(grant.opensAtMs).getUTCMonth() + 1)
    || !int(approvedAtMs) || !int(expiresAtMs) || approvedAtMs < grant.opensAtMs || expiresAtMs > grant.closesAtMs
    || expiresAtMs <= approvedAtMs || expiresAtMs - approvedAtMs > MAX_PERMIT_MS
    || !own(admission, ["privateMeshVerified", "soloOperator", "prepaidNoTopUp", "noOverridesOrAddons", "rolesVerified",
      "exclusiveUnrestorableLedger", "sufficientStorageAllowance", "operationCeilingExternallyEnforced", "maxPaidAttemptLeases", "reviewDigest"])
    || [admission.privateMeshVerified, admission.soloOperator, admission.prepaidNoTopUp, admission.noOverridesOrAddons,
      admission.rolesVerified, admission.exclusiveUnrestorableLedger, admission.sufficientStorageAllowance,
      admission.operationCeilingExternallyEnforced].some((x) => x !== true)
    || !int(admission.maxPaidAttemptLeases) || admission.maxPaidAttemptLeases < 1 || admission.maxPaidAttemptLeases > grant.slotCount) throw invalid();
  return value;
}

async function boundedJson(stream, max, signal) {
  const chunks = [];
  let length = 0;
  for await (const value of stream) {
    if (signal?.aborted) throw invalid();
    const bytes = Buffer.from(value);
    length += bytes.length;
    if (length > max) throw invalid();
    chunks.push(bytes);
  }
  return Buffer.concat(chunks, length);
}

async function readRemote(fetchOnce, url, secret, signal) {
  const response = await fetchOnce(url, { method: "GET", redirect: "error", cache: "no-store", signal,
    headers: { Authorization: "Bearer " + secret, Accept: "application/json", "Cache-Control": "no-cache" } });
  if (response.status !== 200 || !response.body || !/^application\/json\b/i.test(response.headers.get("content-type") || "")) {
    await response.body?.cancel().catch(() => {});
    throw invalid();
  }
  return JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(await boundedJson(response.body, 131072, signal)));
}

function exactAssignment(policy, id, type, keyHash) {
  return policy?.id === id && policy.policy_type === type && policy.is_workspace_default === false
    && JSON.stringify(policy.api_key_hashes) === JSON.stringify([keyHash])
    && ["member_ids", "opted_out_api_key_hashes", "overridden_api_key_hashes", "opted_out_member_ids", "overridden_member_ids"]
      .every((key) => Array.isArray(policy[key]) && policy[key].length === 0);
}

/** Independently check exact named policy assignments using only read-only GETs.
 * Never call an assignment endpoint that can create a missing assignment.
 * This diagnostic result does not issue a release/custody lease.
 */
export async function verifyOpenRouterPolicy({ workspaceId, providerKeyHash, guardrailId, budgetGuardrailId, openRouterRead },
  fetchOnce = fetch, signal) {
  if (![workspaceId, guardrailId, budgetGuardrailId].every((x) => typeof x === "string" && UUID.test(x))
    || guardrailId === budgetGuardrailId || !HEX.test(providerKeyHash || "") || !TOKEN.test(openRouterRead || "") || signal?.aborted) return false;
  const router = "https://openrouter.ai/api/v1/";
  const scope = "?workspace_id=" + workspaceId;
  const call = (path) => readRemote(fetchOnce, router + path, openRouterRead, signal);
  const [workspacePage, keysPage, modelPage, budgetPage] = await Promise.all([
    call("workspaces/" + workspaceId), call("keys" + scope),
    call("guardrails/policies/model-availability/" + guardrailId + scope),
    call("guardrails/policies/budget/" + budgetGuardrailId + scope),
  ]);
  const workspace = workspacePage?.data, guard = modelPage?.data, budget = budgetPage?.data;
  const key = Array.isArray(keysPage?.data) && keysPage.total_count === 1 && keysPage.data.length === 1 ? keysPage.data[0] : null;
  const model = guard?.config, spending = budget?.config;
  return !signal?.aborted && workspace?.id === workspaceId && workspace.slug === WORKSPACE
    && workspace.is_observability_io_logging_enabled === false && workspace.is_data_discount_logging_enabled === false
    && workspace.is_observability_broadcast_enabled === false
    && key?.hash === providerKeyHash && key.disabled === false && typeof key.limit === "number" && key.limit > 0 && key.limit <= 1
    && key.limit_reset === "monthly"
    && exactAssignment(guard, guardrailId, "model_availability", providerKeyHash)
    && exactAssignment(budget, budgetGuardrailId, "budget", providerKeyHash)
    && ["anthropic", "google", "openai", "other", "xai"].every((group) => model?.["enforce_zdr_" + group] === true)
    && ["google", "openai", "other"].every((group) => model?.["allow_safety_retention_" + group] === false)
    && model.enable_free_model_training === false && model.enable_paid_model_training === false
    && model.enable_free_model_publication === false && model.allow_provisional_providers === false
    && JSON.stringify(model.allowed_models) === '["openai/gpt-oss-120b"]'
    && JSON.stringify(model.allowed_providers) === '["amazon-bedrock"]'
    && typeof spending?.limit_usd === "number" && spending.limit_usd > 0 && spending.limit_usd <= 1
    && spending.reset_interval === "monthly" && spending.include_byok_in_budgets === false;
}

async function verifyLive(config, fetchOnce, signal) {
  const { grant, binding, providerKeyHash, guardrailId, budgetGuardrailId } = config.permit;
  const r2 = `https://api.cloudflare.com/client/v4/accounts/${grant.account}/r2/buckets/${BUCKET}`;
  const callCF = (path) => readRemote(fetchOnce, r2 + path, config.cloudflareRead, signal).then((x) => {
    if (x.success !== true) throw invalid();
    return x.result;
  });
  const [provider, bucket, lock, managed, custom] = await Promise.all([
    verifyOpenRouterPolicy({ workspaceId: binding.workspaceId, providerKeyHash, guardrailId, budgetGuardrailId,
      openRouterRead: config.openRouterRead }, fetchOnce, signal),
    callCF(""), callCF("/lock"), callCF("/domains/managed"), callCF("/domains/custom"),
  ]);
  const rule = Array.isArray(lock?.rules) && lock.rules.length === 1 ? lock.rules[0] : null;
  const prefix = `hive-paid-zdr/v1/${grant.epoch}/`;
  return provider && bucket?.name === BUCKET && bucket.storage_class === "Standard" && managed?.enabled === false
    && Array.isArray(custom?.domains) && custom.domains.length === 0
    && rule?.enabled === true && rule.prefix === prefix && rule.condition?.type === "Indefinite";
}

function proofFor(permit, purpose, checkedAtMs) {
  if (purpose === "release") return { schema: "redacted-analysis-paid-release/v1", workspace: WORKSPACE,
    ledgerEpoch: permit.grant.epoch, minimumLedgerRevision: 0, checkedAtMs,
    soloOperatorAuthorized: true, privateIngress: true, paidModeExplicitlyEnabled: true, approvedDedicatedKeyOnly: true,
    prepaidOnlyNoTopUp: true, zdrOnlyNoSafetyRetention: true, sharedProviderOnly: true, loggingAndBroadcastsOff: true,
    onlyExactEndpointNoOverridesOrAddons: true, trustedClockAndLedgerContinuity: true };
  return { ...permit.grant, schema: "hive-redacted-paid-custody/v1", checkedAtMs, prefix: `hive-paid-zdr/v1/${permit.grant.epoch}/`,
    dedicatedPrivateStandardBucket: true, independentSignedLiveReadback: true, indefiniteExactPrefixLock: true,
    applicationAndRestoreCannotWriteLock: true, readbackAndAdminIdentitiesAreSeparate: true, noOtherDataWriters: true,
    exclusiveManualGrantNoOverlap: true, verifiedStorageHeadroomAndOperationCeiling: true, trustedClock: true };
}

/** Issue leases only after a separately signed, tightly scoped operator permit AND live official readbacks. */
export function makePaidAuthority(config, { fetchOnce = fetch, now = Date.now, admitAttempt } = {}) {
  const permit = verifyPermit(config);
  const signer = createPrivateKey(config.signer);
  if (typeof admitAttempt !== "function" || signer.asymmetricKeyType !== "ed25519" || createPublicKey(signer).export({ type: "spki", format: "pem" })
    === createPublicKey(config.ownerKey).export({ type: "spki", format: "pem" })
    || ![config.openRouterRead, config.cloudflareRead].every((value) => typeof value === "string" && TOKEN.test(value))
    || config.openRouterRead === config.cloudflareRead || permit.binding.hiveRelease !== config.hiveRelease
    || !UUID.test(config.hiveDeployment || "") || permit.binding.hiveDeployment !== config.hiveDeployment) throw invalid();
  let active = false;
  let custodyLeases = 0;
  return async (input, signal) => {
    const before = now();
    if (active || signal.aborted || !int(before) || before < permit.approvedAtMs || before >= permit.expiresAtMs
      || !own(input, ["purpose", "challenge", "binding", "grant"]) || !same(input.binding, permit.binding) || !same(input.grant, permit.grant)
      || !["release", "custody"].includes(input.purpose) || typeof input.challenge !== "string" || input.challenge.length !== 43
      || decode(input.challenge, 32).length !== 32
      || (input.purpose === "custody" && custodyLeases >= permit.admission.maxPaidAttemptLeases)) throw invalid();
    active = true;
    try {
      if (!await verifyLive({ ...config, permit }, fetchOnce, signal)) throw invalid();
      await admitAttempt(input.purpose === "custody" ? "claim" : "verify", permit.grant,
        permit.admission.maxPaidAttemptLeases, signal, input.challenge);
      if (input.purpose === "custody") custodyLeases++;
      const checkedAtMs = now();
      if (signal.aborted || !int(checkedAtMs) || checkedAtMs < before || checkedAtMs >= permit.expiresAtMs
        || checkedAtMs - before >= 2500) throw invalid();
      const evidence = proofFor(permit, input.purpose, checkedAtMs);
      const raw = Buffer.from(JSON.stringify({ schema: ATTESTATION, purpose: input.purpose, challenge: input.challenge,
        binding: permit.binding, grant: permit.grant, evidence }));
      return { payload: raw.toString("base64url"), signature: sign(null, raw, signer).toString("base64url") };
    } finally { active = false; }
  };
}

function send(response, status, body) {
  if (response.destroyed || response.writableEnded) return;
  response.writeHead(status, { "Content-Type": "application/json", "Cache-Control": "no-store",
    Connection: "close", "X-Content-Type-Options": "nosniff" });
  response.end(body === undefined ? "" : JSON.stringify(body));
}

export function makePrivateLeaseServer({ issue, bind, peer, token }) {
  const secret = Buffer.from(token, "ascii");
  const server = createServer({ maxHeaderSize: 4096, headersTimeout: 2000, requestTimeout: 3500,
    connectionsCheckingInterval: 500 }, (request, response) => {
    const scope = new AbortController();
    const timer = setTimeout(() => scope.abort(), 2500);
    response.once("close", () => scope.abort());
    void (async () => {
      const auth = /^Bearer ([A-Za-z0-9_-]{32,256})$/.exec(request.headers.authorization ?? "")?.[1];
      if (request.method !== "POST" || request.url !== PATH || request.socket.localAddress !== bind || request.socket.remoteAddress !== peer
        || request.headers.host !== HOST + ":" + PORT || request.headersDistinct.host?.length !== 1
        || request.headersDistinct.authorization?.length !== 1 || auth?.length !== secret.length
        || !timingSafeEqual(Buffer.from(auth, "ascii"), secret)) return send(response, 404);
      if (request.headers["content-type"] !== "application/json" || request.headersDistinct["content-type"]?.length !== 1
        || request.headersDistinct["content-length"]?.length !== 1 || !/^[1-9]\d{0,3}$/.test(request.headers["content-length"] || "")
        || Number(request.headers["content-length"]) > 4096
        || ["content-encoding", "transfer-encoding", "expect", "upgrade"].some((name) => request.headers[name] !== undefined)) return send(response, 400);
      const bytes = await boundedJson(request, 4096, scope.signal);
      if (bytes.length !== Number(request.headers["content-length"])) return send(response, 400);
      const result = await issue(canonical(bytes), scope.signal);
      if (scope.signal.aborted) return send(response, 503);
      return send(response, 200, result);
    })().catch(() => send(response, 503)).finally(() => clearTimeout(timer));
  });
  server.maxConnections = 8;
  server.maxRequestsPerSocket = 1;
  server.setTimeout(3000, (socket) => socket.destroy());
  server.on("checkContinue", (_request, response) => send(response, 404));
  server.on("checkExpectation", (_request, response) => send(response, 404));
  server.on("upgrade", (_request, socket) => socket.destroy());
  server.on("connect", (_request, socket) => socket.destroy());
  server.on("clientError", (_error, socket) => socket.destroy());
  return server;
}

function run(env) {
  if (env.HIVE_PAID_AUTHORITY_ENABLED !== "true") return;
  const value = (key) => env["HIVE_PAID_AUTHORITY_" + key] || "";
  const bind = value("BIND_IPV4"), peer = value("AIMS_PEER_IPV4"), token = value("RELAY_TOKEN");
  const secret = [token, value("OPENROUTER_READ_KEY"), value("CLOUDFLARE_READ_KEY")];
  if (env.KOYEB_SERVICE_PRIVATE_DOMAIN !== HOST || env.KOYEB_REGION !== "fra" || env.KOYEB_PORT_18769_PROTOCOL !== "tcp"
    || !UUID.test(value("ORG_ID")) || env.KOYEB_ORGANIZATION_ID !== value("ORG_ID")
    || !UUID.test(value("SERVICE_ID")) || env.KOYEB_SERVICE_ID !== value("SERVICE_ID")
    || !SHA.test(env.KOYEB_GIT_SHA || "") || env.KOYEB_GIT_SHA !== value("HIVE_SHA")
    || !localRange(bind) || !localRange(peer) || bind === peer || !secret.every((x) => TOKEN.test(x)) || new Set(secret).size !== 3) throw invalid();
  const addresses = Object.values(networkInterfaces()).flat();
  if (!addresses.some((record) => !record.internal && record.family === "IPv4" && record.address === bind)
    || addresses.some((record) => record.address === peer)) throw invalid();
  const pem = (key) => value(key).replaceAll("\\n", "\n");
  const counter = [value("ATTEMPT_CALL_TOKEN"), value("ATTEMPT_ACCESS_CLIENT_ID"), value("ATTEMPT_ACCESS_CLIENT_SECRET")];
  if (new Set([...secret, ...counter]).size !== 6) throw invalid();
  const admitAttempt = makePaidAttemptClient({ token: counter[0], clientId: counter[1], clientSecret: counter[2] });
  const issue = makePaidAuthority({ payload: value("PERMIT"), signature: value("PERMIT_SIGNATURE"), ownerKey: pem("OWNER_PUBLIC_KEY"),
    signer: pem("SIGNER_PRIVATE_KEY"), hiveRelease: env.KOYEB_GIT_SHA,
    hiveDeployment: env.KOYEB_REGIONAL_DEPLOYMENT_ID, openRouterRead: secret[1], cloudflareRead: secret[2] }, { admitAttempt });
  const server = makePrivateLeaseServer({ issue, bind, peer, token });
  server.on("error", () => { process.exitCode = 1; });
  server.listen({ host: bind, port: PORT, exclusive: true });
  for (const event of ["SIGTERM", "SIGINT"]) process.once(event, () => {
    server.close();
    server.closeAllConnections();
  });
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  try { run(process.env); } catch { process.exitCode = 1; }
}
