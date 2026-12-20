const HOST = "https://hive-paid-attempts.jonathan-harris.online/v1/attempt-custody/";
const tokenPattern = /^[A-Za-z0-9_-]{43,128}$/;
const accessPattern = /^[A-Za-z0-9_.-]{16,256}$/;
const unavailable = () => new Error("paid attempt custody unavailable");

export function makePaidAttemptClient({ token, clientId, clientSecret }, fetchOnce = fetch) {
  if (typeof token !== "string" || !tokenPattern.test(token)
    || ![clientId, clientSecret].every((value) => typeof value === "string" && accessPattern.test(value))
    || new Set([token, clientId, clientSecret]).size !== 3) throw unavailable();
  return async function admit(purpose, grant, maxPaidAttemptLeases, signal, challenge) {
    if (!["verify", "claim"].includes(purpose) || !signal || signal.aborted) throw unavailable();
    const data = { grant: { account: grant.account, bucket: grant.bucket, epoch: grant.epoch, slotCount: grant.slotCount,
      opensAtMs: grant.opensAtMs, closesAtMs: grant.closesAtMs, maxPaidAttemptLeases } };
    if (purpose === "claim") data.challenge = challenge;
    const response = await fetchOnce(HOST + purpose, { method: "POST", redirect: "error", cache: "no-store", signal,
      headers: { "Content-Type": "application/json", "Cache-Control": "no-cache", Authorization: "Bearer " + token,
        "CF-Access-Client-Id": clientId, "CF-Access-Client-Secret": clientSecret }, body: JSON.stringify(data) });
    if (response.status !== 204 || response.body !== null || !/^no-store\b/.test(response.headers.get("cache-control") ?? "")
      || signal.aborted) {
      await response.body?.cancel().catch(() => {});
      throw unavailable();
    }
  };
}
