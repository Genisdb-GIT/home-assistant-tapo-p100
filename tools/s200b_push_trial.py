"""Bounded S200B push trial; no HA installation or Dreame actions.

Requires local_receiver.py and s200b_push_preflight.py beside this file.
Never run while relying on the hub as an armed security system.
"""

import asyncio
import fcntl
import getpass
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import secrets
import signal
import sys

import aiohttp
from aiohttp import web
from local_receiver import (
    DiscoveryResponder,
    VirtualReceiver,
    auth_hash,
    discovery_reply,
)
from plugp100.api.requests.tapo_request import TapoRequest
from plugp100.common.credentials import AuthCredential
from plugp100.devices.factory import DeviceConnectConfiguration, connect
from s200b_push_preflight import check_ports, normalize, rule_index

GESTURES = {
    "click": ("singleClick", "reverseStatus", "reverse_status"),
    "left": ("rotation", "decreaseBrightness", "decrease_brightness"),
    "right": ("rotation", "increaseBrightness", "increase_brightness"),
}
PERIOD = {
    "period_type": 0,
    "days_of_week": 127,
    "start_time": 0,
    "end_time": 0,
    "start_type": 0,
    "end_type": 0,
}


def rule_input(rule, receiver_id, enabled, version):
    event, service, _ = GESTURES[rule["gesture"]]
    trigger = {"thingName": rule["device_id"], "event": {"name": event}}
    if event == "rotation":
        trigger["event"]["paramList"] = [
            {
                "key": "rotate_deg",
                "dataType": "INT",
                "op": "LT" if rule["gesture"] == "left" else "GT",
                "value": {"data": "0"},
            }
        ]
    return {
        "smartPk": {"id": rule["id"]},
        "version": version,
        "enabled": enabled,
        "effectivePeriod": {"periodType": "ALL_DAY", "daysOfWeek": 127},
        "triggerSetting": {"condition": 0, "things": [trigger]},
        "actionSetting": {
            "things": [
                {
                    "thingName": receiver_id,
                    "service": {"serviceId": service, "inputParams": {}},
                }
            ]
        },
    }


def owned(rule, native, receiver_id):
    """Match the same native ownership fields as the integration."""
    actions = native.get("action_setting_list", [])
    teams = native.get("trigger_team_list", [])
    events = [event for team in teams for event in team.get("event_list", [])]
    event, service, _ = GESTURES[rule["gesture"]]
    predicates = []
    if event == "rotation":
        op = "LT" if rule["gesture"] == "left" else "GT"
        predicates = [f'"rotate_deg":  __{op}[0]']
    return (
        native.get("id") == rule["id"]
        and len(actions) == 1
        and len(events) == 1
        and len(teams) == 1
        and teams[0].get("team") == 0
        and teams[0].get("team_type") == 0
        and native.get("condition") == 0
        and native.get("condition_type") == 0
        and native.get("effective_periods") == [PERIOD]
        and actions[0].get("device_id") == receiver_id
        and actions[0].get("type") == 3
        and actions[0].get("delay_seconds") == 0
        and actions[0].get("future_type") == 0
        and not actions[0].get("action_id")
        and actions[0].get("service", {}).get("id") == service
        and actions[0].get("service", {}).get("params") == {}
        and events[0].get("device_id") == rule["device_id"]
        and events[0].get("event_id") == event
        and events[0].get("param_list") == predicates
    )


async def query(client, method, params):
    """Allow only the four known operations; never retry mutations on the wire."""
    if method not in {"debug", "get_local_device_list", "update_rule", "delete_rule"}:
        raise ValueError("Unexpected action manager operation")
    if method == "debug" and params != {"method": "rule_content", "index": 0}:
        raise ValueError("Unexpected debug operation")
    write = method in {"update_rule", "delete_rule"}
    request = TapoRequest(
        "debug_nbus", {"obj": "action_manager", "method": method, "params": params}
    )
    try:
        # Public protocol property in the pinned plugp100 6.0.2.
        response = await asyncio.wait_for(
            client.protocol.send_request(request, retry=0 if write else 1), 30
        )
        return response.get_or_raise().result
    except BaseException:
        # An interrupted KLAP exchange can leave the sequence/session stale.
        # close() resets it without closing our externally owned HTTP session.
        await client.close()
        raise


async def snapshot(client):
    return rule_index(
        await query(client, "debug", {"method": "rule_content", "index": 0})
    )


