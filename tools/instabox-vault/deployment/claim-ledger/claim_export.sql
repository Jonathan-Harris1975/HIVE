-- Bind values only from the exact, independently verified binary owner signature
-- and the matching ciphertext. Re-check expiry using the database clock.
-- Return exactly one matching row to authorize a single staging attempt.
INSERT INTO hive_vault_export_claims
  (instance_id, grant_id, object_id, ciphertext_sha256, ciphertext_bytes, issued_at, expires_at, claimed_at)
SELECT ?1, ?2, ?3, ?4, ?5, ?6, ?7, unixepoch()
WHERE ?6 <= unixepoch()
  AND unixepoch() < ?7
  AND ?7 BETWEEN ?6 + 1 AND ?6 + 600
ON CONFLICT (instance_id, grant_id) DO NOTHING
RETURNING instance_id, grant_id, object_id, ciphertext_sha256, ciphertext_bytes, claimed_at;
