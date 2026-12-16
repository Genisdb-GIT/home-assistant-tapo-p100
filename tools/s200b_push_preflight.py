"""Read-only safety preflight for an H100/S200B local push trial."""

import asyncio
import getpass
import ipaddress
import json
from pathlib import Path
import socket
import sys
import unicodedata

import aiohttp
from plugp100.api.requests.tapo_request import TapoRequest
from plugp100.common.credentials import AuthCredential
from plugp100.devices.factory import DeviceConnectConfiguration, connect


def normalize(value):
    return "".join(
        char
        for char in unicodedata.normalize("NFKD", value.casefold())
        if not unicodedata.combining(char)
    ).strip()


def rule_index(data):
    rules = data.get("rule_content_list")
    if not isinstance(rules, list) or type(data.get("sum")) is not int:
        raise ValueError("Missing complete rule metadata")
    indexed = {rule["id"]: rule for rule in rules}
    if data["sum"] != len(rules) or len(indexed) != len(rules):
        raise ValueError("Incomplete or duplicate rule list")
    return indexed


def semantics(rules):
    return {
        key: {k: v for k, v in rule.items() if k not in ("enabled", "version")}
        for key, rule in rules.items()
    }


def check_ports(host):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
        route.connect((host, 21112))
        source = route.getsockname()[0]
    with (
        socket.socket(socket.AF_INET, socket.SOCK_STREAM) as tcp,
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp,
    ):
        tcp.bind((source, 18080))
        udp.bind((source, 20002))
    return source


async def main():
    backup = json.loads(Path(sys.argv[1]).read_text())
    if backup.get("snapshot_complete") is not True:
        raise ValueError("Incomplete original backup")
    original = rule_index(backup["native_response"])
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
        devices = children.get_children_base_info()
        matches = [
            child
            for child in devices
            if child.model.upper() == "S200B"
            and normalize(child.nickname) == normalize(nickname)
        ]
        if len(matches) != 1:
            raise ValueError("Expected exactly one test button")
        info = (
            await asyncio.wait_for(
                client.execute_raw_request(TapoRequest.get_device_info()), 30
            )
        ).get_or_raise()
        if info.get("model") != "H100":
            raise ValueError("Expected H100")
        native = (
            await asyncio.wait_for(
                client.execute_raw_request(
                    TapoRequest(
                        "debug_nbus",
                        {
                            "obj": "action_manager",
                            "method": "debug",
                            "params": {"method": "rule_content", "index": 0},
                        },
                    )
                ),
                30,
            )
        ).get_or_raise()
        current = rule_index(native)
        selected = matches[0]
        used = any(
            event.get("device_id") == selected.device_id
            for rule in current.values()
            for team in rule.get("trigger_team_list", [])
            for event in team.get("event_list", [])
        )
        source = check_ports(str(host))
        print(
            json.dumps(
                {
                    "hub_model": info.get("model"),
                    "hub_firmware": info.get("fw_ver"),
                    "button_firmware": selected.firmware_version,
                    "s200d_count": sum(d.model.upper() == "S200D" for d in devices),
                    "rule_count": len(current),
                    "rules_exact_match": current == original,
                    "rules_same_except_enabled_version": (
                        semantics(current) == semantics(original)
                    ),
                    "test_button_in_existing_local_rules": used,
                    "receiver_lan_ip": source,
                    "receiver_ports_free": True,
                    "rule_writes": 0,
                }
            )
        )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as error:
        print(json.dumps({"error_type": type(error).__name__, "preflight_ok": False}))
        raise SystemExit(1) from None
