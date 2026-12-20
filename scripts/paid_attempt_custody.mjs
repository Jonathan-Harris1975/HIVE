import { closeSync, constants, fstatSync, fsyncSync, lstatSync, mkdirSync, openSync, readFileSync, realpathSync } from "node:fs";
import { join } from "node:path";

export const PAID_ATTEMPT_MOUNT = "/var/lib/hive-paid-attempts";
const EPOCH = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;
const ACCOUNT = /^[a-f0-9]{32}$/;
const unavailable = () => new Error("paid attempt custody unavailable");
const privateOwner = (stat) => stat.uid === process.geteuid() && (stat.mode & 0o077) === 0;
const noFollowRead = constants.O_RDONLY | constants.O_NOFOLLOW;

export function isExactAttemptMount(mountInfo) {
  return typeof mountInfo === "string" && mountInfo.split("\n").filter((line) =>
    line.split(" - ")[0]?.split(" ")[4] === PAID_ATTEMPT_MOUNT).length === 1;
}

export function makePaidAttemptCustody(root, verifyMount) {
  if (typeof verifyMount !== "function") throw unavailable();
  function openEpoch(grant, limit) {
    if (!verifyMount() || realpathSync(root) !== root || !EPOCH.test(grant.epoch) || !ACCOUNT.test(grant.account)
      || grant.bucket !== "hive-paid-zdr-custody" || !Number.isSafeInteger(grant.slotCount)
      || grant.slotCount < 1 || grant.slotCount > 9
      || !Number.isSafeInteger(limit) || limit < 1 || limit > grant.slotCount) throw unavailable();
    const dir = join(root, grant.epoch), base = lstatSync(root), sub = lstatSync(dir);
    if (!base.isDirectory() || !sub.isDirectory() || !privateOwner(base) || !privateOwner(sub)
      || base.dev !== sub.dev || realpathSync(dir) !== dir) throw unavailable();
    const manifest = join(dir, "grant.json"), stat = lstatSync(manifest);
    const expected = JSON.stringify({ account: grant.account, bucket: grant.bucket, epoch: grant.epoch,
      slotCount: grant.slotCount, opensAtMs: grant.opensAtMs, closesAtMs: grant.closesAtMs, maxPaidAttemptLeases: limit }) + "\n";
    if (!stat.isFile() || !privateOwner(stat) || stat.dev !== sub.dev || stat.nlink !== 1
      || stat.size !== Buffer.byteLength(expected)) throw unavailable();
    const markerFd = openSync(manifest, noFollowRead);
    try {
      if (readFileSync(markerFd, "utf8") !== expected) throw unavailable();
    } finally { closeSync(markerFd); }
    return { dir, device: sub.dev, inode: sub.ino };
  }
  return {
    verify(grant, limit) { openEpoch(grant, limit); },
    claim(grant, limit) {
      const { dir, device, inode } = openEpoch(grant, limit);
      const fd = openSync(dir, noFollowRead | constants.O_DIRECTORY);
      try {
        const opened = fstatSync(fd);
        if (opened.dev !== device || opened.ino !== inode) throw unavailable();
        for (let n = 1; n <= limit; n++) {
          const slot = join(dir, "attempt-" + String(n).padStart(2, "0"));
          try {
            // No delete or refund: even an ambiguous fsync must not create a lease.
            mkdirSync(slot, { mode: 0o700 });
          } catch (error) {
            if (error?.code !== "EEXIST") throw unavailable();
            const taken = lstatSync(slot);
            if (!taken.isDirectory() || !privateOwner(taken) || taken.dev !== device) throw unavailable();
            continue;
          }
          fsyncSync(fd);
          const current = lstatSync(dir);
          if (!verifyMount() || current.dev !== device || current.ino !== inode) throw unavailable();
          return true;
        }
        return false;
      } finally { closeSync(fd); }
    },
  };
}

export function openProductionPaidAttemptCustody() {
  return makePaidAttemptCustody(PAID_ATTEMPT_MOUNT,
    () => isExactAttemptMount(readFileSync("/proc/self/mountinfo", "utf8")));
}
