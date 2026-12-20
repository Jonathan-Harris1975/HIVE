import { timingSafeEqual } from "node:crypto";

const HOST = "hive-paid-attempts.jonathan-harris.online";
const PATH = "/v1/attempt-custody";
const NAME = "hive-paid-attempt-custody-v1";
const TOKEN = /^[A-Za-z0-9_-]{43,128}$/;
const UUID = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;
const CHALLENGE = /^[A-Za-z0-9_-]{43}$/;
const ACCOUNT = /^[a-f0-9]{32}$/;
const BUCKET = "hive-paid-zdr-custody";
const MAX = 768;
const clean = (status) => new Response(null, { status, headers: { "Cache-Control": "no-store" } });
const keys = (x, list) => x !== null && typeof x === "object" && !Array.isArray(x)
  && Object.keys(x).length === list.length && list.every((k) => Object.hasOwn(x, k));

function allows(request, expected) {
  const supplied = /^Bearer ([A-Za-z0-9_-]{43,128})$/.exec(request.headers.get("authorization") ?? "")?.[1];
  return typeof expected === "string" && TOKEN.test(expected) && supplied?.length === expected.length
    && timingSafeEqual(Buffer.from(supplied, "ascii"), Buffer.from(expected, "ascii"));
}

function admitted(v) {
  if (!keys(v, ["account", "bucket", "epoch", "slotCount", "opensAtMs", "closesAtMs", "maxPaidAttemptLeases"])
    || typeof v.account !== "string" || !ACCOUNT.test(v.account) || v.bucket !== BUCKET
    || typeof v.epoch !== "string" || !UUID.test(v.epoch)
    || ![v.slotCount, v.opensAtMs, v.closesAtMs, v.maxPaidAttemptLeases].every(Number.isSafeInteger)
    || v.slotCount < 1 || v.slotCount > 9 || v.maxPaidAttemptLeases < 1 || v.maxPaidAttemptLeases > v.slotCount
    || v.opensAtMs < 1 || v.opensAtMs >= v.closesAtMs
    || v.closesAtMs - v.opensAtMs > 31 * 86_400_000) return false;
  const start = new Date(v.opensAtMs);
  return v.closesAtMs <= Date.UTC(start.getUTCFullYear(), start.getUTCMonth() + 1);
}

async function bounded(request) {
  if (request.headers.get("content-type") !== "application/json" || request.headers.has("content-encoding")) throw new Error();
  const length = request.headers.get("content-length");
  if (length !== null && (!/^[1-9]\d{0,2}$/.test(length) || Number(length) > MAX)) throw new Error();
  const reader = request.body?.getReader();
  if (!reader) throw new Error();
  const bytes = new Uint8Array(MAX);
  let size = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      if (size + value.length > MAX) throw new Error();
      bytes.set(value, size);
      size += value.length;
    }
  } finally {
    void reader.cancel().catch(() => {});
    reader.releaseLock();
  }
  if (length !== null && size !== Number(length)) throw new Error();
  const raw = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(bytes.subarray(0, size));
  const parsed = JSON.parse(raw);
  if (JSON.stringify(parsed) !== raw) throw new Error();
  return parsed;
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (env.PAID_ATTEMPT_COUNTER_ENABLED !== "true" || url.origin !== `https://${HOST}` || url.search
      || request.method !== "POST") return clean(404);
    const purpose = url.pathname === PATH + "/verify" ? "verify" : url.pathname === PATH + "/claim" ? "claim"
      : url.pathname === PATH + "/enrol" ? "enrol" : null;
    if (purpose === "enrol") {
      if (env.PAID_ATTEMPT_ENROL_ENABLED !== "true" || env.PAID_ATTEMPT_ENROL_TOKEN === env.PAID_ATTEMPT_CALL_TOKEN
        || !allows(request, env.PAID_ATTEMPT_ENROL_TOKEN)) return clean(404);
    } else if (!purpose || !allows(request, env.PAID_ATTEMPT_CALL_TOKEN)) return clean(404);
    let data;
    try { data = await bounded(request); } catch { return clean(400); }
    const fields = purpose === "claim" ? ["grant", "challenge"] : ["grant"];
    if (!keys(data, fields) || !admitted(data.grant) || (purpose === "claim"
      && (typeof data.challenge !== "string" || !CHALLENGE.test(data.challenge)))) return clean(400);
    // The binding gets only validated control fields. No user text or provider credentials enter this Worker.
    try {
      const obj = env.PAID_ATTEMPTS.get(env.PAID_ATTEMPTS.idFromName(NAME));
      const result = await obj.fetch("https://counter.invalid/" + purpose, { method: "POST", body: JSON.stringify(data) });
      return clean([204, 409, 503].includes(result.status) ? result.status : 503);
    } catch { return clean(503); }
  },
};

export class PaidAttemptCounter {
  constructor(ctx) {
    this.storage = ctx.storage;
    this.sql = ctx.storage.sql;
    this.sql.exec(`CREATE TABLE IF NOT EXISTS grants (
      epoch TEXT PRIMARY KEY, account TEXT NOT NULL, bucket TEXT NOT NULL, slots INTEGER NOT NULL,
      opens INTEGER NOT NULL, closes INTEGER NOT NULL, month TEXT NOT NULL UNIQUE,
      cap INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS claims (
      epoch TEXT NOT NULL, challenge TEXT NOT NULL, PRIMARY KEY (epoch, challenge)
    );`);
  }
  async fetch(request) {
    try {
      const purpose = new URL(request.url).pathname;
      const { grant: g, challenge } = await request.json();
      const now = Date.now();
      const status = this.storage.transactionSync(() => {
        if (purpose === "/enrol") {
          const month = new Date(g.opensAtMs).toISOString().slice(0, 7);
          if (g.closesAtMs <= now || this.sql.exec(
            "SELECT epoch FROM grants WHERE epoch = ? OR month = ? OR (opens < ? AND closes > ?) LIMIT 1",
            g.epoch, month, g.closesAtMs, g.opensAtMs).toArray().length) return 409;
          this.sql.exec("INSERT INTO grants(epoch,account,bucket,slots,opens,closes,month,cap) VALUES(?,?,?,?,?,?,?,?)",
            g.epoch, g.account, g.bucket, g.slotCount, g.opensAtMs, g.closesAtMs, month, g.maxPaidAttemptLeases);
          return 204;
        }
        const matched = this.sql.exec(
          "SELECT attempts, cap FROM grants WHERE epoch=? AND account=? AND bucket=? AND slots=? AND opens=? AND closes=? AND cap=? AND opens<=? AND closes>?",
          g.epoch, g.account, g.bucket, g.slotCount, g.opensAtMs, g.closesAtMs, g.maxPaidAttemptLeases, now, now).toArray()[0];
        if (!matched) return 409;
        if (purpose === "/verify") return 204;
        if (purpose !== "/claim" || matched.attempts >= matched.cap || this.sql.exec(
          "SELECT 1 FROM claims WHERE epoch=? AND challenge=?", g.epoch, challenge).toArray().length) return 409;
        this.sql.exec("INSERT INTO claims(epoch,challenge) VALUES(?,?)", g.epoch, challenge);
        this.sql.exec("UPDATE grants SET attempts=attempts+1 WHERE epoch=?", g.epoch);
        return 204;
      });
      if (status === 204) await this.storage.sync();
      return clean(status);
    } catch { return clean(503); }
  }
}
