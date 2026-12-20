export const CLAIM_SQL = `-- Fixed bind order: instance, job ID (also opaque object ID), ciphertext
-- digest, ciphertext byte count, signed issue time, exact expiry time.
INSERT INTO hive_vault_ingestion_claims
  (instance_id, job_id, ciphertext_sha256, ciphertext_bytes, issued_at, expires_at, claimed_at)
SELECT ?1, ?2, ?3, ?4, ?5, ?6, unixepoch()
WHERE ?5 <= unixepoch()
  AND unixepoch() < ?6
  AND ?6 = ?5 + 90
ON CONFLICT (instance_id, job_id) DO NOTHING
RETURNING instance_id AS instance, job_id, claimed_at, ciphertext_sha256 AS sha256, ciphertext_bytes AS size_bytes;`;

const PATH = "/v1/ingestion-claims";
const ID = /^[a-f0-9]{32}$/;
const SHA = /^[a-f0-9]{64}$/;
const TOKEN = /^[a-zA-Z0-9_-]{43,86}$/;
const HOST = /^hive-vault-ingestion-claims\.[a-z0-9][a-z0-9-]{0,62}\.[a-z]{2,24}$/;
const FIELDS = ["expires_at", "instance", "issued_at", "job_id", "sha256", "size_bytes"];
const ENCODER = new TextEncoder();
const DECODER = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });
const MAX_BODY = 1024;
const MAX_CIPHERTEXT = 9437184;
const BODY_MS = 5000;

const fail = (code) => respond(code, {
  error: ({ 400: "invalid-request", 401: "unauthorised", 404: "not-found",
    409: "claim-denied", 413: "size-limit", 503: "claim-unavailable" })[code],
});

function respond(code, value) {
  const data = JSON.stringify(value);
  return new Response(data, {
    status: code,
    headers: {
      "Content-Type": "application/json",
      "Content-Length": String(ENCODER.encode(data).byteLength),
      "Cache-Control": "no-store",
      "X-Content-Type-Options": "nosniff",
    },
  });
}

const is = (regex, value) => typeof value === "string" && regex.test(value) &&
  !/[\r\n]/.test(value);

function sealedConfig(env) {
  const host = env.VAULT_INGESTION_CLAIM_HOST;
  return env.VAULT_INGESTION_CLAIMS_ENABLED === "1" &&
    is(HOST, host) && !/(?:^|\.)(?:workers\.dev|workers\.pages\.dev|pages\.dev)$/.test(host) &&
    is(ID, env.VAULT_INGESTION_INSTANCE_ID) && is(TOKEN, env.VAULT_INGESTION_CALLER_TOKEN) &&
    typeof env.VAULT_INGESTION_LEDGER?.prepare === "function";
}

function authorised(request, secret) {
  const authorization = request.headers.get("authorization");
  if (authorization === null || !authorization.startsWith("Bearer ")) return false;
  const token = authorization.slice(7);
  if (!is(TOKEN, token) || token.length !== secret.length) return false;
  return crypto.subtle.timingSafeEqual(ENCODER.encode(token), ENCODER.encode(secret));
}

class Fault extends Error {
  constructor(status) {
    super("claim denied");
    this.status = status;
  }
}

