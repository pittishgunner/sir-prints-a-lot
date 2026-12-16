# Home Assistant setup for Sir prints-a-lot

Everything the app expects next to it on a Home Assistant OS install, copied from
a working setup. `PREFIX` below = the Bambu Lab entities' prefix, e.g.
`p2s_01p00a123456789` (the app option `entity_prefix`; look at any
`sensor.<prefix>_print_status`). `NOTIFY` = your phone's notify action without
`notify.`, e.g. `mobile_app_my_phone`.

## 1. Apps and integrations

| What | Where | Why |
|---|---|---|
| **HACS**, then **Bambu Lab** (greghesp/ha-bambulab) | Settings → Devices & services | Printer entities. Sign in with the **Bambu Cloud** account (not LAN-only): the app reads that login for the print history. |
| **MariaDB** app | Settings → Apps → App store | The app's data. Defaults are fine; the app makes its own database and user. |
| **Samba share** app | App store | The PC tools (pshare, bridge, import) read the token and copy files over it. |
| Home Assistant **Companion app** on the phone | phone | Push notifications (optional). |
| Cloudflared app | (optional) | A public address for the page. |

## 2. Install the app

1. Settings → Apps → App store → ⋮ → **Repositories** → add the GitHub URL of this repository.
2. Install **Sir prints-a-lot**, then fill the **Configuration** tab:
   `username`/`password` (the built-in admin), `printer_ip`, `access_code` (printer
   screen → Settings → LAN-only mode / access code), `entity_prefix`, `currency`,
   `filament_price_per_kg`, `plate_wash_hours` / `plate_wash_plates` (2.7: remind to wash
   the plate after that many print hours or plates since the last wash, default 20 / 10, a
   starting guess); optional `site_name`, `admin_name`, `notify_service`, `public_url`.
3. Start it; the page is on port 8766. Updates show up in HA when the version in
   `printer_share/config.yaml` goes up.

## 3. Helpers

Settings → Devices & services → Helpers → Create helper:

| Type | Name → entity id | Used for |
|---|---|---|
| Toggle | Printer plate clear → `input_boolean.printer_plate_clear` | "plate cleared" button, queue, auto-start |
| Toggle | Printer auto start → `input_boolean.printer_auto_start` | auto-start switch (needs the print bridge) |
| Button | Printer auto start cancel → `input_button.printer_auto_start_cancel` | Cancel from the phone |
| Button | Printer plate washed → `input_button.printer_plate_washed` | each press records a plate wash (2.7, optional; the page and pshare can too) |
| Template → Sensor | P2S End time stable → `sensor.p2s_end_time_stable` | end time on the page and in the estimate |

Template sensor: device class **Timestamp**. State template:

```jinja
{% set r = states.sensor.PREFIX_remaining_time %}{% set h = r.state | float(0) %}{% if is_state('sensor.PREFIX_print_status', 'pause') %}{{ (now() + timedelta(hours=h)).replace(second=0, microsecond=0).isoformat() }}{% else %}{{ (r.last_changed + timedelta(hours=h)).replace(second=0, microsecond=0).isoformat() }}{% endif %}
```

Availability template (under Advanced options):

```jinja
{{ states('sensor.PREFIX_print_status') in ['running', 'pause'] and has_value('sensor.PREFIX_remaining_time') }}
```

Other entity ids? Set the matching app options (`plate_entity`, `end_time_entity`,
`plate_washed_entity`, ...).

The app publishes `sensor.printer_plate` (2.7): state = print hours since the last plate wash;
attributes `plates`, `failed`, `paused`, `last_wash`, `due`, `due_reason`. A tile of it and a
button card for `input_button.printer_plate_washed` fit a dashboard. Plate reminders are pushed
through `notify_service` (once per wash each): when a print ends past the limits, and at once when
a print fails or pauses with a spaghetti/adhesion error in its first 5 layers.

## 4. Camera for dashboards

The app is the only thing that connects to the printer camera and re-streams it
on the host. For HA dashboards add **Generic Camera** with stream source
`rtsp://127.0.0.1:18556/printer` (no still image URL), named so its entity is
`camera.p2s_shared` (else set the option `photo_camera`). The app also takes the
result photo of every print from it.

## 5. Smart plug (optional)

A plug with power and energy readings gives the page's power line and the kWh per
print. Defaults `sensor.3d_printer_plug_power` / `sensor.3d_printer_plug_energy`,
or set `power_entity` / `energy_entity`. Without one those stay empty.

## 6. Automations (optional, phone)

Settings → Automations → Create → ⋮ → Edit in YAML, paste, replace `PREFIX` and `NOTIFY`.

**3D Printer - Notify print finished or failed**: finished/failed/HMS/pause pushes;
finished or failed turn the plate helper off, the push's "Plate cleared" button or a
new print turns it on again.

