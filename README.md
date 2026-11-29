<p align="center">
  <img src="docs/assets/readme-hero.svg" alt="musehive — A home for your agent swarm. Python 3.11+, zero dependencies, local-first." width="1200">
</p>

<h1 align="center">Your swarm. One hive.</h1>

<p align="center">
  <strong>Get a computer swarm-ready. Give your agents a place to be seen.</strong><br>
  A zero-dependency local live swarm console and setup wizard for AI coding agents (Claude Code, Codex, Devin).<br>
  蜂巢 — the swarm's hive. Formerly <code>agent-console</code>.
</p>

<p align="center">
  <a href="#run-it">Quick start</a> ·
  <a href="#inside-the-hive">See the hive</a> ·
  <a href="#setup-profiles">Profiles</a> ·
  <a href="docs/remote.md">Remote access</a>
</p>

| Bring a machine online | See the swarm | Keep control |
| --- | --- | --- |
| Guided checks and setup you can copy. | Pixel bees with roles, models, and states. | You run setup. The roster only reads. |

**One Python process. No pip install. No frontend build.** Needs Python 3.11 or newer and nothing else.

## Inside the hive

![Pixel-bee swarm roster and setup wizard demo](docs/assets/demo.gif)

_Recorded with `python3 wizard.py --demo` (labeled example roster and read-only local checks)._

| Swarm roster (`--demo`) |
| --- |
| ![Swarm roster with seven colored pixel bees](docs/assets/swarm-roster.png) |

_The setup-wizard screenshot is being re-recorded for the Swarm Lite checklist._

The wizard feels like a new computer's welcome screen: each step turns green when its check passes.
Some steps have a **Run** button; the others give you a command to copy and run yourself.
The roster is a separate, read-only view — it never starts, stops, or messages agents.
When every check is already green the page opens on the swarm; mid-setup it resumes the checklist.

## Run it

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

Options:

```sh
musehive                       # prints http://127.0.0.1:8765/?token=... and opens your browser
musehive --port 9000           # try another port first; a busy port falls back to a free one
musehive --no-open             # print the tokenized address only
musehive --demo                # setup wizard + clearly labeled example bee roster
musehive --roster /path/to/sessions  # read-only session JSON directory or file
musehive --profile lite        # force the bundled Swarm Lite checklist
musehive --profile full        # force the external Full MuseOS checklist
musehive --steps /path/to/steps.toml # your own checklist; wins over --profile
musehive --new                 # start another wizard even if one is already running
```

One hive at a time: a running wizard records its address in `~/.local/state/musehive/server.json`
(`$XDG_STATE_HOME/musehive/` when set; mode 0600, it holds the token). Launching again prints that
address and exits instead of starting a second server, so an agent can run
`musehive --no-open` and hand you the link. If the running one was started with other
options (`--demo`, `--roster`, `--steps`, a different resolved profile), the launch stops and
says so; `--new` skips the check.

It listens on `127.0.0.1` only, requires a per-launch random token (`?token=...` / `X-Wizard-Token`),
and serializes all write runs (one at a time). Ctrl+C stops it.

## Setup profiles

The badge in the top bar shows which checklist is active and who updates it.

musehive works standalone right away to monitor local Claude/Codex/Devin CLI processes and system load; optional skills packs, `herdr`/`my-rules`, quota panels, and queen boards plug in incrementally when present.

**Swarm Lite (bundled default, `install.sh --pack swarm`).** The public checklist in
`steps.toml`: Python 3.11+ and git, exactly one agent CLI (`claude`, `codex`, or `devin` —
one is enough), the swarm skills pack in a client skills folder
(`~/.claude/skills`, `~/.codex/skills`, or `~/.config/devin/skills`), and the `musehive`
launcher. The skills step's **Run** installs from a local pack checkout; point it there
with `MUSEHIVE_SKILLS_DIR=/path/to/skills` (or run its installer yourself —
`install.sh --pack swarm`).

**Full MuseOS (external, `my-rules safe-update`).** A machine's bigger private checklist
lives outside this repository. `auto` (the default) selects it only when a profile file
exists — the first of `~/.config/museos/musehive-steps.toml` or
`~/.config/musehive/profile.toml` — otherwise it stays on Swarm Lite. `MUSEHIVE_FULL_STEPS`
points auto/full resolution at a different file. `--profile lite|full` forces a choice;
`--steps <file>` overrides everything and shows as a custom checklist. External profile
files are trusted local configuration: their `check` commands run every time the wizard
checks status.

## Swarm roster & live hive

