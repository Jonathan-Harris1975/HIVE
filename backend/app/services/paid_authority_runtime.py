"""Default-off supervisor for the private, separate HIVE lease process."""

import asyncio
import logging
import os
import shutil
from pathlib import Path

log = logging.getLogger(__name__)
_PREFIX = "HIVE_PAID_AUTHORITY_"
_SCOPED = (
    "ENABLED", "BIND_IPV4", "AIMS_PEER_IPV4", "RELAY_TOKEN", "HIVE_SHA", "ORG_ID", "SERVICE_ID",
    "OPENROUTER_READ_KEY", "CLOUDFLARE_READ_KEY", "PERMIT", "PERMIT_SIGNATURE", "OWNER_PUBLIC_KEY",
    "SIGNER_PRIVATE_KEY", "ATTEMPT_CALL_TOKEN", "ATTEMPT_ACCESS_CLIENT_ID", "ATTEMPT_ACCESS_CLIENT_SECRET",
)
_KOYEB = (
    "KOYEB_SERVICE_PRIVATE_DOMAIN", "KOYEB_REGION", "KOYEB_PORT_18769_PROTOCOL",
    "KOYEB_ORGANIZATION_ID", "KOYEB_SERVICE_ID", "KOYEB_GIT_SHA", "KOYEB_REGIONAL_DEPLOYMENT_ID",
)


async def start_paid_authority(app_env: str) -> asyncio.subprocess.Process | None:
    if app_env.lower() != "production" or os.environ.get(_PREFIX + "ENABLED") != "true":
        return None
    node = shutil.which("node")
    script = Path(__file__).resolve().parents[3] / "scripts" / "paid_authority.mjs"
    child_env = {name: os.environ[name] for name in (*(_PREFIX + key for key in _SCOPED), *_KOYEB)
                 if name in os.environ}
    # No inherited AIMS/HIVE admin, inference, restore or general environment keys.
    if not node or not script.is_file() or len(child_env) != len(_SCOPED) + len(_KOYEB):
        log.warning("HIVE paid authority not started: scoped configuration unavailable")
        return None
    try:
        return await asyncio.create_subprocess_exec(
            node, str(script), env=child_env, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        log.warning("HIVE paid authority not started: launcher unavailable")
        return None


async def stop_paid_authority(process: asyncio.subprocess.Process | None) -> None:
    if process is None or process.returncode is not None:
        return
    try:
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=3)
        except TimeoutError:
            process.kill()
            await process.wait()
    except ProcessLookupError:
        await process.wait()