```yaml
alias: 3D Printer - Notify print finished or failed
mode: parallel
max: 10
triggers:
  - trigger: state
    entity_id: sensor.PREFIX_print_status
    to: finish
    not_from: [unavailable, unknown, offline]
    id: finished
  - trigger: state
    entity_id: sensor.PREFIX_print_status
    to: failed
    not_from: [unavailable, unknown, offline]
    id: failed
  - trigger: state
    entity_id: binary_sensor.PREFIX_hms_errors
    to: "on"
    not_from: [unavailable, unknown]
    id: hms
  - trigger: state
    entity_id: sensor.PREFIX_print_status
    to: pause
    not_from: [unavailable, unknown, offline]
    id: paused
  - trigger: event
    event_type: mobile_app_notification_action
    event_data: {action: PRINTER_PLATE_CLEARED}
    id: plate_cleared
  - trigger: state
    entity_id: sensor.PREFIX_print_status
    to: [prepare, running]
    from: [finish, failed, idle]
    id: print_started
actions:
  - choose:
      - conditions: [{condition: trigger, id: finished}]
        sequence:
          - action: input_boolean.turn_off
            target: {entity_id: input_boolean.printer_plate_clear}
          - action: notify.NOTIFY
            data:
              title: ✅ Print finished
              message: >-
                {{ states('sensor.PREFIX_task_name') }} is done ({{ states('sensor.PREFIX_print_weight') }} g).{% set n = state_attr('sensor.printer_queue', 'next') %}{{ ' Clear the plate, next up: ' ~ n ~ '.' if n else ' Clear the plate when you can.' }}
              data:
                tag: bambu_print
                group: bambu
                actions: [{action: PRINTER_PLATE_CLEARED, title: Plate cleared}]
      - conditions: [{condition: trigger, id: failed}]
        sequence:
          - action: input_boolean.turn_off
            target: {entity_id: input_boolean.printer_plate_clear}
          - action: notify.NOTIFY
            data:
              title: ❌ Print failed
              message: >-
                {{ states('sensor.PREFIX_task_name') }} failed at layer {{ states('sensor.PREFIX_current_layer') }}/{{ states('sensor.PREFIX_total_layer_count') }} ({{ states('sensor.PREFIX_print_progress') }}%). Stage: {{ states('sensor.PREFIX_current_stage') }}.{% set n = state_attr('sensor.printer_queue', 'next') %}{{ ' Clear the plate, next up: ' ~ n ~ '.' if n else ' Clear the plate when you can.' }}
              data:
                tag: bambu_print
                group: bambu
                push: {interruption-level: time-sensitive}
                actions: [{action: PRINTER_PLATE_CLEARED, title: Plate cleared}]
      - conditions: [{condition: trigger, id: hms}]
        sequence:
          - delay: {seconds: 5}
          - variables:
              hms_count: "{{ state_attr('binary_sensor.PREFIX_hms_errors', 'Count') | int(0) }}"
              hms_error: "{{ state_attr('binary_sensor.PREFIX_hms_errors', '1-Error') or 'Printer reported an error' }}"
              hms_code: "{{ state_attr('binary_sensor.PREFIX_hms_errors', '1-Code') or '' }}"
              hms_wiki: "{{ state_attr('binary_sensor.PREFIX_hms_errors', '1-Wiki') or '' }}"
          - action: notify.NOTIFY
            data:
              title: "{{ '⏸️ Print paused' if is_state('sensor.PREFIX_print_status', 'pause') else '⚠️ Printer warning' }}"
              message: >-
                {{ hms_error }}{{ ' (+' ~ (hms_count - 1) ~ ' more)' if hms_count > 1 else '' }} — {{ states('sensor.PREFIX_task_name') }}, layer {{ states('sensor.PREFIX_current_layer') }}/{{ states('sensor.PREFIX_total_layer_count') }}.{{ ' [' ~ hms_code ~ ']' if hms_code else '' }}
              data:
                tag: bambu_alert
                group: bambu
                url: "{{ hms_wiki }}"
                push: {interruption-level: time-sensitive}
      - conditions: [{condition: trigger, id: paused}]
        sequence:
          - delay: {seconds: 5}
          - if:
              - condition: state
                entity_id: binary_sensor.PREFIX_hms_errors
                state: "off"
              - condition: not
                conditions:
                  - condition: state
                    entity_id: sensor.PREFIX_current_stage
                    state: paused_user
            then:
              - action: notify.NOTIFY
                data:
                  title: ⏸️ Print paused
                  message: >-
                    {{ states('sensor.PREFIX_task_name') }} paused at layer {{ states('sensor.PREFIX_current_layer') }}/{{ states('sensor.PREFIX_total_layer_count') }}. Reason: {{ states('sensor.PREFIX_current_stage') | replace('_', ' ') }}.
                  data:
                    tag: bambu_alert
                    group: bambu
                    push: {interruption-level: time-sensitive}
      - conditions: [{condition: trigger, id: [plate_cleared, print_started]}]
        sequence:
          - action: input_boolean.turn_on
            target: {entity_id: input_boolean.printer_plate_clear}
```

