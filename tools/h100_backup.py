"""Read-only H100 rule snapshot. Run locally; never upload raw output."""

import asyncio
from datetime import datetime, timezone
import getpass
import ipaddress
import json
import os
from pathlib import Path

import aiohttp
from plugp100.api.requests.tapo_request import TapoRequest
from plugp100.common.credentials import AuthCredential
from plugp100.devices.factory import DeviceConnectConfiguration, connect


async def main():
    host = ipaddress.IPv4Address(input("H100 IPv4: ").strip())
    if not host.is_private or host.is_loopback or host.is_unspecified:
        raise ValueError("LAN address required")
    username = input("Tapo email: ").strip()
    password = getpass.getpass("Tapo password: ")
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=15),
        cookie_jar=aiohttp.CookieJar(unsafe=True),
    ) as session:
        cfg = DeviceConnectConfiguration(
            host=str(host),
            port=80,
            credentials=AuthCredential(username, password),
            device_type="SMART.TAPOHUB",
            encryption_type="klap",
            encryption_version=2,
        )
        hub = await asyncio.wait_for(connect(cfg, session), 30)
        result = await asyncio.wait_for(
            hub.client.execute_raw_request(
                TapoRequest(
                    "debug_nbus",
                    {
                        "obj": "action_manager",
                        "method": "debug",
                        "params": {"method": "rule_content", "index": 0},
                    },
                )
            ),
            20,
        )
        data = result.get_or_raise()
        rules = data.get("rule_content_list")
        if not isinstance(rules, list):
            raise ValueError("Rule list unavailable")
        complete = data.get("sum") == len(rules)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        folder = Path("/config/tapo-backups")
        folder.mkdir(mode=0o700, exist_ok=True)
        path = folder / f"h100-rules-{stamp}.json"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump(
                {
                    "timestamp_utc": stamp,
                    "snapshot_complete": complete,
                    "native_response": data,
                },
                stream,
                indent=2,
                ensure_ascii=False,
            )
        print(
            json.dumps(
                {
                    "saved": str(path),
                    "rule_count": len(rules),
                    "snapshot_complete": complete,
                }
            )
        )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as error:
        print(json.dumps({"error_type": type(error).__name__}))
        raise SystemExit(1) from None
