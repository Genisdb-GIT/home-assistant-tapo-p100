"""Checks shared by permanent provisioning and offline-HA manual removal."""

import asyncio
import json
import re

from plugp100.api.requests.tapo_request import TapoRequest

HUB_FW = "1.7.10 Build 260725 Rel.042335"
BUTTON_FW = "1.13.0 Build 250226 Rel.134253"
GESTURES = {
    "single_click": ("singleClick", "reverseStatus", "reverse_status"),
    "positive": ("rotation", "increaseBrightness", "increase_brightness"),
    "negative": ("rotation", "decreaseBrightness", "decrease_brightness"),
}


def same(left, right):
    """JSON comparisons must distinguish false from 0, and 1 from 1.0."""
    return json.dumps(left, sort_keys=True, allow_nan=False) == json.dumps(
        right, sort_keys=True, allow_nan=False
    )


def check_ids(hub, button, receiver):
    ids = (hub, button, receiver)
    if (
        not all(isinstance(i, str) and re.fullmatch("[0-9a-fA-F]{40}", i) for i in ids)
        or len({i.upper() for i in ids}) != 3
    ):
        raise ValueError("Invalid or conflicting device IDs")


async def verify_devices(client, hub, button, receiver):
    """Check the actual KLAP endpoint, not just cached Home Assistant objects."""
    check_ids(hub, button, receiver)
    info = (
        await asyncio.wait_for(
            client.execute_raw_request(TapoRequest.get_device_info()), 15
        )
    ).get_or_raise()
    if (info.get("model"), info.get("fw_ver"), info.get("device_id")) != (
        "H100",
        HUB_FW,
        hub,
    ):
        raise RuntimeError("H100 identity or firmware mismatch")
    page = (
        await asyncio.wait_for(client.get_child_device_list(all_pages=True), 30)
    ).get_or_raise()
    children = page.child_device_list
    ids = [c["device_id"].upper() for c in children]
    if (
        type(page.sum) is not int
        or page.sum != len(children)
        or page.start_index != 0
        or len(set(ids)) != len(ids)
        or receiver.upper() in ids
        or hub.upper() in ids
        or not any(
            (
                c.get("device_id"),
                c.get("model"),
                c.get("fw_ver"),
                c.get("parent_device_id"),
            )
            == (button, "S200B", BUTTON_FW, hub)
            for c in children
        )
    ):
        raise RuntimeError("Unverified S200B, child list or receiver collision")


def check_original(original, button, receiver):
    if not isinstance(original, dict) or not original:
        raise RuntimeError("Missing original rules on security hub")
    for key, rule in original.items():
        if (
            not isinstance(key, str)
            or not key
            or rule.get("id") != key
            or rule.get("enabled") is not False
        ):
            raise RuntimeError("Disarm and verify original local rules first")
        content = json.dumps(rule).upper()
        if button.upper() in content or receiver.upper() in content:
            raise RuntimeError("S200B or receiver already used by another rule")


def check_plan(state):
    """The entire intent is saved before write #1, even for partial installs."""
    rules = state["rules"]
    original = state["s200b_original_rules"]
    if (
        state.get("s200b_managed") is not True
        or type(state.get("s200b_provisioning")) is not bool
        or not isinstance(rules, list)
        or len(rules) != 3
        or [r["gesture"] for r in rules] != list(GESTURES)
    ):
        raise RuntimeError("Invalid permanent ownership plan")
    button = rules[0]["device_id"]
    check_ids(state["s200b_hub_id"], button, state["receiver_id"])
    check_original(original, button, state["receiver_id"])
    tokens = {key[-5:].lower() for key in original}
    for rule in rules:
        key = rule["id"]
        if (
            set(rule) != {"id", "device_id", "gesture"}
            or rule["device_id"] != button
            or not re.fullmatch("H[0-9a-f]{7}", key)
            or key[-5:] in tokens
        ):
            raise RuntimeError("Invalid or conflicting permanent rule")
        tokens.add(key[-5:])
    return button


def owns(rule, native, receiver):
    """Match the complete native fixture. Only enabled trigger times may vary."""
    event, service, _ = GESTURES[rule["gesture"]]
    predicates = []
    if event == "rotation":
        op = "GT" if rule["gesture"] == "positive" else "LT"
        predicates = [f'"rotate_deg":  __{op}[0]']
    enabled = native.get("enabled")
    actions = native.get("action_setting_list")
    if type(enabled) is not bool or not isinstance(actions, list) or len(actions) != 1:
        return False
    stamp = actions[0].get("trigger_time")
    if type(stamp) is not int or not (
        stamp == 0 or (enabled and 946684800 <= stamp <= 4294967295)
    ):
        return False
    return same(
        native,
        {
            "id": rule["id"],
            "version": 2 if enabled else 1,
            "enabled": enabled,
            "condition": 0,
            "condition_type": 0,
            "effective_periods": [
                {
                    "period_type": 0,
                    "days_of_week": 127,
                    "start_time": 0,
                    "end_time": 0,
                    "start_type": 0,
                    "end_type": 0,
                }
            ],
            "trigger_team_list": [
                {
                    "team": 0,
                    "team_type": 0,
                    "event_list": [
                        {
                            "device_id": rule["device_id"],
                            "event_id": event,
                            "param_list": predicates,
                        }
                    ],
                }
            ],
            "action_setting_list": [
                {
                    "device_id": receiver,
                    "trigger_time": stamp,
                    "type": 3,
                    "delay_seconds": 0,
                    "future_type": 0,
                    "service": {"id": service, "params": {}},
                }
            ],
        },
    )