async def registered_ids(client):
    result = await query(client, "get_local_device_list", {})
    devices = result.get("device_list")
    if not isinstance(devices, list):
        raise ValueError("Receiver registration list unavailable")
    ids = [
        item.get("device_id") if isinstance(item, dict) else item for item in devices
    ]
    if any(not isinstance(item, str) or not item for item in ids):
        raise ValueError("Malformed receiver registration")
    if len(set(ids)) != len(ids):
        raise ValueError("Duplicate receiver registration")
    return set(ids)


def check_receivers(current, original, receiver_id):
    if current - {receiver_id} != original:
        raise RuntimeError("Unrelated receiver registrations changed")


def backup_digest(original):
    return hashlib.sha256(
        json.dumps(original, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def validate_plan(rules, original, receiver_id):
    if (
        not isinstance(receiver_id, str)
        or len(receiver_id) != 40
        or any(c not in "0123456789ABCDEF" for c in receiver_id)
        or not isinstance(rules, list)
        or len(rules) != len(GESTURES)
    ):
        raise ValueError("Invalid trial journal")
    tokens = {identifier[-5:] for identifier in original}
    gestures = set()
    devices = set()
    for rule in rules:
        identifier = rule["id"]
        gesture = rule["gesture"]
        device_id = rule["device_id"]
        if (
            not isinstance(identifier, str)
            or len(identifier) != 8
            or not identifier.startswith("H")
            or any(c not in "0123456789abcdef" for c in identifier[1:])
            or identifier[-5:] in tokens
            or gesture not in GESTURES
            or gesture in gestures
            or not isinstance(device_id, str)
            or len(device_id) != 40
            or any(c not in "0123456789abcdefABCDEF" for c in device_id)
            or device_id == receiver_id
        ):
            raise ValueError("Invalid or conflicting trial rule")
        tokens.add(identifier[-5:])
        gestures.add(gesture)
        devices.add(device_id)
    if len(devices) != 1:
        raise ValueError("Trial must target exactly one button")


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_journal(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(data, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    sync_directory(path.parent)


async def guarded_mutation(client, original, rule, receiver_id, method):
    """One write, strictly scoped to an owned ID; reconcile uncertain replies."""
    validate_id = rule["id"]
    if validate_id in original:
        raise RuntimeError("Refusing to modify an original rule")
    before = await snapshot(client)
    # This trial uses at most one temporary rule at any time.
    check_original(before, original, [rule])
    native = before.get(validate_id)
    if method == "create":
        if native is not None:
            raise RuntimeError("Trial ID already exists")
        params = rule_input(rule, receiver_id, False, 1)
        operation = "update_rule"
        enabled = False
    elif method in {"enable", "delete"}:
        if native is None or not owned(rule, native, receiver_id):
            raise RuntimeError("Trial rule ownership not verified")
        if method == "enable":
            if native.get("enabled") is not False or type(native.get("version")) is not int:
                raise RuntimeError("Unexpected disabled trial state")
            params = rule_input(rule, receiver_id, True, native["version"] + 1)
            operation = "update_rule"
            enabled = True
        else:
            params = {"delete_list": [{"id": validate_id}]}
            operation = "delete_rule"
            enabled = None
    else:
        raise ValueError("Unknown mutation")
    try:
        await query(client, operation, params)
    except Exception as error:
        print(
            json.dumps({"uncertain_write": method, "error_type": type(error).__name__}),
            flush=True,
        )
    # A missing response does not imply a failed write. Read back once and
    # never send the same write again automatically.
    after = await snapshot(client)
    check_original(after, original, [rule])
    current = after.get(validate_id)
    if method == "delete":
        if current is not None:
            raise RuntimeError("Trial rule deletion not verified")
    elif (
        current is None
        or not owned(rule, current, receiver_id)
        or current.get("enabled") is not enabled
    ):
        raise RuntimeError("Trial rule write not verified")
    return after


async def cleanup_rules(client, original, rules, receiver_id):
    """Remove at most the single verified trial rule, never restore by overwrite."""
    current = await snapshot(client)
    check_original(current, original, rules)
    present = [rule for rule in rules if rule["id"] in current]
    if len(present) > 1:
        raise RuntimeError("Unexpected number of trial rules")
    if present:
        rule = present[0]
        if not owned(rule, current[rule["id"]], receiver_id):
            raise RuntimeError("Unverified trial rule retained")
        await guarded_mutation(client, original, rule, receiver_id, "delete")
    return await snapshot(client) == original


def check_original(current, original, rules):
    ids = {rule["id"] for rule in rules}
    if {key: value for key, value in current.items() if key not in ids} != original:
        raise RuntimeError("Unrelated rules changed; no further trial writes")


def make_rules(device_id, original):
    tokens = {identifier[-5:] for identifier in original}
    rules = []
    for gesture in GESTURES:
        identifier = "H" + secrets.token_hex(4)[:7]
        while identifier[-5:] in tokens:
            identifier = "H" + secrets.token_hex(4)[:7]
        tokens.add(identifier[-5:])
        rules.append({"id": identifier, "device_id": device_id, "gesture": gesture})
    return rules


async def trial(client, host, source, username, password, selected, original, journal):
    receiver_id = secrets.token_hex(20).upper()
    rules = make_rules(selected.device_id, original)
    routes = {rule["id"][-5:]: rule for rule in rules}
    report = {gesture: [] for gesture in GESTURES}
    seen = set()
    capturing = False

    def on_action(action):
        token = action.get("action_dedup_id")
        if (
            not capturing
            or not isinstance(token, str)
            or len(token) != 25
            or not token.startswith("LC6")
            or token in seen
        ):
            return
        rule = routes.get(token[8:13])
        if not rule or action.get("method") != GESTURES[rule["gesture"]][2]:
            return
        gesture = rule["gesture"]
        delta = action.get("params", {}).get("delta")
        if gesture != "click" and (type(delta) is not int or not 1 <= delta <= 100):
            return
        seen.add(token)
        report[gesture].append(delta)
        print(json.dumps({"push": gesture, "delta": delta}), flush=True)

    receiver = VirtualReceiver(
        auth_hash(username, password), receiver_id, peer=host, on_action=on_action
    )
    discovery = {
        "device_type": "SMART.TAPOBULB",
        "device_model": "HA-VIRTUAL",
        "device_id": receiver_id,
        "ip": f"{source}:18080",
        "mac": receiver.mac,
        "owner": hashlib.md5(username.encode()).hexdigest(),
        "factory_default": False,
        "mgt_encrypt_schm": {
            "encrypt_type": "KLAP",
            "lv": 2,
            "http_port": 18080,
            "is_support_https": False,
        },
    }
    runner = web.AppRunner(receiver.application(), access_log=None)
    transport = None
    announced = False
    journal_written = False
    cleanup_ok = False

    def announce(withdraw=False):
        value = dict(discovery)
        if withdraw:
            value.update(owner="0" * 32, factory_default=True)
        packet = discovery_reply(
            bytes.fromhex("020000010000000000000000463cb5d3"), value
        )
        transport.sendto(packet, (host, 21112))

    try:
        if await snapshot(client) != original:
            raise RuntimeError("Original rules changed before registration")
        await runner.setup()
        await web.TCPSite(runner, source, 18080).start()
        (
            transport,
            responder,
        ) = await asyncio.get_running_loop().create_datagram_endpoint(
            DiscoveryResponder, local_addr=(source, 20002)
        )
        responder.devices[host] = discovery
        fd = os.open(journal, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        journal_written = True
        with os.fdopen(fd, "w") as stream:
            json.dump(
                {"hub": host, "receiver_id": receiver_id, "rules": rules},
                stream,
                indent=2,
            )
            stream.flush()
            os.fsync(stream.fileno())
        print("Registering temporary receiver...", flush=True)
        announced = True
        for _ in range(6):
            announce()
            await asyncio.sleep(3)
            if await registered(client, receiver_id):
                break
        else:
            raise RuntimeError("Receiver not registered; no rules created")
        if await snapshot(client) != original:
            raise RuntimeError("Original rules changed during registration")
        for rule in rules:
            current = await snapshot(client)
            check_original(current, original, rules)
            if rule["id"] in current:
                raise RuntimeError("Rule ID conflict")
            await query(client, "update_rule", rule_input(rule, receiver_id, False, 1))
            current = await snapshot(client)
            check_original(current, original, rules)
            native = current.get(rule["id"], {})
            if (
                not owned(rule, native, receiver_id)
                or native.get("enabled") is not False
            ):
                raise RuntimeError("Disabled trial rule ownership not verified")
            await query(
                client,
                "update_rule",
                rule_input(rule, receiver_id, True, native["version"] + 1),
            )
            current = await snapshot(client)
            check_original(current, original, rules)
            native = current.get(rule["id"], {})
            if (
                not owned(rule, native, receiver_id)
                or native.get("enabled") is not True
            ):
                raise RuntimeError("Active trial rule ownership not verified")
        current = await snapshot(client)
        check_original(current, original, rules)
        if not all(
            owned(rule, current.get(rule["id"], {}), receiver_id)
            and current[rule["id"]].get("enabled") is True
            for rule in rules
        ):
            raise RuntimeError("Not all trial rules are active")
        capturing = True
        print("READY: click, turn left, turn right. 60 seconds.", flush=True)
        for _ in range(12):
            announce()
            await asyncio.sleep(5)
        capturing = False
        print(json.dumps({"push_results": report}), flush=True)
    finally:
        capturing = False
        if journal_written and announced:
            try:
                current = await snapshot(client)
                for rule in rules:
                    native = current.get(rule["id"])
                    if native is None:
                        continue
                    if not owned(rule, native, receiver_id):
                        print("WARNING: unverified trial rule retained", flush=True)
                        continue
                    await query(
                        client, "delete_rule", {"delete_list": [{"id": rule["id"]}]}
                    )
                    current = await snapshot(client)
                current = await snapshot(client)
                rules_restored = current == original
            except Exception:
                rules_restored = False
            try:
                announce(withdraw=True)
                await asyncio.sleep(2)
                receiver_removed = not await registered(client, receiver_id)
            except Exception:
                receiver_removed = False
            cleanup_ok = rules_restored and receiver_removed
            print(
                json.dumps(
                    {
                        "original_rules_exact_match": rules_restored,
                        "receiver_removed": receiver_removed,
                        "cleanup_ok": cleanup_ok,
                    }
                ),
                flush=True,
            )
        elif journal_written:
            cleanup_ok = True
        if transport is not None:
            transport.close()
        await runner.cleanup()
        if journal_written and cleanup_ok:
            journal.rename(journal.with_name(f"s200b-trial-{receiver_id[:12]}.json"))
        elif journal_written:
            print("STOP: keep pending journal; do not retry", flush=True)
    if not cleanup_ok:
        raise RuntimeError("Trial cleanup not fully verified")


async def main():
    backup_path = Path(sys.argv[1])
    backup = json.loads(backup_path.read_text())
    if backup.get("snapshot_complete") is not True:
        raise ValueError("Incomplete original backup")
    original = rule_index(backup["native_response"])
    journal = backup_path.parent / "s200b-push-trial-pending.json"
    if journal.exists():
        raise RuntimeError("Existing pending trial; do not retry")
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
            (await asyncio.wait_for(client.get_child_device_list(all_pages=True), 60))
            .get_or_raise()
            .get_children_base_info()
        )
        matches = [
            child
            for child in children
            if child.model.upper() == "S200B"
            and normalize(child.nickname) == normalize(nickname)
        ]
        if len(matches) != 1:
            raise ValueError("Expected exactly one matching S200B")
        info = (
            await asyncio.wait_for(
                client.execute_raw_request(TapoRequest.get_device_info()), 30
            )
        ).get_or_raise()
        if info.get("model") != "H100" or not info.get("fw_ver", "").startswith(
            "1.7.10 Build 260725"
        ):
            raise ValueError("Unverified hub firmware")
        if not matches[0].firmware_version.startswith("1.13.0"):
            raise ValueError("Unverified button firmware")
        if await snapshot(client) != original:
            raise RuntimeError("Rules differ from original backup")
        if any(
            event.get("device_id") == matches[0].device_id
            for rule in original.values()
            for team in rule.get("trigger_team_list", [])
            for event in team.get("event_list", [])
        ):
            raise RuntimeError("Test button already used by native rules")
        source = check_ports(str(host))
        print("Temporary receiver and 3 new local rules; no Dreame commands.")
        print(
            "Alarm must be disarmed. Do not edit Tapo or interrupt power during trial."
        )
        if input("Type PROBAR to authorize writes, or Enter to exit: ") != "PROBAR":
            print("Cancelled without writes.")
            return
        await trial(
            client, str(host), source, username, password, matches[0], original, journal
        )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as error:
        print(
            json.dumps({"error_type": type(error).__name__, "trial_completed": False})
        )
        raise SystemExit(1) from None
