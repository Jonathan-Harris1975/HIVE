export const INSERT_SQL = `INSERT INTO hive_vault_verified_provenance
  (instance_id, object_id, ciphertext_sha256, ciphertext_bytes, producer_id, key_id, attested_at, expires_at, verified_at)
SELECT ?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, unixepoch()
WHERE ?7 <= unixepoch() AND unixepoch() < ?8 AND ?8 = ?7 + 90
ON CONFLICT (instance_id, object_id) DO NOTHING
RETURNING instance_id AS instance, object_id, ciphertext_sha256 AS sha256, ciphertext_bytes AS size_bytes;`;
export const READ_SQL = `SELECT instance_id AS instance, object_id, ciphertext_sha256 AS sha256, ciphertext_bytes AS size_bytes
FROM hive_vault_verified_provenance WHERE instance_id = ?1 AND object_id = ?2;`;

const READ_ROUTE = "/v1/verified-ciphertext-provenance";
const PRIVATE_READ_URL = "https://vault-provenance.internal" + READ_ROUTE;
const WRITE_URL = "https://hive-vault-provenance-writer.internal/v1/record-verified-ciphertext";
const READ_HOST = /^hive-vault-provenance\.[a-z0-9][a-z0-9-]{0,62}\.[a-z]{2,24}$/;
const ID = /^[a-f0-9]{32}$/;
const SHA = /^[a-f0-9]{64}$/;
const PRODUCER = /^[a-z][a-z0-9-]{1,39}$/;
const TOKEN = /^[A-Za-z0-9_-]{43,86}$/;
const SEGMENT = /^[A-Za-z0-9_-]+$/;
const KID = /^[A-Za-z0-9_-]{8,80}$/;
const PUBLIC_KEY = /^[a-f0-9]{64}$/;
const LIMIT = 4096;
const MAX_BYTES = 9437184;
const KEYS = ["aud", "exp", "iat", "instance", "iss", "object_id", "producer", "sha256", "size_bytes", "status"];
const HEADER = ["alg", "kid", "typ"];
const encoder = new TextEncoder();
const decoder = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });

class Unavailable extends Error {
  constructor(status) {
    super("provenance unavailable");
    this.status = status;
  }
}

const valid = (rule, value) => typeof value === "string" && rule.test(value) && !/[\r\n]/.test(value);
const isObject = (v) => v !== null && typeof v === "object" && Object.getPrototypeOf(v) === Object.prototype;
const json = (doc) => JSON.stringify(Object.fromEntries(Object.keys(doc).sort().map((k) => [k, doc[k]])));
function respond(code, doc = { status: "unavailable" }) {
  const raw = json(doc);
  return new Response(raw, { status: code, headers: {
    "Content-Type": "application/json", "Content-Length": String(encoder.encode(raw).byteLength),
    "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
  } });
}

function canonical(raw, keys) {
  const value = JSON.parse(raw);
  if (!isObject(value) || Object.keys(value).length !== keys.length
      || !keys.every((k) => Object.hasOwn(value, k)) || json(value) !== raw) throw new Unavailable(400);
  return value;
}

function bearer(request, expected) {
  const supplied = request.headers.get("authorization");
  if (!supplied?.startsWith("Bearer ")) return false;
  const label = supplied.slice(7);
  return valid(TOKEN, label) && label.length === expected.length &&
      crypto.subtle.timingSafeEqual(encoder.encode(label), encoder.encode(expected));
}

