<p align="center">
  <img src="docs/assets/readme-hero.svg" alt="musehive — A home for your agent swarm. Python 3.11+, zero dependencies, local-first." width="1200">
</p>

<h1 align="center">musehive</h1>

<p align="center">
  <strong>Your swarm. One hive.</strong><br>
  A zero-dependency local live swarm console and setup wizard for AI coding agents<br>
  (Claude Code, Codex, Devin). One Python process, no pip install, no frontend build.<br>
  Python 3.11+ and nothing else.
</p>

<p align="center">
  <a href="https://musetee.org/musehive/demo/"><img src="https://img.shields.io/badge/%F0%9F%90%9D_LIVE_DEMO-watch_the_bees_fly%2C_no_install_needed-e05d44?style=for-the-badge" alt="Live demo: watch the bees fly, no install needed"></a>
  <a href="https://youtu.be/dJH0DyvIX4U"><img src="https://img.shields.io/badge/%E2%96%B6_DEMO_VIDEO-77s_walkthrough_on_YouTube-FF0000?style=for-the-badge&logo=youtube&logoColor=white" alt="Watch the 77-second demo video on YouTube"></a>
</p>

<p align="center">
  <a href="https://musetee.org/musehive/demo/"><b>▶ Live demo</b></a> ·
  <a href="https://youtu.be/dJH0DyvIX4U"><b>🎬 Demo video</b></a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="#inside-the-live-hive-cockpit">The cockpit</a> ·
  <a href="#setup-profiles">Profiles</a> ·
  <a href="#api">API</a> ·
  <a href="docs/remote.md">Remote access</a>
</p>

| Bring a machine online | See the swarm | Keep control |
| --- | --- | --- |
| Guided checks and setup you can copy. | Pixel bees with roles, models, boards and states. | Read-only by design — nothing is started, stopped or messaged. |

## Inside the Live Hive Cockpit

<p align="center">
  <a href="https://musetee.org/musehive/demo/"><img src="docs/assets/demo.gif" alt="Animated musehive hive cockpit: a breathing Needs-You dock, quota fuel bars, board progress pills and live pixel bees fluttering in their chambers — click for the live demo" width="1220"></a>
</p>
<p align="center">
  <img src="docs/assets/musehive-cockpit.png" alt="Full musehive hive cockpit page: chambers for working, needs-you and resting pixel bees" width="720">
</p>

*Captured from `musehive --demo` — a clearly labeled example hive: crowned queen
coordinator, fluttering live bees, Needs-You dock, boards strip and fuel bars.
Live bees bob and flutter their wings; stale or recorded bees honestly keep
still.*

Switch to **Swarm roster** and the hive starts breathing. What you get today:

- **Bilingual UI (`EN / 中文`)** — defaults to English with an instant `EN / 中文`
  toggle in the top bar (persisted in `localStorage`, or via `?lang=en` / `?lang=zh`),
  translating the setup wizard, cockpit telemetry, model pool, detail drawer, and
  demo snapshot in place.
- **Needs You dock** — an amber breathing strip across the top, fed cross-source:
  herdr pane labels/statuses and queen-board hard gates (`blocked` blocks at the
  live generation). When a source is not connected the dock says exactly what is
  unverifiable instead of pretending all is calm.
- **Crowned Queen Coordinator** — board `queen` check-ins become coordinator
  bees. Check-ins from several boards that share an identity
  (`(machine, pid)`, `session` or `pane`) aggregate into **one** crowned bee
  listing every board (`Queen · #1 #2` / `蜂后 · #1 #2`). The crown is claimed live only via an
  explicit key or a strict `(machine, pid, started_at)` match — a process that
  started *after* the check-in is a reused PID and the crown is refused. No live
  match → an honest resting queen (`Queen session is not running locally or has left`), never a fake
  working one.
- **Living Pixel-Bee Chambers** — Working / Waiting / Resting. Wings flutter only
  on fresh live observations; recorded board entries and stale records keep
  still. Click any bee or board block pill for a read-only Detail Drawer.
