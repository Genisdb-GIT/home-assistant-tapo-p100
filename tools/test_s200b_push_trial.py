"""Offline safety tests for the standalone S200B trial (no real hub or NAS)."""

import asyncio
from copy import deepcopy
import importlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "custom_components" / "tapo" / "hub"))
trial = importlib.import_module("s200b_push_trial")

RECEIVER = "F" * 40
BUTTON = "A" * 40
OTHER = "B" * 40
FIXTURES = json.loads((ROOT / "tests/fixtures/h100_native_rules.json").read_text())


def original_rules():
    return {
        "alarm-rule": {
            "id": "alarm-rule",
            "enabled": False,
            "version": 4,
            "trigger_team_list": [{"event_list": [{"device_id": OTHER}]}],
        }
    }


def native_rule(rule, enabled=False, version=1):
    fixture_index = {"click": 0, "left": 2, "right": 1}[rule["gesture"]]
    result = deepcopy(FIXTURES[fixture_index])
    result.update(id=rule["id"], enabled=enabled, version=version)
    return result


class FakeHub:
    """Independent native fixtures; all operations stay in memory."""

    def __init__(self):
        self.original = original_rules()
        self.rules = deepcopy(self.original)
        self.plan = trial.make_rules(BUTTON, self.original)
        self.operations = []
        self.receivers = {OTHER}
        self.client = SimpleNamespace(
            protocol=SimpleNamespace(send_request=AsyncMock(side_effect=self.send)),
            close=AsyncMock(),
        )
        self.fail_next_write = None
        self.incomplete = False
        self.max_temporary = 0

    async def send(self, request, retry):
        assert request.method == "debug_nbus"
        assert request.params["obj"] == "action_manager"
        method = request.params["method"]
        params = request.params["params"]
        self.operations.append((method, deepcopy(params), retry))
        if method == "debug":
            assert params == {"method": "rule_content", "index": 0}
            result = {
                "sum": len(self.rules) + int(self.incomplete),
                "rule_content_list": deepcopy(list(self.rules.values())),
            }
        elif method == "get_local_device_list":
            result = {"device_list": sorted(self.receivers)}
        elif method in {"update_rule", "delete_rule"}:
            assert retry == 0
            failure, self.fail_next_write = self.fail_next_write, None
            if failure == "before":
                raise TimeoutError
            if method == "update_rule":
                identifier = params["smartPk"]["id"]
                assert identifier not in self.original
                rule = next(rule for rule in self.plan if rule["id"] == identifier)
                assert params == trial.rule_input(
                    rule, RECEIVER, params["enabled"], params["version"]
                )
                self.rules[identifier] = native_rule(
                    rule, params["enabled"], params["version"]
                )
            else:
                identifier = params["delete_list"][0]["id"]
                assert identifier not in self.original
                assert len(params["delete_list"]) == 1
                del self.rules[identifier]
            self.max_temporary = max(
                self.max_temporary, len(set(self.rules) - set(self.original))
            )
            if failure == "after":
                raise TimeoutError
            result = {}
        else:
            raise AssertionError(f"Unexpected operation: {method}")
        return SimpleNamespace(get_or_raise=lambda: SimpleNamespace(result=result))

    @property
    def writes(self):
        return [op for op in self.operations if op[0] in {"update_rule", "delete_rule"}]


class TrialSafetyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.hub = FakeHub()
        self.rule = self.hub.plan[0]

    async def mutate(self, method):
        return await trial.guarded_mutation(
            self.hub.client, self.hub.original, self.rule, RECEIVER, method
        )

    async def test_one_rule_at_a_time_and_exact_restore(self):
        for rule in self.hub.plan:
            self.rule = rule
            await self.mutate("create")
            await self.mutate("enable")
            await self.mutate("delete")
        self.assertEqual(self.hub.rules, self.hub.original)
        self.assertEqual(self.hub.max_temporary, 1)
        self.assertEqual(len(self.hub.writes), 9)

    async def test_timeout_after_write_requires_recovery_not_retry(self):
        self.hub.fail_next_write = "after"
        with self.assertRaises(trial.TrialWriteUncertain):
            await self.mutate("create")
        self.assertEqual(len(self.hub.writes), 1)
        self.hub.client.close.assert_awaited_once()
        self.assertIn(self.rule["id"], self.hub.rules)

    async def test_timeout_before_write_stops_without_retry(self):
        self.hub.fail_next_write = "before"
        with self.assertRaises(trial.TrialWriteUncertain):
            await self.mutate("create")
        self.assertEqual(len(self.hub.writes), 1)
        self.assertEqual(self.hub.rules, self.hub.original)

    async def test_uncertain_delete_requires_recovery_without_repeat(self):
        await self.mutate("create")
        self.hub.fail_next_write = "after"
        with self.assertRaises(trial.TrialWriteUncertain):
            await self.mutate("delete")
        self.assertEqual(len(self.hub.writes), 2)
        self.assertEqual(self.hub.rules, self.hub.original)

    async def test_original_rule_changed_blocks_writes(self):
        self.hub.rules["alarm-rule"]["enabled"] = True
        with self.assertRaises(RuntimeError):
            await self.mutate("create")
        self.assertEqual(self.hub.writes, [])

    async def test_original_rule_id_cannot_be_modified(self):
        self.rule = dict(self.rule, id="alarm-rule")
        with self.assertRaises(RuntimeError):
            await self.mutate("delete")
        self.assertEqual(self.hub.writes, [])

    async def test_incomplete_snapshot_blocks_writes(self):
        self.hub.incomplete = True
        with self.assertRaises(ValueError):
            await self.mutate("create")
        self.assertEqual(self.hub.writes, [])

    async def test_collision_never_overwrites(self):
        self.hub.rules[self.rule["id"]] = native_rule(self.rule)
        with self.assertRaises(RuntimeError):
            await self.mutate("create")
        self.assertEqual(self.hub.writes, [])

    async def test_changed_target_never_deleted(self):
        self.hub.rules[self.rule["id"]] = native_rule(self.rule)
        self.hub.rules[self.rule["id"]]["action_setting_list"][0]["device_id"] = OTHER
        with self.assertRaises(RuntimeError):
            await trial.cleanup_rules(
                self.hub.client, self.hub.original, self.hub.plan, RECEIVER
            )
        self.assertEqual(self.hub.writes, [])

    async def test_changed_trigger_time_never_deleted(self):
        self.hub.rules[self.rule["id"]] = native_rule(self.rule)
        self.hub.rules[self.rule["id"]]["action_setting_list"][0]["trigger_time"] = 1
        with self.assertRaises(RuntimeError):
            await self.mutate("delete")
        self.assertEqual(self.hub.writes, [])

    async def test_triggered_rule_is_removed_without_touching_alarm(self):
        for rule in self.hub.plan:
            self.rule = rule
            native = native_rule(rule, True, 2)
            native["action_setting_list"][0]["trigger_time"] = 1797427425
            self.hub.rules[rule["id"]] = native
            await self.mutate("delete")
        self.assertEqual(self.hub.rules, self.hub.original)
        self.assertEqual(len(self.hub.writes), 3)

    async def test_timestamp_does_not_override_ownership_checks(self):
        for value in (None, True, -1, 1, "1797427425", 4294967296):
            with self.subTest(value=value):
                native = native_rule(self.rule, True, 2)
                native["action_setting_list"][0]["trigger_time"] = value
                self.hub.rules[self.rule["id"]] = native
                with self.assertRaises(RuntimeError):
                    await self.mutate("delete")
        native = native_rule(self.rule, True, 2)
        native["action_setting_list"][0]["trigger_time"] = 1797427425
        native["action_setting_list"][0]["device_id"] = OTHER
        self.hub.rules[self.rule["id"]] = native
        with self.assertRaises(RuntimeError):
            await self.mutate("delete")
        self.assertEqual(self.hub.writes, [])

    async def test_original_timestamp_change_still_blocks_writes(self):
        self.hub.rules["alarm-rule"]["action_setting_list"] = [
            {"trigger_time": 1797427425}
        ]
        with self.assertRaises(RuntimeError):
            await self.mutate("create")
        self.assertEqual(self.hub.writes, [])

    async def test_recovery_only_removes_verified_trial_rule(self):
        self.hub.rules[self.rule["id"]] = native_rule(self.rule, True, 2)
        self.assertTrue(
            await trial.cleanup_rules(
                self.hub.client, self.hub.original, self.hub.plan, RECEIVER
            )
        )
        self.assertEqual(self.hub.rules, self.hub.original)
        self.assertEqual(len(self.hub.writes), 1)

    async def test_recovery_stops_if_unrelated_rules_changed(self):
        self.hub.rules[self.rule["id"]] = native_rule(self.rule, True, 2)
        self.hub.rules["alarm-rule"]["enabled"] = True
        with self.assertRaises(RuntimeError):
            await trial.cleanup_rules(
                self.hub.client, self.hub.original, self.hub.plan, RECEIVER
            )
        self.assertEqual(self.hub.writes, [])

    async def test_unexpected_operation_never_sent(self):
        with self.assertRaises(ValueError):
            await trial.query(self.hub.client, "reset", {})
        self.assertEqual(self.hub.operations, [])

    async def test_receiver_changes_rejected(self):
        with self.assertRaises(RuntimeError):
            trial.check_receivers({RECEIVER, BUTTON}, {OTHER}, RECEIVER)

    def test_journal_rejects_conflicting_id_and_wrong_hub(self):
        plan = {
            "format": 2,
            "hub": "192.0.2.1",
            "source": "192.0.2.2",
            "hub_id": "hub",
            "backup_digest": trial.backup_digest(self.hub.original),
            "receiver_id": RECEIVER,
            "rules": self.hub.plan,
            "original_receivers": [OTHER],
        }
        trial.validate_journal(plan, "192.0.2.1", "192.0.2.2", "hub", self.hub.original)
        with self.assertRaises(ValueError):
            trial.validate_journal(
                plan, "192.0.2.1", "192.0.2.2", "different", self.hub.original
            )
        plan["rules"][0]["id"] = "alarm-rule"
        with self.assertRaises(ValueError):
            trial.validate_plan(plan["rules"], self.hub.original, RECEIVER)

    def test_existing_rule_action_target_blocks_trial(self):
        self.hub.original["alarm-rule"]["action_setting_list"] = [{"device_id": BUTTON}]
        with self.assertRaises(ValueError):
            trial.validate_plan(self.hub.plan, self.hub.original, RECEIVER)

    async def test_failed_post_write_read_requires_recovery(self):
        real_snapshot = trial.snapshot
        reads = 0

        async def broken_snapshot(client):
            nonlocal reads
            reads += 1
            if reads == 2:
                raise TimeoutError
            return await real_snapshot(client)

        with patch.object(trial, "snapshot", side_effect=broken_snapshot):
            with self.assertRaises(trial.TrialWriteUncertain):
                await self.mutate("create")
        self.assertEqual(len(self.hub.writes), 1)
        self.assertIn(self.rule["id"], self.hub.rules)

    async def test_full_simulated_trial_never_touches_alarm(self):
        await self.simulate_trial(False)

    async def test_full_trial_uncertain_write_never_mutates_in_finally(self):
        await self.simulate_trial(True)

    async def simulate_trial(self, uncertain):
        # No sockets or real HTTP: emulate discovery and capture callbacks.
        plan = {
            "receiver_id": RECEIVER,
            "rules": self.hub.plan,
            "original_receivers": [OTHER],
        }
        callback = None

        def receiver_factory(*args, **kwargs):
            nonlocal callback
            callback = kwargs["on_action"]
            return SimpleNamespace(mac="02:00:00:00:00:00", application=lambda: None)

        def packet_sent(packet, _address):
            message = json.loads(packet[16:])["result"]
            if message["factory_default"]:
                self.hub.receivers.discard(RECEIVER)
            else:
                self.hub.receivers.add(RECEIVER)

        async def fake_sleep(_seconds):
            for rule in self.hub.plan:
                if self.hub.rules.get(rule["id"], {}).get("enabled") is True:
                    token = "LC6xxxxx" + rule["id"][-5:] + "x" * 12
                    event = {
                        "action_dedup_id": token,
                        "method": trial.GESTURES[rule["gesture"]][2],
                        "params": {"delta": 9},
                    }
                    # Real H100 firmware updates the action execution timestamp.
                    self.hub.rules[rule["id"]]["action_setting_list"][0][
                        "trigger_time"
                    ] = 1797427425
                    callback(event)
                    callback(event)

        transport = MagicMock()
        transport.sendto.side_effect = packet_sent
        responder = SimpleNamespace(devices={})
        runner = MagicMock()
        runner.setup = AsyncMock()
        runner.cleanup = AsyncMock()
        site = MagicMock()
        site.start = AsyncMock()
        if uncertain:
            self.hub.fail_next_write = "after"
        with tempfile.TemporaryDirectory() as folder:
            journal = Path(folder) / "pending.json"
            with (
                patch.object(trial, "VirtualReceiver", side_effect=receiver_factory),
                patch.object(trial.web, "AppRunner", return_value=runner),
                patch.object(trial.web, "TCPSite", return_value=site),
                patch.object(
                    asyncio.get_running_loop(),
                    "create_datagram_endpoint",
                    AsyncMock(return_value=(transport, responder)),
                ),
                patch.object(trial.asyncio, "sleep", side_effect=fake_sleep),
                patch.object(trial, "sync_directory"),
            ):
                args = (
                    self.hub.client,
                    "192.0.2.1",
                    "192.0.2.2",
                    "test",
                    "test",
                    self.hub.original,
                    journal,
                    plan,
                    False,
                )
                if uncertain:
                    with self.assertRaises(trial.TrialWriteUncertain):
                        await trial.run_trial(*args)
                    self.assertTrue(journal.exists())
                    self.assertEqual(len(self.hub.writes), 1)
                    self.assertEqual(
                        self.hub.rules["alarm-rule"], self.hub.original["alarm-rule"]
                    )
                    self.assertEqual(self.hub.receivers, {OTHER, RECEIVER})
                    return
                await trial.run_trial(*args)
            self.assertFalse(journal.exists())
            self.assertEqual(len(list(Path(folder).glob("s200b-trial-*.json"))), 1)
        self.assertEqual(self.hub.rules, self.hub.original)
        self.assertEqual(self.hub.receivers, {OTHER})
        self.assertEqual(self.hub.max_temporary, 1)
        self.assertEqual(len(self.hub.writes), 9)


