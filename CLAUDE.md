# Sir prints-a-lot (code name Printer Share)

A Home Assistant app that shows a Bambu Lab printer (built on a P2S + AMS) to
family and friends without HA accounts: camera, status, history, costs,
filament, the "Up next" queue, printing from the queue (via the PC bridge),
users and permissions.

One public GitHub repository, used by more than one household: every install
runs the same code from it. What differs per install lives in the app's
**options** (Configuration tab) and, on each PC, in the git-ignored
`local.json` (see `local.example.json`) and `CLAUDE.local.md` (that owner's own
setup and rules: read it too when it exists). Never write one household's
addresses, entity ids, names or paths into tracked files.

It's a **personal family-and-friends project**, never sold: keep logins long
(sliding sessions, nobody nagged to re-login) and features practical, not
enterprise-grade. End goal: a PWA that replaces Bambu Handy, with the printer
in LAN-only mode (not started; see "Later").

## Layout

| Path | What |
|---|---|
| `repository.yaml` | Makes this repo an HA app repository (Settings → Apps → Repositories) |
| `printer_share/` | The HA app (config.yaml, Dockerfile, app/). HA builds it on the device |
| `printer_share/app/server.py` | aiohttp server: auth middleware, routes, auto-start, bridge API, go2rtc proxy. Its docstring lists every endpoint |
| `printer_share/app/auth.py` | Users, roles, permissions, sessions, activity log (MariaDB) |
| `printer_share/app/db.py` | MariaDB bootstrap (own `printer_share` db + user via the Supervisor `mysql` service) + schema |
| `printer_share/app/printfiles.py` | Print files on HA's share (2.10): the app reads `/share/<print_folder>` and `/share/printer_files` itself (details, previews, re-print matches); queue items name share paths |
| `printer_share/app/makerworld.py` | MakerWorld links: design details, which profile (printer, plates), the profile download with the Bambu Cloud token (2.11) |
| `printer_share/app/mwfiles.py` | Studio projects the app writes (2.11): one plate of a multi-plate project (`split`), a recoloured copy (`recolor`) |
| `printer_share/app/stores.py` | Notes, favourites, deleted runs, queue, events, projects, spools (+ swap checks), nozzles (MariaDB-backed stores) |
| `printer_share/app/eta.py` | Up next "all done" (2.5): back to back and realistic, learned from the history (pure functions) |
| `printer_share/app/plate.py` | Plate washes (2.7): since-the-last-wash stats, due rules, reminders, the HA button, `sensor.printer_plate` |
| `printer_share/app/orders.py` | Orders (2.8): every purchase with its lines (filament, printer, hotends, accessories), prices, VAT, shipping, rate; landed prices, price history; arrival seals spools + updates the price table |
| `printer_share/app/swaps.py` | Swap questions (2.3): page box under the AMS, phone pushes with answer buttons, nozzle "swapped to N2?" |
| `printer_share/app/history.py` | Print history (local recorder + Bambu Cloud), costs, filament report, `sensor.printer_history`, imports (2.6) |
| `printer_share/app/www/` | index (app.js, drawer.* = the tabbed Filament / Costs / Orders / Accessories drawer, charts.*), login, account (account.*), PWA files |
| `bridge/` | Print bridge on Windows PCs and Macs, more than one at once (1.6: tray / menu-bar app; copies the item's file from HA's share, opens Bambu Studio, slices, sends; camera plate check). `share_files.py` = the share from a computer (also pshare's). Studio drivers: `studio_job.ps1` (Windows UI Automation), `studio_mac.py` (macOS Accessibility). See `bridge/README.md` |
| `tools/pshare/pshare.py` | CLI for Claude sessions: comments, queue, spools, nozzles, swap questions, plate washes (token, LAN only, never prints) |
| `tools/import_app/import_app.py` | Export another printer app's data, import it into a fresh install (2.6) |
| `tools/mirror_print_files.ps1` | Mirrors a PC folder's *.3mf/*.stl to the HA share for downloads |
| `docs/ha-setup.md` | Everything an install needs around the app in HA (integration, MariaDB, helpers, camera, automations) |
| `tests/` | `run_tests.ps1` (throwaway MariaDB on :3399), `test_auth.py`, `test_ledger.py` (spool ledger), `test_plate.py` (plate washes), `test_nozzles.py`, `test_swaps.py`, `test_projects.py`, `test_eta.py`, `test_print_files.py` (share files, several bridges), `test_import.py`, `test_orders.py`, `test_bridge_mac.py` (bridge on macOS, no DB), `test_mwfiles.py` (MakerWorld downloads, plates, colours), `preview.py` |

## Working rules

- **Never press ▶ / start a print**, never switch auto-start on: that's the printer owner's decision (the API refuses the token anyway).
- **Viewers read the page**: no private details (names, gifts, photos) in comments, queue titles, project names or anything shown on it.
- **Don't test on live data**: no real adds or edits through the live API to "try" something. Use `tests/run_tests.ps1` or instantly reverted toggles.
- **Slug stays `printer_share`**. Renaming it makes HA see a new app and loses `/data` (options; the DB password in `db.json` is recreated, the MariaDB data stays). Only the display name (and the option `site_name`) is "Sir prints-a-lot".
- **Per-install values are options, not code** (2.6): `site_name`, `currency`, `public_url`, `notify_service`, entity ids (`power_entity`, `plate_entity`, ...). New option = add it to `config.yaml`'s schema (HA drops unknown options) and to `docs/ha-setup.md`.
- Clean up after yourself: remove code, entities or automations your change made obsolete, in the same task.
- **Spool grams left = the ledger** (2.1): start weight − grams the history charges to the spool + corrections. The AMS `remain` is only a hint (it resets when the AMS re-reads a tag). Weighed a spool: `pshare.py spool set S2 --left 510`; a print used other grams than counted (failed, printed air): `pshare.py grams <id> <g>`.
- **Nozzles (2.2)**: every nozzle has an id (N1..); a print counts to the nozzle on the printer at its start. Installs are recorded only by people: `pshare.py nozzle install N2 [--from ISO]` (mistake: `nozzle undo`). HA's `nozzle_size` is never trusted to switch: it sweeps 0.2/0.4/0.6/0.8 whenever Bambu Studio talks to the printer, so the app only flags a difference that lasted 2 h.
- **Swap questions (2.3)**: whatever the app decides on its own (an RFID tag bound to a spool, a guess, "which spool?", a spool taken out, a 2 h nozzle difference that only one spare fits) becomes a question the owner answers on the page (under the AMS, `spools.manage`) or from the phone push (option `notify_service`, buttons come back as `mobile_app_notification_action` `PSHARE_<id>_<answer>` over HA's WebSocket). Spools carry a written label (S21) that should match: correcting a binding moves the RFID tag. Claude: `pshare.py swaps` / `swap c12 ok|S21|storage|empty|dismiss` / `swap nz yes|no`; don't answer for the owner unless they said what's on the label.
- **Projects (2.4)**: plates that belong together. A queue item names one (`--project "<name>"`, or 📁 on the page); its prints join it by themselves when they print (`History._link_projects`, matched by start time), or by hand from a print's ✎ box. Project names are public (viewers see them), unlike a queue item's `session`. A print taken out by hand is stored as `''` so the automatic link leaves it alone; a project nothing points to any more is removed. Up next folds consecutive plates of one project (the folded state is per device); the history folds a project's prints into one row with its own ★.
- **Up next estimate (2.5, `eta.py`)**: "back to back" chains the estimates from the current end; "realistic" scales slicer estimates by the median actual/estimate of finished queue prints (samples kept in kv `eta_samples`, done items leave the queue after 7 days), adds 22 min plate cooling (PLA below ~35 °C) + the median plate change (gaps ≤ 1 h, last 60 days) after every print, and starts prints only in the local hours (HA's time zone) prints were started in the last 60 days. Auto-start only skips that wait when the printer is idle and the plate already marked clear. `sensor.printer_queue` `total_minutes` is unchanged, `realistic_end` added.
- **Plate washes (2.7, `plate.py`)**: a wash is recorded from the page ("Plate washed", perm `print`), `pshare.py plate washed [--at ISO] [--note T]` or a press of `input_button.printer_plate_washed` (option `plate_washed_entity`; the last press seen is in kv `plate_button_seen`). "Since the last wash" (plates, print hours, failed) comes from the history; adhesion pauses and failures with their layer are in `plate_events`. Due = options `plate_wash_hours` / `plate_wash_plates` reached (a guess, not a Bambu rule) or a failure / spaghetti-adhesion pause in the first 5 layers; the page turns amber and ▶ asks with a warning, never blocks. Pushes (each once per wash, kv `plate_reminders`): "due" when a print ends, "wash before resending" at once after an early failure/pause. No wash recorded = nothing due. A wrong or test wash: `pshare.py plate delete W3`.
- **Orders (2.8, `orders.py`)**: every purchase as on the receipt (shop, order no., placed/arrived, currency + rate to the install currency, subtotal/discount/shipping/VAT/credit/total/paid, each line's qty, list price, discount, price, gift/refill, linked spools `S..` or nozzles `N..`), kinds filament/printer/hotend/accessory/part/other. Everyone logged in sees them (Filament drawer: Orders, Past prices). Record with `pshare.py order add FILE.json [--make-spools]` (creates the missing spools of filament lines), `order arrived O4 [--at]` when the parcel is here (on-order spools → sealed, price-table purchases with `"order": "O4"` → arrived). **Never store names, addresses or phone numbers** from a receipt. The price table (`filament_prices.json`) stays the source of per-kg costs; its purchases name their order.
- **Imports (2.6)**: `tools/import_app` brings another printer app's history photos, failed prints' progress, comments, stars, spools and prices into a fresh install. Prints land as local records (`History.import_local`, token-only `POST /api/admin/import/print`) that join the Bambu Cloud entries by start time; spools and prices are only written when the install has none.
- **Thumbnails** live in `/config/printer_share/thumbs` (2.6, moved from `/data/thumbs` once), so they survive reinstalling from another repository.
- **Print files live on HA's share (2.10)**: a queue item's `file` is a share path (`print_jobs/x.3mf`), never a computer's own path (the API refuses those). `pshare.py queue add --file <local .3mf>` copies it to the share (`bridge/share_files.py`: same file reused, another file of that name a queued item uses gets `_2`). The app reads the files itself (`printfiles.py`), so it is ready for LAN mode, where it sends them without a bridge.
- **MakerWorld downloads (2.11)**: a MakerWorld link whose profile is made for the option `printer_model` (default P2S) is downloaded with the Bambu Lab integration's cloud token (`makerworld.download`, not a published API) to `<print_folder>/makerworld/<instance id>/` and split into one single-plate file per plate (`mwfiles.split`), one queue item each, in one project. Profiles for another printer are never downloaded or converted (Studio refuses to send a P1S project to a P2S, tested): they stay reminders with `mw.no_file` saying why. Re-adding the same profile reuses its files (`index.json`); unused profile folders go after a day. Tested in Studio: splitting keeps a plate's pauses and layer heights (they name objects by their position in the model, renumbered).
- **Picked colours (2.11)**: an item's `colors` = `{"<project filament id>": {slot, color, type, name}}`, set from the page (dots of a row with a file, perm `queue.edit`) or `{"op": "colors"}`. Every filament of the item needs a tray, each tray once, no Ext: Studio's send dialog maps one filament per tray by type and colour (tested: recoloured filaments land on their trays; a second filament with the same colour goes elsewhere). When a bridge claims the print, `colored_job` checks the trays still hold that filament (else refused: "pick again") and hands the bridge `<print_folder>/.colors/<item id>/<same file name>` (Studio names the job after the file), the item keeps its file. Bridges need no change.
- **Several bridges (2.10 / bridge 1.6)**: each known by its host name (`BRIDGES` in server.py); any online one that is 1.6+ and reaches the share claims a print (locked; only it may report on it). Heartbeat every 30 s while working; silent 5 min = the print fails. One plate watcher (`plate_watcher()`), notifications only from the bridge on the computer that queued (`session_host`, from pshare's host) or else the watcher. Older bridges get no prints, the page says why.
- Rejected before, don't propose again: uploads between one install's page and another's.

## Release

1. Bump `version` in `printer_share/config.yaml` and **add its entry at the top of "Versions" below, in the same commit** (every release, also a one-line fix): what changed, and what an install has to do after updating, or "nothing to do". Write it for any household: option names, helper ids and steps, never this household's values (addresses, entity prefixes, phone services, names).
2. Run `.\tests\run_tests.ps1`, commit, push to `main`.
3. Each HA: Settings → Apps → Check for updates → Sir prints-a-lot → Update (Claude: `ha_manage_app` `check_updates`, then `update` the installed slug from `ha_get_app`). Then read the app log (`ha_get_logs` source `supervisor`).
4. Check the page (login page 200, `/api/me` 401 without a session) and, where a bridge runs, that `bridge/bridge.log` has no poll errors.
5. Then do the "after updating" steps of every version between the one that install had and the new one, with that install's own ids from its `CLAUDE.local.md`. They change the owner's Home Assistant (helpers, dashboards), so ask the owner first, back up a dashboard before editing it, and skip what they don't want.

## Versions

Newest first. Another install (e.g. a friend's, updated from this same repository) reads this after an update to see what changed and what to set up on its side. Its own choices (which dashboard cards, which phone) stay its own.

- **2.11.0**: MakerWorld links print with ▶, and colours can be picked. A pasted MakerWorld link whose profile is made for your printer (new option `printer_model`, default `P2S`) is downloaded to Home Assistant's share with the Bambu Lab integration's cloud login; a project with several plates becomes one queue item per plate, in one project. A link without a profile whose default profile is for another printer takes the most printed profile for yours. Profiles for other printers stay reminders and say why (Bambu Handy converts them). Click the colour dots of a row with a file to pick the AMS tray for each filament (each tray once); the print bridge then prints a copy in those colours, and refuses with "pick again" if the AMS changed. The app now writes to the share (only `<print_folder>/makerworld` and `<print_folder>/.colors`), so its share mapping is read-write. After updating:
  - update the app (the new version maps the share read-write by itself);
  - optional: set `printer_model` if your printer isn't a P2S (MakerWorld's name: `X1C`, `P1S`, `A1`, ...);
  - downloads need the Bambu Lab integration signed in to Bambu Cloud (it already is when the print history comes from the cloud);
  - the print bridges need no update.
- **2.10.4**: a big live countdown (time left, ticking every second) between the % and the layer count on the status card, sized to fill that space. It counts towards the end-time helper (minute-precise, so it shows "any moment" at zero while the print finishes), stands still in amber while paused, and is hidden when nothing prints. After updating: nothing to do.
- **2.10.3 + Print bridge 1.6.4**: a bridge says whether the `claude` CLI is on its computer. One without it never watches the plate (the camera check asks Claude) while a bridge with it is online, and a session's notifications go to a bridge that can deliver them; the bridge itself skips both instead of retrying. The page's tooltip says "no Claude CLI". After updating: update the app; pull where every bridge runs and restart it.
- **2.10.2 + Print bridge 1.6.3**: a bridge in Dry run (checks everything, never presses Send) leaves prints to a live bridge when one is online, and still takes them when it is the only one. The page's "Print bridge" tooltip marks it "Dry run". After updating: update the app; pull where every bridge runs and restart it (a bridge before 1.6.3 doesn't say it is in Dry run, so it still competes for prints).
- **2.10.1 + Print bridge 1.6.2**: a computer that can't run Studio right now says so in every request, and the app gives it no prints: a Mac whose screen is locked or nobody is logged in (a locked Mac ignores the keys the driver sends Studio, tested). The page's "Print bridge" line shows why. Requests without a computer name no longer show up as a "?" bridge, and the bridge sends its name with the camera frame too. A cut-off text after "Printer" (the plate type on a Mac) is no longer taken for the printer. A Mac bridge only prints while that Mac is unlocked. After updating: update the app; pull where the bridge runs and restart it.
- **Print bridge 1.6.1**: on a Mac, Studio's Slice plate / Print plate aren't visible to Accessibility, so the driver uses Studio's shortcuts sent to its own Studio process (Cmd+R slices, Cmd+Shift+G opens the send dialog, asked until the plate is sliced) and waits for the dialog's texts to fill in. Image descriptions no longer read as warnings, and a label or plate type after "Printer" is no longer taken for the printer. The printer name and the Send button still aren't readable on a Mac, so a Mac bridge refuses every print with "Couldn't read which printer Studio picked" (nothing is sent). Python from python.org, not Homebrew (Local Network permission), see `bridge/README.md` "On a Mac". After updating: pull where the bridge runs and restart it. The HA app is unchanged.
- **2.10.0 + Print bridge 1.6**: print files live on Home Assistant's share and any number of computers can run the print bridge. The app reads the queued `.3mf` files itself from `/share/<print_folder>` (new option, default `print_jobs`) and `/share/printer_files` (details, previews, re-print matches); the bridges' file lists and preview uploads are gone. Any online bridge 1.6+ that has the share mounted takes the next print (claims are locked, only the claimer reports, a bridge silent for 5 min while working fails its print); one bridge watches the plate; a Claude session is told only by the bridge on its own computer. Bridges before 1.6 get no prints (the page's "Print bridge" line says why). Queue items that still name a computer's own file are copied to the share by the bridge 1.6 on that computer. After updating:
  - on every computer that runs the bridge or pshare: pull the repository and restart the bridge (Mac: `launchctl kickstart -k gui/$(id -u)/com.sirprintsalot.bridge`; Windows: the tray icon's Quit, then run the scheduled task "Printer Share - print bridge");
  - make sure each of them reaches HA's `share` share: Windows `\<ha_host>\share` (saved Samba credentials), Mac: Finder → Go → Connect to Server → `smb://<ha_host>/share`, and add it to Login Items (or set `shares.share` in `local.json`);
  - `file_roots` in `local.json` is no longer used (remove it); Claude sessions keep working in their own folders, `pshare.py queue add --file` copies the file to the share;
  - optional: the option `print_folder` if the folder on the share should have another name.
- **Print bridge 1.5.1**: on a Mac, when ▶ fails (Studio didn't open the project, no Slice plate, no send dialog...), the page's message says what Studio showed: window texts without the menu bar, questions attached to a window (`sheet:`), and whether another Bambu Studio was running. The full Accessibility tree is saved as `bridge/probe_fail_<time>.txt` (the last 10 kept). The bridge re-reads Studio's version at every job (Studio updates itself). After updating: pull the repository where the bridge runs and restart the bridge (Mac: `launchctl kickstart -k gui/$(id -u)/com.sirprintsalot.bridge`; Windows: the tray icon's Quit, then run the scheduled task "Printer Share - print bridge"). The HA app is unchanged.
- **2.9.0**: the Filament drawer is split into tabs: Filament (stock, spools, usage), Costs (overview, chart, spending, price per kg, prints), Orders (orders, past prices) and Accessories (nozzles, printer and other non-filament purchases). Each tab has its own link (`#filament`, `#costs`, `#orders`, `#accessories`); chips jump between tabs and flash the row (spool ↔ order line, nozzle ↔ order line, product ↔ stock / past prices, shop → its orders). After updating: nothing to do (dashboard links to `#filament` keep working).
- **2.8.2**: an order line may link more nozzles than its quantity (a hotend kit). After updating: nothing to do.
- **2.8.1**: orders whose invoice is for the full amount and whose discount came off at payment (total = before, paid = after) add up, and the Orders card lists that discount after the total. After updating: nothing to do.
- **2.8.0**: orders (`orders.py`, schema v8, created by itself on start): every purchase with its lines and prices (filament, the printer, hotends, accessories), shown to everyone logged in in the Filament drawer (Orders, Past prices); `pshare.py orders` / `order add|set|arrived|delete`. After updating:
  - optional: record your past orders with `pshare.py order add <file.json>` (fields in `orders.py`'s docstring; no names, addresses or phones), linking the spools you already have (`"spools": ["S9", ...]`) or `--make-spools` for new ones;
  - optional: in `filament_prices.json`, give each purchase `"order": "<O id>"` so `order arrived` marks it arrived.
- **2.7.2**: translucent filament (AMS colour with alpha, e.g. clear PETG `#00000000`) draws see-through on the AMS card instead of black. After updating: nothing to do.
- **2.7.1**: the Up next header wraps under the title on phones. After updating: nothing to do.
- **2.7.0**: plate washes and wash reminders (`plate.py`, schema v7, created by itself on start). After updating:
  - optional: create the helper **Button** "Printer plate washed" → `input_button.printer_plate_washed` (other id: option `plate_washed_entity`); each press records a wash. The page's "Plate washed" button and `pshare.py plate washed` work without it;
  - record the last wash once: `pshare.py plate washed --at <ISO with zone>` (or press the page button right after a wash). Until one is recorded nothing is ever due;
  - options `plate_wash_hours` / `plate_wash_plates` (default 20 / 10, a guess) appear in the Configuration tab; the reminders are pushed through `notify_service` (unset = page only);
  - optional: show `sensor.printer_plate` (state = print hours since the wash; `plates`, `due`, `due_reason` attributes) and the button on a dashboard.
- **2.6.1**: go2rtc's camera player scripts ship with the app (fixes "player not ready"). After updating: nothing to do.
- **Print bridge 1.5**: the bridge runs on a Mac too (`bridge/README.md`). After updating: on a PC, nothing to do; pull the repository where the bridge runs.
- **2.6.0**: first version from this public repository; per-install options (`site_name`, `public_url`, entity options), imports from another printer app (`tools/import_app`). After updating from a local copy: follow `docs/ha-setup.md`.

## Auth (2.0)

- The Configuration-tab login is the built-in admin (id 0, optional option `admin_name`). Everyone else is in `users`.
- Roles viewer / queue / operator / admin are presets of the perms `history.annotate`, `queue.edit`, `print`, `history.manage`, `spools.manage`, `control` (reserved for LAN mode) and `users.manage`. Per-user ticks are stored as deltas.
- Enforced in `server.py` `ROUTE_PERMS` + `queue_op` per op. The page hides controls from `/api/status` → `me`.
- Sessions: cookie `ps_sid`, 400-day max-age re-sent on use, a device unused for 365 days logs in again. Disable, password reset or log out ends sessions at once.
- The pshare/bridge token (`/config/printer_share/bridge_token.txt`, LAN only, never through Cloudflare) has fixed perms. Only it may set a queue item's `file`/`session`, and only it may import (`/api/admin/*`).

## Home Assistant pieces this relies on

See `docs/ha-setup.md`: the Bambu Lab integration (signed in to Bambu Cloud), MariaDB, Samba, the helpers `input_boolean.printer_plate_clear`, `input_boolean.printer_auto_start`, `input_button.printer_auto_start_cancel`, the template `sensor.p2s_end_time_stable`, `camera.p2s_shared` (Generic Camera reading this app's go2rtc re-stream `rtsp://127.0.0.1:18556/printer`), an optional smart plug, the automations "3D Printer - Notify print finished or failed" and "3D Printer - Auto-start countdown". Published by the app: `sensor.printer_history`, `sensor.printer_queue`; thumbnails copied to `/config/www/print_history`. Files on HA: `/config/printer_share/` (`filament_prices.json`, `bridge_token.txt`, `thumbs/`, `export/`).

## Later (not now, owners' call)

LAN-only + Developer Mode: the app sends prints itself (FTPS + MQTT; the project's 3MFs are already sliced). It loses Handy, cloud history details and Studio's filament check. PWA with Web Push to replace Handy notifications.
