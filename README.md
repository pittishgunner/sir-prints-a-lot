# Sir prints-a-lot

A Home Assistant app that shows a Bambu Lab printer to family and friends:
live camera, what's printing, history and costs, filament stock, and a shared
"Up next" queue. People log in with their own account; what they can do
depends on their role (watch, queue, print, admin). Made for a P2S with an AMS;
other Bambu printers on the same integration should mostly work.

A personal family-and-friends project, shared as is.

## Install

In Home Assistant: Settings → Apps → App store → ⋮ → Repositories → add this
repository's URL, then install **Sir prints-a-lot**. What it needs around it
(Bambu Lab integration, MariaDB, helpers, camera, automations):
[docs/ha-setup.md](docs/ha-setup.md).

## In this repository

- `printer_share/`: the Home Assistant app (one version for everyone: bump
  `printer_share/config.yaml`'s version, push, and every install sees the update)
- `bridge/`: optional helper on a Windows PC or Mac that sends queued prints through Bambu Studio
- `tools/pshare/`: CLI for Claude sessions (comments, queue, spools, nozzles)
- `tools/import_app/`: bring the data of another printer app over
- `tools/mirror_print_files.ps1`: shared print files from the PC
- `tests/`: `.\tests\run_tests.ps1` (offline, throwaway MariaDB)
- `local.example.json`: each PC's own values (copy to the git-ignored `local.json`)

Working on it: [CLAUDE.md](CLAUDE.md).
