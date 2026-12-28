# Substashen

Substashen is a Windows dashboard for **NVIDIA GPUs with a 16-pin 12VHPWR or 12V-2x6 power connector**, paired with an **MSI MPG Ai1300TS PCIE5 or MPG Ai1600TS PCIE5** power supply. It reads per-pin current through MSI Afterburner, tracks GPU and PSU telemetry, and sounds an alarm when it detects a fault.

![Full dashboard with the power path, pin currents, GPU readings, trends and energy](docs/screenshots/dashboard-full.png)

## Protection rules

| Condition | Response |
| --- | --- |
| The same pin exceeds 8 A in two consecutive fresh samples, or one reading is above 10 A and below 30 A | Sounds an alarm, covers every monitor, and attempts to close verified NVIDIA GPU processes. Retries while the fault persists and the data stays fresh. |
| A fresh PSU Safeguard+ alarm | Triggers the same response immediately. |
| PSU +12 V is outside 11.6-12.6 V for three fresh samples | Sounds an alarm and covers every monitor. |
| A cable's pins differ by at least 4 A at 15 A or more total for five seconds | Shows a warning and logs the event. |
| A pin's running RMS current reaches 7 A, a GPU exceeds its configured cap by more than 20 W for 30 seconds, or Afterburner's applied power limit stays above the allowed margin for a minute | Shows a warning and logs the event. |
| Required sensor data is missing, more than 15 seconds old, or appears frozen | Shows **Not protected**. An offline alarm appears after about 30 seconds without good data, subject to the two-minute startup grace period. |

**Protected** requires live data from all 12 distinct pin sensors and a valid PSU +12 V reading. Stale or frozen data cannot authorize process closure. Afterburner normally updates once a second but can fall several seconds behind while the CPU is at 100%, so readings up to 15 seconds old still count as live. The Link row says how old they are once they pass 5 seconds. Substashen verifies each process executable before attempting to close it. If Windows denies access or the executable cannot be verified, the alert reports the failure.

![Demo overcurrent alert showing 8.40 A on cable 1, pin 4](docs/screenshots/alert-overcurrent-demo.png)

The screenshots use simulated readings. This monitor depends on Afterburner and the PSU plugin and is supplementary to the PSU's hardware protection.

## Dashboard

- **Standard** shows the highest pin, per-pin current and peak markers, cable balance, PSU readings, GPU telemetry, and applied Afterburner settings.
- **Full** adds 90-second trends and energy history. PSU uptime comes from USB. Energy history comes from MSI Center when available.
- **Link** shows sensor availability. Hover a reading or control for details. Night mode dims the panel, with warning and fault colours kept at full strength.

![Standard dashboard](docs/screenshots/dashboard-standard.png)

| Hover help | Night mode |
| --- | --- |
| ![Help for the highest-pin reading](docs/screenshots/dashboard-pin-tooltip.png) | ![Night mode dashboard](docs/screenshots/dashboard-night.png) |

## Requirements

- Windows 11 and Python 3.12 or later. The app uses the Python standard library.
- MSI Afterburner **4.6.7 Beta 2 or later**, with GPU monitoring and the MSI PSU plugin enabled under **Settings > Monitoring**. [MSI setup guide](https://ph.msi.com/blog/msi-gpu-safeguard-msi-afterburner-protect-your-gpu-by-reducing-power-during-abnormal-current)
- **MSI MPG Ai1300TS PCIE5 or MPG Ai1600TS PCIE5**. Both models expose per-pin current monitoring through GPU Safeguard+. [MSI GPU Safeguard+ documentation](https://www.msi.com/blog/what-is-msi-gpu-safeguard)
- **NVIDIA GPU with 12VHPWR or 12V-2x6**. The app reads pin currents from the PSU, so monitoring is designed around the connector and available telemetry across GPU generations. [MSI connector guide](https://www.msi.com/support/technical_details/PSU_SPEC_12VHPWR_12V2X6)
- NVIDIA driver with `nvidia-smi` available. MSI Center is optional for energy history.

Developed on an MPG Ai1300TS PCIE5 with two RTX 5080s. This release expects both six-pin sensor groups to report before it shows **Protected**. Check the Link row if your build uses one cable or leaves a PSU port unused. GPU-specific readouts, including memory temperature, depend on the card and driver.

## Install

Run directly from a permanent folder:

```bat
pythonw substashen.pyw
```

For Windows startup, run `launcher\build.bat`, then double-click **Install Substashen Autostart.bat** in File Explorer. Manage it under **Settings > Apps > Startup**, or run **Remove Substashen Autostart.bat** to remove the startup entry.

## Controls

| Control | Action |
| --- | --- |
| `C` or double-click the header | Switch between Full and Standard. |
| `D` / **Data** | Show raw readings and recent events. |
| `M` / **Minimize** | Minimize. Monitoring continues. |
| `N` | Toggle night mode. |
| `O` | Toggle reduced opacity when the pointer leaves. |
| `T` / **Test** | Play the alarm and preview the alert. No processes are closed. |
| **Relaunch** | Restart the app. Monitoring pauses during the restart. |
| Drag the header or resize grip | Move or resize the panel. The app saves its position and zoom. |

The panel always stays whole on one monitor. If a monitor is disconnected or changes resolution, the panel moves or shrinks to fit, then returns to its saved place when the monitor is back.

Click the panel before using shortcuts.

## Settings and logs

- `settings.json` stores view, zoom, position, model labels (`gpu_models`), and the per-GPU advisory cap (`power_cap_w`, default 270 W).
- `incidents.log` records alerts, acknowledgements, warnings and daily summaries. `day.json` keeps daily peaks and counts across restarts.
- `substashen.log` records diagnostics.

## Data sources and tests

Substashen reads live sensors from Afterburner shared memory. Applied settings and optional NVIDIA temperature and voltage queries run on a background thread. PSU uptime is read over USB with the two read-only commands documented in [PSU_PROTOCOL.md](PSU_PROTOCOL.md). The dashboard draws on the CPU and pauses animation when minimized or when nothing is moving.

```bat
python substashen.pyw --selftest
python substashen.pyw --demo
python substashen.pyw --demo-fault
```

Both demo modes use simulated data and skip process closure.

## Credits

[IBM Plex](https://github.com/IBM/plex) fonts are bundled under the SIL Open Font License. PSU protocol references include [MeltAlarm](https://github.com/DeniDoman/meltalarm), [RTXLens](https://github.com/Codeh4ck/RTXLens), and [msi-psu-monitor](https://github.com/boboom66/msi-psu-monitor).
