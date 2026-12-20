SELECT instance_id AS instance, object_id, ciphertext_sha256 AS sha256, ciphertext_bytes AS size_bytes
FROM hive_vault_verified_provenance WHERE instance_id = ?1 AND object_id = ?2;
