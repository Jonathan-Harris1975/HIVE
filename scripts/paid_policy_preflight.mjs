import { verifyOpenRouterPolicy } from "./paid_authority.mjs";

// This diagnostic reads the dedicated policy metadata only and cannot issue a
// permit, sign a lease, open a listener, reserve custody or invoke inference.
const get = (key) => process.env["HIVE_PAID_AUTHORITY_" + key] || "";
let passed = false;
try {
  const signal = AbortSignal.timeout(3000);
  passed = await verifyOpenRouterPolicy({ workspaceId: get("WORKSPACE_ID"), providerKeyHash: get("PROVIDER_KEY_HASH"),
    guardrailId: get("MODEL_POLICY_ID"), budgetGuardrailId: get("BUDGET_POLICY_ID"),
    openRouterRead: get("OPENROUTER_READ_KEY") }, fetch, signal);
} catch { /* report no response content or credential material */ }
process.stdout.write(JSON.stringify({ schema: "hive-paid-policy-preflight/v1", passed, releaseAuthorized: false }) + "\n");
process.exitCode = passed ? 0 : 1;
