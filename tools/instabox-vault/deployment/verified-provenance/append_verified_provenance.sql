INSERT INTO hive_vault_verified_provenance
  (instance_id, object_id, ciphertext_sha256, ciphertext_bytes, producer_id, key_id, attested_at, expires_at, verified_at)
SELECT ?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, unixepoch()
WHERE ?7 <= unixepoch() AND unixepoch() < ?8 AND ?8 = ?7 + 90
ON CONFLICT (instance_id, object_id) DO NOTHING
RETURNING instance_id AS instance, object_id, ciphertext_sha256 AS sha256, ciphertext_bytes AS size_bytes;
