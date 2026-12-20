-- Fixed bind order: instance, job ID (also opaque object ID), ciphertext
-- digest, ciphertext byte count, signed issue time, exact expiry time.
INSERT INTO hive_vault_ingestion_claims
  (instance_id, job_id, ciphertext_sha256, ciphertext_bytes, issued_at, expires_at, claimed_at)
SELECT ?1, ?2, ?3, ?4, ?5, ?6, unixepoch()
WHERE ?5 <= unixepoch()
  AND unixepoch() < ?6
  AND ?6 = ?5 + 90
ON CONFLICT (instance_id, job_id) DO NOTHING
RETURNING instance_id AS instance, job_id, claimed_at, ciphertext_sha256 AS sha256, ciphertext_bytes AS size_bytes;
