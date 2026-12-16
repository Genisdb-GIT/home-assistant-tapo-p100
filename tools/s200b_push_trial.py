"""Bounded S200B push trial; no HA installation or Dreame actions.

Requires local_receiver.py and s200b_push_preflight.py beside this file.
Never run while relying on the hub as an armed security system.
"""

import asyncio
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


class TrialWriteUncertain(RuntimeError):
    """A mutation may have reached the hub; require explicit recovery."""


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


def valid_trigger_time(native, action):
    """The H100 records the last execution time of an enabled rule in place."""
    value = action.get("trigger_time")
    # Keep zero mandatory on newly created disabled rules. For enabled rules,
    # accept only zero or a plausible unsigned 32-bit Unix timestamp in seconds.
    return type(value) is int and (
        value == 0
        or (native.get("enabled") is True and 946684800 <= value <= 4294967295)
    )


def owned(rule, native, receiver_id):
    """Match ownership; allow only the observed runtime timestamp variation."""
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
        and valid_trigger_time(native, actions[0])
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
    protected = devices | {receiver_id}
    for native in original.values():
        sources = [
            event.get("device_id")
            for team in native.get("trigger_team_list", [])
            for event in team.get("event_list", [])
        ]
        targets = [
            action.get("device_id") for action in native.get("action_setting_list", [])
        ]
        if protected.intersection(sources + targets):
            raise ValueError("Trial source or receiver already used by original rule")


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
            if (
                native.get("enabled") is not False
                or type(native.get("version")) is not int
            ):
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
    except (Exception, asyncio.CancelledError) as error:
        # Even a successful HTTP response is insufficient if read-back fails.
        # Do not issue another mutation, including in finally. Preserve the
        # journal for an explicit, independently verified recovery.
        print(
            json.dumps({"uncertain_write": method, "error_type": type(error).__name__}),
            flush=True,
        )
        raise TrialWriteUncertain(method) from error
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
    return backup_digest(await snapshot(client)) == backup_digest(original)


def check_original(current, original, rules):
    ids = {rule["id"] for rule in rules}
    unrelated = {key: value for key, value in current.items() if key not in ids}
    if backup_digest(unrelated) != backup_digest(original):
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