function role(request, env) {
  if (env.VAULT_PROVENANCE_ENABLED !== "1" || !valid(ID, env.VAULT_PROVENANCE_INSTANCE)
      || typeof env.VAULT_VERIFIED_PROVENANCE?.prepare !== "function") throw new Unavailable(503);
  const url = new URL(request.url);
  if (request.method !== "POST" || url.protocol !== "https:" || url.search || url.hash) throw new Unavailable(404);
  if (url.href === WRITE_URL) {
    // The writer is a service-binding-only contract. Never publish its
    // hostname or accept write requests on the approved read hostname.
    if (env.VAULT_PROVENANCE_PRIVATE_WRITER_ENABLED !== "1"
        || !valid(PRODUCER, env.VAULT_PROVENANCE_PRODUCER)
        || !valid(KID, env.VAULT_PROVENANCE_SIGNER_KID)
        || !valid(PUBLIC_KEY, env.VAULT_PROVENANCE_PUBLIC_KEY)
        || !valid(TOKEN, env.VAULT_PROVENANCE_WRITER_TOKEN)
        || env.VAULT_PROVENANCE_READER_TOKEN === env.VAULT_PROVENANCE_WRITER_TOKEN) throw new Unavailable(503);
    if (!bearer(request, env.VAULT_PROVENANCE_WRITER_TOKEN)) throw new Unavailable(401);
    return "write";
  }
  if (url.pathname !== READ_ROUTE || !valid(READ_HOST, env.VAULT_PROVENANCE_READ_HOST)
      || url.host !== env.VAULT_PROVENANCE_READ_HOST) throw new Unavailable(404);
  if (!valid(TOKEN, env.VAULT_PROVENANCE_READER_TOKEN)
      || env.VAULT_PROVENANCE_READER_TOKEN === env.VAULT_PROVENANCE_WRITER_TOKEN) throw new Unavailable(503);
  // External exact Access Service Auth policy is a separately verified gate;
  // no caller-supplied Access identity header grants application admission.
  if (!bearer(request, env.VAULT_PROVENANCE_READER_TOKEN)) throw new Unavailable(401);
  return "read";
}

