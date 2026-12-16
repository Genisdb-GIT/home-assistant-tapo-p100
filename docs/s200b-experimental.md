# Experimental H100 / S200B local push

This branch is **development-only**. Do **not** install it on a production Home Assistant instance or enable its rules on a home-security hub before the safety and hardware checks below.

## Provenance

Based on the `codex/h100-local-push` branch, GitHub PR [petretiandrea/home-assistant-tapo-p100#1012](https://github.com/petretiandrea/home-assistant-tapo-p100/pull/1012), starting at commit `ae63cf4d981d6b61852dd254c85fec1887641f7f`. The upstream push receiver was validated on **H100 1.7.10 Build260725 Rel042335 with S200D**, not S200B. A bounded hardware trial on H100 `1.7.10 Build 260725 Rel.042335` / S200B `1.13.0 Build 250226 Rel.134253` confirmed single click, left and right push events, and exact restoration of the two pre-existing native rules. This verifies the temporary trial only, not the permanent integration.

## Opt-in and fail-closed behavior

- An H100/S200B never begins fast event-log polling in this branch, even when the experimental feature is disabled. Its button/dial event entities remain disabled/unavailable until explicitly selected for push. Ordinary device-information refreshes still occur.
- S200B push is **off by default**. When setting up the H100, only S200D devices can be selected. To enable S200B, save `local_push_s200b_experimental=true`, reopen **Configure**, and **separately** select the exact S200B. Merely enabling the experimental switch cannot create S200B push rules.
- When no S200D is present and no S200B is explicitly selected, no push manager starts and **no local hub rules are changed**.
- Existing S200D defaults in the parent experimental PR are unchanged; if S200D devices are paired, deselect them before installing if you do not want them managed.
- S200B rotation keeps `direction` and `signed_amount`; optional legacy `degrees` is always `null` for S200B because the S200D lookup was not verified on S200B.
- This implementation is *not* zero-contact: its push mode periodically checks receiver registration and rules, but **does not poll the event log continuously**.

## Permanent S200B lifecycle (not yet approved for production)

- Only one explicitly selected S200B, on the exact tested firmware pair, is supported by this conservative path. Only the three physically verified gestures are provisioned; double click is not provisioned.
- Initial provisioning requires disarmed pre-existing native rules and a complete snapshot. Each rule is created disabled and read back, then enabled and read back; all other rules must match before and after each write. An interruption marker is persisted before writing; no automatic continuation or deletion is allowed after uncertain provisioning.
- If the initial rule check fails (for example, because alarm rules are enabled), this receiver stops trying to provision. Disarming later does not resume the same background task. Review the cause before reloading the entry or restarting HA, which can run a fresh check. If a plan was saved, use the manual diagnosis below. Never clear a pending marker to retry.
- Existing S200B rules are verified, not rewritten, when Home Assistant reconnects or restarts. A missing or changed rule causes unavailability and requires manual review rather than automatic repair.
- Shutdown/deselection leaves permanent rules in place. A normal stop withdraws the receiver. An interrupted installation retains the ownership plan and blocks further writes.
- On this security hub an empty original snapshot is a blocker. The manager re-reads the saved plan before writing and verifies the live hub, paired button, receiver registration and rules around each write. An unexpected response stops the sequence.

## Manual diagnosis and removal of permanent S200B rules

This procedure is for a future, authorized maintenance window. It does not apply to the temporary trial journal. No Home Assistant installation is needed on the computer running the tool.

1. Back up HA and the hub rules. **Stop Home Assistant completely and disarm the alarm.** Verify both manually. Keep them that way through the final check. Do not edit Tapo, press the button, interrupt power or run a second tool. The hub offers no atomic compare-and-delete.
2. Copy the correct H100 entry's `.storage/tapo.local_push.<entry_id>` from the HA configuration directory to a private folder outside the repository. Keep its exact filename. Never edit it, share it, commit it or delete the original. It is the trusted ownership record. If missing, damaged or uncertain, stop.
3. From the repository root on the same LAN, with uv installed, replace the example path below with the path to the copy. Enter the H100 private IPv4 address (port 80) and Tapo credentials at the prompts. The default command reads only.

```sh
uv run --no-project --python 3.14.2 --with plugp100==6.0.2 --with aiohttp --with cryptography python tools/s200b_remove.py "/private/tapo.local_push.ENTRY_ID"
```

4. Review the verified rule IDs and absent count. Require `original_rules_exact_match: true`. Any changed foreign field, including alarm version or timestamp, blocks deletion even after disarming. Never change the backup to make it match. A complete saved plan is required even if provisioning was interrupted. Only the exact native shapes (disabled v1 during provisioning or enabled v2, with a valid execution timestamp) are supported.
5. For intentional removal only, repeat the same command with `--remove` appended and type exactly `ELIMINAR` when prompted. Missing rules are skipped. Each request targets one verified ID with retries disabled. The tool checks the live devices, receiver list and entire rule set before and after each deletion. It never writes original rules, sends discovery packets, unregisters receivers or modifies HA storage.
6. On any error, **stop**. A timed-out deletion may have succeeded. Keep the copy, review the alarm and repeat only the read-only diagnosis. Resolve discrepancies independently before considering another explicit removal. There is no automatic rollback.
7. Repeat diagnosis with the same copy. Expect `verified_rules: []`, `absent: 3` and an exact original match. The interruption flag describes the saved file and will not change. Check the original alarm rules in Tapo. If the receiver still appears registered, review separately before declaring cleanup complete. Keep the ownership file in place, disable the experimental selection before resuming normal operation and verify alarm operation. A stale plan blocks automatic recreation and reuse by S200D. Do not reset the store to bypass that guard.

The CLI cannot prove that HA is stopped or that the security system is disarmed. A disabled local rule is not proof of alarm status. The protocol is undocumented. The empty success result, firmware-specific fields and removal behavior still need controlled hardware validation. Run `npm test` for offline trial and removal simulations plus Ruff. HA lifecycle tests run separately in CI.

## Real hardware safety gates

1. Back up Home Assistant configuration and record/export existing Tapo Local Smart Actions, especially the door alarm/security automations. Check no rule IDs clash or mutate unrelated rules.
2. Verify H100/S200B reports its native trigger event names and payload shape, without modifying existing rules. The S200D mapping `singleClick`, `doubleClick`, and `rotation` is **not** guaranteed for S200B.
3. Dry-run proposed rule input and ownership validation against the actual H100 firmware. Do not write rules until the S200B payload has been confirmed.
4. Check the NAS TCP 18080 and UDP 20002 listener addresses and local firewall. Receiver announces to H100 UDP 21112. Never open WAN port forwards. The Home Assistant container must remain on host networking.
5. Test one S200B only: isolated click, clockwise and counterclockwise turns, bursts, restarts, disconnection, recovery, duplicate suppression and no effect on existing door/alarm devices.
6. Require a second review and automated CI success before merging or enabling this code on the NAS.

## Status

- The temporary trial confirmed all three push gestures and cleanup; permanent provisioning, recovery and restart behavior still require separate validation.
- Upstream local push uses an undocumented, firmware-specific protocol. Its registration can modify H100 local rules for explicitly selected knobs; follow the safety gates above.
- No Dreame or vacuum automation is included. Only after validated input events will it be safe to map click/left/right to manual washboard cleaning/vacuum/vacuum-plus-mop.