remove = importlib.import_module("s200b_remove")


class PermanentRemovalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.hub = FakeHub()
        self.client = self.hub.client
        self.info = {
            "device_id": "C" * 40,
            "model": "H100",
            "fw_ver": "1.7.10 Build 260725 Rel.042335",
        }
        self.child = {
            "device_id": BUTTON,
            "parent_device_id": "C" * 40,
            "model": "S200B",
            "fw_ver": "1.13.0 Build 250226 Rel.134253",
        }
        self.page = SimpleNamespace(
            start_index=0, sum=1, child_device_list=[self.child]
        )
        self.client.execute_raw_request = AsyncMock(
            return_value=SimpleNamespace(get_or_raise=lambda: self.info)
        )
        self.client.get_child_device_list = AsyncMock(
            return_value=SimpleNamespace(get_or_raise=lambda: self.page)
        )
        self.plan = [
            {"gesture": g, "device_id": BUTTON, "id": f"H123456{i}"}
            for i, g in enumerate(("single_click", "positive", "negative"))
        ]
        self.state = {
            "receiver_id": RECEIVER,
            "rules": self.plan,
            "s200b_managed": True,
            "s200b_provisioning": False,
            "s200b_hub_id": "C" * 40,
            "s200b_original_rules": deepcopy(self.hub.original),
        }
        for rule, fixture in zip(self.plan, FIXTURES):
            self.hub.rules[rule["id"]] = dict(deepcopy(fixture), id=rule["id"])
        self.first = self.hub.rules[self.plan[0]["id"]]

    async def uninstall(self, answer="ELIMINAR"):
        with patch("builtins.input", return_value=answer):
            await remove.inspect_rules(self.client, self.state, True)

    def test_store_wrapper_and_duplicate_keys(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "tapo.local_push.example"
            store = {"key": path.name, "version": 1, "data": self.state}
            path.write_text(json.dumps(store))
            self.assertEqual(remove.load_store(path), self.state)
            for raw in (
                json.dumps(self.state),
                json.dumps(dict(store, key="other")),
                json.dumps(dict(store, version=True)),
                '{"version": 1,' + json.dumps(store)[1:],
            ):
                path.write_text(raw)
                with self.assertRaises((ValueError, KeyError)):
                    remove.load_store(path)

    async def test_default_and_wrong_confirmation_never_write(self):
        with patch("builtins.input", side_effect=AssertionError):
            await remove.inspect_rules(self.client, self.state)
        for answer in ("", "eliminar", "ELIMINAR ", "yes"):
            await self.uninstall(answer)
        self.assertFalse(self.hub.writes)

    async def test_delete_verified_ids_once_then_noop(self):
        self.first["action_setting_list"][0]["trigger_time"] = 1797427425
        await self.uninstall()
        with patch("builtins.input", side_effect=AssertionError):
            await remove.inspect_rules(self.client, self.state, True)
        self.assertEqual(
            self.hub.writes,
            [("delete_rule", {"delete_list": [{"id": r["id"]}]}, 0) for r in self.plan],
        )
        self.assertEqual(self.hub.rules, self.hub.original)

    async def test_every_interrupted_provisioning_boundary(self):
        full = deepcopy(self.hub.rules)
        self.state["s200b_provisioning"] = True
        for writes in range(7):
            with self.subTest(writes=writes):
                self.hub.operations.clear()
                self.hub.rules = deepcopy(self.hub.original)
                for i, rule in enumerate(self.plan):
                    if writes > 2 * i:
                        key = rule["id"]
                        enabled = writes > 2 * i + 1
                        self.hub.rules[key] = dict(
                            full[key], version=2 if enabled else 1, enabled=enabled
                        )
                await self.uninstall()
                self.assertEqual(len(self.hub.writes), (writes + 1) // 2)
                self.assertEqual(self.hub.rules, self.hub.original)

    async def test_invalid_identity_store_or_snapshot_never_writes(self):
        last = self.hub.rules[self.plan[-1]["id"]]
        for target, change in [
            (self.info, {"device_id": OTHER}),
            (self.info, {"fw_ver": "unknown"}),
            (self.info, {"model": "H200"}),
            (self.child, {"parent_device_id": OTHER}),
            (self.child, {"device_id": OTHER}),
            (self.child, {"model": "S200D"}),
            (self.child, {"fw_ver": "unknown"}),
            (self.state, {"receiver_id": BUTTON}),
            (self.state, {"receiver_id": OTHER}),
            (self.state, {"s200b_managed": 1}),
            (self.state, {"s200b_provisioning": 0}),
            (self.state, {"s200b_original_rules": {}}),
            (self.state, {"rules": self.plan[:2]}),
            (self.plan[1], {"device_id": OTHER}),
            (self.plan[1], {"id": "H0034560"}),
            (self.plan[1], {"gesture": "negative"}),
            (self.hub.rules, {"foreign": {"id": "foreign"}}),
            (self.hub.rules["alarm-rule"], {"enabled": True}),
            (self.hub.rules["alarm-rule"], {"enabled": 0}),
            (last, {"version": 3}),
            (last, {"version": 1, "enabled": False}),
            (last, {"enabled": 1}),
            (last, {"extra": False}),
            (last, {"condition": False}),
            (last["action_setting_list"][0], {"device_id": OTHER}),
            (last["action_setting_list"][0], {"trigger_time": True}),
            (last["action_setting_list"][0]["service"], {"params": {"unexpected": 1}}),
            (last["trigger_team_list"][0]["event_list"][0], {"param_list": []}),
            (last["trigger_team_list"][0]["event_list"][0], {"device_id": OTHER}),
        ]:
            with (
                self.subTest(change=change),
                patch.dict(target, change),
                self.assertRaises((ValueError, RuntimeError)),
            ):
                await self.uninstall()
        self.hub.incomplete = True
        with self.assertRaises(ValueError):
            await self.uninstall()
        self.assertFalse(self.hub.writes)

    async def test_paired_receiver_and_incomplete_children_block_removal(self):
        self.page.child_device_list.append({"device_id": RECEIVER})
        for self.page.sum in (1, 2):
            with self.assertRaises(RuntimeError):
                await self.uninstall()
        self.assertFalse(self.hub.writes)

    async def test_pre_write_drift_cancels(self):
        def confirm(prompt):
            self.hub.rules["alarm-rule"]["version"] += 1
            return "ELIMINAR"

        with (
            patch("builtins.input", side_effect=confirm),
            self.assertRaises(RuntimeError),
        ):
            await remove.inspect_rules(self.client, self.state, True)
        self.assertFalse(self.hub.writes)

    async def test_timeout_never_retries_manual_rerun_checks_remaining(self):
        for fault in ("before", "after"):
            self.hub.fail_next_write = fault
            count = len(self.hub.writes)
            with self.assertRaises(TimeoutError):
                await self.uninstall()
            self.assertEqual(len(self.hub.writes), count + 1)
        await self.uninstall()
        self.assertEqual(len(self.hub.writes), 4)
        self.assertEqual(self.hub.rules, self.hub.original)

    async def test_uncertain_reply_and_post_write_drift_stop_immediately(self):
        original = deepcopy(self.hub.rules)

        async def send(request, retry):
            result = await self.hub.send(request, retry)
            if request.params["method"] == "delete_rule":
                if fault == "reply":
                    return SimpleNamespace(
                        get_or_raise=lambda: SimpleNamespace(result=None)
                    )
                if fault == "receiver":
                    self.hub.receivers.add(RECEIVER)
                elif fault == "read":
                    self.hub.incomplete = True
                elif fault == "ignored":
                    self.hub.rules = deepcopy(original)
                else:
                    self.hub.rules["alarm-rule"]["version"] += 1
            return result

        self.client.protocol.send_request.side_effect = send
        for fault in ("reply", "receiver", "read", "ignored", "alarm"):
            self.hub.rules = deepcopy(original)
            self.hub.operations.clear()
            self.hub.incomplete = False
            with (
                self.subTest(fault=fault),
                self.assertRaises((ValueError, RuntimeError)),
            ):
                await self.uninstall()
            self.assertEqual(len(self.hub.writes), 1)


if __name__ == "__main__":
    unittest.main()
