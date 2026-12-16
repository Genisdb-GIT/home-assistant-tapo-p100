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
- Existing S200B rules are verified, not rewritten, when Home Assistant reconnects or restarts. A missing or changed rule causes unavailability and requires manual review rather than automatic repair.
- Shutdown/deselection does not delete persistent S200B rules. The virtual receiver is withdrawn on a normal stop. Removal must use a separate, independently reviewed and tested cleanup procedure, with the original rules protected. Do not remove the Home Assistant ownership store.
- A manual removal/recovery procedure, full CI, backup, restart and alarm coexistence checks are still required before installation on the security hub.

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
