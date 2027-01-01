from __future__ import annotations

import logging
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any, Iterator

from app.core.config import Settings
from app.storage.d1_sql_client import D1Connection
from app.storage.sql_store_utils import (
    _default_conversation_title,
    _float_or_none,
    _int_or_none,
    _json_dumps_safe,
    _json_or_none,
    _now,
    _query_terms,
    _score_chunk,
    _strip_nul,
    _strip_nul_text,
)

logger = logging.getLogger("uvicorn.error.hive.sql_store")


class SqlStore:
    """Optional SQL persistence layer for HIVE.

    Production rules:
    - Works with SQLite for local/dev smoke tests.
    - Works with PostgreSQL or Cloudflare D1 for production persistence.
    - Uses true UPSERTs instead of insert-then-update exception flow.
    - Rolls back every failed transaction before closing. D1 writes use its
      atomic batch endpoint because its HTTP API has no interactive transaction.
    - Returns structured diagnostics; chat/file routes keep working if DB writes fail.
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.url = settings.sql_database_url

    @property
    def selected_backend(self) -> str:
        return self.settings.selected_database_backend

    @property
    def enabled(self) -> bool:
        return self.settings.sql_database_configured

    @property
    def dialect(self) -> str:
        return self.selected_backend

    def safe_config(self) -> dict[str, object]:
        return {
            "enabled": self.enabled,
            "dialect": self.dialect if self.enabled else None,
            "host_configured": bool(self.settings.database_host),
            "user_configured": bool(self.settings.database_user),
            "password_configured": bool(self.settings.database_password),
            "database_name": self.settings.database_name or None,
            "d1_database_id_configured": bool(self.settings.database_d1_database_id),
            "url_configured": bool(self.settings.database_url),
            "sslmode": self.settings.database_sslmode or None,
            "connect_timeout_seconds": self.settings.database_connect_timeout_seconds,
            "statement_timeout_seconds": self.settings.database_statement_timeout_seconds,
            "statement_timeout_sql": self._postgres_statement_timeout_sql()
            if self.dialect == "postgres"
            else None,
        }

    def init_schema(self) -> dict[str, object]:
        if not self.enabled:
            return {
                "ok": False,
                "enabled": False,
                "message": "SQL database is disabled or not configured.",
            }

        statements = self._schema_statements()
        try:
            with self._transaction() as cur:
                for statement in statements:
                    cur.execute(statement)
                self._ensure_auto_titled_column(cur)
                self._ensure_message_order_column(cur)
            return {
                "ok": True,
                "enabled": True,
                "dialect": self.dialect,
                "tables": self.table_names(),
            }
        except Exception as exc:  # pragma: no cover - exact driver exceptions vary by provider
            return {"ok": False, "enabled": True, "dialect": self.dialect, "error": str(exc)}

    def diagnostics(self) -> dict[str, object]:
        payload: dict[str, object] = {"ok": True, **self.safe_config()}
        if not self.enabled:
            payload["probe"] = {"ok": False, "message": "SQL database disabled."}
            return payload
        try:
            with self._connect() as conn:
                cur = conn.cursor()
                cur.execute(self._select_one_sql())
                row = cur.fetchone()
            payload["probe"] = {"ok": True, "result": row[0] if row else None}
        except Exception as exc:  # pragma: no cover
            payload["ok"] = False
            payload["probe"] = {"ok": False, "error": str(exc)}
        return payload

    def ping_write(self) -> dict[str, object]:
        """Verify that the SQL write path can commit and roll back cleanly.

        This creates and deletes a tiny probe conversation in one transaction. It is
        safe to run repeatedly and should be the first check after a DB error.
        """

        if not self.enabled:
            return {"ok": False, "enabled": False}

        probe_id = f"probe-{uuid.uuid4()}"
        now = _now()
        try:
            with self._transaction() as cur:
                cur.execute(
                    self._sql(
                        "INSERT INTO hive_conversations (id, mode, model, title, created_at, updated_at) VALUES (__PARAM__, __PARAM__, __PARAM__, __PARAM__, __PARAM__, __PARAM__)"
                    ),
                    (probe_id, "diagnostic", "probe", "SQL write probe", now, now),
                )
                cur.execute(
                    self._sql("DELETE FROM hive_conversations WHERE id=__PARAM__"), (probe_id,)
                )
            return {"ok": True, "enabled": True, "dialect": self.dialect, "probe_id": probe_id}
        except Exception as exc:  # pragma: no cover
            return {
                "ok": False,
                "enabled": True,
                "dialect": self.dialect,
                "probe_id": probe_id,
                "error": str(exc),
            }

    def record_chat(
        self,
        *,
        conversation_id: str | None,
        mode: str,
        user_message: str,
        assistant_reply: str | None,
        model_used: str | None,
        provider: str | None,
        usage: dict[str, Any] | None,
        metadata: dict[str, Any] | None = None,
        extra_usage: list[dict[str, Any]] | None = None,
    ) -> dict[str, object]:
        if not self.enabled:
            return {"ok": False, "enabled": False}

        conv_id = conversation_id or str(uuid.uuid4())
        total_tokens = _int_or_none((usage or {}).get("total_tokens"))
        cost = _float_or_none((usage or {}).get("cost"))
        created = _now()
        metadata_json = _json_dumps_safe(metadata or {})
        safe_reply = _strip_nul_text(assistant_reply or "")
        safe_user_message = _strip_nul_text(user_message or "")
        safe_model_used = _strip_nul_text(model_used) if model_used else None
        safe_provider = _strip_nul_text(provider) if provider else None
        schema_init_result: dict[str, object] | None = None

        for attempt in range(2):
            try:
                with self._transaction() as cur:
                    self._upsert_conversation(
                        cur,
                        conv_id,
                        mode,
                        safe_model_used,
                        created,
                        title=_default_conversation_title(safe_user_message),
                    )
                    cur.execute(
                        self._sql(
                            "UPDATE hive_conversations SET message_order=message_order+2 "
                            "WHERE id=__PARAM__"
                        ),
                        (_strip_nul_text(conv_id),),
                    )
                    self._insert_message(
                        cur,
                        conv_id,
                        "user",
                        safe_user_message,
                        None,
                        None,
                        None,
                        None,
                        metadata_json,
                        created,
                        -1,
                    )
                    assistant_message_id = "tracked:" + str(uuid.uuid4())
                    self._insert_message(
                        cur,
                        conv_id,
                        "assistant",
                        safe_reply,
                        safe_model_used,
                        safe_provider,
                        total_tokens,
                        cost,
                        metadata_json,
                        created,
                        0,
                        message_id=assistant_message_id,
                    )
                    if usage:
                        self._insert_cost_event(
                            cur, conv_id, safe_model_used, safe_provider, usage, created,
                            event_id="assistant:" + assistant_message_id,
                        )
                    for usage_attempt in extra_usage or []:
                        attempt_usage = usage_attempt.get("usage")
                        self._insert_cost_event(
                            cur, conv_id, usage_attempt.get("model"), usage_attempt.get("provider"),
                            attempt_usage if isinstance(attempt_usage, dict) else {}, created,
                        )
                response: dict[str, object] = {"ok": True, "conversation_id": conv_id}
                if schema_init_result is not None:
                    response["schema_auto_init"] = schema_init_result
                return response
            except Exception as exc:  # pragma: no cover
                error = str(exc)
                if attempt == 0 and self._looks_like_missing_schema_error(error):
                    schema_init_result = self.init_schema()
                    if schema_init_result.get("ok"):
                        continue
                    return {
                        "ok": False,
                        "conversation_id": conv_id,
                        "error": error,
                        "schema_auto_init": schema_init_result,
                    }
                return {"ok": False, "conversation_id": conv_id, "error": error}

        return {"ok": False, "conversation_id": conv_id, "error": "record_chat_retry_exhausted"}

    def record_usage_event(
        self,
        *,
        conversation_id: str,
        model_used: str | None,
        provider: str | None,
        usage: dict[str, Any],
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, object]:
        """Record cost for model calls that do not create a chat message."""

        if not self.enabled:
            return {"ok": False, "enabled": False}
        enriched_usage = dict(usage)
        if metadata:
            enriched_usage["hive_metadata"] = metadata
        try:
            with self._transaction() as cur:
                self._insert_cost_event(
                    cur,
                    conversation_id,
                    model_used,
                    provider,
                    enriched_usage,
                    _now(),
                )
            return {"ok": True, "conversation_id": conversation_id}
        except Exception as exc:  # pragma: no cover - driver-specific failures
            return {"ok": False, "conversation_id": conversation_id, "error": str(exc)}

    def reconcile_interrupted_usage(
        self, *, conversation_id: str, message_id: str, usage: dict[str, Any],
        model: str | None, provider: str | None,
    ) -> dict[str, object]:
        """Attach provider-confirmed usage once, atomically, to an interrupted turn."""
        if not self.enabled:
            return {"ok": False, "enabled": False}
        event_id = "assistant:" + message_id
        try:
            with self._transaction() as cur:
                cur.execute(self._sql("""
                    INSERT INTO hive_cost_events
                    (id, conversation_id, model, provider, prompt_tokens, completion_tokens,
                     total_tokens, cost_usd, usage_json, created_at)
                    SELECT __PARAM__, conversation_id, __PARAM__, __PARAM__, __PARAM__, __PARAM__,
                           __PARAM__, __PARAM__, __PARAM__, __PARAM__
                    FROM hive_messages WHERE id=__PARAM__ AND conversation_id=__PARAM__
                      AND role='assistant' AND cost_usd IS NULL
                    ON CONFLICT(id) DO NOTHING
                """), (event_id, model, provider, usage.get("prompt_tokens"),
                       usage.get("completion_tokens"), usage.get("total_tokens"), usage.get("cost"),
                       _json_dumps_safe(usage), _now(), message_id, conversation_id))
                cur.execute(self._sql("""
                    UPDATE hive_messages SET cost_usd=__PARAM__, token_total=__PARAM__,
                      model=COALESCE(__PARAM__, model), provider=COALESCE(__PARAM__, provider)
                    WHERE id=__PARAM__ AND conversation_id=__PARAM__ AND role='assistant'
                      AND cost_usd IS NULL AND EXISTS (SELECT 1 FROM hive_cost_events WHERE id=__PARAM__)
                """), (usage.get("cost"), usage.get("total_tokens"), model, provider,
                       message_id, conversation_id, event_id))
            return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def unresolved_interrupted_usage(self, conversation_id: str) -> list[dict[str, Any]]:
        """Find recoverable turns even when they are outside the displayed history page."""
        if not self.enabled:
            return []
        try:
            with self._connect() as conn:
                cur = conn.cursor()
                cur.execute(self._sql("""
                    SELECT id, role, cost_usd, metadata_json FROM hive_messages
                    WHERE conversation_id=__PARAM__ AND role='assistant' AND cost_usd IS NULL
                      AND metadata_json LIKE __PARAM__ ORDER BY created_at ASC, id ASC
                """), (conversation_id, "%generation_id%"))
                messages = self._fetch_dicts(cur)
            for message in messages:
                message["metadata"] = _json_or_none(message.pop("metadata_json", None))
            return messages
        except Exception as exc:
            logger.warning("Unresolved usage lookup failed: %s", type(exc).__name__)
            return []

    def record_file(
        self, file_result: Any, extra_metadata: dict[str, Any] | None = None
    ) -> dict[str, object]:
        if not self.enabled:
            return {"ok": False, "enabled": False}

        data = asdict(file_result) if is_dataclass(file_result) else dict(file_result)
        object_key = data.get("object_key") or data.get("key")
        if not object_key:
            return {"ok": False, "error": "file result has no object_key"}

        if extra_metadata:
            data = dict(data)
            data.update(extra_metadata)
        data = _strip_nul(data)
        now = _now()
        metadata_json = _json_dumps_safe(data)
        try:
            with self._transaction() as cur:
                self._upsert_file(cur, data, metadata_json, now)
            return {"ok": True, "object_key": object_key}
        except Exception as exc:  # pragma: no cover
            return {"ok": False, "object_key": object_key, "error": str(exc)}

    def record_file_chunks(
        self,
        *,
        object_key: str,
        chunks: list[dict[str, Any]],
        source_metadata: dict[str, Any] | None = None,
        replace_existing: bool = True,
    ) -> dict[str, object]:
        """Persist chunk records for one stored file.

        Existing chunks are replaced by default so re-chunking with a new chunk
        size cannot leave stale records behind.
        """

        if not self.enabled:
            return {"ok": False, "enabled": False}
        if not object_key:
            return {"ok": False, "error": "object_key is required"}
        object_key = _strip_nul_text(object_key)

        now = _now()
        try:
            with self._transaction() as cur:
                if replace_existing:
                    cur.execute(
                        self._sql("DELETE FROM hive_file_chunks WHERE object_key=__PARAM__"),
                        (object_key,),
                    )
                for chunk in chunks:
                    metadata = dict(source_metadata or {})
                    metadata.update(chunk.get("metadata") or {})
                    self._upsert_file_chunk(cur, object_key, chunk, metadata, now)
            return {
                "ok": True,
                "object_key": object_key,
                "chunk_count": len(chunks),
                "replaced_existing": replace_existing,
            }
        except Exception as exc:  # pragma: no cover
            return {
                "ok": False,
                "object_key": object_key,
                "chunk_count": len(chunks),
                "error": str(exc),
            }

    def list_file_chunks(
        self,
        *,
        object_key: str,
        limit: int = 50,
        offset: int = 0,
        include_content: bool = False,
    ) -> dict[str, object]:
        if not self.enabled:
            return {"ok": False, "enabled": False}
        content_column = (
            "content" if include_content else "SUBSTR(content, 1, 360) AS content_preview"
        )
        try:
            with self._connect() as conn:
                cur = conn.cursor()
                cur.execute(
                    self._sql(
                        """
                    SELECT id, object_key, chunk_index, __CONTENT_COLUMN__, char_start, char_end,
                           token_estimate, content_sha256, metadata_json, created_at, updated_at
                    FROM hive_file_chunks
                    WHERE object_key=__PARAM__
                    ORDER BY chunk_index ASC
                    LIMIT __PARAM__ OFFSET __PARAM__
                    """
                    ).replace("__CONTENT_COLUMN__", content_column),
                    (object_key, _int_or_none(limit) or 50, _int_or_none(offset) or 0),
                )
                rows = self._fetch_dicts(cur)
            for row in rows:
                row["metadata"] = _json_or_none(row.pop("metadata_json", None))
            return {
                "ok": True,
                "enabled": True,
                "object_key": object_key,
                "count": len(rows),
                "chunks": rows,
            }
        except Exception as exc:  # pragma: no cover
            return {"ok": False, "enabled": True, "object_key": object_key, "error": str(exc)}

    def search_file_chunks(
        self,
        *,
        query: str,
        object_key: str | None = None,
        limit: int = 6,
        candidate_limit: int = 300,
    ) -> dict[str, object]:
        """Simple SQL-backed lexical retrieval for chunked files.

        This is intentionally not a Vectorize replacement. It gives HIVE a stable
        retrieval contract before embeddings are introduced.
        """

        if not self.enabled:
            return {"ok": False, "enabled": False}
        p = self._param()
        terms = _query_terms(query)
        where_parts: list[str] = []
        params: list[Any] = []
        if object_key:
            where_parts.append(f"object_key={p}")
            params.append(object_key)
        if terms:
            term_sql = " OR ".join([f"LOWER(content) LIKE {p}" for _ in terms])
            where_parts.append(f"({term_sql})")
            params.extend([f"%{term}%" for term in terms])
        where_sql = "WHERE " + " AND ".join(where_parts) if where_parts else ""
        try:
            with self._connect() as conn:
                cur = conn.cursor()
                cur.execute(
                    self._sql(
                        """
                    SELECT id, object_key, chunk_index, content, char_start, char_end,
                           token_estimate, content_sha256, metadata_json, created_at, updated_at
                    FROM hive_file_chunks
                    __WHERE_SQL__
                    ORDER BY object_key ASC, chunk_index ASC
                    LIMIT __PARAM__
                    """
                    ).replace("__WHERE_SQL__", where_sql),
                    tuple(params + [_int_or_none(candidate_limit) or 300]),
                )
                rows = self._fetch_dicts(cur)
            for row in rows:
                row["metadata"] = _json_or_none(row.pop("metadata_json", None))
                row["score"] = _score_chunk(str(row.get("content") or ""), query)
            rows.sort(
                key=lambda item: (
                    float(item.get("score") or 0),
                    -int(item.get("chunk_index") or 0),
                ),
                reverse=True,
            )
            selected = rows[: _int_or_none(limit) or 6]
            return {
                "ok": True,
                "enabled": True,
                "query": query,
                "object_key": object_key,
                "terms": terms,
                "retrieval_source": "sql",
                "retrieval_mode": "sql",
                "fallback_used": False,
                "vector_hits": 0,
                "sql_fallback_hits": len(selected),
                "candidate_count": len(rows),
                "count": len(selected),
                "chunks": selected,
            }
        except Exception as exc:  # pragma: no cover
            return {
                "ok": False,
                "enabled": True,
                "query": query,
                "object_key": object_key,
                "error": str(exc),
            }

    def get_file_chunks_by_ids(
        self,
        *,
        chunk_ids: list[str],
        object_key: str | None = None,
        include_content: bool = True,
    ) -> dict[str, object]:
        """Fetch SQL chunk rows by their IDs in caller-supplied order.

        Vectorize vector IDs are the same as SQL chunk IDs, so this is the
        bridge back from semantic matches to the durable source-of-truth rows.
        """

        if not self.enabled:
            return {"ok": False, "enabled": False}
        clean_ids = [str(item) for item in chunk_ids if item]
        if not clean_ids:
            return {"ok": True, "enabled": True, "count": 0, "chunks": []}
        p = self._param()
        placeholders = ", ".join([p for _ in clean_ids])
        content_column = (
            "content" if include_content else "SUBSTR(content, 1, 360) AS content_preview"
        )
        params: list[Any] = list(clean_ids)
        where_object = ""
        if object_key:
            where_object = f" AND object_key={p}"
            params.append(object_key)
        try:
            with self._connect() as conn:
                cur = conn.cursor()
                cur.execute(
                    self._sql(
                        """
                    SELECT id, object_key, chunk_index, __CONTENT_COLUMN__, char_start, char_end,
                           token_estimate, content_sha256, metadata_json, created_at, updated_at
                    FROM hive_file_chunks
                    WHERE id IN (__PLACEHOLDERS__)__WHERE_OBJECT__
                    """
                    )
                    .replace("__CONTENT_COLUMN__", content_column)
                    .replace("__PLACEHOLDERS__", placeholders)
                    .replace("__WHERE_OBJECT__", where_object),
                    tuple(params),
                )
                rows = self._fetch_dicts(cur)
            order = {chunk_id: index for index, chunk_id in enumerate(clean_ids)}
            for row in rows:
                row["metadata"] = _json_or_none(row.pop("metadata_json", None))
            rows.sort(key=lambda item: order.get(str(item.get("id")), len(order)))
            return {"ok": True, "enabled": True, "count": len(rows), "chunks": rows}
        except Exception as exc:  # pragma: no cover
            return {"ok": False, "enabled": True, "error": str(exc), "chunk_ids": clean_ids}

    def table_counts(self) -> dict[str, object]:
        """Return safe row counts for operational tables.

        Each table count uses a separate connection so one missing table does not
        poison the rest of the diagnostic check on PostgreSQL.
        """

        if not self.enabled:
            return {"ok": False, "enabled": False}
        counts: dict[str, int | str] = {}
        for table in self.table_names():
            try:
                with self._connect() as conn:
                    cur = conn.cursor()
                    safe_table = self._sql_table(table)
                    statement = self._sql("SELECT COUNT(*) FROM __TABLE__").replace(
                        "__TABLE__", safe_table
                    )
                    cur.execute(statement)
                    row = cur.fetchone()
                    counts[table] = int(row[0]) if row else 0
            except Exception as exc:  # table may not exist before /db/init
                counts[table] = f"unavailable: {exc}"
        return {"ok": True, "enabled": True, "counts": counts}

    def list_conversations(self, *, limit: int = 50) -> dict[str, object]:
        if not self.enabled:
            return {"ok": False, "enabled": False}
        sql = self._sql("""
            WITH recent_conversations AS (
              SELECT id, mode, model, title, auto_titled, created_at, updated_at
              FROM hive_conversations
              ORDER BY updated_at DESC
              LIMIT __PARAM__
            )
            SELECT
              c.id,
              c.mode,
              c.model,
              c.title,
              c.auto_titled,
              c.created_at,
              c.updated_at,
              COUNT(m.id) AS message_count,
              CASE WHEN COUNT(CASE WHEN m.role='assistant' AND m.token_total IS NULL THEN 1 END) > 0
                THEN NULL ELSE SUM(CASE WHEN m.role='assistant' THEN m.token_total ELSE 0 END) END AS total_tokens,
              CASE WHEN COUNT(CASE WHEN m.role='assistant' AND m.cost_usd IS NULL THEN 1 END) > 0
                OR (SELECT COUNT(*) FROM hive_cost_events e WHERE e.conversation_id=c.id AND e.cost_usd IS NULL) > 0
              OR COUNT(CASE WHEN m.role='assistant' AND m.id LIKE 'tracked:%' AND NOT EXISTS (
                    SELECT 1 FROM hive_cost_events e
                    WHERE e.conversation_id=c.id AND e.id='assistant:' || m.id
                 ) THEN 1 END) > 0
                THEN NULL ELSE (SELECT SUM(e.cost_usd) FROM hive_cost_events e WHERE e.conversation_id=c.id) END AS total_cost_usd,
              CASE WHEN COUNT(CASE WHEN m.role='assistant' AND m.cost_usd IS NULL THEN 1 END) > 0
                OR (SELECT COUNT(*) FROM hive_cost_events e WHERE e.conversation_id=c.id AND e.cost_usd IS NULL) > 0
              OR COUNT(CASE WHEN m.role='assistant' AND m.id LIKE 'tracked:%' AND NOT EXISTS (
                    SELECT 1 FROM hive_cost_events e
                    WHERE e.conversation_id=c.id AND e.id='assistant:' || m.id
                 ) THEN 1 END) > 0
                THEN NULL ELSE (SELECT SUM(e.cost_usd) FROM hive_cost_events e WHERE e.conversation_id=c.id) END AS cost_usd
            FROM recent_conversations c
            LEFT JOIN hive_messages m ON m.conversation_id = c.id
            GROUP BY c.id, c.mode, c.model, c.title, c.auto_titled, c.created_at, c.updated_at
            ORDER BY c.updated_at DESC
        """)
        schema_init_result: dict[str, object] | None = None
        for attempt in range(2):
            try:
                with self._connect() as conn:
                    cur = conn.cursor()
                    cur.execute(sql, (_int_or_none(limit) or 50,))
                    rows = self._fetch_dicts(cur)
                for row in rows:
                    row["auto_titled"] = bool(row.get("auto_titled"))
                response: dict[str, object] = {
                    "ok": True,
                    "enabled": True,
                    "count": len(rows),
                    "conversations": rows,
                }
                if schema_init_result is not None:
                    response["schema_auto_init"] = schema_init_result
                return response
            except Exception as exc:  # pragma: no cover
                error = str(exc)
                if attempt == 0 and self._looks_like_missing_schema_error(error):
                    schema_init_result = self.init_schema()
                    if schema_init_result.get("ok"):
                        continue
                    return {
                        "ok": False,
                        "enabled": True,
                        "error": error,
                        "schema_auto_init": schema_init_result,
                    }
                return {"ok": False, "enabled": True, "error": error}
        return {"ok": False, "enabled": True, "error": "list_conversations_retry_exhausted"}

    def rename_conversation(self, conversation_id: str, title: str) -> dict[str, object]:
        if not self.enabled:
            return {"ok": False, "enabled": False}
        clean_title = " ".join((title or "").split()).strip()
        if not clean_title:
            return {"ok": False, "enabled": True, "error": "title_required"}
        try:
            with self._transaction() as cur:
                cur.execute(
                    self._sql(
                        "UPDATE hive_conversations SET title=__PARAM__, auto_titled=0, updated_at=__PARAM__ WHERE id=__PARAM__"
                    ),
                    (clean_title[:200], _now(), conversation_id),
                )
                updated = int(cur.rowcount or 0)
            if updated == 0:
                return {
                    "ok": False,
                    "enabled": True,
                    "error": "conversation_not_found",
                    "conversation_id": conversation_id,
                }
            return {
                "ok": True,
                "enabled": True,
                "conversation_id": conversation_id,
                "title": clean_title[:200],
            }
        except Exception as exc:  # pragma: no cover
            return {
                "ok": False,
                "enabled": True,
                "conversation_id": conversation_id,
                "error": str(exc),
            }

    def set_auto_title(self, conversation_id: str, title: str) -> dict[str, object]:
        if not self.enabled:
            return {"ok": False, "enabled": False}
        clean_title = " ".join((title or "").split()).strip()
        if not clean_title:
            return {"ok": False, "enabled": True, "error": "title_required"}
        try:
            with self._transaction() as cur:
                cur.execute(
                    self._sql(
                        "UPDATE hive_conversations SET title=__PARAM__, auto_titled=1, updated_at=__PARAM__ WHERE id=__PARAM__"
                    ),
                    (clean_title[:200], _now(), conversation_id),
                )
                updated = int(cur.rowcount or 0)
            if updated == 0:
                return {
                    "ok": False,
                    "enabled": True,
                    "conversation_id": conversation_id,
                    "error": "conversation_not_found",
                }
            return {
                "ok": True,
                "enabled": True,
                "conversation_id": conversation_id,
                "title": clean_title[:200],
                "auto_titled": True,
            }
        except Exception as exc:  # pragma: no cover
            return {
                "ok": False,
                "enabled": True,
                "conversation_id": conversation_id,
                "error": str(exc),
            }

    def conversation_auto_title_state(self, conversation_id: str) -> dict[str, object]:
        if not self.enabled or not conversation_id:
            return {"ok": False, "enabled": self.enabled, "conversation_id": conversation_id}
        try:
            with self._connect() as conn:
                cur = conn.cursor()
                cur.execute(
                    self._sql(
                        "SELECT id, title, auto_titled FROM hive_conversations WHERE id=__PARAM__"
                    ),
                    (conversation_id,),
                )
                rows = self._fetch_dicts(cur)
            if not rows:
                return {
                    "ok": False,
                    "enabled": True,
                    "conversation_id": conversation_id,
                    "error": "conversation_not_found",
                }
            row = rows[0]
            return {
                "ok": True,
                "enabled": True,
                "conversation_id": conversation_id,
                "title": row.get("title"),
                "auto_titled": bool(row.get("auto_titled")),
            }
        except Exception as exc:  # pragma: no cover
            return {
                "ok": False,
                "enabled": True,
                "conversation_id": conversation_id,
                "error": str(exc),
            }

    def delete_conversation(self, conversation_id: str) -> dict[str, object]:
        if not self.enabled:
            return {"ok": False, "enabled": False}
        try:
            with self._transaction() as cur:
                cur.execute(
                    self._sql("SELECT id FROM hive_conversations WHERE id=__PARAM__"),
                    (conversation_id,),
                )
                exists = cur.fetchone() is not None
                if not exists:
                    return {
                        "ok": False,
                        "enabled": True,
                        "error": "conversation_not_found",
                        "conversation_id": conversation_id,
                    }
                cur.execute(
                    self._sql("DELETE FROM hive_cost_events WHERE conversation_id=__PARAM__"),
                    (conversation_id,),
                )
                cost_events_deleted = int(cur.rowcount or 0) if self.dialect != "d1" else 0
                cur.execute(
                    self._sql("DELETE FROM hive_messages WHERE conversation_id=__PARAM__"),
                    (conversation_id,),
                )
                messages_deleted = int(cur.rowcount or 0) if self.dialect != "d1" else 0
                cur.execute(
                    self._sql("DELETE FROM hive_conversations WHERE id=__PARAM__"),
                    (conversation_id,),
                )
                if self.dialect == "d1":
                    cost_events_deleted, messages_deleted, conversations_deleted = cur.flush_batch()
                else:
                    conversations_deleted = int(cur.rowcount or 0)
            return {
                "ok": conversations_deleted == 1,
                "enabled": True,
                "conversation_id": conversation_id,
                "conversations_deleted": conversations_deleted,
                "messages_deleted": messages_deleted,
                "cost_events_deleted": cost_events_deleted,
            }
        except Exception as exc:  # pragma: no cover
            return {
                "ok": False,
                "enabled": True,
                "conversation_id": conversation_id,
                "error": str(exc),
            }

    def get_conversation(self, conversation_id: str, *, limit: int = 100) -> dict[str, object]:
        if not self.enabled:
            return {"ok": False, "enabled": False}
        try:
            with self._connect() as conn:
                cur = conn.cursor()
                cur.execute(
                    self._sql(
                        "SELECT id, mode, model, title, auto_titled, created_at, updated_at FROM hive_conversations WHERE id=__PARAM__"
                    ),
                    (conversation_id,),
                )
                conversation_rows = self._fetch_dicts(cur)
                if not conversation_rows:
                    return {
                        "ok": False,
                        "enabled": True,
                        "error": "conversation_not_found",
                        "conversation_id": conversation_id,
                    }
                cur.execute(
                    self._sql(
                        """
                    SELECT id, role, content, model, provider, token_total, cost_usd, metadata_json, created_at
                    FROM hive_messages
                    WHERE conversation_id=__PARAM__
                    ORDER BY created_at DESC, message_order DESC, id DESC
                    LIMIT __PARAM__
                    """
                    ),
                    (conversation_id, _int_or_none(limit) or 100),
                )
                messages = list(reversed(self._fetch_dicts(cur)))
            for message in messages:
                message["metadata"] = _json_or_none(message.pop("metadata_json", None))
            conversation = conversation_rows[0]
            conversation["auto_titled"] = bool(conversation.get("auto_titled"))
            return {
                "ok": True,
                "enabled": True,
                "conversation": conversation,
                "message_count": len(messages),
                "messages": messages,
            }
        except Exception as exc:  # pragma: no cover
            logger.warning("Conversation lookup failed: %s", type(exc).__name__)
            return {
                "ok": False,
                "enabled": True,
                "conversation_id": conversation_id,
                "error": "conversation_storage_unavailable",
            }

    def first_conversation_exchange(self, conversation_id: str) -> dict[str, str | None]:
        """Return the first user message and first assistant reply for auto-titling."""

        if not self.enabled or not conversation_id:
            return {"user_message": None, "assistant_reply": None}
        try:
            with self._connect() as conn:
                cur = conn.cursor()
                cur.execute(
                    self._sql(
                        """
                    SELECT role, content
                    FROM hive_messages
                    WHERE conversation_id=__PARAM__ AND role IN ('user', 'assistant')
                    ORDER BY created_at ASC, message_order ASC, id ASC
                    LIMIT 8
                    """
                    ),
                    (conversation_id,),
                )
                rows = self._fetch_dicts(cur)
        except Exception as error:
            logger.warning(
                "SQL query failed conversation_id=%s method=first_conversation_exchange error_type=%s error=%s",
                conversation_id,
                type(error).__name__,
                error,
            )
            return {"user_message": None, "assistant_reply": None}

        first_user: str | None = None
        first_assistant: str | None = None
        for row in rows:
            role = str(row.get("role") or "")
            content = str(row.get("content") or "").strip()
            if not content:
                continue
            if role == "user" and first_user is None:
                first_user = content
            elif role == "assistant" and first_assistant is None:
                first_assistant = content
            if first_user and first_assistant:
                break
        return {"user_message": first_user, "assistant_reply": first_assistant}

    def recent_chat_turns(self, conversation_id: str, *, limit: int = 20) -> list[dict[str, str]]:
        """Return recent user/assistant turns suitable for model context hydration."""

        if not self.enabled or not conversation_id:
            return []
        try:
            with self._connect() as conn:
                cur = conn.cursor()
                cur.execute(
                    self._sql(
                        """
                    SELECT role, content
                    FROM hive_messages
                    WHERE conversation_id=__PARAM__ AND role IN ('user', 'assistant')
                    ORDER BY created_at DESC, message_order DESC, id DESC
                    LIMIT __PARAM__
                    """
                    ),
                    (conversation_id, _int_or_none(limit) or 20),
                )
                rows = list(reversed(self._fetch_dicts(cur)))
            return [
                {"role": str(row.get("role")), "content": str(row.get("content") or "")}
                for row in rows
                if row.get("role") in {"user", "assistant"} and row.get("content")
            ]
        except Exception as error:
            logger.warning(
                "SQL query failed conversation_id=%s method=recent_chat_turns error_type=%s error=%s",
                conversation_id,
                type(error).__name__,
                error,
            )
            return []

    def list_files(self, *, limit: int = 50) -> dict[str, object]:
        if not self.enabled:
            return {"ok": False, "enabled": False}
        try:
            with self._connect() as conn:
                cur = conn.cursor()
                cur.execute(
                    self._sql(
                        """
                    SELECT id, object_key, filename, storage, bucket, public_url, size_bytes, content_type, sha256, created_at, updated_at
                    FROM hive_files
                    ORDER BY updated_at DESC
                    LIMIT __PARAM__
                    """
                    ),
                    (_int_or_none(limit) or 50,),
                )
                rows = self._fetch_dicts(cur)
            return {"ok": True, "enabled": True, "count": len(rows), "files": rows}
        except Exception as exc:  # pragma: no cover
            return {"ok": False, "enabled": True, "error": str(exc)}

    def cost_summary(
        self,
        *,
        by_model_limit: int = 20,
        since: str | None = None,
        until: str | None = None,
    ) -> dict[str, object]:
        if not self.enabled:
            return {"ok": False, "enabled": False}
        p = self._param()
        where_clauses: list[str] = []
        params: list[object] = []
        if since:
            where_clauses.append(f"created_at >= {p}")
            params.append(since)
        if until:
            where_clauses.append(f"created_at < {p}")
            params.append(until)
        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
        try:
            with self._connect() as conn:
                cur = conn.cursor()
                cur.execute(
                    self._sql(
                        """
                    SELECT
                      COUNT(*) AS event_count,
                      COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                      COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                      COALESCE(SUM(total_tokens), 0) AS total_tokens,
                      COALESCE(SUM(cost_usd), 0) AS cost_usd
                    FROM hive_cost_events
                    __WHERE_SQL__
                    """
                    ).replace("__WHERE_SQL__", where_sql),
                    tuple(params),
                )
                totals = self._fetch_dicts(cur)[0]
                cur.execute(
                    self._sql(
                        """
                    SELECT
                      model,
                      provider,
                      COUNT(*) AS event_count,
                      COALESCE(SUM(total_tokens), 0) AS total_tokens,
                      COALESCE(SUM(cost_usd), 0) AS cost_usd
                    FROM hive_cost_events
                    __WHERE_SQL__
                    GROUP BY model, provider
                    ORDER BY cost_usd DESC, total_tokens DESC
                    LIMIT __PARAM__
                    """
                    ).replace("__WHERE_SQL__", where_sql),
                    (*params, _int_or_none(by_model_limit) or 20),
                )
                by_model = self._fetch_dicts(cur)
            return {"ok": True, "enabled": True, "totals": totals, "by_model": by_model}
        except Exception as exc:  # pragma: no cover
            return {"ok": False, "enabled": True, "error": str(exc)}

    def model_governance_audit(
        self,
        *,
        since: str | None = None,
        until: str | None = None,
        limit: int = 10_000,
    ) -> dict[str, object]:
        """Summarise recorded selection decisions for monthly rationalisation."""

        if not self.enabled:
            return {"ok": False, "enabled": False}
        p = self._param()
        clauses = [f"role = {p}"]
        params: list[object] = ["assistant"]
        if since:
            clauses.append(f"created_at >= {p}")
            params.append(since)
        if until:
            clauses.append(f"created_at < {p}")
            params.append(until)
        where_sql = " AND ".join(clauses)
        try:
            with self._connect() as conn:
                cur = conn.cursor()
                cur.execute(
                    self._sql(
                        """
                    SELECT model, cost_usd, metadata_json
                    FROM hive_messages
                    WHERE __WHERE_SQL__
                    ORDER BY created_at DESC
                    LIMIT __PARAM__
                    """
                    ).replace("__WHERE_SQL__", where_sql),
                    (*params, max(1, min(int(limit), 50_000))),
                )
                rows = self._fetch_dicts(cur)
        except Exception as exc:  # pragma: no cover
            return {"ok": False, "enabled": True, "error": str(exc)}

        governed = 0
        premium_requested = 0
        premium_approved = 0
        premium_replaced = 0
        free_replaced = 0
        emergency_uses = 0
        outcome_missing = 0
        classifications: dict[str, int] = {}
        issue_counts: dict[str, int] = {}
        model_counts: dict[str, int] = {}
        for row in rows:
            metadata = _json_or_none(row.get("metadata_json"))
            if not isinstance(metadata, dict):
                continue
            decision = metadata.get("model_governance")
            if not isinstance(decision, dict):
                continue
            governed += 1
            model = str(row.get("model") or decision.get("selected_model") or "unknown")
            model_counts[model] = model_counts.get(model, 0) + 1
            classification = str(decision.get("data_classification") or "unknown")
            classifications[classification] = classifications.get(classification, 0) + 1
            source = str(decision.get("selection_source") or "")
            if decision.get("premium_override"):
                premium_requested += 1
            if source == "approved_premium_override":
                premium_approved += 1
                justification = decision.get("justification")
                if isinstance(justification, dict):
                    emergency_uses += int(bool(justification.get("emergency")))
                    if not justification.get("actual_outcome"):
                        outcome_missing += 1
            if source == "premium_override_replaced_with_baseline":
                premium_replaced += 1
            if source == "free_override_replaced_with_baseline":
                free_replaced += 1
            raw_issues = [
                *(decision.get("justification_issues") or []),
                *(decision.get("policy_issues") or []),
            ]
            for issue in raw_issues:
                key = str(issue)
                issue_counts[key] = issue_counts.get(key, 0) + 1

        review_actions: list[str] = []
        if premium_replaced:
            review_actions.append(
                "Review rejected premium requests and coach requestors on required evidence."
            )
        if outcome_missing:
            review_actions.append(
                "Close approved premium uses by recording actual quality and cost outcomes."
            )
        if free_replaced:
            review_actions.append(
                "Confirm public-data classification before requesting a free endpoint."
            )
        return {
            "ok": True,
            "enabled": True,
            "governed_request_count": governed,
            "premium_requested_count": premium_requested,
            "premium_approved_count": premium_approved,
            "premium_replaced_count": premium_replaced,
            "free_replaced_count": free_replaced,
            "emergency_use_count": emergency_uses,
            "approved_outcome_missing_count": outcome_missing,
            "data_classifications": classifications,
            "issue_counts": issue_counts,
            "model_request_counts": dict(
                sorted(model_counts.items(), key=lambda item: (-item[1], item[0]))
            ),
            "review_actions": review_actions,
            "budget_control": "advisory_only",
        }

    def cleanup_test_records(
        self,
        *,
        test_run_id: str | None = None,
        object_key_prefix: str | None = None,
        dry_run: bool = True,
    ) -> dict[str, object]:
        """Delete smoke-test records by explicit test_run_id and/or object-key prefix.

        The default is dry-run so this endpoint can be used safely from MAST or
        ad-hoc test scripts before any destructive cleanup is allowed.
        """

        if not self.enabled:
            return {"ok": False, "enabled": False}
        if not test_run_id and not object_key_prefix:
            return {
                "ok": False,
                "enabled": True,
                "error": "test_run_id or object_key_prefix is required",
                "dry_run": dry_run,
            }

        metadata_like = f"%{test_run_id}%" if test_run_id else None
        prefix_like = f"{object_key_prefix}%" if object_key_prefix else None

        try:
            with self._transaction() as cur:
                conversation_ids: list[str] = []
                object_keys: list[str] = []

                if metadata_like:
                    cur.execute(
                        self._sql(
                            "SELECT DISTINCT conversation_id FROM hive_messages WHERE metadata_json LIKE __PARAM__"
                        ),
                        (metadata_like,),
                    )
                    conversation_ids = [str(row[0]) for row in cur.fetchall() if row and row[0]]

                    cur.execute(
                        self._sql(
                            "SELECT DISTINCT object_key FROM hive_files WHERE metadata_json LIKE __PARAM__"
                        ),
                        (metadata_like,),
                    )
                    object_keys.extend(str(row[0]) for row in cur.fetchall() if row and row[0])

                    cur.execute(
                        self._sql(
                            "SELECT DISTINCT object_key FROM hive_file_chunks WHERE metadata_json LIKE __PARAM__"
                        ),
                        (metadata_like,),
                    )
                    object_keys.extend(str(row[0]) for row in cur.fetchall() if row and row[0])

                if prefix_like:
                    cur.execute(
                        self._sql(
                            "SELECT DISTINCT object_key FROM hive_files WHERE object_key LIKE __PARAM__"
                        ),
                        (prefix_like,),
                    )
                    object_keys.extend(str(row[0]) for row in cur.fetchall() if row and row[0])
                    cur.execute(
                        self._sql(
                            "SELECT DISTINCT object_key FROM hive_file_chunks WHERE object_key LIKE __PARAM__"
                        ),
                        (prefix_like,),
                    )
                    object_keys.extend(str(row[0]) for row in cur.fetchall() if row and row[0])

                conversation_ids = sorted(set(conversation_ids))
                object_keys = sorted(set(object_keys))

                counts = {
                    "conversation_ids": len(conversation_ids),
                    "object_keys": len(object_keys),
                    "messages": self._count_in(
                        cur, "hive_messages", "conversation_id", conversation_ids
                    ),
                    "cost_events": self._count_in(
                        cur, "hive_cost_events", "conversation_id", conversation_ids
                    ),
                    "conversations": self._count_in(
                        cur, "hive_conversations", "id", conversation_ids
                    ),
                    "file_chunks": self._count_in(
                        cur, "hive_file_chunks", "object_key", object_keys
                    ),
                    "files": self._count_in(cur, "hive_files", "object_key", object_keys),
                }

                if not dry_run:
                    self._delete_in(cur, "hive_cost_events", "conversation_id", conversation_ids)
                    self._delete_in(cur, "hive_messages", "conversation_id", conversation_ids)
                    self._delete_in(cur, "hive_conversations", "id", conversation_ids)
                    self._delete_in(cur, "hive_file_chunks", "object_key", object_keys)
                    self._delete_in(cur, "hive_files", "object_key", object_keys)

            return {
                "ok": True,
                "enabled": True,
                "dry_run": dry_run,
                "test_run_id": test_run_id,
                "object_key_prefix": object_key_prefix,
                "matched": counts,
                "deleted": {} if dry_run else counts,
            }
        except Exception as exc:  # pragma: no cover
            return {"ok": False, "enabled": True, "dry_run": dry_run, "error": str(exc)}

    def table_names(self) -> list[str]:
        return [
            "hive_conversations",
            "hive_messages",
            "hive_files",
            "hive_file_chunks",
            "hive_cost_events",
        ]

    def preview_reset(self) -> dict[str, object]:
        """Read row counts for HIVE SQL tables without modifying data."""
        if not self.enabled:
            return {"ok": False, "enabled": False, "message": "SQL database is disabled or not configured."}
        counts = self.table_counts()
        raw_counts = counts.get("counts")
        if not counts.get("ok") or not isinstance(raw_counts, dict):
            return {"ok": False, "enabled": True, "message": "Could not count SQL rows."}
        table_counts: dict[str, int] = {}
        for name in self.table_names():
            value = raw_counts.get(name)
            if not isinstance(value, int) or value < 0:
                return {"ok": False, "enabled": True, "message": "SQL row counts are incomplete."}
            table_counts[name] = value
        return {
            "ok": True,
            "target": "hive_sql",
            "dialect": self.dialect,
            "tables": [{"name": name, "rows": table_counts[name]} for name in self.table_names()],
            "total_rows": sum(table_counts.values()),
            "preserves": ["SQL schema", "R2 objects", "Vectorize data"],
        }

    def reset_all_data(self) -> dict[str, object]:
        """Remove all HIVE application rows while preserving the SQL schema.

        PostgreSQL uses one transactional TRUNCATE with CASCADE and identity reset.
        SQLite and D1 use DELETE statements in a transaction so local development
        and production D1 exercise the same public operation safely.
        """

        if not self.enabled:
            return {
                "ok": False,
                "enabled": False,
                "message": "SQL database is disabled or not configured.",
            }

        if self.dialect == "d1" and self.settings.hive_d1_egress_enabled:
            return {"ok": False, "message": "Administrative D1 reset requires a separate owner-authorised path."}
        before = self.table_counts()
        if not before.get("ok"):
            return {
                "ok": False,
                "enabled": True,
                "dialect": self.dialect,
                "message": "Could not inspect SQL tables before reset.",
                "before": before,
            }

        tables = self.table_names()
        try:
            with self._transaction() as cur:
                if self.dialect == "postgres":
                    table_sql = ", ".join(f'"{name}"' for name in tables)
                    cur.execute(f"TRUNCATE TABLE {table_sql} RESTART IDENTITY CASCADE")
                elif self.dialect in {"sqlite", "d1"}:
                    for table in reversed(tables):
                        # table is sourced only from the fixed table_names() allow-list above.
                        cur.execute(f'DELETE FROM "{table}"')  # nosec B608
                else:
                    return {
                        "ok": False,
                        "enabled": True,
                        "dialect": self.dialect,
                        "message": "Unsupported SQL database dialect.",
                    }
        except Exception as exc:  # pragma: no cover - exact driver exceptions vary
            return {
                "ok": False,
                "enabled": True,
                "dialect": self.dialect,
                "error": str(exc),
                "before": before,
            }

        after = self.table_counts()
        after_counts = after.get("counts")
        counts_cleared = isinstance(after_counts, dict) and all(
            isinstance(value, int) and value == 0 for value in after_counts.values()
        )
        return {
            "ok": bool(after.get("ok")) and counts_cleared,
            "enabled": True,
            "dialect": self.dialect,
            "tables_cleared": tables,
            "before": before.get("counts", {}),
            "after": after.get("counts", {}),
        }

    def _schema_statements(self) -> list[str]:
        # TEXT timestamps keep the schema portable between SQLite and PostgreSQL.
        return [
            """
            CREATE TABLE IF NOT EXISTS hive_conversations (
                id TEXT PRIMARY KEY,
                mode TEXT,
                model TEXT,
                title TEXT,
                auto_titled INTEGER NOT NULL DEFAULT 0,
                message_order INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_hive_conversations_updated
            ON hive_conversations (updated_at DESC)
            """,
            """
            CREATE TABLE IF NOT EXISTS hive_messages (
                id TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                model TEXT,
                provider TEXT,
                token_total INTEGER,
                cost_usd REAL,
                metadata_json TEXT,
                created_at TEXT NOT NULL,
                message_order INTEGER
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_hive_messages_conversation
            ON hive_messages (conversation_id, created_at)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_hive_messages_conversation_role_created
            ON hive_messages (conversation_id, role, created_at)
            """,
            """
            CREATE TABLE IF NOT EXISTS hive_files (
                id TEXT PRIMARY KEY,
                object_key TEXT UNIQUE NOT NULL,
                filename TEXT,
                storage TEXT,
                bucket TEXT,
                public_url TEXT,
                size_bytes INTEGER,
                content_type TEXT,
                sha256 TEXT,
                metadata_json TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_hive_files_object_key
            ON hive_files (object_key)
            """,
            """
            CREATE TABLE IF NOT EXISTS hive_file_chunks (
                id TEXT PRIMARY KEY,
                object_key TEXT NOT NULL,
                chunk_index INTEGER NOT NULL,
                content TEXT NOT NULL,
                char_start INTEGER,
                char_end INTEGER,
                token_estimate INTEGER,
                content_sha256 TEXT,
                metadata_json TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(object_key, chunk_index)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_hive_file_chunks_object_key
            ON hive_file_chunks (object_key, chunk_index)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_hive_file_chunks_sha256
            ON hive_file_chunks (content_sha256)
            """,
            """
            CREATE TABLE IF NOT EXISTS hive_cost_events (
                id TEXT PRIMARY KEY,
                conversation_id TEXT,
                model TEXT,
                provider TEXT,
                prompt_tokens INTEGER,
                completion_tokens INTEGER,
                total_tokens INTEGER,
                cost_usd REAL,
                usage_json TEXT,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_hive_cost_events_created
            ON hive_cost_events (created_at)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_hive_cost_events_conversation
            ON hive_cost_events (conversation_id)
            """,
        ]

    def _ensure_auto_titled_column(self, cur: Any) -> None:
        """Add the non-destructive auto-title marker for existing databases."""

        if self.dialect == "postgres":
            cur.execute(
                "ALTER TABLE hive_conversations ADD COLUMN IF NOT EXISTS auto_titled INTEGER NOT NULL DEFAULT 0"
            )
            return
        if self.dialect in {"sqlite", "d1"}:
            cur.execute("PRAGMA table_info(hive_conversations)")
            columns = {str(row[1]) for row in cur.fetchall()}
            if "auto_titled" not in columns:
                cur.execute(
                    "ALTER TABLE hive_conversations ADD COLUMN auto_titled INTEGER NOT NULL DEFAULT 0"
                )

    def _ensure_message_order_column(self, cur: Any) -> None:
        """Add and backfill a stable per-conversation write sequence."""

        if self.dialect == "postgres":
            cur.execute(
                "ALTER TABLE hive_conversations ADD COLUMN IF NOT EXISTS "
                "message_order INTEGER NOT NULL DEFAULT 0"
            )
            cur.execute("ALTER TABLE hive_messages ADD COLUMN IF NOT EXISTS message_order INTEGER")
        elif self.dialect in {"sqlite", "d1"}:
            cur.execute("PRAGMA table_info(hive_conversations)")
            conversation_columns = {str(row[1]) for row in cur.fetchall()}
            if "message_order" not in conversation_columns:
                cur.execute(
                    "ALTER TABLE hive_conversations ADD COLUMN "
                    "message_order INTEGER NOT NULL DEFAULT 0"
                )
            cur.execute("PRAGMA table_info(hive_messages)")
            columns = {str(row[1]) for row in cur.fetchall()}
            if "message_order" not in columns:
                cur.execute("ALTER TABLE hive_messages ADD COLUMN message_order INTEGER")

        cur.execute(
            """
            WITH existing_orders AS (
                SELECT conversation_id, MAX(message_order) AS max_order
                FROM hive_messages
                WHERE message_order IS NOT NULL
                GROUP BY conversation_id
            ),
            pending AS (
                SELECT message.id,
                       COALESCE(existing_orders.max_order, 0) + ROW_NUMBER() OVER (
                           PARTITION BY message.conversation_id
                           ORDER BY message.created_at,
                                    CASE WHEN message.role='user' THEN 0 ELSE 1 END,
                                    message.id
                       ) AS assigned_order
                FROM hive_messages AS message
                LEFT JOIN existing_orders
                    ON existing_orders.conversation_id=message.conversation_id
                WHERE message.message_order IS NULL
            )
            UPDATE hive_messages
            SET message_order=(
                SELECT pending.assigned_order
                FROM pending
                WHERE pending.id=hive_messages.id
            )
            WHERE message_order IS NULL
            """
        )
        cur.execute(
            """
            WITH conversation_orders AS (
                SELECT conversation_id, MAX(message_order) AS max_order
                FROM hive_messages
                GROUP BY conversation_id
            )
            UPDATE hive_conversations
            SET message_order=(
                SELECT conversation_orders.max_order
                FROM conversation_orders
                WHERE conversation_orders.conversation_id=hive_conversations.id
            )
            WHERE message_order < (
                SELECT conversation_orders.max_order
                FROM conversation_orders
                WHERE conversation_orders.conversation_id=hive_conversations.id
            )
            """
        )
        cur.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_hive_messages_conversation_order "
            "ON hive_messages (conversation_id, message_order)"
        )

    def _fetch_dicts(self, cur: Any) -> list[dict[str, Any]]:
        columns = [item[0] for item in cur.description or []]
        return [dict(zip(columns, row)) for row in cur.fetchall()]

    @contextmanager
    def _connect(self) -> Iterator[Any]:
        conn: Any
        if self.dialect == "d1":
            conn = D1Connection(
                account_id=self.settings.d1_account_id,
                database_id=self.settings.database_d1_database_id,
                api_key=self.settings.d1_api_key,
                timeout_seconds=self.settings.d1_timeout_seconds,
                sage_selected=self.settings.hive_d1_egress_enabled,
                sage_token=self.settings.hive_d1_egress_token.get_secret_value(),
            )
            try:
                yield conn
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
            return

        if self.dialect == "sqlite":
            path = self._sqlite_path()
            if str(path) != ":memory:":
                path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(":memory:" if str(path) == ":memory:" else path)
            try:
                yield conn
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
                raise
            finally:
                conn.close()
            return

        if self.dialect == "postgres":
            try:
                import psycopg
            except ImportError as exc:  # pragma: no cover
                raise RuntimeError("psycopg[binary] is required for PostgreSQL support") from exc
            conn = None
            try:
                conn = psycopg.connect(
                    self.url, connect_timeout=self.settings.database_connect_timeout_seconds
                )
                timeout_sql = self._postgres_statement_timeout_sql()
                if timeout_sql:
                    with conn.cursor() as cur:
                        # PostgreSQL does not accept bind placeholders for this SET command
                        # on psycopg/Koyeb. Use a sanitised integer literal instead.
                        cur.execute(timeout_sql)
                try:
                    yield conn
                except Exception:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    raise
            except Exception:
                if conn is not None:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                raise
            finally:
                if conn is not None:
                    conn.close()
            return

        raise RuntimeError(f"Unsupported SQL database URL: {self.url!r}")

    @contextmanager
    def _transaction(self) -> Iterator[Any]:
        with self._connect() as conn:
            cur = conn.cursor()
            try:
                yield cur
            except Exception:
                conn.rollback()
                raise
            else:
                conn.commit()

    def _postgres_statement_timeout_sql(self) -> str | None:
        """Return safe PostgreSQL statement_timeout SQL or None.

        PostgreSQL/Koyeb rejects parameter binding for ``SET statement_timeout``
        in this context, producing ``SET statement_timeout = $1`` syntax errors.
        The value comes from a typed integer setting, is clamped to >= 0, and is
        converted to milliseconds before being interpolated as a numeric literal.
        """

        try:
            timeout_seconds = int(self.settings.database_statement_timeout_seconds)
        except Exception:
            timeout_seconds = 30
        timeout_ms = max(0, timeout_seconds) * 1000
        if timeout_ms <= 0:
            return None
        return f"SET statement_timeout = {timeout_ms}"

    def _sqlite_path(self) -> Path:
        value = self.url
        for prefix in ("sqlite+aiosqlite:///", "sqlite:///"):
            if value.startswith(prefix):
                stripped = value.removeprefix(prefix)
                return Path(":memory:") if stripped == ":memory:" else Path(stripped)
        if value in {"sqlite://", "sqlite:///:memory:", ":memory:"}:
            return Path(":memory:")
        return Path(value)

    def _param(self) -> str:
        return "%s" if self.dialect == "postgres" else "?"

    def _select_one_sql(self) -> str:
        return "SELECT 1"

    def _upsert_conversation(
        self,
        cur: Any,
        conv_id: str,
        mode: str,
        model: str | None,
        now: str,
        *,
        title: str | None = None,
    ) -> None:
        cur.execute(
            self._sql(
                """
            INSERT INTO hive_conversations
                (id, mode, model, title, auto_titled, created_at, updated_at, message_order)
            VALUES (
                __PARAM__, __PARAM__, __PARAM__, __PARAM__, 0, __PARAM__, __PARAM__,
                COALESCE((
                    SELECT MAX(message_order)
                    FROM hive_messages
                    WHERE conversation_id=__PARAM__
                ), 0)
            )
            ON CONFLICT(id) DO UPDATE SET
              mode=excluded.mode,
              model=excluded.model,
              updated_at=excluded.updated_at
            """
            ),
            (
                _strip_nul_text(conv_id),
                _strip_nul_text(mode),
                _strip_nul_text(model) if model else None,
                _strip_nul_text(title) if title else None,
                now,
                now,
                _strip_nul_text(conv_id),
            ),
        )

    def _insert_message(
        self,
        cur: Any,
        conv_id: str,
        role: str,
        content: str,
        model: str | None,
        provider: str | None,
        total_tokens: int | None,
        cost: float | None,
        metadata_json: str,
        created: str,
        message_order_offset: int,
        *,
        message_id: str | None = None,
    ) -> None:
        cur.execute(
            self._sql(
                """
            INSERT INTO hive_messages
            (id, conversation_id, role, content, model, provider, token_total, cost_usd, metadata_json, created_at, message_order)
            SELECT __PARAM__, __PARAM__, __PARAM__, __PARAM__, __PARAM__, __PARAM__, __PARAM__, __PARAM__, __PARAM__, __PARAM__,
                   hive_conversations.message_order + __PARAM__
            FROM hive_conversations
            WHERE hive_conversations.id=__PARAM__
            """
            ),
            (
                message_id or str(uuid.uuid4()),
                _strip_nul_text(conv_id),
                _strip_nul_text(role),
                _strip_nul_text(content or ""),
                _strip_nul_text(model) if model else None,
                _strip_nul_text(provider) if provider else None,
                total_tokens,
                cost,
                _strip_nul_text(metadata_json),
                created,
                message_order_offset,
                _strip_nul_text(conv_id),
            ),
        )

    def _upsert_file(self, cur: Any, data: dict[str, Any], metadata_json: str, now: str) -> None:
        object_key = _strip_nul_text(str(data.get("object_key") or data.get("key") or ""))
        filename = data.get("original_name") or data.get("filename") or Path(str(object_key)).name
        values = (
            str(uuid.uuid4()),
            object_key,
            _strip_nul_text(str(filename)),
            _strip_nul_text(str(data.get("storage"))) if data.get("storage") is not None else None,
            _strip_nul_text(str(data.get("bucket"))) if data.get("bucket") is not None else None,
            _strip_nul_text(str(data.get("public_url")))
            if data.get("public_url") is not None
            else None,
            _int_or_none(data.get("size_bytes")),
            _strip_nul_text(str(data.get("content_type")))
            if data.get("content_type") is not None
            else None,
            _strip_nul_text(str(data.get("sha256"))) if data.get("sha256") is not None else None,
            _strip_nul_text(metadata_json),
            now,
            now,
        )
        cur.execute(
            self._sql(
                """
            INSERT INTO hive_files
            (id, object_key, filename, storage, bucket, public_url, size_bytes, content_type, sha256, metadata_json, created_at, updated_at)
            VALUES (__PARAM__, __PARAM__, __PARAM__, __PARAM__, __PARAM__, __PARAM__, __PARAM__, __PARAM__, __PARAM__, __PARAM__, __PARAM__, __PARAM__)
            ON CONFLICT(object_key) DO UPDATE SET
              filename=excluded.filename,
              storage=excluded.storage,
              bucket=excluded.bucket,
              public_url=excluded.public_url,
              size_bytes=excluded.size_bytes,
              content_type=excluded.content_type,
              sha256=excluded.sha256,
              metadata_json=excluded.metadata_json,
              updated_at=excluded.updated_at
            """
            ),
            values,
        )

    def _upsert_file_chunk(
        self,
        cur: Any,
        object_key: str,
        chunk: dict[str, Any],
        metadata: dict[str, Any],
        now: str,
    ) -> None:
        safe_metadata_json = _json_dumps_safe(metadata)
        values = (
            str(uuid.uuid4()),
            _strip_nul_text(object_key),
            _int_or_none(chunk.get("chunk_index")) or 0,
            _strip_nul_text(str(chunk.get("content") or "")),
            _int_or_none(chunk.get("char_start")),
            _int_or_none(chunk.get("char_end")),
            _int_or_none(chunk.get("token_estimate")),
            _strip_nul_text(str(chunk.get("content_sha256")))
            if chunk.get("content_sha256") is not None
            else None,
            _strip_nul_text(safe_metadata_json),
            now,
            now,
        )
        cur.execute(
            self._sql(
                """
            INSERT INTO hive_file_chunks
            (id, object_key, chunk_index, content, char_start, char_end, token_estimate, content_sha256, metadata_json, created_at, updated_at)
            VALUES (__PARAM__, __PARAM__, __PARAM__, __PARAM__, __PARAM__, __PARAM__, __PARAM__, __PARAM__, __PARAM__, __PARAM__, __PARAM__)
            ON CONFLICT(object_key, chunk_index) DO UPDATE SET
              content=excluded.content,
              char_start=excluded.char_start,
              char_end=excluded.char_end,
              token_estimate=excluded.token_estimate,
              content_sha256=excluded.content_sha256,
              metadata_json=excluded.metadata_json,
              updated_at=excluded.updated_at
            """
            ),
            values,
        )

    def _insert_cost_event(
        self,
        cur: Any,
        conv_id: str,
        model: str | None,
        provider: str | None,
        usage: dict[str, Any],
        created: str,
        *,
        event_id: str | None = None,
    ) -> None:
        cur.execute(
            self._sql(
                """
            INSERT INTO hive_cost_events
            (id, conversation_id, model, provider, prompt_tokens, completion_tokens, total_tokens, cost_usd, usage_json, created_at)
            VALUES (__PARAM__, __PARAM__, __PARAM__, __PARAM__, __PARAM__, __PARAM__, __PARAM__, __PARAM__, __PARAM__, __PARAM__)
            """
            ),
            (
                event_id or str(uuid.uuid4()),
                _strip_nul_text(conv_id),
                _strip_nul_text(model) if model else None,
                _strip_nul_text(provider) if provider else None,
                _int_or_none(usage.get("prompt_tokens")),
                _int_or_none(usage.get("completion_tokens")),
                _int_or_none(usage.get("total_tokens")),
                _float_or_none(usage.get("cost")),
                _json_dumps_safe(usage),
                created,
            ),
        )

    def _count_in(self, cur: Any, table: str, column: str, values: list[str]) -> int:
        if not values:
            return 0
        placeholders = ", ".join([self._param() for _ in values])
        safe_table = self._sql_table(table)
        safe_column = self._sql_column(column)
        statement = self._sql(
            "SELECT COUNT(*) FROM __TABLE__ WHERE __COLUMN__ IN (__PLACEHOLDERS__)"
        )
        statement = (
            statement.replace("__TABLE__", safe_table)
            .replace("__COLUMN__", safe_column)
            .replace("__PLACEHOLDERS__", placeholders)
        )
        cur.execute(statement, tuple(values))
        row = cur.fetchone()
        return int(row[0]) if row else 0

    def _delete_in(self, cur: Any, table: str, column: str, values: list[str]) -> None:
        if not values:
            return
        placeholders = ", ".join([self._param() for _ in values])
        safe_table = self._sql_table(table)
        safe_column = self._sql_column(column)
        statement = self._sql("DELETE FROM __TABLE__ WHERE __COLUMN__ IN (__PLACEHOLDERS__)")
        statement = (
            statement.replace("__TABLE__", safe_table)
            .replace("__COLUMN__", safe_column)
            .replace("__PLACEHOLDERS__", placeholders)
        )
        cur.execute(statement, tuple(values))

    def _sql(self, statement: str) -> str:
        """Render the neutral bind token for the active DB-API driver.

        Query text stays static at call sites. Runtime values are still supplied
        separately to ``execute`` so they cannot alter the SQL structure.
        """

        return statement.replace("__PARAM__", self._param())

    def _sql_table(self, table: str) -> str:
        if table not in self.table_names():
            raise ValueError(f"Unsupported SQL table: {table}")
        return table

    @staticmethod
    def _sql_column(column: str) -> str:
        if column not in {"id", "conversation_id", "object_key"}:
            raise ValueError(f"Unsupported SQL column: {column}")
        return column

    def _looks_like_missing_schema_error(self, error: str) -> bool:
        lowered = (error or "").lower()
        return any(
            needle in lowered
            for needle in (
                "no such table",
                "does not exist",
                "undefinedtable",
                'relation "hive_',
                "relation hive_",
            )
        )