- **Load & IO Pulse Bar** — CPU load vs. the gate limit and IO pressure, the same
  rules the dispatch gate uses.
- **Vendor Quota Fuel Bars** — per-vendor remaining windows with the vendor's own
  sample timestamps, plus **Boards Progress Strip** — one card per queen board
  with per-block state pills.

## Static demo

A zero-dependency, no-backend snapshot of `musehive --demo` lives in
[`docs/demo/index.html`](docs/demo/index.html) — the same cockpit, replayed
from an embedded `DEMO_JSON` payload instead of a live server. To publish it on
GitHub Pages: repo Settings → Pages → Deploy from a branch → `main` / `docs`,
then open the site's `demo/` path. Regenerate the snapshot any time with
`make demo` (or `python3 tools/make_demo.py` where make is absent).

## Architecture

**One Python process. Zero dependencies.** `hive.py`'s `HiveCache` gives every
source its own TTL and single-flight lock over two thread pools:

- **fast lane** — local processes (start times via `/proc`/`ps` for the
  anti-PID-reuse check), gate reading, herdr panes, session records;
- **slow lane** — vendor quota, config, plugin discovery, and the
  `board_fold.py --json` queen-board fold at 25 s TTL.

Refresh is lazy: a source re-reads only when the API is asked after its TTL
expired — hidden tabs cost zero upstream calls. The page polls
`GET /api/hive` every 3 s only while visible (`If-None-Match` → semantic ETag
304 skips the redraw), pauses when the tab hides, and a failed upstream keeps
its last good value with the original `observed_at`. It listens on `127.0.0.1`
only, behind a per-launch token (`?token=…` / `X-Wizard-Token`), and emits a
strict allowlist: no argv, prompts, paths, machine names or backend handles.
Animations respect reduced-motion preferences.

## Quick start

From a fresh clone, install the `musehive` command once:

```sh
gh repo clone musetee/musehive
sh musehive/scripts/install-launcher.sh   # writes ~/.local/bin/musehive
musehive
```

Or skip the launcher and run the wizard straight from the checkout:

```sh
python3 wizard.py
```

### What a fresh install shows

