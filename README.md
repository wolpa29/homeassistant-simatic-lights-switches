<img src="custom_components/simatic/brand/icon.png" align="right" width="64" height="64" alt="">

# PLC Control for S7

**English** · [Deutsch](README.de.md) · [Technical reference](docs/reference.md) · [Try a light](docs/light-simulator.html#en) · [Try a blind](docs/simulator.html#en)

Connect Home Assistant to a compatible Siemens SIMATIC S7 PLC. Use your existing address map to add lights, switches, buttons and blinds. Control each blind with **Open, Stop and Close** on a single cover.

This independent community project is unaffiliated with Siemens AG. SIMATIC is a registered trademark of Siemens AG, used here to identify compatible PLCs.

**Change language** in [User profile → Localization → Language](https://www.home-assistant.io/docs/configuration/user-configuration/). Reopen the setup dialog. Your device names and PLC addresses stay the same.

## Install or update to 0.1.1

Requires **Home Assistant Core 2025.11.0 or later**. Back up Home Assistant and your current component before installing. Wait until all blinds have stopped.

**Upgrading from 0.1.0?** The name, icon and GitHub address have changed. Update in place as usual. Your settings and entity IDs stay the same. If HACS shows no update, open the existing repository and select **⋮ → Update information**.

**Upgrading from 0.0.3?** Keep your existing integration. Valid UI entries retain their addresses and entity IDs. Older connections without a saved write method use **Byte**. Replacing a local READ-ONLY build removes its forced write protection. [Check the upgrade notes](docs/reference.md#upgrading-from-003) before updating.

<!-- ha-marketplace:exclude-start -->
[![Open in Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=wolpa29&repository=homeassistant-plc-control-for-s7&category=integration)
<!-- ha-marketplace:exclude-end -->

- **Marketplace** · If available, select **Install** in Marketplace. You can also paste [the repository URL](https://github.com/wolpa29/homeassistant-plc-control-for-s7) into **Settings → Marketplace → Add from link**. Choose **Integration** if prompted.
- **HACS** · [Open the custom repository](https://my.home-assistant.io/redirect/hacs_repository/?owner=wolpa29&repository=homeassistant-plc-control-for-s7&category=integration) or add `https://github.com/wolpa29/homeassistant-plc-control-for-s7` under **HACS → ⋮ → Custom repositories** as **Integration**. Download or update **PLC Control for S7**.
- **Manual** · Extract the [release source code](https://github.com/wolpa29/homeassistant-plc-control-for-s7/releases/tag/v0.1.1). Copy the complete `custom_components/simatic` folder into your Home Assistant configuration directory, replacing any previous copy.

**Restart Home Assistant** after installation or update. Check the write method and feedback on existing channels. Add blinds and buttons as needed. The update leaves your dashboards unchanged.

## Quick start

1. **Connect.** For a new PLC, open **Settings → Devices & services → Add integration → PLC Control for S7**. Enter the PLC hostname or IP address, rack and slot. Start with **Read only**. This blocks all commands, including Stop.
2. **Add a device** on the integration page. Use its gear icon to edit it later. Verify the feedback before enabling writes. **Byte** writes the whole control byte. **Single bit** requires PLC support.

<details>
<summary><b>Which device and address settings do I need?</b></summary>

| How the PLC works | Choose |
| --- | --- |
| One pulse toggles a load with independent on/off feedback. | Light → **One toggle button** or switch → **Target state with feedback** |
| One pulse switches on, a different one switches off. | Light → **Separate On and Off buttons** |
| A control bit must stay high while on. | Light or switch → **Maintained control bit** |
| Each press triggers an action, such as a doorbell. | **Button** without state feedback |
| A legacy switch requires a press on both actions. | **Pulse on both on and off**. Off can start a motor. Exclude these channels from scenes and group commands. |
| A second pulse in the active direction stops a motor. | **Add blind** |

A command at `DB12.DBX3.5` uses control DB **12**, byte **3**, bit **5**. Pulse duration is the number of milliseconds the control bit stays set. Feedback comes from a data block (DB) or an output (PA). For example, `PA 7.2` means byte **7**, bit **2**. Use the actual addresses of your PLC.

</details>

## Set up a light

1. **Choose a mode.** Select **One toggle button** if the same input turns the light on and off. For two inputs, select **Separate On and Off buttons**. Both create a single light entity.
2. **Enter the command address and pulse duration.** For two buttons, enter **On** first, then **Off**. Both use the same duration.
3. **Select the lamp's own status bit** in DB or PA. If the light already matches your request, the integration skips the pulse. Wall switch changes appear through the same feedback.

[**Try the light offline**](docs/light-simulator.html#en) · Press On twice and watch the pulse counter. On GitHub, download the HTML file and open it in a browser.

<details>
<summary><b>Screenshots, example addresses and advanced feedback settings</b></summary>

| Control mode | Feedback | Simulation |
| :---: | :---: | :---: |
| [![Select the control mode](docs/images/light-mode-en.png)](docs/images/light-mode-en.png) | [![Configure feedback](docs/images/light-feedback-en.png)](docs/images/light-feedback-en.png) | [![Light demo](docs/images/light-simulator-en.png)](docs/light-simulator.html#en) |

| Example | One button | Separate buttons |
| --- | --- | --- |
| Turn on | `DB12.DBX3.5` | `DB12.DBX3.5` |
| Turn off | same button | `DB12.DBX3.6` |
| Feedback | `DB12.DBX4.5` | `DB12.DBX4.5` |

- **Pulse duration** controls how long an input stays high. The default for new lights is 10 ms. Use the timing expected by the PLC.
- Enable **Invert feedback** only if 0 means the light is on. The command bits keep their original polarity.
- **Confirmation timeout** sets how long to wait for the requested state after a command. The default is 2.5 s, adjustable from 0.1 to 30 s. If confirmation is missing, the integration sends no second pulse. Check feedback first.

For room or floor actions, assign the individual lamps to [areas and floors](https://www.home-assistant.io/docs/organizing/floors/) and use `light.turn_off`. Keep raw pulse channels and legacy PLC group commands out of these targets.

</details>

## Set up a blind

A second pulse in the active direction must stop your motor.

1. Choose the control method and **position source**. **Enter PLC addresses directly** creates one cover. **Pair existing switches** keeps their entity IDs.
2. Select **Up**, then **Down** for the same motor. Each direction needs its own command and a distinct feedback bit in the same PA byte. Mark verified floor controls as group commands.
3. With no position display, setup ends after Down. With either other option, enter the details on the fourth page.

| Position source | When to use it |
| --- | --- |
| **No position display** | You only need Open, Stop and Close. |
| **Estimate from travel times** | You know the height and travel times. The estimate also follows observed wall switch movements. |
| **External sensor or number helper** | An independent entity reports position regularly. |

**Setup in Home Assistant 2026.12.2** with an example blind. Click any screenshot for full size.

| Source selection | Travel times | External sensor |
| :---: | :---: | :---: |
| [![Select the position source](docs/images/blind-source-en.png)](docs/images/blind-source-en.png) | [![Travel times and optional delays](docs/images/blind-timing-en.png)](docs/images/blind-timing-en.png) | [![Readings and time limits](docs/images/blind-external-en.png)](docs/images/blind-external-en.png) |

<details>
<summary><b>How do I measure travel times and start delays?</b></summary>

| Setting | Meaning |
| --- | --- |
| Height | Clear opening in centimetres when fully raised. |
| Full opening / closing time | Time the complete movement in each direction, excluding startup delays. |
| Base delay at every start | Time from active PLC feedback until movement begins. Leave at 0 for immediate movement. |
| Extra delay from 0% / 100% | Only the additional wait when starting from that end. In the middle, only the base delay applies. |

For a 50-second opening time, a 0.2-second base delay and 0.5 seconds extra from fully closed, 0 to 50% takes 25.7 seconds. From 25 to 75% it takes 25.2 seconds.

A fully observed trip establishes the first reference. Alternatively, while stationary, use **Developer tools → Actions →** `simatic.set_estimated_position` to record the observed opening without moving the motor. An active PLC output alone cannot prove physical movement.

</details>

<details>
<summary><b>How do I set the sensor scale and time limits?</b></summary>

Select a numeric sensor or number helper. Enter its actual readings at closed and open. The conversion is linear. For a sensor measuring percent closed, enter **100 at closed** and **0 at open**. A reading of 20 now means 80% open. Set height to 0 for percentages only.

- **Maximum reading age** (10 s) should exceed the normal reporting interval. Stale or invalid readings make position unknown and block new targets.
- **Time allowed without progress** (3 s) should cover motor startup and the reporting interval. An unchanged reading does not count as progress.
- **Maximum travel time** (90 s) must allow a full trip. Both travel timers start when the PLC confirms direction.

The external source replaces the estimate. Use slow or manual helpers for display only. A missing reading or expired timer during an automatic trip triggers a guarded stop check.

</details>

## Try a target position

[**0% = fully closed · 100% = fully open**](https://contributors.home-assistant.io/core/entities/cover/). Change the values in the [offline simulator](docs/simulator.html#en) and run a trip at eight times normal speed. On GitHub, download the HTML file and open it locally. Select English in the top right. The demo sends no commands.

[![Simulating a trip from 22% to 74% open](docs/images/simulator-en.png)](docs/simulator.html#en)

Enable **travel to a target position** separately for each blind after verifying the mapping and stop behavior. The [cover position slider](https://www.home-assistant.io/dashboards/features/#cover-position) issues a real command. A new target replaces a running target. During manual travel, stop and wait for idle before choosing a percentage. If Home Assistant or the connection fails, the motor can keep running to its end stop.

[Connection and failure behavior](docs/reference.md#connection-and-failure-behavior) · [Upgrading from 0.0.3](docs/reference.md#upgrading-from-003) · [Tests](docs/reference.md#local-verification) · [Credits](docs/reference.md#credits)

## License and contributions

Copyright © 2026 Paul Wolfmajer. Released under the [GNU General Public License, version 3 only](LICENSE), without warranty.

If you improve the integration, please consider sharing your changes in a public fork or a pull request so others can benefit. Contributing to this repository is voluntary.