**3D Printer - Auto-start countdown** (only with the print bridge): the app fires
`printer_share_autostart` events; this turns them into a push with a Cancel button.

```yaml
alias: 3D Printer - Auto-start countdown
mode: parallel
max: 10
triggers:
  - {trigger: event, event_type: printer_share_autostart, event_data: {phase: countdown}, id: countdown}
  - {trigger: event, event_type: printer_share_autostart, event_data: {phase: cancelled}, id: cancelled}
  - {trigger: event, event_type: printer_share_autostart, event_data: {phase: sent}, id: sent}
  - {trigger: event, event_type: mobile_app_notification_action, event_data: {action: PRINTER_AUTOSTART_CANCEL}, id: cancel_tapped}
actions:
  - choose:
      - conditions: [{condition: trigger, id: countdown}]
        sequence:
          - action: notify.NOTIFY
            data:
              title: "⏵ Auto-start in {{ trigger.event.data.seconds }} s"
              message: "{{ trigger.event.data.title }} starts by itself (plate clear, printer idle). Tap Cancel to stop it."
              data:
                tag: bambu_autostart
                group: bambu
                push: {interruption-level: time-sensitive}
                actions: [{action: PRINTER_AUTOSTART_CANCEL, title: Cancel, destructive: true}]
      - conditions: [{condition: trigger, id: cancelled}]
        sequence:
          - action: notify.NOTIFY
            data:
              title: Auto-start cancelled
              message: >-
                {{ trigger.event.data.title }} stays first in the queue{{ ' (' ~ trigger.event.data.reason ~ ')' if trigger.event.data.reason is defined and trigger.event.data.reason else '' }}.
              data: {tag: bambu_autostart, group: bambu}
      - conditions: [{condition: trigger, id: sent}]
        sequence:
          - action: notify.NOTIFY
            data:
              title: "⏵ Auto-start: sending"
              message: "{{ trigger.event.data.title }} is being sent to the printer by the PC."
              data: {tag: bambu_autostart, group: bambu}
      - conditions: [{condition: trigger, id: cancel_tapped}]
        sequence:
          - action: input_button.press
            target: {entity_id: input_button.printer_auto_start_cancel}
```

## 7. On the PC or Mac (optional)

Clone this repository, copy `local.example.json` to `local.json` and fill it in.
Then `tools/pshare/pshare.py` (comments, queue, spools from a Claude session),
the print bridge (▶ prints through Bambu Studio: `bridge/install.ps1` on Windows,
`bridge/install_mac.sh` on a Mac, see `bridge/README.md`) and
`tools/mirror_print_files.ps1` (shared print files, Windows) work for your Home Assistant.
On a Mac, mount the `config` and `share` shares in Finder (Go → Connect to Server →
`smb://<HA address>/config`, then `.../share`) and add them to Login Items: the
tools read the token from `/Volumes/config`, print files are on `/Volumes/share`.

**Print files (2.10)**: everything ▶ prints lives on Home Assistant's `share`, in
the folder named by the option `print_folder` (default `print_jobs`, created by the
first file). `pshare.py queue add ... --file <local .3mf>` copies a file there; the
app reads it itself (details, previews, re-prints also find the downloads in
`printer_files`). Any computer that runs the print bridge and has the share
mounted can print: run it on more than one if you like (the page lists each).
Moving from another printer app: `tools/import_app/import_app.py`.

**MakerWorld links (2.11)**: a link pasted in Up next downloads the profile's project
to `<print_folder>/makerworld/<profile id>/` (one file per plate, removed a day after
no queue item uses it), when the profile is made for your printer: option
`printer_model`, as MakerWorld names it (default `P2S`; e.g. `X1C`, `P1S`, `A1`).
The download uses the Bambu Lab integration's cloud login, so it needs the
integration signed in to Bambu Cloud (not LAN mode). A design with no profile for
your printer: the profile for another printer is downloaded and the print bridge
(1.6.6+) converts its copy with its own Bambu Studio's presets, as switching the
printer in Studio does (2.11.2); a profile Studio can't convert is refused with
the reason. Colours picked on the page are
written to a copy in `<print_folder>/.colors/` when a bridge takes the print.

**Files sent from the page (2.13)**: people with the permission "Send .3mf files to
the queue" (Account → the person; admins have it) can add a Bambu Studio project in
Up next. It is stored in `<print_folder>/uploads/<id>/`, without any G-code that was
inside, and prints only after someone who may start prints presses OK on its row.
Removed a day after no queue item uses it. The app writes nothing else on the share.