musehive runs standalone: it lists the agent CLI processes it finds
(`claude`, `codex`, `devin`) as live bees, and labels every missing
source honestly instead of pretending all is calm. Pair it with the
companion swarm orchestrator [`musetee/muse-swarm`](https://github.com/musetee/muse-swarm)
(plus optional built-in scripts `scripts/quota.py`, `scripts/model_pool.py`,
`scripts/project_status.py`, `scripts/boss_todo.py`, and `scripts/hive_up.py`) to light up the full
cockpit — project status overview, boss to-do link, Needs-You dock, queen boards, quota fuel bars, and model-pool
status — automatically with zero changes required here.

One hive at a time: a running wizard records its address in
`$XDG_STATE_HOME/musehive/server.json` (mode 0600 — it holds the token).
Launching again prints that address and exits; `--new` skips the check.
Ctrl+C or `musehive --stop` stops it — either way the shutdown touches only
the console's own HTTP process, never an agent.

### CLI options

```sh
musehive                       # prints http://127.0.0.1:8765/?token=... and opens your browser
musehive --port 9000           # try another port first; a busy port falls back to a free one
musehive --no-open             # print the tokenized address only
musehive --demo                # clearly labeled demo hive: crowned queen, boards, fuel bars
musehive --roster /path/to/sessions  # read-only session JSON directory or file
musehive --profile lite        # force the bundled Swarm Lite checklist
musehive --profile full        # force the external Full MuseOS checklist
musehive --steps /path/to/steps.toml # your own checklist; wins over --profile
musehive --new                 # start another wizard even if one is already running
musehive --stop                # stop the running console; refused while a setup step runs
```

## Updating

Three steps on any machine that already runs a checkout:

```sh
git -C ~/musehive pull --ff-only origin main   # your checkout path
musehive --stop                                                      # or the page's Stop console
musehive                                                             # restart; the tokenized URL changes every start
```

The `musehive` launcher calls the checkout, so no reinstall step is needed —
only refresh it after a clone (`sh scripts/install-launcher.sh`). A console
started before `--stop` existed answers `musehive --stop` with a refusal
instead of stopping: signal its recorded pid by hand once (`server.json`
holds it), and every later version stops cleanly. An old browser tab never
reconnects — the token is per start, by design.

The same three steps work over ssh on another machine:

```sh
ssh <host> 'cd ~/musehive && git pull --ff-only origin main'
ssh <host> '~/.local/bin/musehive --stop'
ssh <host> 'nohup ~/.local/bin/musehive --no-open --port 8765 \
  > ~/.local/state/musehive/musehive.log 2>&1 &'
ssh <host> 'cat ~/.local/state/musehive/server.json'   # prints the new URL
```

Swarm skills are a separate update line: `my-rules safe-update` where
my-rules is installed.

## Setup profiles

The badge in the top bar shows which checklist is active and who updates it.
musehive works standalone out of the box for Claude Code / Codex / Devin local
processes and system load; skills packs, `herdr`/`my-rules`, quota panels and
queen boards plug in incrementally when present.

**Swarm Lite** — bundled default (`install.sh --pack swarm`), the public
checklist in `steps.toml`: Python 3.11+ and git, one agent CLI, the swarm
skills pack in a client skills folder, and the `musehive` launcher. The skills
step's **Run** installs from a local pack checkout; point it there with
`MUSEHIVE_SKILLS_DIR=/path/to/skills`.

**Full MuseOS** — external profile (`my-rules safe-update`), a machine's bigger
private checklist living outside this repository. `auto` (the default) selects
it only when a profile file exists — `~/.config/museos/musehive-steps.toml` or
`~/.config/musehive/profile.toml` — otherwise it stays on Swarm Lite.
`MUSEHIVE_FULL_STEPS` points resolution at a different file; `--steps <file>`
wins over everything and badges as a custom checklist.

## API

All endpoints are local-only and token-guarded; `/api/hive` additionally honors
`If-None-Match` and `?force=1`.

| Endpoint | What it answers |
| --- | --- |
| `GET /api/status` | checklist rows, active profile, overall readiness |
| `POST /api/run/<step>` | stream a declared setup command (SSE; serialized, one at a time) |
| `POST /api/shutdown` | stop the console itself: `{"stopped": true}` then a clean exit; 409 while a step runs |
| `GET /api/hive` | the live cockpit payload: bees, needs_you, boards, gate, quota, config, plugins, coverage, per-source status |
| `GET /api/hive/plugin/<id>` | manual expansion of one discovered `hive 1` plugin panel |
| `GET /api/roster` | the session-record roster snapshot |

Session records are read by default from `$XDG_STATE_HOME/my-rules/sessions/*.json`;
they are recorded snapshots, never live heartbeats. Malformed or unreadable
sources report an honest error — demo data is never silently substituted, and
`--demo` is always clearly labeled.

## Remote access (phone / Tailscale + SSH + herdr)

Guides and helper scripts kept from v1:
- [docs/remote.md](docs/remote.md) · [docs/remote-from-wsl.md](docs/remote-from-wsl.md) · [docs/remote-from-linux.md](docs/remote-from-linux.md)
- `scripts/ssh-host.sh` · `scripts/herdr-hooks.sh`

## Optional: project status overview

`scripts/project_status.py` keeps a one-line status per project in one GitHub issue and shows each project in its own card at the top of the cockpit, right beside the link to your GitHub boss to-do issue.
Point it at the issue with `MUSEHIVE_PROJECTS_ISSUE=<owner>/<repo>#<n>` or one line in `~/.config/swarm-hive/projects`; unset, the source is simply unavailable.
Agents update in place with `python3 scripts/project_status.py set <project> [--state active|review|blocked|done|paused] [--url <link>] <one-line summary>` and remove with `rm <project>`; you can also edit lines directly on GitHub.
To remove it, delete `scripts/project_status.py` and `test_project_status.py`.

## Optional: boss action queue

`scripts/boss_todo.py` keeps the things only you can do in one GitHub issue and surfaces a compact `Boss to-do (N) ↗` (`老板待办 (N) ↗`) link at the top of the cockpit instead of duplicating every line from GitHub.
Point it at the issue with `MUSEHIVE_TODO_ISSUE=<owner>/<repo>#<n>` or one line in `~/.config/swarm-hive/todo`; unset, the source is simply unavailable.
Agents add with `python3 scripts/boss_todo.py add --key <key> [--min 15] [--url <link>] <title>`; you tick the box on GitHub when done.
`add` and `sync` move ticked items to a monthly archive comment and fold items untouched for 7 days; the page itself only reads.
To remove it, delete `scripts/boss_todo.py` and `test_boss_todo.py`.

## Optional: model pool viewer

`scripts/model_pool.py` adds a read-only `Model pool` (`模型池 · Model pool`) card to the cockpit: the pools the swarm uses and the ones it leaves unused, each with its locked model, its roles and a live state read from the quota card.
Two pools of one vendor (the AGY Gemini and Claude/GPT pools) each read only their own quota windows; a pool without a reading of its own shows `Unknown` (`未知`), never its sibling's number.
Click a pool's icon or name to open the vendor's own usage or billing page in a new tab; only `https://` addresses become links, checked once by the script and once more by the page.
It reads the same optional file as the swarm router, `~/.config/swarm-hive/model-pool.json` (`MUSEHIVE_MODEL_POOL` or `--config <path>` point elsewhere), by the router's rules: cooldown floors default to 5% / 5%, and `id`, `client`, `family` and `roles` must be non-empty strings.
The built-in public defaults show only when no path was named and the default file does not exist; a named path that is missing, an unreadable file and a malformed file all show as an error instead of a guess.
The page never learns where the file is: the source is shown as one of `config`, `builtin` or `demo`, and an error names a pool by position and a field by name (`pools[0].enabled …`), never a path or a value from the file.
Check it from a shell with `python3 scripts/model_pool.py [--hive-json]`; nothing in it writes.
To remove it, delete `scripts/model_pool.py` and `test_model_pool.py`.

## Optional: GPU status strip

`scripts/gpu_status.py` adds a read-only `GPU status` (`GPU 状态 · GPUs`) strip under the project cards: one card per GPU with VRAM, utilization and its gpu-registry owner, joined from `nvidia-smi` and the `gpu*.json` lock files.
A busy GPU with no lock shows red as `UNREGISTERED` (`未登记占卡`); a lock on an idle GPU for 10 minutes or more shows amber as `CLAIMED · IDLE` (`已锁低载`).
It reads `~/.config/swarm-hive/gpus.json` (`MUSEHIVE_GPU_CONFIG` or `--config <path>` point elsewhere): `{"version": 1, "busy_mem_mib": 4000, "busy_util_pct": 20, "hosts": [{"id": "lab-gpu-a", "label": "Lab GPU A", "transport": "local" | "ssh_linux" | "ssh_windows", "ssh_host": "<alias>", "registry_dir": "<dir>", "timeout_s": 6}]}`; with no file the strip stays hidden.
SSH runs with `BatchMode=yes` and never through a local shell; the page never sees an ssh alias, a directory or raw error text, only fixed reason codes.
Check it from a shell with `python3 scripts/gpu_status.py list [--hive-json] [--demo]`; nothing in it writes.
To remove it, delete `scripts/gpu_status.py` and `test_gpu_status.py`.

## Test it

```sh
python3 -m unittest discover -p "test_*.py" -v
```

## Files

`wizard.py` (server) · `index.html` (page) · `swarm.py` (read-only roster) · `hive.py`
(live telemetry cache + collectors) · `steps.toml` (Swarm Lite checklist) ·
`scripts/install-launcher.sh` (`~/.local/bin/musehive`) · `test_*.py` (tests) ·
`docs/remote*.md` · `docs/assets/` · `scripts/`

The [hive icon](docs/assets/hive-icon.svg) and [README banner](docs/assets/readme-hero.svg)
are self-contained SVGs in the console's pixel-bee palette. No external fonts,
scripts, or image services.

## License

MIT — see [LICENSE](LICENSE).
