# SysPulse

A modern, native Linux desktop **Resource Monitor** built with Python 3 +
PyQt6 + psutil. All charts (sparklines, area charts, per-core bars, stacked
memory bar, link pill) are hand-drawn with **QPainter** — zero extra
dependencies beyond PyQt6 and psutil.

## Features

- **Overview** — 2×3 glass stat-card grid (CPU, RAM, GPU, VRAM, RX, TX),
  live link-stability pill, top-8 processes.
- **CPU** — per-core utilization bar grid, large smooth area chart
  (frequency + load average), sortable process table (default: CPU %) with
  live search and terminate/kill with confirmation.
- **RAM** — used/cache/free/swap stacked breakdown bar, history chart,
  sortable process table (default: RAM %).
- **GPU & VRAM** — RTX hero card (temp, power vs TDP, util, VRAM bar, fan,
  SM clocks, P-state), dual area charts, GPU process table sorted by VRAM
  (via `nvidia-smi`, throttled + cached).
- **Network & Link** — big negotiated-link status pill
  (green ≥ 2.5 Gb/s, blue ≥ 1 Gb/s, orange < 1 Gb/s, red = down), dual
  RX/TX area chart, interface selector, error/drop/carrier-change counters.
- **Link log** — searchable live timeline of
  `~/Desktop/network-link-log.txt` (START / INFO / WARN / ALERT events).

Architecture: telemetry runs in a background `SamplerThread`
(`syspulse/collectors.py`) with 60-sample ring buffers per chart, so the Qt
UI thread never blocks. A 220 ms poll timer picks up the latest snapshot.

## Usage

```bash
syspulse                          # normal window, overview tab
syspulse --tab gpu --fullscreen   # jump straight to the GPU tab, fullscreen
syspulse --tab net                # network tab
python3 -m syspulse --tab cpu     # module form from the repo root
```

| Flag | Values | Meaning |
|------|--------|---------|
| `--tab` | `overview` `cpu` `ram` `gpu` `vram` `net` `link` | Tab to open / switch to |
| `--fullscreen` | flag | Start (or switch) in fullscreen |
| `--interval` | seconds (float) | Sampling interval (default 1.0) |

Top bar controls: search/filter box (filters the current tab's tables),
refresh-rate selector (0.5 s / 1 s / 2 s / 5 s), Pause/Resume toggle,
Fullscreen toggle (**F11**).

## Single-instance quick switcher

SysPulse binds a `QLocalServer` (`SysPulse-<uid>`). If it is already
running, launching `syspulse --tab <name> --fullscreen` again **does not
spawn a duplicate window** — it sends the request to the existing instance,
which raises itself to the front and switches straight to that tab.

## Files

```
main.py                        executable launcher (CLI flags)
syspulse/__init__.py           package metadata
syspulse/__main__.py           python3 -m syspulse entrypoint
syspulse/collectors.py         CPU/RAM/GPU/network/link-log collectors
syspulse/widgets.py            QPainter charts, stat cards, pill, QSS theme
syspulse/app.py                main window, tabs, single-instance logic
tests/test_collectors.py       unit tests (unittest)
tests/smoke_ui.py              offscreen Qt smoke test
```

## Installation / integration

- `~/.local/bin/syspulse` — executable wrapper invoking
  `python3 $HOME/AI/Benchmarks/syspulse/main.py "$@"`.
- `~/.local/share/applications/syspulse.desktop` — shows SysPulse in the
  KDE app launcher (KRunner / application menu).
- `~/.local/share/plasma/plasmoids/local.sysstats/contents/ui/main.qml` —
  the KDE top-bar plasmoid's CPU/RAM/GPU/VRAM/Net/Link segments now launch
  `syspulse --tab <name> --fullscreen` instead of the old
  `konsole -e htop/nvtop/btop/link-info-popup` commands. The plasmoid's
  JSON polling (`sysstats-line --json`) and top-bar layout are untouched.
  After editing, restart the shell:
  `systemctl --user restart plasma-plasmashell.service`.

## Tests

```bash
cd ~/AI/Benchmarks/syspulse
python3 -m py_compile main.py syspulse/*.py
python3 -m unittest discover -s tests -p 'test_*.py' -v
QT_QPA_PLATFORM=offscreen python3 tests/smoke_ui.py
```