async function data(request, keys, exactBytes = null) {
  // The binding caller builds a Request directly. Its Content-Length can be
  // absent, but the private canonical two-ID body has one exact byte length.
  const declared = request.headers.get("content-length");
  const sizeText = declared ?? (exactBytes === null ? null : String(exactBytes));
  if (request.headers.get("content-type") !== "application/json"
      || request.headers.has("content-encoding") || request.headers.has("transfer-encoding")
      || !sizeText || !/^[1-9][0-9]{0,3}$/.test(sizeText) || Number(sizeText) > LIMIT || !request.body
      || (exactBytes !== null && Number(sizeText) !== exactBytes)) {
    throw new Unavailable(400);
  }
  const bytes = new Uint8Array(Number(sizeText));
  const reader = request.body.getReader();
  let read = 0;
  let ended = false;
  let timer;
  try {
    const close = new Promise((_, reject) => { timer = setTimeout(() => reject(new Unavailable(408)), 5000); });
    while (true) {
      const { done, value } = await Promise.race([reader.read(), close]);
      if (done) {
        ended = true;
        break;
      }
      if (read + value.length > bytes.length) throw new Unavailable(400);
      bytes.set(value, read);
      read += value.length;
    }
    if (read !== bytes.length) throw new Unavailable(400);
    try {
      return canonical(decoder.decode(bytes), keys);
    } catch {
      throw new Unavailable(400);
    }
  } finally {
    clearTimeout(timer);
    if (!ended) reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

function b64(segment, max) {
  if (!valid(SEGMENT, segment) || segment.length > max) throw new Unavailable(400);
  try {
    const standard = segment.replaceAll("-", "+").replaceAll("_", "/");
    const raw = atob(standard + "=".repeat((4 - standard.length % 4) % 4));
    const out = Uint8Array.from(raw, (c) => c.charCodeAt(0));
    if (btoa(raw).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "") !== segment) {
      throw new Unavailable(400);
    }
    return out;
  } catch {
    throw new Unavailable(400);
  }
}

async function claims(token, env) {
  if (typeof token !== "string") throw new Unavailable(400);
  const parts = token.split(".");
  if (parts.length !== 3) throw new Unavailable(400);
  try {
    const [h, p, s] = parts;
    const header = canonical(decoder.decode(b64(h, 512)), HEADER);
    const claim = canonical(decoder.decode(b64(p, 3072)), KEYS);
    const signature = b64(s, 86);
    if (signature.length !== 64 || header.alg !== "EdDSA" || header.typ !== "hive-vault-provenance+jwt"
        || header.kid !== env.VAULT_PROVENANCE_SIGNER_KID || claim.iss !== "hive-vault-private-crypto"
        || claim.aud !== "hive-vault-verified-provenance" || claim.instance !== env.VAULT_PROVENANCE_INSTANCE
        || claim.producer !== env.VAULT_PROVENANCE_PRODUCER || claim.status !== "sealed_stored_restored"
        || !valid(ID, claim.object_id) || !valid(SHA, claim.sha256) || !Number.isSafeInteger(claim.size_bytes)
        || claim.size_bytes < 1 || claim.size_bytes > MAX_BYTES || !Number.isSafeInteger(claim.iat)
        || claim.iat < 1 || !Number.isSafeInteger(claim.exp) || claim.exp !== claim.iat + 90) {
      throw new Unavailable(400);
    }
    const rawPublic = Uint8Array.from(env.VAULT_PROVENANCE_PUBLIC_KEY.match(/../g), (b) => parseInt(b, 16));
    const key = await crypto.subtle.importKey("raw", rawPublic, "Ed25519", false, ["verify"]);
    if (!await crypto.subtle.verify("Ed25519", key, signature, encoder.encode(h + "." + p))) {
      throw new Unavailable(401);
    }
    return claim;
  } catch (e) {
    if (e instanceof Unavailable) throw e;
    throw new Unavailable(400);
  }
}

function exact(row, instance, id) {
  if (!isObject(row) || row.instance !== instance || row.object_id !== id || !valid(SHA, row.sha256)
      || !Number.isSafeInteger(row.size_bytes) || row.size_bytes < 1 || row.size_bytes > MAX_BYTES) {
    throw new Unavailable(503);
  }
  return {instance, object_id: id, sha256: row.sha256, size_bytes: row.size_bytes, status: "verified"};
}

function single(rowset, conflict) {
  if (rowset?.success !== true || !Array.isArray(rowset.results)) throw new Unavailable(503);
  if (rowset.results.length === 0) throw new Unavailable(conflict);
  if (rowset.results.length !== 1) throw new Unavailable(503);
  return rowset.results[0];
}

export default {
  async fetch(request, env) {
    try {
      const kind = role(request, env);
      const db = env.VAULT_VERIFIED_PROVENANCE;
      if (kind === "write") {
        const { attestation } = await data(request, ["attestation"]);
        const proof = await claims(attestation, env);
        // The database clock and immutable primary key govern both expiry and replay.
        const rowset = await db.prepare(INSERT_SQL).bind(proof.instance, proof.object_id, proof.sha256,
          proof.size_bytes, proof.producer, env.VAULT_PROVENANCE_SIGNER_KID, proof.iat, proof.exp).all();
        const row = exact(single(rowset, 409), proof.instance, proof.object_id);
        if (row.sha256 !== proof.sha256 || row.size_bytes !== proof.size_bytes) throw new Unavailable(503);
        return respond(201, row);
      }
      const intent = await data(request, ["instance", "object_id"]);
      if (intent.instance !== env.VAULT_PROVENANCE_INSTANCE || !valid(ID, intent.object_id)) throw new Unavailable(400);
      const rowset = await db.prepare(READ_SQL).bind(intent.instance, intent.object_id).all();
      return respond(200, exact(single(rowset, 404), intent.instance, intent.object_id));
    } catch (e) {
      return respond(e instanceof Unavailable ? e.status : 503);
    }
  },
};

const PRIVATE_READ_BYTES = encoder.encode(json({ instance: "0".repeat(32), object_id: "0".repeat(32) })).byteLength;

// Only the named service entrypoint delegates here. Leaving the default
// dispatch above unchanged keeps this origin out of both existing lanes.
export async function readForReviewProducer(request, env) {
  try {
    if (env.VAULT_PROVENANCE_ENABLED !== "1" || env.VAULT_PROVENANCE_PRIVATE_READER_ENABLED !== "1"
        || !valid(ID, env.VAULT_PROVENANCE_INSTANCE)
        || typeof env.VAULT_VERIFIED_PROVENANCE?.prepare !== "function") return respond(503);
    if (request.method !== "POST" || request.url !== PRIVATE_READ_URL) return respond(404);
    for (const name of ["authorization", "cookie", "origin", "referer", "cf-access-jwt-assertion",
      "cf-access-client-id", "cf-access-client-secret", "range", "sec-fetch-site", "sec-fetch-mode",
      "sec-fetch-dest", "sec-fetch-user"]) {
      if (request.headers.has(name)) return respond(400);
    }
    const input = await data(request, ["instance", "object_id"], PRIVATE_READ_BYTES);
    if (input.instance !== env.VAULT_PROVENANCE_INSTANCE || !valid(ID, input.object_id)) return respond(400);
    const rowset = await env.VAULT_VERIFIED_PROVENANCE.prepare(READ_SQL).bind(input.instance, input.object_id).all();
    return respond(200, exact(single(rowset, 404), input.instance, input.object_id));
  } catch (e) {
    return respond(e instanceof Unavailable ? e.status : 503);
  }
}
