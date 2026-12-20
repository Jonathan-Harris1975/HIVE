import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { mkdirSync, mkdtempSync, readdirSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { basename, join } from "node:path";
import test from "node:test";
import { promisify } from "node:util";
import { isExactAttemptMount, makePaidAttemptCustody, PAID_ATTEMPT_MOUNT } from "./paid_attempt_custody.mjs";

const grant = { account: "1".repeat(32), bucket: "hive-paid-zdr-custody", epoch: "837130ac-0de9-4f3f-9be2-fde2b9deec3e",
  slotCount: 2, opensAtMs: 1000, closesAtMs: 2000 };
const mkdir = (path) => mkdirSync(path, { mode: 0o700 });
const run = promisify(execFile);
function fixture(t) {
  const root = mkdtempSync(join(tmpdir(), "hive-attempt-fixture-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const epoch = join(root, grant.epoch);
  mkdir(epoch);
  const marker = join(epoch, "grant.json");
  writeFileSync(marker, JSON.stringify({ ...grant, maxPaidAttemptLeases: 1 }) + "\n", { mode: 0o600 });
  return { root, epoch, marker };
}
test("two processes racing for the single slot get one claim, and a fresh process cannot reopen it", async (t) => {
  const { root, epoch } = fixture(t);
  const moduleUrl = new URL("./paid_attempt_custody.mjs", import.meta.url).href;
  const code = `import { makePaidAttemptCustody } from ${JSON.stringify(moduleUrl)};
    const s = makePaidAttemptCustody(process.argv[1], () => true);
    console.log(s.claim(JSON.parse(process.argv[2]), 1));`;
  const consume = async () => (await run(process.execPath,
    ["--input-type=module", "-e", code, root, JSON.stringify(grant)])).stdout.trim();
  assert.deepEqual((await Promise.all([consume(), consume()])).sort(), ["false", "true"]);
  assert.equal(await consume(), "false");
  assert.deepEqual(readdirSync(epoch).sort(), ["attempt-01", "grant.json"]);
});
test("no mount, missing or wrong grant, changed budget and substituted slots fail closed", (t) => {
  const { root, epoch, marker } = fixture(t);
  const store = makePaidAttemptCustody(root, () => true);
  store.verify(grant, 1);
  assert.throws(() => makePaidAttemptCustody(root, () => false).claim(grant, 1));
  assert.throws(() => store.verify({ ...grant, closesAtMs: 2001 }, 1));
  assert.throws(() => store.verify(grant, 2));
  symlinkSync("grant.json", join(epoch, "attempt-01"));
  assert.throws(() => store.claim(grant, 1));
  rmSync(marker);
  assert.throws(() => store.verify(grant, 1));
  assert.deepEqual(readdirSync(epoch), ["attempt-01"]);
});
test("dedicated mount must be exact rather than any ancestor or descendant", () => {
  const line = (m) => `27 22 1:2 / ${m} rw - ext4 /dev/example rw`;
  assert.equal(isExactAttemptMount(line(PAID_ATTEMPT_MOUNT)), true);
  assert.equal(isExactAttemptMount(line("/var/lib")), false);
  assert.equal(isExactAttemptMount(line("/" + basename(PAID_ATTEMPT_MOUNT))), false);
  assert.equal(isExactAttemptMount(line(PAID_ATTEMPT_MOUNT) + "\n" + line(PAID_ATTEMPT_MOUNT)), false);
});