async def run_trial(
    client, host, source, username, password, original, journal, plan, recover
):
    receiver_id = plan["receiver_id"]
    rules = plan["rules"]
    original_receivers = set(plan["original_receivers"])
    routes = {rule["id"][-5:]: rule for rule in rules}
    report = {gesture: [] for gesture in GESTURES}
    seen = set()
    active_gesture = None

    def on_action(action):
        token = action.get("action_dedup_id")
        if (
            active_gesture is None
            or not isinstance(token, str)
            or len(token) != 25
            or not token.startswith("LC6")
            or token in seen
        ):
            return
        rule = routes.get(token[8:13])
        if (
            not rule
            or rule["gesture"] != active_gesture
            or action.get("method") != GESTURES[active_gesture][2]
        ):
            return
        delta = action.get("params", {}).get("delta")
        if active_gesture != "click" and (
            type(delta) is not int or not 1 <= delta <= 100
        ):
            return
        seen.add(token)
        report[active_gesture].append(delta)
        print(json.dumps({"push": active_gesture, "delta": delta}), flush=True)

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
    responder = None
    journal_ready = recover
    cleanup_ok = False
    uncertain_write = False

    def announce(withdraw=False):
        value = dict(discovery)
        if withdraw:
            value.update(owner="0" * 32, factory_default=True)
        packet = discovery_reply(
            bytes.fromhex("020000010000000000000000463cb5d3"), value
        )
        responder.devices[host] = value
        transport.sendto(packet, (host, 21112))

    async def verify_receivers(require_present=False):
        current = await registered_ids(client)
        check_receivers(current, original_receivers, receiver_id)
        if require_present and receiver_id not in current:
            raise RuntimeError("Temporary receiver disappeared")
        return receiver_id in current

    try:
        # Only the planned IDs may be present during recovery. Never assume
        # a timed-out or interrupted write was not applied.
        current = await snapshot(client)
        check_original(current, original, rules if recover else [])
        if recover:
            first_receivers = await registered_ids(client)
            check_receivers(first_receivers, original_receivers, receiver_id)
            await asyncio.sleep(10)
            confirmed = await snapshot(client)
            if backup_digest(current) != backup_digest(
                confirmed
            ) or first_receivers != await registered_ids(client):
                raise RuntimeError("Recovery state is not stable; no writes")
            present = [rule for rule in rules if rule["id"] in current]
            if len(present) > 1 or any(
                not owned(rule, current[rule["id"]], receiver_id) for rule in present
            ):
                raise RuntimeError("Pending rule ownership cannot be verified")
        await runner.setup()
        await web.TCPSite(runner, source, 18080).start()
        (
            transport,
            responder,
        ) = await asyncio.get_running_loop().create_datagram_endpoint(
            DiscoveryResponder, local_addr=(source, 20002)
        )
        if not recover:
            if await verify_receivers():
                raise RuntimeError("Temporary receiver ID already registered")
            # Persist the complete recovery plan BEFORE responding to any
            # discovery or sending the first announcement.
            write_journal(journal, plan)
            journal_ready = True
            print("Registering temporary receiver...", flush=True)
            for _ in range(6):
                announce()
                await asyncio.sleep(3)
                if await verify_receivers():
                    break
            else:
                raise RuntimeError("Receiver not registered; no rules created")
            for rule in rules:
                gesture = rule["gesture"]
                await verify_receivers(require_present=True)
                await guarded_mutation(client, original, rule, receiver_id, "create")
                await verify_receivers(require_present=True)
                await guarded_mutation(client, original, rule, receiver_id, "enable")
                await verify_receivers(require_present=True)
                active_gesture = gesture
                print(f"READY: {gesture} — 25 seconds.", flush=True)
                for _ in range(5):
                    announce()
                    await asyncio.sleep(5)
                active_gesture = None
                await guarded_mutation(client, original, rule, receiver_id, "delete")
                await verify_receivers(require_present=True)
                if not report[gesture]:
                    print(json.dumps({"no_push_received": gesture}), flush=True)
                    break
            print(json.dumps({"push_results": report}), flush=True)
    except TrialWriteUncertain:
        uncertain_write = True
        raise
    finally:
        active_gesture = None
        if journal_ready and transport is not None and not uncertain_write:
            rules_restored = False
            receiver_removed = False
            try:
                # A change in the original rule set or a foreign receiver
                # is a hard stop, including during recovery.
                await verify_receivers()
                rules_restored = await cleanup_rules(
                    client, original, rules, receiver_id
                )
                if not rules_restored:
                    raise RuntimeError("Original rules do not match")
                # Withdraw even if the registration is not currently visible.
                # A discovery response may have been in flight during a timeout.
                for _ in range(3):
                    announce(withdraw=True)
                    await asyncio.sleep(3)
                    await verify_receivers()
                receiver_removed = not await verify_receivers()
                rules_restored = backup_digest(await snapshot(client)) == backup_digest(
                    original
                )
            except Exception as error:
                # A final verification error must never archive a pending trial.
                rules_restored = False
                receiver_removed = False
                print(
                    json.dumps({"cleanup_error": type(error).__name__}),
                    flush=True,
                )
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
        elif uncertain_write:
            print(
                json.dumps({"cleanup_ok": False, "recovery_required": True}),
                flush=True,
            )
        elif not journal_ready:
            cleanup_ok = True
        if transport is not None:
            transport.close()
        await runner.cleanup()
        if journal_ready and cleanup_ok:
            journal.rename(journal.with_name(f"s200b-trial-{receiver_id[:12]}.json"))
            sync_directory(journal.parent)
        elif journal.exists():
            print("STOP: keep pending journal; use recovery only", flush=True)
    if not cleanup_ok:
        raise RuntimeError("Trial cleanup not fully verified")


def validate_journal(plan, host, source, hub_id, original):
    if (
        plan.get("format") != 2
        or plan.get("hub") != host
        or plan.get("source") != source
        or plan.get("hub_id") != hub_id
        or plan.get("backup_digest") != backup_digest(original)
    ):
        raise ValueError("Recovery journal does not match this hub and backup")
    validate_plan(plan["rules"], original, plan["receiver_id"])
    receivers = plan["original_receivers"]
    if (
        not isinstance(receivers, list)
        or any(not isinstance(item, str) or not item for item in receivers)
        or len(set(receivers)) != len(receivers)
        or plan["receiver_id"] in receivers
    ):
        raise ValueError("Invalid receiver baseline")


