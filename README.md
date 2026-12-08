# Wiser underfloor heating controller: logged faults, 5-8 December 2026

Data and test record for Drayton support ticket **#287110**.

| | |
|---|---|
| Hub | Wiser HubR `WiserHeat0690DD`, firmware 3.18.3 |
| UFH controller | UFHFull, serial `7CC6B6FFFE1A7B04`, firmware 0.32.2, Zigbee node 50544, device id 6 |
| Setup | One UFH zone ("Downstairs", relay 1) switching a circulation pump. Boiler contact = Hub Channel 1. One room thermostat (device 2), three iTRVs (devices 3-5) on radiators. Hub and controller share one fused spur. |
| Logging | A small computer on site reads the hub's local API (`domain/`, `network/`, `schedules/`, `opentherm/`, `status/`) every 60 s, every 10 s around schedule changes. 5 Dec 14:25 to 8 Dec 11:21. |

All times are GMT (= UTC). Temperatures are in tenths of a degree C, as the hub reports them.

## Summary

**The fault: the controller gets stuck with `InterlockActive` not true.** "Stuck" here means exactly this:
the hub is sending the zone 100 % demand and the controller's Zone 1 LED is on, but
`UnderFloorHeating[6].InterlockActive` is false or missing, the controller's Pump and Boiler LEDs are off,
and the hub's channel demand stays at 0, so the boiler is never called for underfloor heating. In normal
operation `InterlockActive` goes true in the same sample as the demand. In the logged period the stuck
state began after short power interruptions and was cleared by a longer power-off.

**A second observation, which may be normal behaviour:** the controller goes offline for 45 minutes or
more shortly after the hub re-checks its bindings, and recovers by itself. It is recorded here because it
interrupts heating while it lasts; it may be unrelated to the stuck state.

The radio link was good throughout (-55 to -65 dBm both ways, "Good"/"VeryGood").

## Normal operation, for reference

Five UFH heat calls (6 Dec 07:30, 20:35; 7 Dec 07:30, 13:05, 17:25). Each time, in the same sample:

- `UnderFloorHeating[6].Relays[1].DemandPercentage` 0 -> 100
- `UnderFloorHeating[6].InterlockActive` false -> true
- `HeatingChannel[1].PercentageDemand` -> 100, `DemandIsAsynchronous` true, relay On at the next cycle

The room then warms about 1 C per hour. Controller LEDs: Power, Setup, Zone 1, Pump, Boiler (5 lit).

## Observation: controller offline after the hub's binding check (possibly normal, self-recovering)

| Hub marks bindings `Unchecked` -> `SetCorrectly` | Devices | Then |
|---|---|---|
| 6 Dec 00:15 -> 00:17 | 2, 3, 6 | 00:20: thermostat temperature -32768, `InterlockActive` absent, zone falls back to 33 % demand, link data for device 6 absent. Back 01:05. |
| 7 Dec 00:16 -> 00:20 | all | No dropout. |
| 7 Dec 02:25 -> 02:28 | 3, 4, 6 | 02:29: same dropout. Back 03:14. |
| 7 Dec 11:11 -> 11:14 | 2, 3, 4, 6 | 11:16: same dropout, **during a heat call**: channel demand 100 -> 0, boiler off. `InterlockActive` back 12:01. |
| 7 Dec 12:07 -> 12:10 | 2, 3, 4, 6 | 12:13: `InterlockActive` absent again. Spur power-cycled by the household at 12:47. |

The thermostat (device 2) and iTRV 3 use the controller as their Zigbee parent, so they drop with it.

## The fault: stuck (`InterlockActive` not true) after a short power interruption

| Spur switched off | Off for | Hub `lastResetReason` | Underfloor heating afterwards |
|---|---|---|---|
| 7 Dec 12:47 | 3-4 min | `GENERAL_RST` | Normal. `InterlockActive` true 48 s after hub boot. |
| 7 Dec 22:19 | under 90 s | `SOFT_RST` | **Stuck for 13 hours.** |
| 8 Dec 10:59 | 30 s | `GENERAL_RST` | **Still stuck.** |
| 8 Dec 11:08 | 2 min | `GENERAL_RST` | Normal. `InterlockActive` true 15 s after hub boot. |

Before the 22:19 switch-off the heating was working (heat call 17:25-19:42 normal).

### The stuck state, 7 Dec 22:19 to 8 Dec 11:08

- From the first sample after 22:19, `UnderFloorHeating[6]` has no `InterlockActive` and no
  `MeasuredTemperature` field. They did not return.
