-- Dedicated ingestion custody DB/binding, not the export approval database.
CREATE TABLE IF NOT EXISTS hive_vault_ingestion_claims (
  instance_id TEXT NOT NULL CHECK (length(instance_id) = 32 AND instance_id NOT GLOB '*[^a-f0-9]*'),
  job_id TEXT NOT NULL CHECK (length(job_id) = 32 AND job_id NOT GLOB '*[^a-f0-9]*'),
  ciphertext_sha256 TEXT NOT NULL CHECK (length(ciphertext_sha256) = 64 AND ciphertext_sha256 NOT GLOB '*[^a-f0-9]*'),
  ciphertext_bytes INTEGER NOT NULL CHECK (ciphertext_bytes BETWEEN 1 AND 9437184),
  issued_at INTEGER NOT NULL CHECK (issued_at > 0),
  expires_at INTEGER NOT NULL CHECK (expires_at = issued_at + 90),
  claimed_at INTEGER NOT NULL CHECK (claimed_at >= issued_at AND claimed_at < expires_at),
  PRIMARY KEY (instance_id, job_id)
) STRICT, WITHOUT ROWID;

CREATE TRIGGER IF NOT EXISTS hive_vault_ingestion_no_replace
BEFORE INSERT ON hive_vault_ingestion_claims
WHEN EXISTS (SELECT 1 FROM hive_vault_ingestion_claims
             WHERE instance_id = NEW.instance_id AND job_id = NEW.job_id)
BEGIN
  SELECT RAISE(IGNORE);
END;

CREATE TRIGGER IF NOT EXISTS hive_vault_ingestion_no_update
BEFORE UPDATE ON hive_vault_ingestion_claims
BEGIN
  SELECT RAISE(ABORT, 'ingestion claims are immutable');
END;

CREATE TRIGGER IF NOT EXISTS hive_vault_ingestion_no_delete
BEFORE DELETE ON hive_vault_ingestion_claims
BEGIN
  SELECT RAISE(ABORT, 'ingestion claims are immutable');
END;
