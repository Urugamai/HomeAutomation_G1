On a new Raspberry Pi, assuming the repository is installed at
/home/markw/HomeAutomation_G1:
<br>
<br>
<h1>Initialising commands</h1>
<code>
<br>
sudo apt update
<br>
sudo apt install -y python3-pyqt6 python3-paho-mqtt python3-lgpio python3-yaml watchdog
<br>
cd /home/markw
<br>
git clone https://github.com/Urugamai/HomeAutomation_G1.git
<br>
cd /home/markw/HomeAutomation_G1
<br>
sudo cp controllers/homeautomation-clock.service /etc/systemd/system/
<br>
sudo cp controllers/homeautomation-update.service /etc/systemd/system/
<br>
sudo systemctl daemon-reload
<br>
sudo systemctl enable --now homeautomation-clock.service
<br>
sudo mkdir /mnt/Backup
<br>
sudo mkdir /mnt/WatsonHome
</code>
<br>
<br>
Add these two lines to /etc/fstab
<br>
<code>
//192.168.2.236/Backup /mnt/Backup cifs iocharset=utf8,nofail,x-systemd.automount 0 0
<br>
//192.168.2.236/WatsonHome /mnt/WatsonHome cifs iocharset=utf8,nofail,x-systemd.automount,uid=1000,gid=1000,dir_mode=0755,file_mode=0644 0 0
</code>
<br>
<br>
Run these commands next
<br>
<code>
sudo mount /mnt/Backup
<br>
sudo mount /mnt/WatsonHome
<br>
sudo systemctl daemon-reload
</code>
<br>
<br>
Run this command once if you have history to preserve to NAS (only one day available so dont bother if you updated more than 24 hours ago)
<br>
<code>
python3 ./scripts/migrate_history_to_nas.py
</code>
<br>
<br>
<h1>Check operation:</h1>
<br>
<br>
<code>
systemctl status homeautomation-clock.service<br>
journalctl -u homeautomation-clock.service #-f<br>
sudo journalctl -u desk_controller.service -n 50 --no-pager
</code>
<br>
<br>
<h1>Clock messages</h1>

The top banner uses `config/clock-messages.yml`, loaded when the clock starts.
Rules are checked in order and the first match is shown; otherwise `default` is
shown. The supplied rule displays "Open a window" when the house average is
within 1.5 °C of the upper HVAC target (inclusive) and outside is strictly more
than 2 °C cooler. A missing reading or HVAC setting cannot trigger a rule.

Each condition compares `field` using `lt`, `le`, `gt` or `ge` against either a
numeric `value` or `other` field plus an optional numeric `offset`. All conditions
in a rule must match. Available fields are `house_temperature`,
`outside_temperature`, `target_min`, `target_max`, `forecast_today_min`,
`forecast_today_max`, `forecast_tomorrow_min`, and `forecast_tomorrow_max`
(temperatures in °C). For example, a future rule can compare
`forecast_today_max` against a fixed `value` while comparing `outside_temperature`
against another value:

```yaml
  - message: Warm later
    conditions:
      - {field: forecast_today_max, op: ge, value: 30}
      - {field: outside_temperature, op: lt, value: 15}
```

Add it to `rules` in the desired priority order. Restart the clock after
changing the file; invalid configuration is logged and shows "Have wonderful day".
<br>
<br>
<h1>Rotate screen</h1>
<h2>option 1:</h2>

```bash
export DISPLAY=:0;
wlr-randr --output HDMI-A-1 --transform 90
```
<br>For older systems use<br>

```bash
xrandr --output HDMI-1 --rotate left
```
<h2>option 2:</h2>

```bash
vi ~/.config/wayfire.ini</code> and add:
```
<code>
<br>[output:HDMI-A-1]
<br>transform = 90
</code>
<h2>option 3:</h2>
as root

```bash
vi /boot/firmware/cmdline.txt
```
KEEP IT AS ONE LINE and append
<code>
<br>
video=HDMI-A-1:400x1280M@59,rotate=90
</code>
<br>
<h2>option 4:</h2>
The Pi Zero WH and 32-bit OS do not change the recommendation
if it is using KMS, and `HDMI-A-1` indicates it likely is.
Use the `video=...rotate=90` kernel argument in
`/boot/firmware/cmdline.txt`.
<br>Otherwise:<br>
Confirm the graphics stack with:

```bash
grep -E 'dtoverlay=.*vc4|display_rotate' /boot/firmware/config.txt
```