Switch to **Swarm roster** for the living hive cockpit: an amber **Needs You** dock, load & IO
telemetry, quota fuel bars, a **看板进度 (Boards)** strip of queen-board block pills, and pixel
bees grouped into Working / Waiting / Resting chambers. Click a bee or a block pill for a
read-only detail drawer; a collapsible panel holds lineup config and `hive 1` plugin cards.
The view polls `GET /api/hive` every 3 s only while visible (`If-None-Match` → 304 skips
redraw), pauses when the tab hides, and never starts, stops, or messages agents.
No frontend packages, external assets, or build step are needed; animations respect
reduced-motion preferences.

`GET /api/hive` is served by `hive.py`'s `HiveCache`: per-source TTL + single-flight locks over
two thread pools — fast (local load/procs, `my-rules fleet` panes, session records) and slow
(`swarm-quota`, `swarm-config`, plugin discovery, and the `board_fold.py --json` queen-board
fold at 25 s TTL). Refresh is lazy: it runs only when the API is asked and a TTL expired, so
hidden tabs cost zero upstream calls. `?force=1` re-arms manually, `If-None-Match` answers 304,
and a failed upstream keeps its last good value + original `observed_at`.

The board source is read-only: `board_fold.py` is looked up next to `hive.py` (override with
`MUSEHIVE_BOARD_FOLD_SCRIPT`) and run as `python3 board_fold.py --json` with a 20 s timeout.
Active board blocks become `source: "board"` bees — **recorded entries, not live heartbeats**
(`animated: false`) — and active `blocked` blocks at the live generation surface in
`needs_you` beside fleet needs. A board bee merges with a pane/session bee only when **both
sides carry the same explicit correlation key** (`claim_token`, `session`, or a `pane` +
matching workspace + generation + a record ≤1 h fresh) — never on name/model/time similarity.
`coverage.boards` reports unconfigured / unreachable / partial / collecting honestly, and in
`--demo` mode the fold is never invoked and only synthetic `example.invalid` links appear.

By default it reads existing `$XDG_STATE_HOME/my-rules/sessions/*.json`
(`~/.local/state/my-rules/sessions` without XDG). These are **recorded snapshots, not live
heartbeats**: `launched` is shown as `launched`, never guessed to mean `working`. Refresh reads
the source again; it does not probe processes or call a CLI. Models and roles missing from the
source are not inferred. Prompts, command arguments, paths, logs and backend handles are omitted.

`--roster` accepts one session JSON object (including exported `my-rules session get TOKEN --json`
output), an array of objects, or a directory of JSON records. A structured roster exported by your
project may supply these display fields:

```json
[
  {"name":"coordinator", "role":"coordinator", "model":"Your reported model", "status":"working"},
  {"name":"scout", "role":"worker", "status":"waiting"}
]
```

`token` can replace `name`; `kind` and `updated_at` are optional. Exported `live.status` takes
precedence over recorded `status`. Unsupported states display `unknown`. Arbitrary Markdown
ledgers are not scraped: they have no reliable activity/model schema. Use a structured JSON
export instead. Nothing is written back to a source or MuseOS. Sources are limited to 200 records
and 1 MiB per file; malformed/unreadable sources show an error, not a pretend healthy swarm.
`--demo` is an explicit, mutually exclusive preview option; demo data never silently replaces
real sessions. No source means an honest empty state.

## Edit the steps

The bundled checklist is `steps.toml`. Each `[[steps]]` table has: `id`, `group`, `title`,
`check` (10 s read-only command, exit 0 = ready), and either `run` (with optional `timeout`,
default 10 s) or `manual` (copyable command). Steps may use `$MUSEHIVE_HOME` to reach files
inside the checkout. Changes show up when you click **Re-check all**; no restart needed.

## Remote access (phone / Tailscale + SSH + herdr)

Guides and helper scripts kept from v1:
- [docs/remote.md](docs/remote.md) · [docs/remote-from-wsl.md](docs/remote-from-wsl.md) · [docs/remote-from-linux.md](docs/remote-from-linux.md)
- `scripts/ssh-host.sh` · `scripts/herdr-hooks.sh`

## Test it

```sh
python3 -m unittest test_wizard.py test_swarm.py test_hive.py test_board_integration.py
```

## Files

`wizard.py` (server) · `index.html` (page) · `swarm.py` (read-only roster) · `hive.py`
(live telemetry cache + collectors) · `steps.toml`
(Swarm Lite checklist) · `scripts/install-launcher.sh` (`~/.local/bin/musehive`) ·
`test_*.py` (tests) · `docs/remote*.md` · `docs/assets/` · `scripts/`

The [hive icon](docs/assets/hive-icon.svg) and [README banner](docs/assets/readme-hero.svg) are
self-contained SVGs in the console's pixel-bee palette. No external fonts, scripts, or image services.

## License

MIT — see [LICENSE](LICENSE).
