"""Read three S200B gestures once, without registering or writing hub rules."""

import asyncio
import getpass
import ipaddress
import json
import unicodedata

import aiohttp
from plugp100.api.requests.tapo_request import TapoRequest
from plugp100.api.requests.trigger_logs_params import GetTriggerLogsParams
from plugp100.common.credentials import AuthCredential
from plugp100.devices.factory import DeviceConnectConfiguration, connect


def normalize(value):
    return "".join(
        char
        for char in unicodedata.normalize("NFKD", value.casefold())
        if not unicodedata.combining(char)
    ).strip()


async def read_events(client, device_id):
    response = await asyncio.wait_for(
        client.control_child(
            device_id, TapoRequest.get_child_event_logs(GetTriggerLogsParams(20, 0))
        ),
        30,
    )
    data = response.get_or_raise()
    logs = data["logs"]
    if not isinstance(logs, list):
        raise ValueError("Unexpected event log format")
    return logs


async def main():
    host = ipaddress.IPv4Address(input("H100 IPv4: ").strip())
    if not host.is_private or host.is_loopback or host.is_unspecified:
        raise ValueError("LAN address required")
    username = input("Tapo email: ").strip()
    password = getpass.getpass("Tapo password: ")
    nickname = input("Exact test button name: ").strip()
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=30),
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
        client = hub.client
        children = (
            await asyncio.wait_for(client.get_child_device_list(all_pages=True), 60)
        ).get_or_raise()
        matches = [
            child
            for child in children.get_children_base_info()
            if child.model.upper() == "S200B"
            and normalize(child.nickname) == normalize(nickname)
        ]
        if len(matches) != 1:
            raise ValueError("Expected exactly one matching S200B; no test performed")
        child = matches[0]
        print(json.dumps({"model": child.model, "firmware": child.firmware_version}))
        before = await read_events(client, child.device_id)
        seen = {(e.get("id"), e.get("timestamp")) for e in before}
        report = {}
        for label, instruction in (
            ("click", "Press the test button once"),
            ("left", "Turn the test button left once"),
            ("right", "Turn the test button right once"),
        ):
            input(f"{instruction}, then press Enter here: ")
            await asyncio.sleep(4)
            events = await read_events(client, child.device_id)
            report[label] = [
                {
                    "event": event.get("event"),
                    "rotate_deg": (event.get("params") or {}).get("rotate_deg"),
                }
                for event in events
                if (event.get("id"), event.get("timestamp")) not in seen
            ]
            seen.update((e.get("id"), e.get("timestamp")) for e in events)
        print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as error:
        print(json.dumps({"error_type": type(error).__name__}))
        raise SystemExit(1) from None