- `dtoverlay=vc4-kms-v3d` → use `cmdline.txt` with `video=HDMI-A-1:400x1280M@59,rotate=90`.
- `vc4-fkms-v3d` or no VC4 overlay → use legacy `/boot/firmware/config.txt` instead:

```ini
display_rotate=1
```


Then reboot.
<br>
<h1>The service assumes:</h1>
<li>user markw<br>
<li>display :0<br>
<li>path to Xauthority is: /home/markw/.Xauthority
<br>
Adjust those paths in the service file if the new device uses a different
username.
<br>
<br>
Clock host schedules can be configured in
`config/clock-host-config.yml`. Each top-level key is a device hostname:

```yaml
bathroom-clock:
  turn-on: "0400"
  turn-off: "1000"
  touch-on-duration: 60
```

The display stays on during the scheduled period. Outside that period it
sleeps, and a touch or key press wakes it for the configured number of
minutes.
<br>
The power, climate (sensor, setpoint and relay) and EV charger history behind
the charts is recorded by the daemons that collect each value (Sigen, environment,
Ecowitt, Matter thermostat, HVAC and charger) as append-only daily files under
`/mnt/WatsonHome/history/<series>/YYYY-MM-DD.jsonl` when the NAS mount is
available. Nothing is pruned, so longer chart ranges and analytics can use it;
the displays only read it (`libraries/history_log.py`, `libraries/chart_history.py`).
Series are `power` (every minute), `environment` (per sensor, every minute,
including outdoor weather and soil moisture), `hvac` (every minute and on any
setpoint or relay change) and `charger` (every minute and on any amp change).
To keep the last 24 hours collected before the daemons were upgraded, run
`python scripts/migrate_history_to_nas.py` once beforehand (`--dry-run` to preview;
safe to repeat). It converts `home_power_history.json` and `home_climate_history.json`
into these series and leaves the old files in place.
The Status Core power chart's house-consumption line shows grid-supplied usage in
red, battery discharge when no grid power is used in blue, and solar-supplied
usage in green.

Environment light readings are displayed and published as irradiance in W/m².
Blind automation opens blinds at 10 W/m², with per-blind dusk thresholds in
`config/blind-settings.yml`.
On C-Bus floor screens, blind and shutter buttons cycle ON, STOP, OFF, STOP.
Their labels show estimated percent open (`~`), not measured position. The
default `open_travel_seconds` and `close_travel_seconds` in
`config/blind-settings.yml` are 60 seconds; override either per device after
measuring it. The estimate assumes constant speed and may drift. It shows
`--%` until a complete opening or closing has established an endpoint, and
becomes unknown after the blind daemon restarts or loses MQTT. Unsupported
partial-level commands also make it unknown. Missed C-Bus events or a stalled
motor can make the estimate inaccurate. The screen hides stale estimates.
Restart `blinds.service` after changing travel times.

After a screen restart, the next direction is based on the last reported C-Bus
level; a stopped cover with unknown previous direction starts with ON. Stopping
a configured blind sets its manual automation hold, but HVAC overrides can
still move it.

**STOP requires level translation mode on the L5501RBCP actuator:** it sends
C-Bus level 5 (approximately 2%). This installation's actuator setting and
physical stop behavior have not been verified. Confirm the mode and test one
cover under supervision before relying on STOP; without the correct mode the
cover may move instead of stopping. Deploy the updated code to the home
controller and each desk controller, then restart `blinds.service`,
`home_controller.service`, and each `desk_controller.service`.

The HVAC daemon requests sun-facing blind closure when the house average is at
or above the cooling target minus `solar_closing.normal_margin_c` (default
0.5 °C), or `solar_closing.away_margin_c` (default 3 °C) during vacation and
empty-house modes. Restart `hvac.service` after changing these settings. Low-light
closure, manual operation, and cooling-triggered closure remain separate.

## Sigen local telemetry and battery reserve

`sigen_power.service` reads inverter telemetry and manages the reserve over
local Modbus, without requiring the Sigen cloud or internet access. It publishes
to the local MQTT broker and writes power history when the NAS is available.
`config/sigen-battery.yml` configures the Modbus connection, reserve schedule,
target and polling interval. The restart script installs
the combined service and disables any old `sigen_battery.service` before
starting it. Restart `sigen_power.service` after changing the configuration.
Do not run the old battery service alongside it.

