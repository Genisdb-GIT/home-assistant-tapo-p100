# S200B hardware validation gates

Status: simulated CI passed at 565a5bb1346ee26b1450b377a599ddf8353c87aa. Hardware not validated.

TP-Link documents local button single tap and both rotation directions: https://www.tp-link.com/us/support/faq/3807/?app=kasa . This does not establish the S200B native payload or virtual receiver compatibility.

## Before enabling any push rule

1. Back up HA configuration. Record existing Tapo automations and alarm behavior. Do not reset or update the hub.
2. Use a separate diagnostic session to read device model, firmware and native rule metadata. No registration, update_rule, delete_rule, reboot, pairing or polling loop. Do not publish credentials, device IDs or raw household rules.
3. Compare a manually created harmless local action, if a spare compatible actuator exists, with the expected singleClick and rotation/rotate_deg schema. Do not use the alarm or door sensors as test actuators. If no spare actuator exists, stop before rule writes and use an isolated test hub or explicitly approved controlled test.
4. Verify the complete native rule snapshot and ownership checks. Existing rules must remain unchanged.
5. Verify LAN-only listener, peer filtering, authentication and port availability; never forward ports from WAN.
6. Only after explicit approval, enable one selected S200B, verify gestures without vacuum actions, then disable and confirm owned rules removed and unrelated rules unchanged.
7. Test restart, network loss and duplicate suppression before connecting vacuum actions.

The existing push manager has ownership checks and refuses incomplete native rule snapshots. This is not a guarantee of transactional rollback on hardware failure. A failed cleanup requires investigation before retrying.

Do not install this branch on a production security hub until preflight and dependency review are complete.
