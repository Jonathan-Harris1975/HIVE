from __future__ import annotations

import asyncio
import json
import random
from typing import Any
from urllib.parse import quote

import httpx

from app.core.config import Settings
from app.services import sage_semantic


def _safe_json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return {"raw_text": response.text}


def _cloudflare_error_text(payload: Any) -> str | None:
    if isinstance(payload, dict):
        errors = payload.get("errors")
        if isinstance(errors, list) and errors:
            first = errors[0]
            if isinstance(first, dict) and first.get("message"):
                return str(first["message"])
    return None


def _result_items(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    result = payload.get("result")
    if isinstance(result, list):
        return [item for item in result if isinstance(item, dict)]
    if isinstance(result, dict):
        for key in ("data", "instances", "items", "results"):
            value = result.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    return []


def _instance_id(instance: dict[str, Any]) -> str:
    return str(instance.get("id") or instance.get("name") or "").strip()


def _instance_paused(instance: dict[str, Any]) -> bool:
    # Cloudflare's current configuration uses `paused`; older responses have
    # exposed enable/enabled. Treat only an explicit negative/paused value as
    # unavailable so schema additions do not accidentally hide healthy indexes.
    if instance.get("paused") is True:
        return True
    if instance.get("enabled") is False or instance.get("enable") is False:
        return True
    return False


def _normalise_policy_name(value: object) -> str:
    return str(value or "").strip().lower().replace("_", "-")


def _source_tokens(value: object) -> set[str]:
    """Collect simple source/bucket identifiers from Cloudflare instance metadata."""
    tokens: set[str] = set()
    if isinstance(value, str):
        clean = _normalise_policy_name(value)
        if clean:
            tokens.add(clean)
    elif isinstance(value, dict):
        for key, nested in value.items():
            if str(key).lower() in {"bucket", "bucket_name", "name", "source", "id"}:
                tokens.update(_source_tokens(nested))
            elif isinstance(nested, (dict, list, tuple)):
                tokens.update(_source_tokens(nested))
    elif isinstance(value, (list, tuple)):
        for nested in value:
            tokens.update(_source_tokens(nested))
    return tokens


class AiSearchClient:
    """Cloudflare AI Search adapter used by HIVE.

    The configured ``AI_SEARCH_INSTANCE`` remains the deterministic primary for
    repository indexing and backwards-compatible single-index calls. Discovery,
    diagnostics and HIVE-wide semantic search use the account instance list, then
    apply an explicit source exclusion policy before querying indexes. Static media
    buckets are therefore not treated as knowledge sources. Failures are isolated
    per allowed instance and never make healthy instances disappear from the result.
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.enabled = bool(
            settings.ai_search_enabled
            and settings.ai_search_account_id
            and settings.ai_search_api_token
        )
        if sage_semantic.selected(settings, "ai_search"):
            self.enabled = settings.ai_search_enabled and sage_semantic.configured(settings, "search_list")

    @property
    def excluded_sources(self) -> set[str]:
        return {
            _normalise_policy_name(value)
            for value in self.settings.ai_search_excluded_sources
            if _normalise_policy_name(value)
        }

    def _instance_excluded(self, instance: dict[str, Any] | str) -> bool:
        if isinstance(instance, str):
            return _normalise_policy_name(instance) in self.excluded_sources
        tokens = {
            _normalise_policy_name(_instance_id(instance)),
            _normalise_policy_name(instance.get("name")),
        }
        tokens.update(_source_tokens(instance.get("source") or instance.get("data_source")))
        return bool(tokens & self.excluded_sources)

    @property
    def instances_url(self) -> str:
        return (
            "https://api.cloudflare.com/client/v4/accounts/"
            f"{self.settings.ai_search_account_id}/ai-search/instances"
        )

    @property
    def base_url(self) -> str:
        instance = quote(str(self.settings.ai_search_instance or ""), safe="")
        return f"{self.instances_url}/{instance}"

    def instance_url(self, instance_id: str) -> str:
        return f"{self.instances_url}/{quote(str(instance_id), safe='')}"

    @property
    def headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.settings.ai_search_api_token}",
            "Content-Type": "application/json",
        }

    @property
    def missing_configuration(self) -> list[str]:
        missing: list[str] = []
        if not self.settings.ai_search_enabled:
            missing.append("AI_SEARCH_ENABLED")
        if sage_semantic.selected(self.settings, "ai_search"):
            if not sage_semantic.configured(self.settings, "search_list"):
                missing.append("HIVE_AI_SEARCH_READ_EGRESS_CALLER_TOKEN or legacy credential retirement")
            return missing
        if not self.settings.ai_search_account_id:
            missing.append("AI_SEARCH_ACCOUNT_ID")
        if not self.settings.ai_search_api_token:
            missing.append("CF_WORKERS_AI_API")
        return missing

    @property
    def safe_config(self) -> dict[str, object]:
        return {
            "enabled": self.enabled,
            "account_configured": bool(self.settings.ai_search_account_id),
            "api_token_configured": bool(self.settings.ai_search_api_token),
            "transport": "sage" if sage_semantic.selected(self.settings, "ai_search") else "direct",
            "transport_configured": sage_semantic.configured(self.settings, "search_list") if sage_semantic.selected(self.settings, "ai_search") else bool(self.settings.ai_search_api_token),
            "primary_instance": self.settings.ai_search_instance or None,
            "manage_source_filter": self.settings.ai_search_manage_source_filter,
            "r2_prefix": self.settings.ai_search_r2_prefix or None,
            "search_scope": "allowed_available_instances",
            "excluded_sources": sorted(self.excluded_sources),
            "timeout_seconds": self.settings.ai_search_timeout_seconds,
            "top_k": self.settings.ai_search_top_k,
            "missing": self.missing_configuration,
        }

    def _primary_source_policy(self, instance: dict[str, Any] | None) -> dict[str, Any]:
        """Verify the provider's effective scope without requiring write access."""
        desired_prefix = str(self.settings.ai_search_r2_prefix or "").strip()
        if not self.settings.ai_search_manage_source_filter:
            return {"status": "not_managed"}
        expected_bucket = _normalise_policy_name(self.settings.r2_bucket_repositories)
        if not instance or not desired_prefix or not expected_bucket:
            return {"status": "unverified", "expected_prefix": desired_prefix}
        params = instance.get("source_params")
        if not isinstance(params, dict):
            return {"status": "unverified", "expected_prefix": desired_prefix}
        # The manifests policy limits indexing to actual root-level JSON manifests.
        # Original evidence and snapshots remain in R2 and are accessed by their
        # existing exact-key paths, not by incidental semantic indexing.
        expected_include = ["manifests/*.json"] if desired_prefix == "manifests/" else None
        prefix = params.get("prefix")
        includes = params.get("include_items")
        excludes = params.get("exclude_items")
        matched = (
            _normalise_policy_name(instance.get("type")) == "r2"
            and expected_bucket in _source_tokens(instance.get("source") or instance.get("data_source"))
            and prefix == desired_prefix
            and (expected_include is None or includes == expected_include)
            and (expected_include is None or not excludes)
        )
        return {
            "status": "matched" if matched else "drift",
            "expected_prefix": desired_prefix,
            "effective_prefix": prefix,
            "expected_include_items": expected_include,
            "effective_include_items": includes,
            "effective_exclude_items": excludes,
        }

    async def ensure_primary_source_filter(self) -> dict[str, Any]:
        """Ensure the primary R2-backed AI Search instance indexes manifests only.

        Cloudflare AI Search otherwise attempts to index every object in an R2
        source. Repository snapshots are ZIP archives and are intentionally not
        searchable, so production HIVE manages an R2 ``prefix`` on the primary
        instance. The update is idempotent and preserves other ``source_params``
        such as R2 jurisdiction settings.
        """

        desired_prefix = str(self.settings.ai_search_r2_prefix or "").strip()
        if not self.settings.ai_search_manage_source_filter:
            return {
                "ok": True,
                "enabled": self.enabled,
                "managed": False,
                "changed": False,
                "reason": "AI Search source-filter management is disabled.",
            }
        if not self.enabled:
            return {
                "ok": False,
                "enabled": False,
                "managed": True,
                "changed": False,
                "reason": "AI Search disabled or not configured.",
            }
        if not desired_prefix:
            return {
                "ok": False,
                "enabled": True,
                "managed": True,
                "changed": False,
                "reason": "AI_SEARCH_R2_PREFIX is empty; refusing to broaden indexing to the whole bucket.",
                "error_code": "ai_search_prefix_missing",
            }

        current = await self._request("GET", self.base_url)
        if not current.get("ok"):
            return {
                **current,
                "managed": True,
                "changed": False,
                "desired_prefix": desired_prefix,
            }

        raw = current.get("raw")
        instance = raw.get("result") if isinstance(raw, dict) else None
        if not isinstance(instance, dict):
            return {
                "ok": False,
                "enabled": True,
                "managed": True,
                "changed": False,
                "desired_prefix": desired_prefix,
                "reason": "Cloudflare returned an unexpected AI Search instance payload.",
                "error_code": "ai_search_instance_schema_invalid",
            }

        instance_type = _normalise_policy_name(instance.get("type"))
        if instance_type != "r2":
            return {
                "ok": False,
                "enabled": True,
                "managed": True,
                "changed": False,
                "desired_prefix": desired_prefix,
                "reason": "Configured primary AI Search instance is not R2-backed.",
                "error_code": "ai_search_source_not_r2",
            }

        expected_source = _normalise_policy_name(self.settings.r2_bucket_repositories)
        source_tokens = _source_tokens(instance.get("source") or instance.get("data_source"))
        if not expected_source or expected_source not in source_tokens:
            return {
                "ok": False,
                "enabled": True,
                "managed": True,
                "changed": False,
                "desired_prefix": desired_prefix,
                "reason": "Primary AI Search source does not match the repository R2 bucket.",
                "error_code": "ai_search_source_bucket_mismatch",
            }

        source_params_raw = instance.get("source_params")
        source_params = dict(source_params_raw) if isinstance(source_params_raw, dict) else {}
        current_prefix = str(source_params.get("prefix") or "").strip().lstrip("/")
        expected_include = ["manifests/*.json"] if desired_prefix == "manifests/" else None
        if expected_include is not None and (
            source_params.get("exclude_items")
            or source_params.get("include_items") not in (None, [], expected_include)
        ):
            return {
                "ok": False,
                "enabled": True,
                "managed": True,
                "changed": False,
                "reason": "Conflicting explicit path filters require operator review.",
                "error_code": "ai_search_source_filter_conflict",
            }
        if self._primary_source_policy(instance)["status"] == "matched":
            return {
                "ok": True,
                "enabled": True,
                "managed": True,
                "changed": False,
                "instance": _instance_id(instance) or self.settings.ai_search_instance,
                "prefix": desired_prefix,
            }

        if sage_semantic.selected(self.settings, "ai_search"):
            if desired_prefix != "manifests/":
                return {"ok": False, "enabled": True, "managed": True, "changed": False, "reason": "SAGE source policy is manifests-only."}
            update = await sage_semantic.call(self.settings, "source_filter", {}, float(self.settings.ai_search_timeout_seconds))
            receipt = update.get("result")
            if update.get("ok") and isinstance(receipt, dict) and receipt.get("verified") is True:
                return {**update, "managed": True, "changed": receipt.get("changed"), "instance": self.settings.ai_search_instance, "prefix": desired_prefix}
            return {**update, "ok": False, "managed": True, "changed": None, "error_code": "ai_search_source_filter_unverified"}
        source_params["prefix"] = desired_prefix
        if expected_include is not None:
            source_params["include_items"] = expected_include
        updated = await self._request(
            "PUT",
            self.base_url,
            json_payload={"source_params": source_params},
        )
        if updated.get("ok"):
            readback = await self._request("GET", self.base_url)
            raw_readback = readback.get("raw")
            effective = raw_readback.get("result") if isinstance(raw_readback, dict) else None
            if not readback.get("ok") or self._primary_source_policy(
                effective if isinstance(effective, dict) else None
            )["status"] != "matched":
                return {
                    "ok": False,
                    "enabled": True,
                    "managed": True,
                    "changed": None,
                    "reason": "AI Search accepted the update but effective scope was not verified.",
                    "error_code": "ai_search_source_filter_unverified",
                }
        return {
            **updated,
            "managed": True,
            "changed": bool(updated.get("ok")),
            "instance": _instance_id(instance) or self.settings.ai_search_instance,
            "previous_prefix": current_prefix or None,
            "prefix": desired_prefix,
            "reason": (
                None
                if updated.get("ok")
                else "Unable to update the AI Search R2 prefix; the API token requires AI Search:Edit permission."
            ),
        }

    async def list_instances(self) -> dict[str, Any]:
        if not self.enabled:
            return {
                "ok": False,
                "configured": False,
                **self.safe_config,
                "instances": [],
                "reason": "AI Search disabled or not configured.",
            }

        # Cloudflare's account-level list endpoint is paginated. Request the
        # maximum documented page size and continue until total_count is met so
        # HIVE never silently searches only the first page of an account.
        page = 1
        per_page = 100
        instances: list[dict[str, Any]] = []
        last_result: dict[str, Any] | None = None
        while True:
            separator = "&" if "?" in self.instances_url else "?"
            url = f"{self.instances_url}{separator}page={page}&per_page={per_page}"
            result = await self._request("GET", url)
            last_result = result
            if not result.get("ok"):
                return {
                    **result,
                    "configured": True,
                    "instances": instances,
                    "count": len(instances),
                }
            raw = result.get("raw")
            batch = _result_items(raw)
            instances.extend(batch)
            result_info = raw.get("result_info") if isinstance(raw, dict) else None
            total_count = result_info.get("total_count") if isinstance(result_info, dict) else None
            if not isinstance(total_count, int) or len(instances) >= total_count or not batch:
                break
            page += 1

        return {
            **(last_result or {"ok": True, "enabled": True}),
            "configured": True,
            "instances": instances,
            "count": len(instances),
        }

    async def instance_stats(self, instance_id: str) -> dict[str, Any]:
        """Return indexing statistics for one allowed AI Search instance."""
        if not self.enabled:
            return {"ok": False, "enabled": False, "reason": "AI Search disabled or not configured."}
        if self._instance_excluded(instance_id):
            return {
                "ok": False,
                "enabled": True,
                "instance": instance_id,
                "reason": "AI Search source is excluded by HIVE policy.",
                "error_code": "ai_search_source_excluded",
                "stats": {},
            }
        result = await self._request("GET", f"{self.instance_url(instance_id)}/stats")
        raw = result.get("raw")
        stats = raw.get("result") if isinstance(raw, dict) and isinstance(raw.get("result"), dict) else {}
        return {**result, "instance": instance_id, "stats": stats}

    async def diagnostics(self) -> dict[str, object]:
        """Return account-wide AI Search health plus the configured primary."""
        if not self.enabled:
            return {
                "ok": False,
                "configured": False,
                "status": "not_configured",
                **self.safe_config,
                "reason": (
                    "Missing runtime setting(s): " + ", ".join(self.missing_configuration)
                    if self.missing_configuration
                    else "AI Search is not fully configured."
                ),
                "instances": [],
            }

        listing = await self.list_instances()
        if listing.get("ok"):
            instances = listing.get("instances", [])
            raw_instances = [
                value for value in instances if isinstance(value, dict)
            ] if isinstance(instances, list) else []
            excluded_instances = [
                _instance_id(value) for value in raw_instances if self._instance_excluded(value)
            ]
            normalised = []
            for value in raw_instances:
                if self._instance_excluded(value):
                    continue
                instance_id = _instance_id(value)
                if not instance_id:
                    continue
                normalised.append({
                    "id": instance_id,
                    "name": value.get("name") or instance_id,
                    "paused": _instance_paused(value),
                    "modified_at": value.get("modified_at") or value.get("updated_at"),
                    "last_activity": value.get("last_activity"),
                    "source": value.get("source") or value.get("data_source"),
                })
            # Stats expose indexing errors that are not visible from the
            # instance configuration alone. Fetch them with bounded concurrency
            # so HIVE can distinguish "enabled" from "healthy and indexed".
            semaphore = asyncio.Semaphore(4)

            async def load_stats(item: dict[str, Any]) -> tuple[str, dict[str, Any]]:
                async with semaphore:
                    return item["id"], await self.instance_stats(item["id"])

            stats_results = await asyncio.gather(*(load_stats(item) for item in normalised)) if normalised else []
            stats_by_id = {instance_id: result for instance_id, result in stats_results}
            stats_failures = 0
            indexing_error_count = 0
            degraded_stats_count = 0
            for item in normalised:
                stats_result = stats_by_id.get(item["id"], {})
                stats = stats_result.get("stats") if isinstance(stats_result, dict) else {}
                if not stats_result.get("ok"):
                    stats_failures += 1
                    item["stats_ok"] = False
                    item["stats_error"] = stats_result.get("error") or stats_result.get("reason") or "stats_unavailable"
                    continue
                item["stats_ok"] = True
                item["completed"] = stats.get("completed")
                item["error"] = int(stats.get("error") or 0) if isinstance(stats, dict) else 0
                item["queued"] = stats.get("queued")
                item["running"] = stats.get("running")
                item["outdated"] = stats.get("outdated")
                item["stats_degraded"] = bool(stats.get("degraded"))
                item["last_activity"] = stats.get("last_activity") or item.get("last_activity")
                indexing_error_count += item["error"]
                if item["stats_degraded"]:
                    degraded_stats_count += 1

            active = [item for item in normalised if not item["paused"]]
            paused = [item for item in normalised if item["paused"]]
            primary = str(self.settings.ai_search_instance or "")
            primary_present = any(item["id"] == primary or item["name"] == primary for item in normalised)
            primary_raw = next(
                (item for item in raw_instances if _instance_id(item) == primary and not self._instance_excluded(item)),
                None,
            )
            source_policy = self._primary_source_policy(primary_raw)
            scope_unhealthy = source_policy["status"] in {"drift", "unverified"}
            # Availability is deliberately independent from indexing completeness.
            # A failed/unindexed file is an indexing-health signal, not a reason to
            # take semantic search offline while at least one instance can serve.
            ok = bool(active)
            indexing_healthy = (
                not indexing_error_count and not degraded_stats_count and not stats_failures and not scope_unhealthy
            )
            degraded = ok and (bool(paused) or not indexing_healthy or (bool(primary) and not primary_present))
            reason = None
            if not normalised:
                reason = "Cloudflare returned no allowed AI Search instances."
            elif not active:
                reason = "All AI Search instances are paused or disabled."
            elif scope_unhealthy:
                reason = "AI Search remains available; managed repository indexing scope is not verified."
            elif indexing_error_count:
                reason = f"AI Search remains available; {indexing_error_count} indexing error(s) need attention."
            elif degraded_stats_count:
                reason = f"AI Search remains available; {degraded_stats_count} instance(s) report degraded indexing statistics."
            elif stats_failures:
                reason = f"AI Search remains available; indexing statistics could not be verified for {stats_failures} instance(s)."
            elif paused:
                reason = f"AI Search remains available; {len(paused)} instance(s) are paused or disabled."
            elif primary and not primary_present:
                reason = f"AI Search remains available; configured primary instance '{primary}' was not returned by Cloudflare."
            return {
                "ok": ok,
                "configured": True,
                "status": "unavailable" if not ok else ("degraded" if degraded else "ok"),
                "availability_status": "available" if ok else "unavailable",
                "indexing_healthy": indexing_healthy,
                **self.safe_config,
                "discovered_instance_count": len(raw_instances),
                "excluded_instance_count": len(excluded_instances),
                "excluded_instances": excluded_instances,
                "instance_count": len(normalised),
                "active_instance_count": len(active),
                "paused_instance_count": len(paused),
                "indexing_error_count": indexing_error_count,
                "degraded_stats_count": degraded_stats_count,
                "stats_failure_count": stats_failures,
                "primary_present": primary_present,
                "primary_source_policy": source_policy,
                "instances": normalised,
                "status_code": listing.get("status_code"),
                "reason": reason,
            }

        # A list permission failure should be visible rather than silently
        # pretending the configured primary represents the whole account.
        return {
            "ok": False,
            "configured": True,
            "status": "error",
            **self.safe_config,
            "instance_count": 0,
            "active_instance_count": 0,
            "paused_instance_count": 0,
            "primary_present": False,
            "instances": [],
            "status_code": listing.get("status_code"),
            "reason": listing.get("error") or "AI Search instance discovery failed.",
        }

    async def search(self, query: str, *, top_k: int | None = None, instance_id: str | None = None) -> dict[str, Any]:
        """Search one instance, retaining the original API contract."""
        if not self.enabled:
            return {
                "ok": False,
                "enabled": False,
                "reason": "AI Search disabled or not configured.",
                "matches": [],
            }
        target = str(instance_id or self.settings.ai_search_instance or "").strip()
        if not target:
            return {"ok": False, "enabled": True, "reason": "AI Search instance is not set.", "matches": []}
        if self._instance_excluded(target):
            return {
                "ok": False,
                "enabled": True,
                "instance": target,
                "reason": "AI Search source is excluded by HIVE policy.",
                "error_code": "ai_search_source_excluded",
                "matches": [],
            }
        # Current Cloudflare AI Search places retrieval controls under
        # ai_search_options.retrieval. Keep the simple text `query` form so the
        # call stays compact while matching the current REST schema.
        managed_manifests = (
            self.settings.ai_search_manage_source_filter
            and target == self.settings.ai_search_instance
            and self.settings.ai_search_r2_prefix == "manifests/"
        )
        retrieval: dict[str, Any] = {
            "max_num_results": max(1, min(50, int(top_k or self.settings.ai_search_top_k))),
        }
        options: dict[str, Any] = {"retrieval": retrieval}
        if managed_manifests:
            # A source-plan resync can mark objects skipped before old
            # vectors are removed. Restrict the provider query as well and
            # avoid reusing cached responses from the previous whole-bucket scope.
            retrieval["filters"] = {"folder": "manifests/"}
            options["cache"] = {"enabled": False}
            options["query_rewrite"] = {"enabled": False}
        payload = {"query": query, "ai_search_options": options}
        result = await self._request("POST", f"{self.instance_url(target)}/search", json_payload=payload)
        matches = self._extract_matches(result.get("raw"))
        if sage_semantic.selected(self.settings, "ai_search"):
            receipt = result.get("result")
            if isinstance(receipt, dict) and type(receipt.get("scope_rejected_count")) is int and receipt["scope_rejected_count"] > 0:
                result["scope_rejected_count"] = receipt["scope_rejected_count"]
        if managed_manifests:
            def in_scope(match: Any) -> bool:
                if not isinstance(match, dict):
                    return False
                item = match.get("item")
                key = item.get("key") if isinstance(item, dict) else None
                key = key or match.get("filename") or match.get("source")
                if not isinstance(key, str) or not key.startswith("manifests/"):
                    return False
                name = key.removeprefix("manifests/")
                return bool(name) and "/" not in name and name.endswith(".json")

            eligible = [match for match in matches if in_scope(match)]
            rejected = len(matches) - len(eligible)
            if rejected:
                # Even a stale/malformed provider response cannot leak through
                # the raw payload or be counted as a valid empty search.
                result.pop("raw", None)
                result["scope_rejected_count"] = rejected
                if not eligible:
                    result["ok"] = False
                    result["error_code"] = "ai_search_source_scope_mismatch"
                    result["reason"] = "Repository search returned no verifiable in-scope manifests."
            matches = eligible
        result["instance"] = target
        result["matches"] = matches
        result["count"] = len(matches)
        return result

    async def search_all(self, query: str, *, top_k: int | None = None) -> dict[str, Any]:
        """Search every active Cloudflare AI Search instance and merge results."""
        if not self.enabled:
            return {
                "ok": False,
                "enabled": False,
                "reason": "AI Search disabled or not configured.",
                "matches": [],
                "instances": [],
            }

        listing = await self.list_instances()
        discovered = listing.get("instances", []) if listing.get("ok") else []
        instance_ids = [
            _instance_id(item)
            for item in discovered
            if (
                isinstance(item, dict)
                and _instance_id(item)
                and not _instance_paused(item)
                and not self._instance_excluded(item)
            )
        ]
        # Preserve a deterministic fallback for accounts whose token can run an
        # instance but does not have list permission. Diagnostics still reports
        # that discovery problem; search remains useful rather than going dark.
        fallback = str(self.settings.ai_search_instance or "").strip()
        if not instance_ids and fallback and not self._instance_excluded(fallback):
            instance_ids = [fallback]

        instance_ids = list(dict.fromkeys(instance_ids))
        if not instance_ids:
            return {
                "ok": False,
                "enabled": True,
                "reason": listing.get("error") or "No active AI Search instances were discovered.",
                "matches": [],
                "instances": [],
            }

        requested = max(1, int(top_k or self.settings.ai_search_top_k))
        semaphore = asyncio.Semaphore(4)

        async def run(instance_id: str) -> dict[str, Any]:
            async with semaphore:
                return await self.search(query, top_k=requested, instance_id=instance_id)

        results = await asyncio.gather(*(run(instance_id) for instance_id in instance_ids))
        merged: list[dict[str, Any]] = []
        seen: set[str] = set()
        failures: list[dict[str, Any]] = []
        for instance_id, result in zip(instance_ids, results, strict=True):
            if not result.get("ok"):
                failures.append({
                    "instance": instance_id,
                    "status_code": result.get("status_code"),
                    "error": result.get("error") or result.get("reason") or "search_failed",
                })
                continue
            for match in result.get("matches", []):
                enriched = dict(match) if isinstance(match, dict) else {"value": match}
                enriched["_ai_search_instance"] = instance_id
                identity = str(
                    enriched.get("id")
                    or enriched.get("chunk_id")
                    or enriched.get("url")
                    or json.dumps(enriched, sort_keys=True, default=str)
                )
                if identity in seen:
                    continue
                seen.add(identity)
                merged.append(enriched)

        def score(item: dict[str, Any]) -> float:
            for key in ("score", "similarity", "relevance_score"):
                value = item.get(key)
                if isinstance(value, (int, float)):
                    return float(value)
            return 0.0

        if any(score(item) for item in merged):
            merged.sort(key=score, reverse=True)
        merged = merged[:requested]
        successful = len(instance_ids) - len(failures)
        return {
            "ok": successful > 0,
            "enabled": True,
            "scope": "allowed_available_instances",
            "instance_count": len(instance_ids),
            "successful_instances": successful,
            "failed_instances": failures,
            "instances": instance_ids,
            "matches": merged,
            "count": len(merged),
            "discovery_ok": bool(listing.get("ok")),
        }

    @staticmethod
    def _extract_matches(raw: Any) -> list[Any]:
        if isinstance(raw, dict):
            data = raw.get("result") if isinstance(raw.get("result"), dict) else raw
            if isinstance(data, dict):
                for key in ("data", "chunks", "results"):
                    candidate = data.get(key)
                    if isinstance(candidate, list):
                        return candidate
        return []

    async def _request(
        self, method: str, url: str, *, json_payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        if sage_semantic.selected(self.settings, "ai_search"):
            timeout = float(self.settings.ai_search_timeout_seconds)
            if method == "GET" and url == self.instances_url + "?page=1&per_page=100":
                return await sage_semantic.call(self.settings, "search_list", {}, timeout)
            for instance in sage_semantic.INSTANCES:
                base = self.instance_url(instance)
                if method == "GET" and url == base:
                    return await sage_semantic.call(self.settings, "search_info", {"instance": instance}, timeout)
                if method == "GET" and url == base + "/stats":
                    return await sage_semantic.call(self.settings, "search_stats", {"instance": instance}, timeout)
                if method == "POST" and url == base + "/search" and json_payload is not None:
                    return await sage_semantic.call(self.settings, "search_query", {"instance": instance, **json_payload}, timeout)
            return {"ok": False, "enabled": True, "attempt": 0, "error": "AI Search operation outside SAGE scope."}
        attempts = max(1, int(self.settings.ai_search_max_attempts))
        timeout = max(1.0, float(self.settings.ai_search_timeout_seconds))
        last: dict[str, Any] | None = None
        for attempt in range(1, attempts + 1):
            try:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    response = await client.request(method, url, headers=self.headers, json=json_payload)
                raw = _safe_json(response)
                ok = response.status_code < 400 and bool(
                    raw.get("success", True) if isinstance(raw, dict) else True
                )
                result = {
                    "ok": ok,
                    "enabled": True,
                    "status_code": response.status_code,
                    "attempt": attempt,
                    "raw": raw,
                    "error": None if ok else _cloudflare_error_text(raw) or response.text,
                }
                if ok:
                    return result
                last = result
                if response.status_code < 500 and response.status_code != 429:
                    return result
                if attempt < attempts:
                    await self._sleep_before_retry(attempt, response=response)
            except httpx.HTTPError as error:
                last = {
                    "ok": False,
                    "enabled": True,
                    "status_code": None,
                    "attempt": attempt,
                    "raw": None,
                    "error": str(error),
                }
                if attempt < attempts:
                    await self._sleep_before_retry(attempt)
        return last or {"ok": False, "enabled": True, "error": "AI Search request failed."}

    @staticmethod
    async def _sleep_before_retry(attempt: int, *, response: "httpx.Response | None" = None) -> None:
        if response is not None and response.status_code == 429:
            retry_after = response.headers.get("Retry-After")
            if retry_after:
                try:
                    delay = min(30.0, max(0.0, float(retry_after)))
                    await asyncio.sleep(delay)
                    return
                except ValueError:
                    pass
        base_delay = min(8.0, 0.5 * (2 ** (attempt - 1)))
        await asyncio.sleep(base_delay + random.uniform(0, 0.25))