The retained `home/power/sigen` topic reports grid import and battery charging
as positive kW, and Sigen photovoltaic output in kW. On controller and clock
screens, grid import is shown as negative and export as positive; the MQTT
convention remains unchanged for charger automation. Grid flow comes directly
from the grid sensor and refreshes at the configured polling interval. The
derived house consumption is approximate and can differ from actual load due
to conversion losses or generation not measured by the Sigen inverter.
Daily solar production is
read from Modbus register 30272; if unsupported it is `null` and the desk
display shows `--`. Third-party inverter production is not included in
`solar_power`. When `[SIGEN]` credentials are present in `config.ini`, an
independent background worker retrieves cloud-only load, EV, air-conditioning,
station status and operating mode approximately once per minute. Set
`cloud_enabled = false` in that section to disable it; `region` defaults to
`au`. Cloud values expire after three minutes without a successful refresh:
the numeric fields become `null` and `operational_mode` becomes `UNKNOWN`.
Cloud failures do not block local telemetry or reserve control. The Modbus
readings and their correspondence with the installation must be checked on
the inverter.
If essential readings fail, no new telemetry is published; the broker's
retained last reading can therefore be stale until communication recovers.

During the window the controller raises the discharge cutoff to at least the
configured target every day. Below the target it enables remote solar-first
charging only on the weekdays listed in `reserve.grid-charge-days`, using the
local calendar day. All seven days are allowed by default; for example, use
`[monday, tuesday, wednesday, thursday, friday]` for weekdays or `[]` to disable
scheduled charging. Invalid entries disable scheduled charging and are logged.
For a window spanning midnight, the allowed day changes at midnight. This
setting controls this service's scheduled charging command, not charging
initiated by other inverter modes or controllers.

Scheduled charging adjusts the ESS charge-power limit based on the remaining
SOC gap, rated capacity and time until the end of the allowed window. It also
allows the estimated available solar surplus, so solar can reach the target
early. The limit applies to total battery charging, not just grid power.
Solar surplus is estimated from measured power flows and may be understated
when generation is curtailed. The target is not guaranteed if charging power,
solar, SOC resolution, conversion losses or connectivity are limiting. The
controller never exceeds an existing explicit ESS charge-power limit or the
plant's reported rated charging power. It saves and restores an existing
explicit limit; if the prior value is the unknown `0xFFFFFFFF`, it instead
leaves the reported rated charging power as an explicit limit. Depending on
firmware and settings, that limit may also affect other operating modes.
External changes to the limit are not overwritten. If essential measurements
or limit writes fail, the service attempts to stop scheduled charging and
restore the limit, logging any failures.

At the target it disables remote charging; at the end of the window it
restores the saved cutoffs and remote control setting. It refuses to take over
an already-enabled remote EMS. Recovery state is stored in
`~/.local/state/homeautomation/sigen-battery.json`; do not delete it while
restoration is pending. Restoration is retried after a restart or if the
configuration is disabled. Changes to the Modbus host, port or device ID
prevent recovery of the saved settings until those values are restored.

**Commission under supervision:** neither writes nor cutoff behaviour have
been verified on this inverter. Monitor the first cycle, including charge
stopping at the configured target, discharge protection, restoration at the
configured end time, and the normal
self-consumption mode afterwards. The inverter may change operating mode when
remote EMS is disabled. Polling, the inverter's own cutoff and connectivity
are not independent safety interlocks: a crash, service stop, inverter fault
or network failure may leave charging or modified limits active past the window.
The controller selects solar-first mode before enabling remote EMS; if this
inverter does not allow that write while EMS is disabled, charging will not
start and the error will appear in the service log. Whether solar-first also
draws grid power when solar is insufficient has not been verified on this
inverter; monitor the first cycle.
If charging does not stop, stop it using the inverter's controls and verify
its cutoffs and operating mode. To disable the automation normally, set
`enabled: false` and restart the service while the inverter is reachable;
stopping the service alone does not restore settings. Check
`journalctl -u sigen_power.service` for errors or pending restoration.

## EV charger solar following

`charger.service` retains its status at `home/charger/status` and accepts a
retained manual-override command at `home/charger/override`. Publish either
payload from an MQTT client or the Android controller:

```json
{"enabled": true}
```

```json
{"enabled": false}
```

Automatic charging is armed when battery state of charge reaches 99% and starts
only when grid export reaches the three-phase 6 A minimum (4,320 W). Once
charging, it remains enabled until battery SOC falls below 60%. It uses measured
grid export to adjust the Ocular current limit between 6 A and 32 A, at most
once per 10 minutes. Manual override charges at 32 A and can be enabled or
disabled immediately from either controller's Charger page or MQTT.