async function readCanonical(request) {
  if (request.headers.get("content-type") !== "application/json" ||
      request.headers.has("content-encoding") || request.headers.has("transfer-encoding") ||
      request.headers.has("range")) throw new Fault(400);
  const length = request.headers.get("content-length");
  if (!length || !/^[1-9][0-9]{0,4}$/.test(length)) throw new Fault(400);
  const size = Number(length);
  if (size > MAX_BODY) throw new Fault(413);
  if (!request.body) throw new Fault(400);
  const bytes = new Uint8Array(size);
  const reader = request.body.getReader();
  let taken = 0;
  let complete = false;
  let timer;
  try {
    const deadline = new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Fault(400)), BODY_MS);
    });
    for (;;) {
      const { done, value } = await Promise.race([reader.read(), deadline]);
      if (done) break;
      if (taken + value.byteLength > size) throw new Fault(413);
      bytes.set(value, taken);
      taken += value.byteLength;
    }
    complete = true;
  } finally {
    clearTimeout(timer);
    if (!complete) reader.cancel().catch(() => {});
    reader.releaseLock();
  }
  if (taken !== size) throw new Fault(400);
  try {
    const raw = DECODER.decode(bytes);
    const parsed = JSON.parse(raw);
    if (!parsed || Array.isArray(parsed) || Object.getPrototypeOf(parsed) !== Object.prototype) {
      throw new Fault(400);
    }
    // Require one canonical representation, rejecting duplicate keys even
    // when duplicate values are equal, alternate whitespace and UTF-8 escapes.
    const keys = Object.keys(parsed).sort();
    if (keys.length !== FIELDS.length || !keys.every((k, i) => k === FIELDS[i])) {
      throw new Fault(400);
    }
    if (raw !== JSON.stringify(Object.fromEntries(keys.map((k) => [k, parsed[k]])))) {
      throw new Fault(400);
    }
    return parsed;
  } catch {
    throw new Fault(400);
  }
}

function boundValues(meta, instance) {
  if (meta.instance !== instance || !is(ID, meta.job_id) || !is(SHA, meta.sha256) ||
      !Number.isSafeInteger(meta.size_bytes) || meta.size_bytes < 1 ||
      meta.size_bytes > MAX_CIPHERTEXT ||
      !Number.isSafeInteger(meta.issued_at) || meta.issued_at < 1 ||
      !Number.isSafeInteger(meta.expires_at) || meta.expires_at !== meta.issued_at + 90) {
    throw new Fault(400);
  }
  return [meta.instance, meta.job_id, meta.sha256, meta.size_bytes, meta.issued_at, meta.expires_at];
}

function exactReceipt(row, meta) {
  if (!row || row.instance !== meta.instance || row.job_id !== meta.job_id ||
      row.sha256 !== meta.sha256 || row.size_bytes !== meta.size_bytes ||
      !Number.isSafeInteger(row.claimed_at) || row.claimed_at < meta.issued_at ||
      row.claimed_at >= meta.expires_at) throw new Fault(503);
  return {
    claimed_at: row.claimed_at, instance: meta.instance, job_id: meta.job_id,
    sha256: meta.sha256, size_bytes: meta.size_bytes,
  };
}

export default {
  async fetch(request, env) {
    try {
      if (!sealedConfig(env)) return fail(503);
      const url = new URL(request.url);
      if (url.protocol !== "https:" || url.host !== env.VAULT_INGESTION_CLAIM_HOST ||
          url.pathname !== PATH || url.search || url.hash || request.method !== "POST") {
        return fail(404);
      }
      // This role secret is independently pinned. Do not trust a caller-chosen
      // Access identity header; the Access service-auth policy is an external
      // deployment gate in addition to, not instead of, this check.
      if (!authorised(request, env.VAULT_INGESTION_CALLER_TOKEN)) return fail(401);
      const meta = await readCanonical(request);
      const values = boundValues(meta, env.VAULT_INGESTION_INSTANCE_ID);
      const rowset = await env.VAULT_INGESTION_LEDGER.prepare(CLAIM_SQL).bind(...values).all();
      if (!rowset || rowset.success !== true || !Array.isArray(rowset.results)) return fail(503);
      if (rowset.results.length === 0) return fail(409);
      if (rowset.results.length !== 1) return fail(503);
      return respond(201, exactReceipt(rowset.results[0], meta));
    } catch (exc) {
      // No request paths, data, DB exceptions, credentials or receipts in logs.
      return fail(exc instanceof Fault ? exc.status : 503);
    }
  },
};
