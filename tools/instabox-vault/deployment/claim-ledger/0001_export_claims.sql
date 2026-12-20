-- Dedicated vault metadata only. Do not apply to a shared app database.
CREATE TABLE IF NOT EXISTS hive_vault_export_claims (
  instance_id TEXT NOT NULL CHECK (length(instance_id) = 32 AND instance_id NOT GLOB '*[^a-f0-9]*'),
  grant_id TEXT NOT NULL CHECK (length(grant_id) = 32 AND grant_id NOT GLOB '*[^a-f0-9]*'),
  object_id TEXT NOT NULL CHECK (length(object_id) = 32 AND object_id NOT GLOB '*[^a-f0-9]*'),
  ciphertext_sha256 TEXT NOT NULL CHECK (length(ciphertext_sha256) = 64 AND ciphertext_sha256 NOT GLOB '*[^a-f0-9]*'),
  ciphertext_bytes INTEGER NOT NULL CHECK (ciphertext_bytes BETWEEN 1 AND 34603008),
  issued_at INTEGER NOT NULL CHECK (issued_at > 0),
  expires_at INTEGER NOT NULL CHECK (expires_at BETWEEN issued_at + 1 AND issued_at + 600),
  claimed_at INTEGER NOT NULL CHECK (claimed_at >= issued_at AND claimed_at < expires_at),
  PRIMARY KEY (instance_id, grant_id)
) STRICT, WITHOUT ROWID;

-- Also keep INSERT OR REPLACE from silently replacing claims when SQLite
-- recursive delete triggers are disabled. The fixed claim query sees no row.
CREATE TRIGGER IF NOT EXISTS hive_vault_claims_no_replace
BEFORE INSERT ON hive_vault_export_claims
WHEN EXISTS (SELECT 1 FROM hive_vault_export_claims
             WHERE instance_id = NEW.instance_id AND grant_id = NEW.grant_id)
BEGIN
  SELECT RAISE(IGNORE);
END;

CREATE TRIGGER IF NOT EXISTS hive_vault_claims_no_update
BEFORE UPDATE ON hive_vault_export_claims
BEGIN
  SELECT RAISE(ABORT, 'vault claims are immutable');
END;

CREATE TRIGGER IF NOT EXISTS hive_vault_claims_no_delete
BEFORE DELETE ON hive_vault_export_claims
BEGIN
  SELECT RAISE(ABORT, 'vault claims are immutable');
END;
