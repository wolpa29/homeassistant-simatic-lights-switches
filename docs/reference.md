# PLC Control for S7 · Technical reference

[English quick start](../README.md) · [Deutsche Kurzanleitung](../README.de.md) · [Light simulator](light-simulator.html#en) · [Blind simulator](simulator.html#en)

This custom integration connects Home Assistant to compatible Siemens SIMATIC S7
PLCs through [python-snap7](https://github.com/gijzelaerr/python-snap7). It reads
feedback from data blocks (DB) and outputs (PA).
Configure lights, switches, push buttons and optional blinds in the UI.
The integration uses the PLC's existing bit assignments. It contains no PLC program.

This independent community project is unaffiliated with Siemens AG. SIMATIC
is a registered trademark of Siemens AG, used here to identify compatible PLCs.

## Installation

**Version 0.1.1** requires Home Assistant Core 2025.11.0 or newer. Home Assistant installs
`python-snap7==3.9.1` from the manifest. No library path is required.

Before updating, wait until all blinds are stationary. Make a restorable Home
Assistant backup and keep a copy of the running component. Review the notes for
[0.1.0](#upgrading-from-010) or [0.0.3](#upgrading-from-003), especially if you used a READ-ONLY build.

<!-- ha-marketplace:exclude-start -->
[![Open in Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=wolpa29&repository=homeassistant-plc-control-for-s7&category=integration)
[![Open in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=wolpa29&repository=homeassistant-plc-control-for-s7&category=integration)
<!-- ha-marketplace:exclude-end -->

- **Marketplace** · If available, select **Install** in Marketplace
  or paste [the repository URL](https://github.com/wolpa29/homeassistant-plc-control-for-s7)
  into **Settings → Marketplace → Add from link**. Choose **Integration** if asked.
- **HACS** · Add `https://github.com/wolpa29/homeassistant-plc-control-for-s7`
  as a [custom repository](https://www.hacs.xyz/docs/faq/custom_repositories/)
  of type **Integration**. Download or update **PLC Control for S7**.
- **Manual** · Extract the source archive from the
  [GitHub release](https://github.com/wolpa29/homeassistant-plc-control-for-s7/releases/tag/v0.1.1).
  Replace the entire `custom_components/simatic` directory under the Home Assistant
  configuration directory. Verify that `manifest.json` is directly inside
  `custom_components/simatic`.

**Restart Home Assistant** after installation or update. For a new PLC, start
with **Read only**. This blocks PLC commands from this integration, including
Stop. Other clients and scripts with direct PLC access are unaffected.

## Connect and add channels

1. Under **Settings → Devices & services**, add **PLC Control for S7**. Enter the
   hostname or IPv4 address, rack and slot. The defaults are 0 and 2. New
   connections default to **Read only**. Existing connections keep their
   write method. A connection test cannot verify the address map.
2. Select **Add light** or **Add switch**. Name the channel, select its control
   mode and choose DB, PA or no separate feedback. Target control needs feedback.
   For a single stateless press use **Add button** instead.
3. Enter the existing control DB number, byte and bit. New addresses start blank.
   For pulses, set a duration between 10 and 2,000 ms. Timing depends on PLC
   scans, scheduling and communication latency. Command bits are active high.
   For separate light buttons, enter the On address first and Off next.
4. If you selected feedback, enter its address. For a DB, use the number,
   byte and bit. PA needs only the byte and bit. The last page saves the
   channel. Closing the dialog earlier discards the draft.

Use the gear on an existing channel to edit it in place. Verify the feedback
and command mapping before enabling writes.

| Existing PLC behavior | Home Assistant setting | What a command does |
| --- | --- | --- |
| One pulse toggles a load with independent feedback | Light → One toggle button, or switch → Target state with feedback | Check feedback before pulsing and wait for confirmation. |
| The PLC has separate momentary On and Off inputs | Light → Separate On and Off buttons | Read the status, pulse the selected input only if needed and wait for confirmation. |
| A pulse acts like pressing a physical key | Button | Press once, without an assumed on/off state. |
| Existing automations send both on and off as key presses | Light or switch, pulse | Both actions send a pulse. Without feedback the state stays unknown. |
| A maintained DB bit requests on or off | Light or switch, held bit | Set or clear that bit. With no separate feedback, the displayed state is the command bit. |

**Keep raw pulse channels out of all-off groups, scenes and voice commands.**
An off action on these channels can start a load or motor. Use a button for
new stateless controls. Do not select held-bit mode for an impulse input.

### Light feedback

The two checked pulse modes require a DB or PA state bit distinct from the
commands. The two command bits may share a byte or be in different DBs. Both
use a single configured pulse duration. If either is already high when a pulse
is needed, the integration refuses to write. A lamp with two inputs still has
one device, one light entity and one feedback bit. Reconfiguration preserves
its identity. Existing lights keep their previous mode unless explicitly edited.

Open **Advanced feedback settings** on the status page to interpret a low
bit as On. This applies only to the selected light's feedback, including
fresh reads before commands, wall changes and late confirmations. It leaves
other bits and lights unchanged. For checked pulses and maintained inputs
with separate feedback, the confirmation timeout is 0.1–30 s per light
(default 2.5 s). It starts after the command completes. The integration checks
again at roughly 100 ms intervals. Queuing and PLC response time can add latency.
A raw pulse has no target to confirm.

Use Home Assistant [areas and floors](https://www.home-assistant.io/docs/organizing/floors/)
for multi-room actions. For example, choose **Light: Turn off** with the
desired floor as the target after checking its membership. A floor action
can include lights from other integrations. For a smaller set, pick the
specific entities or use a dedicated label. Keep legacy raw commands disabled
and outside the targets. Confirm results per light. Each light has its own
transaction and individual commands can fail.

### Optional blinds

Select **Add blind** to create a single Home Assistant cover with open, close
and stop. There are two ways to set it up.

- **Direct addresses** store both control and feedback addresses in the
  cover. Enter a DB bit, PA bit and pulse duration for each direction.
  No separate switch entities are created.
- **Existing switches** link two unused momentary switches and preserve their
  IDs. Pick up first and down second. The original switches stay usable outside
  the cover command sequence. Pressing a linked switch cancels a timed target.

Use the cover only when a second pulse in the active direction stops travel.
Each direction needs its own control bit and motion bit. Both motion bits must
be in the same PA byte. Check the addresses for the actual motor. The pair is
read together. A reversal through the cover stops first and waits one second
after confirmed idle. The remaining pause also applies after a separate stop
command or an observed wall stop. Stop cancels a pending restart. Missing or
contradictory motion feedback makes the cover unavailable. This pause only
applies to cover commands and relies on observed motion during this session.

A floor command can mirror the motion of one room. Multiple direction switches
sharing a motion signal are excluded from blind setup. For an independently
verified group command, edit that switch, choose pulse and PA feedback and
mark it as a **group command**. It remains a raw switch and is never offered
for a blind. The individual direction can then be used if unambiguous. No role
is derived from names or addresses. Keep just one cover per physical motor,
including any existing templates and scripts.

### Position source

Each blind offers three choices. Leave position off for open, close and stop
only, estimate from travel times, or select a numeric Home Assistant entity.
Changing modes clears the old position settings. Enable target travel separately
for the new source. Existing time estimates keep their settings on upgrade.

#### Estimate from travel times

Enable estimation on the blind, enter its fully open height in centimetres
and the upward and downward travel times in seconds, excluding all start delays.
For constant speed, divide height by speed in matching units. Delays start at
the first observed direction feedback. Model only time during which that
feedback is active but the opening is unchanged.

| Delay | Applies to |
| --- | --- |
| Every start | Each newly observed movement |
| Extra opening delay | Opening from fully closed only |
| Extra closing delay | Closing from fully open only |

Each field accepts 0 to 30 seconds. The applicable end delay is added to the
common delay once per start. Retargeting in the same direction does not restart
the delay. All three delays default to zero for new blinds. Earlier estimates retain their
reference when the wiring and effective timing have not changed.

- Home Assistant shows **100% open** and **0% closed**. The attributes
  `position_source` and `opening_height_cm` identify the estimated clear opening.
  Without a position source the resting position remains unknown.
- The initial position is unknown until a complete travel interval has been
  observed or a known resting position has been entered. In **Developer tools
  → Actions**, run `simatic.set_estimated_position` on this cover with a
  `position` between 0 and 100. This sets the estimate locally. The action
  checks both outputs for idle and cannot drive the motor.
- The timer runs while a direction bit in the PLC output image is active.
  Wall-button operation counts too. Short pulses can fall between polls.
  If the bit is active while the blind stays still, the estimated position
  will change anyway. The bit alone cannot confirm motion or an end stop.
- Loss of communication, conflicting outputs and long gaps during movement
  invalidate the estimate. A resting estimate can survive a reload with
  unchanged settings. If the displayed position disagrees with the blind,
  check the drive and direction mapping before setting a new reference.
  The integration never starts a calibration run.

#### External sensor or number helper

Choose a regularly updated `sensor.*` or `input_number.*` for this blind.
Enter its readings at the two ends of travel, in its own units. Home Assistant
maps these linearly to 0% closed and 100% open. For a sensor that measures
distance to the floor, for example, use the actual readings at each end.
For a helper that counts percent **closed**, enter 100 at closed and 0 at open.
Set the optional full height to calculate `opening_height_cm`, or leave it at 0.

The integration listens to that entity without polling the PLC for a height.
The cover reports `position_source: external` and `position_entity`. Unavailable,
restored, non-numeric, out-of-range or expired readings leave the position
unknown and block new targets. Manual control still requires valid direction
feedback. There is no fallback to time estimation. Reference adjustment is
for estimates only.

Set the maximum age above the normal reporting interval, even at rest
(default 10 seconds). A new report of the same value keeps it fresh. This
measures reporting to Home Assistant, which cannot verify how recently the
physical sensor actually sampled the blind. Use display only for a helper that
is manually edited, updates slowly or derives its value from this cover.

### Optional target positions

Turn on **Enable travel to a target position** only for a tested blind with
reliable paired motion feedback and stop-on-second-pulse behavior. Existing
blinds without this setting keep their existing controls. Read-only connections
do not advertise this action.

- Use the native [cover position action](https://www.home-assistant.io/integrations/cover/)
  or add the [cover position feature](https://www.home-assistant.io/dashboards/features/#cover-position)
  to a tile. A target requires a known starting position. If the blind is
  already moving manually from Home Assistant or the wall, a target is rejected
  in either direction and never queued. Stop it and wait for idle first.
- With travel times, one estimator supplies the display and a one-shot timer.
  A new leg shorter than one pulse or one confirmation interval is rejected.
- With an external source, the first reading reaching or crossing the target
  requests a stop. The comparison uses the unrounded opening. An invalid or
  expired reading, a reversal of more than 0.5 percentage points, no progress
  (default 3 seconds) or the maximum runtime (default 90 seconds) also requests
  a stop during an automatic trip. The timers start on confirmation of motion,
  even when the start pulse had to wait for other commands. Allow for motor
  startup and sensor reporting delay. These limits never stop a manual trip.
- All automatic stops check the expected direction again before writing.
  A missing or inconsistent PLC signal cancels the goal without a blind pulse.
  There is no automatic retry or correction pulse. Allow for sensor updates,
  communication and pulse latency in actual stopping distance.
- A replacement target in the same direction reuses the running movement.
  Reversal waits for confirmed idle and the reversal pause. Manual controls
  cancel the plan. A detected wall stop or direction change also cancels it.
  The temporary `target_position` attribute clears when the plan ends.
  `current_position` follows the selected source, including any overshoot.
- Ordinary settings changes wait for active targets to finish before reload.
  An explicit unload or restart discards targets. If the connection or Home
  Assistant fails, the drive may continue to its physical limit. A wall stop
  followed by a restart between samples can be missed. Independent travel
  limits and local controls are essential. Never rely on this timer for protection.

## Upgrading from 0.1.0

The display name, icon and GitHub address changed in 0.1.1. Update the existing
installation and restart Home Assistant. Your configuration entries, devices,
entity IDs and automations remain intact. The integration domain `simatic`, installation folder
`custom_components/simatic` and action `simatic.set_estimated_position` stay the same.

If HACS still shows the previous name or no update, open the existing repository
and select **⋮ → Update information**. If you used a local READ-ONLY build, review
the [write method warning](#upgrading-from-003) before installing.

## Upgrading from 0.0.3

Keep the existing connection and subentries. Valid UI configurations retain
the addresses and entity IDs. The update leaves dashboards and automations
unchanged. Add buttons and blinds explicitly. To keep existing direction
switches, choose **Pair existing switches** when adding a blind.

**Check the write method.** Existing connections keep their saved setting.
Older entries without a write method default to **Byte**, which writes the
whole control byte. Only new connections default to **Read only**. If you
used a locally built READ-ONLY package, installing the release removes its
forced write protection. A stored write method can become active on restart.
Keep affected automations paused until you have checked the configuration.

- Lights with complete DB feedback now check the target before pulsing.
  Lights without feedback retain raw pulses and report unknown. The default
  pulse remains 10 ms. Partial feedback addresses disable the affected light.
  Verify the missing field before editing it. Check whether a group command works in both directions.
  A signal indicating that any light is on cannot establish this.
  Use a button for a one-way action.
- Switches keep the 100 ms pulse on both actions, including a repeated press
  to stop motion. PA feedback works with or without the old dummy status DB.
  The obsolete library field is ignored.
- Invalid addresses and duplicate command bits disable the affected channels.
  Review the log and repair the corresponding entries. Accepted encoding bounds
  are rack 0–7, slot 0–31, DB 1–65535, byte 0–2097151 and bit 0–7. Actual CPU
  and block limits can be smaller. Use one hostname per endpoint. Aliases and
  an IP address for the same PLC cannot be reliably matched.
- The YAML integrations under [original](../original/) are historical. Their
  Snap7 1.3 dependency conflicts with this version. Record the old IDs and
  addresses, remove the old components from the installation and map the
  channels in the UI. Check every reference before enabling actions. There
  is no automatic YAML migration.

On Core 2025.11.0, Home Assistant itself resolves a light toggle from the last
reported state. A toggle immediately after using a wall switch can therefore
be a no-op. Use explicit on/off actions for reliable target control. In our
2026.12.2 test, Home Assistant called the entity toggle method, which reads
fresh feedback before deciding what to do.

## Connection and failure behavior

One client per entry serializes commands. Each configuration produces a read
plan for the unique feedback bytes. A held bit without separate feedback uses
its own address. Stateless buttons add no periodic read. On a shared one-second
cycle, each run of adjacent bytes in one area and DB is read in blocks of up
to 64 bytes. For example, PA 101, 102, 103 and 139 produce two reads, skipping
104 through 138. DB 414 and DB 415 stay separate even at matching offsets.
During target travel a second shared scan checks only participating PA bytes about
every 200 ms. Commands perform their own fresh checks. Communication
failures mark entities unavailable. Reads reconnect with backoff. Commands are
never replayed automatically.

If a connected PLC explicitly rejects a particular byte during a read before
writing, the command fails and only that address loses its value. This keeps
unrelated stop timers alive. An uncertain reply after a write is treated as
a connection failure.

The default byte method reads the byte again before releasing a pulse. Another
writer can still change a neighboring bit between a read and write. Use this
method only with coordinated byte ownership. Single-bit writes are opt-in for
compatible PLCs. A failed bit write never triggers a byte write.

A lost reply can leave a command bit high. The integration refuses another
pulse on a high bit and never clears it on startup or reconnect. Clearing the
bit could itself trigger an action. After uncertain feedback, check the actual
state and cause before issuing further commands. For lights and switches in
checked pulse modes the shared poll can also confirm a target after the initial
timeout. Without confirmation, more pulses on that channel remain blocked. This guard
is in memory only and is lost on reload.

## Local verification

The following example requires Docker and Python. The first two commands obtain
the test dependencies. The test containers have only loopback, read-only source
mounts and an empty temporary configuration. No live PLC or Home Assistant
credentials are needed.

```bash
docker pull ghcr.io/home-assistant/home-assistant:2026.12.2
python3 -m pip install --no-deps --target .test-modules python-snap7==3.9.1
bash tests/run.sh
python3 scripts/package.py /tmp/simatic-builds
```

Set `MODULES` to an existing absolute module directory or `HA_IMAGE` to another
locally available Home Assistant image. The packaging script creates local
CONTROL and READ-ONLY test archives. To verify the READ-ONLY archive, extract
it into an empty directory and run
`COMPONENTS=/absolute/path/custom_components bash tests/run.sh test_ha.py test_target_ha.py test_scan_ha.py test_external_ha.py test_bad_address_ha.py test_language_ha.py test_light_ha.py test_areas_ha.py`.
The tests cover Home Assistant flows, entity and device registries, commands,
disconnects, a loopback Snap7 server and blind control. Simulated failures
produce expected error messages. These tests cannot validate physical PLC
timing, hardware support or the wiring of a specific installation.

With Playwright and Chromium installed, run `node tests/simulator.cjs` and
`node tests/light-simulator.cjs` from the repository root to test both demos
in both languages. Set `CHROMIUM_BIN`
to use an existing Chromium executable. Set `PREVIEW=docs/images` to refresh
the simulator screenshots.

## Credits
Big thanks to [@dereisele](https://github.com/dereisele). He inspired my very first Home Assistant integration and helped me figure out the snap7 setup for my Simatic smart home back in 2023. Finally sharing my own custom component code now after some successfully connected years between Home Assistant and my Simatic home automation. Thanks for the support!
