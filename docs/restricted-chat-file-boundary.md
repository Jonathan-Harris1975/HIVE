# HIVE Chat credentials and restricted files

Ordinary HIVE Chat is advisory and for public or redacted material. Do not submit
credentials or unredacted sensitive content. A vault reference is not a secret
value; workloads resolve a scoped credential separately at execution time. Rotate
any credential known to have been pasted. Do not treat matching rules as proof
that an unknown, encoded or reflowed secret cannot escape detection.

Interactive streaming, file questions and generated conversation titles reject
recognisable credentials before the model request. New uploads are screened
before durable storage; indexing and retrieval also reject recognisable
credential material before embedding or inference. Unsupported, opaque, nested
or incompletely extracted uploads are refused. Ordinary chat does not accept new
ZIP-based uploads, including DOCX and XLSX: a bounded archive reader alone
does not establish that all member data was reviewed. Export redacted text,
CSV, or a text-only PDF within the supported bounds. Guarded inspection of
previously stored archives and separate repository intake are unchanged. Upload handling
can briefly stage bytes during parsing, but deletes staging files. No audit
result includes a detected credential value or a parsing exception. This does
not change production AIMS, RAMS or MAST routes.

## Unredacted files: stay disabled

A different display mode in the present chat is not a restricted workspace. The
ordinary HIVE access key is shared; HIVE stores originals and chat messages and
can derive chunks or embeddings. The current provider data-collection control
does not eliminate inference disclosure, application storage, or backup copies.

Before opening a separate local-only workspace:

1. Designate a trusted named workstation or dedicated host; verify named identity,
   MFA for remote access, per-request file ownership, and no reuse of shared HIVE
   credentials. Start without exposing an internet-facing origin.
2. Verify the inference and extraction run entirely on that host, with no
   external AI, fallback, thumbnails, telemetry, or indexing. Block processing
   if the approved engine is unavailable. No password, API key or private key
   becomes model input even in this workspace.
3. Isolate each request and verify encrypted storage only where unavoidable,
   short expiry, no content logs or search indexing, no unapproved crash dumps or
   swap copies, and verified deletion of original, derived and any backup copies.
4. Prove allowed and denied access, no egress, cleanup on success/failure,
   expiry and restore behaviour with synthetic documents. Only then authorise
   a first real file. Do not use ordinary HIVE's existing stores as a fallback.
