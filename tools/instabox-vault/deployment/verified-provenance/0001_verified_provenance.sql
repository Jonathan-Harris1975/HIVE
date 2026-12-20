-- One dedicated provenance database; do not reuse ingestion or export claims.
CREATE TABLE IF NOT EXISTS hive_vault_verified_provenance (
  instance_id TEXT NOT NULL CHECK (length(instance_id) = 32 AND instance_id NOT GLOB '*[^a-f0-9]*'),
  object_id TEXT NOT NULL CHECK (length(object_id) = 32 AND object_id NOT GLOB '*[^a-f0-9]*'),
  ciphertext_sha256 TEXT NOT NULL CHECK (length(ciphertext_sha256) = 64 AND ciphertext_sha256 NOT GLOB '*[^a-f0-9]*'),
  ciphertext_bytes INTEGER NOT NULL CHECK (ciphertext_bytes BETWEEN 1 AND 9437184),
  producer_id TEXT NOT NULL CHECK (length(producer_id) BETWEEN 2 AND 40),
  key_id TEXT NOT NULL CHECK (length(key_id) BETWEEN 8 AND 80),
  attested_at INTEGER NOT NULL CHECK (attested_at > 0),
  expires_at INTEGER NOT NULL CHECK (expires_at = attested_at + 90),
  verified_at INTEGER NOT NULL CHECK (verified_at >= attested_at AND verified_at < expires_at),
  PRIMARY KEY (instance_id, object_id)
) STRICT, WITHOUT ROWID;

CREATE TRIGGER IF NOT EXISTS hive_vault_provenance_no_replace
BEFORE INSERT ON hive_vault_verified_provenance
WHEN EXISTS (SELECT 1 FROM hive_vault_verified_provenance
             WHERE instance_id = NEW.instance_id AND object_id = NEW.object_id)
BEGIN SELECT RAISE(IGNORE); END;

CREATE TRIGGER IF NOT EXISTS hive_vault_provenance_no_update
BEFORE UPDATE ON hive_vault_verified_provenance
BEGIN SELECT RAISE(ABORT, 'immutable provenance'); END;

CREATE TRIGGER IF NOT EXISTS hive_vault_provenance_no_delete
BEFORE DELETE ON hive_vault_verified_provenance
BEGIN SELECT RAISE(ABORT, 'immutable provenance'); END;
