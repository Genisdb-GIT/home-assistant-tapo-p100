"""Inspect permanent rules. Only --remove plus typed consent can delete them."""

import argparse
import asyncio
import getpass
import ipaddress
import json
from pathlib import Path
import sys

import aiohttp
from plugp100.common.credentials import AuthCredential
from plugp100.devices.factory import DeviceConnectConfiguration, connect

# Load just the standalone helpers, without importing Home Assistant.
sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "custom_components/tapo/hub")
)
from s200b_push_trial import query, registered_ids, snapshot  # noqa: E402
from s200b_safety import check_plan, owns, same, verify_devices  # noqa: E402


def unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate store field")
    return result


def load_store(path):
    store = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_keys)
    if (
        type(store["version"]) is not int
        or store["version"] != 1
        or store["key"] != path.name
        or not path.name.startswith("tapo.local_push.")
        or not path.name.removeprefix("tapo.local_push.")
    ):
        raise ValueError("Expected original Home Assistant store filename and version")
    check_plan(store["data"])
    return store["data"]


async def inspect_rules(client, state, remove=False):
    button = check_plan(state)
    receiver = state["receiver_id"]
    hub = state["s200b_hub_id"]

    async def read():
        await verify_devices(client, hub, button, receiver)
        devices = await registered_ids(client)
        if any(i != receiver and i.upper() == receiver.upper() for i in devices):
            raise RuntimeError("Ambiguous receiver ID")
        return devices, await snapshot(client)

    devices, expected = await read()
    pending = []
    for rule in state["rules"]:
        key = rule["id"]
        if key in expected:
            if not owns(rule, expected[key], receiver) or (
                not state["s200b_provisioning"] and not expected[key]["enabled"]
            ):
                raise RuntimeError("Permanent rule changed")
            pending.append(key)
    others = {k: v for k, v in expected.items() if k not in pending}
    exact = same(others, state["s200b_original_rules"])
    print(
        json.dumps(
            {
                "interrupted": state["s200b_provisioning"],
                "receiver_registered": receiver in devices,
                "verified_rules": pending,
                "absent": 3 - len(pending),
                "original_rules_exact_match": exact,
            }
        ),
        flush=True,
    )
    if not exact:
        raise RuntimeError("Original rules differ")
    if not remove or not pending:
        return
    if (
        input(
            "Confirm HA stopped, alarm disarmed and deletion of listed rules. Type ELIMINAR: "
        )
        != "ELIMINAR"
    ):
        print("Cancelled. No writes.")
        return
    for key in pending:
        current_devices, before = await read()
        if devices != current_devices or not same(before, expected):
            raise RuntimeError("Change before deletion")
        reply = await query(client, "delete_rule", {"delete_list": [{"id": key}]})
        if reply != {}:
            raise RuntimeError("Unexpected deletion response")
        del expected[key]
        current_devices, after = await read()
        if devices != current_devices or not same(after, expected):
            raise RuntimeError("Deletion not verified")
        print(f"Verified removal: {key}", flush=True)


async def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("store", type=Path)
    parser.add_argument("--remove", action="store_true")
    args = parser.parse_args()
    state = load_store(args.store)
    host = ipaddress.IPv4Address(input("H100 LAN IPv4: ").strip())
    if not any(
        host in ipaddress.IPv4Network(net)
        for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    ):
        raise ValueError("Private LAN required")
    cfg = DeviceConnectConfiguration(
        host=str(host),
        port=80,
        credentials=AuthCredential(
            input("Tapo email: ").strip(), getpass.getpass("Tapo password: ")
        ),
        device_type="SMART.TAPOHUB",
        encryption_type="klap",
        encryption_version=2,
    )
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=30),
        cookie_jar=aiohttp.CookieJar(unsafe=True),
    ) as session:
        hub = await asyncio.wait_for(connect(cfg, session), 30)
        await inspect_rules(hub.client, state, args.remove)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (Exception, KeyboardInterrupt) as error:
        print(
            f"STOP ({type(error).__name__}). Keep the store. Review identity, alarm and rules. Diagnose again without --remove."
        )
        raise SystemExit(1) from None