- **8 Dec 07:30:04, scheduled heat call:** room demand 100, `Relays[1].DemandPercentage` 100.
  `InterlockActive` absent, `HeatingChannel[1].PercentageDemand` 0, relay Off. Room cooled 19.6 -> 19.3 C
  over 3.5 hours.
- Controller LEDs: Power, Setup, Zone 1 solid green; **Pump and Boiler off** (3 lit). HubR heat LED off.
- `BindingsStatus` and `ReportConfigStatus` showed `SetCorrectly` for every device throughout.

### Tests in the stuck state, 8 December

| Time | Action (through the hub's local API) | Result |
|---|---|---|
| 10:34:38 / 10:37:45 | Zone demand 0, then 100 | `InterlockActive` stayed absent; channel 0; relay Off. |
| 10:50:50 - 10:51:44 | `Identify` on device 6 | Controller LEDs flashed (9 green, 1 blue). |
| 10:52:00 | Zone demand 0 | Zone 1 LED went off (2 lit). |
| 10:53:55 | Zone demand 100 | Zone 1 LED came back on (3 lit). Pump and Boiler LEDs stayed off. |
| 10:56:50 | Radiator room set to 23 C | Channel demand 100 within 2 s; boiler relay On at 10:57:28; boiler fired. Controller still 3 LEDs. |
| 10:59 | Spur off 30 s | Hub rebooted at about 11:00. `InterlockActive` present but false; controller rejoined 11:01:11; still 3 LEDs after 7 minutes. `MeasuredTemperature` still absent. |
| 11:04:09 / 11:04:31 | Zone demand 0, then 100 | Zone 1 LED off, then on. Pump and Boiler LEDs stayed off. |
| 11:08 | Spur off 2 min | Hub rebooted at about 11:10. At 11:10:22 `InterlockActive` true, channel 100, relay On. 5 LEDs. `MeasuredTemperature` present at 11:11:12. |
| 11:10:45 | `Identify` on device 6 (healthy state) | LEDs flash; `PendingZigbeeMessageMask` 1 while active, same as in the stuck state. |

So in the stuck state the controller receives and executes the hub's commands, and the hub, its relay
and the boiler respond normally to radiator demand. What does not happen is the controller's own
pump/boiler switching and its interlock report.

## Other observations

- Hub API requests failed on 83 of 8,855 polls and the hub missed 393 of 8,826 pings
  (`data/hub-polls-failed.csv`).
- The hub's free-heap low-water mark (`status/ lowestFreeHeap`) falls to about 25 kB at boot + 4 h on
  every boot.
- From 7 Dec 22:56 to 8 Dec 09:28 the hub's link data for devices 2 and 6 (`ReceptionOfController`,
  `ReceptionOfDevice`) did not change at all, while thermostat temperature reports kept arriving.
  Before that the longest gap for device 6 was 46 minutes.

## Earlier failures (before logging)

Four failures were seen in November and on 1 December with the same LED pattern (Zone 1 on,
Pump and Boiler off, hub heat LED off, app showing a call for heat). Each was cleared by a power cycle
or by removing and re-pairing the controller.

## Files

| Path | Contents |
|---|---|
| `data/wiser-hub-log.sqlite` | Every field of every room, device, channel, UFH controller, schedule and status section, stored whenever it changed (`value_change`, view `reading`), every poll of the hub (`poll`) and logger events (`event`). |
| `data/ufh-key-series.csv` | The same data for the fields used above, as CSV. |
| `data/events.csv` | Logger events: hub reboots with reset reason, unreachable periods, stall detection. |
| `data/hub-polls-failed.csv` | Each failed API request or ping to the hub. |
| `captures/*.json` | Complete `domain/` documents from the hub at six moments: healthy, before and after the 22:19 power cut, during the failed heat call, stuck before the power cycles, recovered. |
| `test-logs/` | 5-second samples across both power cycles, the zone toggle test and the radiator test. Columns: time, hub uptime, room temperature and demand, UFH relay demand, `InterlockActive`, `MeasuredTemperature`, channel demand and relay, controller signal, bindings, pending mask. |
| `logger/` | The logging program. |

```sql
-- everything the UFH controller reported, in order
SELECT datetime(ts,'unixepoch'), metric, value FROM reading
WHERE kind = 'UnderFloorHeating' ORDER BY ts;
-- hub reboots
SELECT datetime(ts,'unixepoch'), detail FROM event WHERE kind = 'HUB_REBOOT_DETECTED';
```

Removed from this copy: the home network's addresses and Wi-Fi details, the hub's location, and the
API secret. Nothing else was changed.
