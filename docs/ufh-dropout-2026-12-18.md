# Drayton #287110 — UFH controller stops transmitting before the hub flags a fault

18 December 2026, GMT. HubR WiserHeat0690DD, UFHFull WF762F1A0902 firmware 0.32.2, Downstairs. Passive Nordic channel 25 capture and Wiser API readings on the same Pi. API times are first observations, with approximately one minute between overnight polls.

| Time | Evidence |
| --- | --- |
| 03:13:47.523 | Last captured short-address MAC data frame sent by the controller (0xc570) before a 45 minute 15 second gap. |
| 03:19:02 | Hub first reports bindings Unchecked for devices 6, 2 and 3. |
| 03:23:02 | Bindings return to SetCorrectly while the controller is still silent apart from apparent ACKs. |
| 03:24:02 | All three devices show NoSignal. Downstairs temperature is invalid and interlock status is missing. |
| 03:59:02.321 | Controller resumes with broadcasts from the same address. Direct traffic to the hub follows within four seconds. |
| 04:00:02 | Hub shows the controller online and temperature valid again. Demand is zero, so this does not test heating. |
| 07:30:04 | Downstairs at 19.6°C, setpoint 21°C, relay 1 demand 100%. During 07:30 the sniffer saw 37 of 37 hub-to-controller ACK requests followed by matching ACKs and 139 controller-to-hub MAC frames, including forwarded traffic. |
| 07:33:04 | UFH_STUCK_DETECTED after three minutes without interlock. |
| 08:51:44 | Live GET still shows 100% demand, interlock false, signal Good, 19.8°C against 21°C. |

## What changed in the diagnosis

All 45 full minutes from 03:14 through 03:58 have other traffic and zero short-address frames sourced by the controller. These are the only such minutes from 21:55 yesterday through 08:49 today. Between the precise last and first frames, 2,451 of 2,480 ACK requests to 0xc570 had a matching ACK, including 9/9 from the hub, 1,244/1,263 from 0x2c07 and 1,198/1,208 from 0x71ba. Matching requires the very next frame to be a MAC ACK with the same sequence number within 5 ms. ACKs lack source addresses, so attribution is inferred.

The observed binding status changes lag the transmission failure by over five minutes. Earlier reports inferred the reverse sequence from the API alone. A radio still automatically acknowledging packets while controller processing or forwarding is stalled fits better than complete power loss. The first returning secured Zigbee frame counter moves from 0x031cd70a to 0x031ce000, a block boundary consistent with a restart. Neither that jump nor the broadcasts prove a reboot or a formal rejoin. Encrypted payloads prevent identifying a specific heat command or confirming its execution.

Please check whether the controller has a watchdog or recovery timeout around 45 minutes, whether MAC auto-ACK continues during a stack stall, and which relay or interlock state is restored on recovery. Compare with a recovery followed by a successful heat call.

## Checks against alternative explanations

* **RF fading.** Median controller RSSI at the sniffer weakened from −75 dBm at 03:10 to −83 dBm at 03:13. There were 18 earlier minutes at or below −80 dBm with continued transmissions. The hub still reported −60 and −64 dBm in the two directions at 03:14. The sniffer measures a different path. This leaves interference possible but weak reception alone does not explain the prolonged failure.
* **Loss of routing.** In the gap, 575 child data requests received an apparent ACK with the frame-pending bit set, yet the sniffer saw no corresponding short-address data from the controller. The last outgoing frame before the gap has the network source of device 3. That identifies traffic being handled at the boundary, without establishing that the valve triggered it.
* **Hub restart.** There was no logged hub uptime regression during the gap and no increase in the hub's NoSignalReset count. The latest preceding hub reboot was a software reset on 17 December at 07:07. The controller security counter advanced 2,294 between the last pre-gap and first post-gap frames. Across consecutive minutes containing controller transmissions in this capture, all other positive changes from last to first were seven or fewer. Check how the firmware reserves frame counters across resets.
* **Loss of connectivity at heat demand.** Of 152 controller transmissions in the 07:30 minute, 96 had the controller's own network source and 56 had another source. The controller was doing more than relaying child traffic. This separates the later interlock symptom from the earlier transmission gap.
* **Earlier incidents.** In all 13 logged controller NoSignal transitions from 5 December through this morning, the most recent change in a non-null controller link measurement was at least ten minutes earlier. Bindings went Unchecked four to five minutes before NoSignal. The API stores changes only, so a stable measurement looks like a stale one. Only the latest event has packet evidence. Earlier API timings cannot establish that a binding operation caused the outage.

[Minute-level observations](../data/ufh-radio-2026-12-18.csv) cover the overnight failure and first heat call. Counts include retransmissions. Signal columns give medians at the sniffer. The ACK columns use timing and sequence matching. Times are receiver estimates and can differ from the Pi clock by about one second.
