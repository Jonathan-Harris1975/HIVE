// Binding-only completion adapter for the separately enrolled operator producer.
// This module has no Worker fetch handler, upload route, or global fetch.
const url = "https://hive-vault-provenance-writer.internal/v1/record-verified-ciphertext";
const id = /^[0-9a-f]{32}$/;
const digest = /^[0-9a-f]{64}$/;
const token = /^[A-Za-z0-9_-]{43,86}$/;
const compact = /^[A-Za-z0-9_-]{1,512}\.[A-Za-z0-9_-]{1,3072}\.[A-Za-z0-9_-]{86}$/;
const enc = new TextEncoder(), dec = new TextDecoder("utf-8", { fatal: true });
const keys = ["object_id", "sha256", "size_bytes", "status"];
const MAX_CIPHER = 9 * 1024 * 1024;

export class RegistrationUnavailable extends Error {
  constructor() { super("Verified custody not confirmed"); }
}
function check(ok) { if (!ok) throw new RegistrationUnavailable(); }
const valid = (re, s) => typeof s === "string" && re.test(s);
const json = (value) => JSON.stringify(value, Object.keys(value).sort());
function record(raw, expected) {
  const value = JSON.parse(raw);
  check(value && typeof value === "object" && !Array.isArray(value)
    && Object.keys(value).length === expected.length && expected.every((k) => Object.hasOwn(value, k))
    && json(value) === raw);
  return value;
}
function proofBytes(h) { return Uint8Array.from(h.match(/../g), (v) => Number.parseInt(v, 16)); }
async function read(response, expected) {
  check(response instanceof Response && response.status === expected && !response.redirected
    && response.headers.get("content-type") === "application/json"
    && response.headers.get("cache-control") === "no-store"
    && !response.headers.has("content-encoding") && !response.headers.has("transfer-encoding"));
  const length = response.headers.get("content-length");
  check(typeof length === "string" && /^[1-9][0-9]{0,2}$/.test(length) && Number(length) <= 512 && response.body);
  const reader = response.body.getReader(), out = new Uint8Array(Number(length));
  let offset = 0;
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      check(value instanceof Uint8Array && value.length > 0 && value.length <= out.length - offset);
      out.set(value, offset);
      offset += value.length;
    }
    check(offset === out.length);
    return dec.decode(out);
  } finally {
    try { await reader.cancel(); } catch { /* Uncertain response remains denied. */ }
    reader.releaseLock();
  }
}
export async function persistVerifiedReceipt(env, { jobId, requestProof, response }) {
  try {
    check(env?.VAULT_PRODUCER_PROVENANCE_ENABLED === "1"
      && valid(id, env.VAULT_PRODUCER_INSTANCE)
      && valid(digest, env.VAULT_PRODUCER_RESPONSE_HMAC_HEX)
      && valid(token, env.VAULT_PRODUCER_PROVENANCE_WRITER_TOKEN)
      && typeof env.VAULT_PRODUCER_PROVENANCE_WRITER?.fetch === "function"
      && valid(id, jobId) && valid(digest, requestProof));
    const raw = await read(response, 201);
    const nativeProof = response.headers.get("x-vault-receipt-proof");
    const attestation = response.headers.get("x-vault-provenance-proof");
    check(valid(digest, nativeProof) && valid(compact, attestation));
    const key = await crypto.subtle.importKey("raw", proofBytes(env.VAULT_PRODUCER_RESPONSE_HMAC_HEX),
      { name: "HMAC", hash: "SHA-256" }, false, ["verify"]);
    check(await crypto.subtle.verify("HMAC", key, proofBytes(nativeProof),
      enc.encode("hive-vault/private-seal/response/v1\n" + jobId + "\n" + requestProof + "\n" + raw)));
    const receipt = record(raw, keys);
    check(receipt.object_id === jobId && valid(digest, receipt.sha256)
      && Number.isSafeInteger(receipt.size_bytes) && receipt.size_bytes > 0 && receipt.size_bytes <= MAX_CIPHER
      && receipt.status === "sealed_stored_restored");
    const payload = dec.decode(Uint8Array.from(atob(attestation.split(".")[1].replaceAll("-", "+").replaceAll("_", "/")),
      (x) => x.charCodeAt(0)));
    const covered = record(payload, [...keys, "aud", "exp", "iat", "instance", "iss", "producer"]);
    check(covered.instance === env.VAULT_PRODUCER_INSTANCE && covered.object_id === jobId
      && covered.sha256 === receipt.sha256 && covered.size_bytes === receipt.size_bytes
      && covered.status === receipt.status);
    const body = json({ attestation });
    // Only this private Service Binding can reach the writer. Never use global fetch.
    const result = await env.VAULT_PRODUCER_PROVENANCE_WRITER.fetch(new Request(url, {
      method: "POST", redirect: "manual",
      headers: { "Content-Type": "application/json", "Content-Length": String(enc.encode(body).length),
        Authorization: "Bearer " + env.VAULT_PRODUCER_PROVENANCE_WRITER_TOKEN },
      signal: AbortSignal.timeout(5_000), body,
    }));
    const admitted = record(await read(result, 201), [...keys, "instance"]);
    check(admitted.instance === env.VAULT_PRODUCER_INSTANCE && admitted.object_id === jobId
      && admitted.sha256 === receipt.sha256 && admitted.size_bytes === receipt.size_bytes && admitted.status === "verified");
    return admitted;
  } catch {
    // No reread or retry: a durable write may have succeeded without a confirmed receipt.
    throw new RegistrationUnavailable();
  }
}
