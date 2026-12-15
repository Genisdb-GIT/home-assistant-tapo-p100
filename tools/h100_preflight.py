"""One-shot LAN diagnostic. No rule writes, registration or polling."""

import asyncio
import getpass
import ipaddress
import json

import aiohttp
from plugp100.api.requests.tapo_request import TapoRequest
from plugp100.common.credentials import AuthCredential
from plugp100.devices.factory import DeviceConnectConfiguration, connect


async def main():
    host = str(ipaddress.IPv4Address(input("H100 IPv4: ").strip()))
    if not ipaddress.IPv4Address(host).is_private:
        raise ValueError("Private LAN address required")
    username = input("Tapo email: ").strip()
    password = getpass.getpass("Tapo password: ")
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=15),
        cookie_jar=aiohttp.CookieJar(unsafe=True),
    ) as session:
        cfg = DeviceConnectConfiguration(
            host=host,
            port=80,
            credentials=AuthCredential(username, password),
            device_type="SMART.TAPOHUB",
            encryption_type="klap",
            encryption_version=2,
        )
        hub = await asyncio.wait_for(connect(cfg, session), 20)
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
            15,
        )
        data = result.get_or_raise()
        rules = data.get("rule_content_list")
        if not isinstance(rules, list):
            raise ValueError("Rule list unavailable")
        print(
            json.dumps(
                {
                    "connected": True,
                    "model": hub.model,
                    "rule_count": len(rules),
                    "snapshot_complete": data.get("sum") == len(rules),
                }
            )
        )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as error:
        print(json.dumps({"connected": False, "error_type": type(error).__name__}))
        raise SystemExit(1) from None