async def main_locked(backup_path, journal, recover):
    backup = json.loads(backup_path.read_text())
    if backup.get("snapshot_complete") is not True:
        raise ValueError("Incomplete original backup")
    original = rule_index(backup["native_response"])
    if not original or any(
        rule.get("enabled") is not False for rule in original.values()
    ):
        raise RuntimeError("Original backup must contain disarmed local rules")
    if journal.exists() != recover:
        raise RuntimeError("Pending journal requires --recover; no trial writes")
    host = ipaddress.IPv4Address(input("H100 IPv4: ").strip())
    if not host.is_private or host.is_loopback or host.is_unspecified:
        raise ValueError("LAN address required")
    username = input("Tapo email: ").strip()
    password = getpass.getpass("Tapo password: ")
    nickname = None if recover else input("Exact test button name: ").strip()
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
        info = (
            await asyncio.wait_for(
                client.execute_raw_request(TapoRequest.get_device_info()), 30
            )
        ).get_or_raise()
        if info.get("model") != "H100" or info.get("fw_ver") != (
            "1.7.10 Build 260725 Rel.042335"
        ):
            raise ValueError("Unverified hub firmware")
        hub_id = info["device_id"]
        source = check_ports(str(host))
        if recover:
            plan = json.loads(journal.read_text())
            validate_journal(plan, str(host), source, hub_id, original)
            print("Recovery: only a strictly verified temporary rule can be removed.")
        else:
            children = (
                (
                    await asyncio.wait_for(
                        client.get_child_device_list(all_pages=True), 60
                    )
                )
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
            if matches[0].firmware_version != "1.13.0 Build 250226 Rel.134253":
                raise ValueError("Unverified button firmware")
            if backup_digest(await snapshot(client)) != backup_digest(original):
                raise RuntimeError("Rules differ from original backup")
            if any(
                event.get("device_id") == matches[0].device_id
                for rule in original.values()
                for team in rule.get("trigger_team_list", [])
                for event in team.get("event_list", [])
            ):
                raise RuntimeError("Test button already used by native rules")
            plan = {
                "format": 2,
                "hub": str(host),
                "source": source,
                "hub_id": hub_id,
                "backup_digest": backup_digest(original),
                "receiver_id": secrets.token_hex(20).upper(),
                "rules": make_rules(matches[0].device_id, original),
                "original_receivers": sorted(await registered_ids(client)),
            }
            if plan["receiver_id"] in {child.device_id.upper() for child in children}:
                raise RuntimeError("Receiver ID conflicts with a paired device")
            validate_journal(plan, str(host), source, hub_id, original)
            print(
                "Temporary receiver, at most ONE new rule at a time; no Dreame commands."
            )
        print(
            "Alarm must be disarmed. Do not edit Tapo or interrupt power during trial."
        )
        answer = "RECUPERAR" if recover else "PROBAR"
        if input(f"Type {answer} to authorize writes, or Enter to exit: ") != answer:
            print("Cancelled without writes.")
            return
        await run_trial(
            client,
            str(host),
            source,
            username,
            password,
            original,
            journal,
            plan,
            recover,
        )


async def main():
    # Only the actual LAN trial needs POSIX file locking and signals.
    # The pure safety tests can import this module on Windows.
    import fcntl

    if len(sys.argv) not in (2, 3) or (
        len(sys.argv) == 3 and sys.argv[2] != "--recover"
    ):
        raise ValueError("Usage: s200b_push_trial.py BACKUP [--recover]")
    backup_path = Path(sys.argv[1])
    journal = backup_path.parent / "s200b-push-trial-pending.json"
    lock_path = backup_path.parent / "s200b-push-trial.lock"
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    cancelled = False

    def stop_once():
        nonlocal cancelled
        if not cancelled:
            cancelled = True
            task.cancel()

    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            loop.add_signal_handler(sig, stop_once)
        await main_locked(backup_path, journal, len(sys.argv) == 3)
    finally:
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            loop.remove_signal_handler(sig)
        os.close(lock_fd)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (Exception, asyncio.CancelledError) as error:
        print(
            json.dumps({"error_type": type(error).__name__, "trial_completed": False})
        )
        raise SystemExit(1) from None
