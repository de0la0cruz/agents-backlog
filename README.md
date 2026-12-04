# Agents & Backlog

Edgar's control app for his 11 bots, their up-to-4 helper slots (44 total), the master task list and the critical path.
It runs locally with Python 3 (stdlib only) and local Ollama, and the same data is shown on edgaraiapps.com at `/agents`.
GbotAR0 is the single writer of this repo. Nothing here is GREEN or LIVE unless a real heartbeat says so.

## Run it
```bash
./run.exe --list                 # plays
./run.exe roster                 # 11 bots + 44 helper slots: busy on, ACTIVE/PENDING/OFFLINE, impact, assigned task
python3 app.py plan              # plan for every idle slot, reviewed by local Ollama (advisory)
python3 app.py plan --no-llm     # same plan, deterministic
python3 app.py plan --write-dispatch           # also append the plan to dispatch/queue.jsonl for the agents
python3 app.py plan --spawn-local 2 [--dry-run] # start up to 2 local Ollama workers on THIS host
python3 app.py serve 8799        # local read-only mirror of the website page: http://127.0.0.1:8799/agents
python3 app.py tick --dry-run    # 6-writer cap, same-host slots (F1 monitor + S1 dispatcher)
python3 app.py dispatch          # write the plan to dispatch/queue.jsonl
python3 app.py beats             # refresh beats/beats.json (private seat masked)
python3 app.py verify            # JSON sanity, memory chain, ledger chain, privacy scan
python3 -m unittest discover -s tests -v
```
Ollama: `OLLAMA_HOST` (default `http://127.0.0.1:11434`), `AB_MODEL` or `--model` (default `qwen3-coder:30b`; if it isn't installed the app says so and uses the best installed model).

## What it reads
| File | What |
|---|---|
| `agents.json` | The canonical 11-bot roster, teams, home host, per-host slots, write mode (GbotF1 monitor `agents@2` shape) |
| `known-work.json` | Last known work per bot from relayed messages (never counts as a heartbeat; `unknown` when there's no report) |
| `critical-path.json` | Edgar's order: 1 copy every app everywhere, 2 website/topology, 3 posting; items, targets, gates, dependencies |
| `tasks/*.json` | Pointer imports of the master task list and GbotQ1's board (see `tasks/SOURCES.md`) |
| `mirror/app-mirror.json` | Host presence of the 53 manifest apps and 70 Chaucer sub-apps, from GbotE1's parity audit and GbotV1's audit |
| `beats/` | Heartbeats (beats@2) |
| `memory/` | Append-only, hash-chained memory |
| `dispatch/queue.jsonl` | Append-only dispatch queue the agents read |
| `dispatch/workstreams.json` | Writing cap of 6: four Studio Grok TUI lanes + E1's email run, two TUI lanes at the head of the queue, V1 held |
| `monitor/` | F1's Heartbeat Monitor v3.2 (r2): beat source for `beats/`, 6-writer cap, same-host slots, Mini 5 GB floor |

## How the plan is made (SOP-WorkStealing)
1. Build every helper slot `<agent>--<host>--<n>` from `agents.json`. A slot is busy if it has an ACTIVE or asleep beat, or an open dispatch.
2. Walk the critical path in order. Gated items are `blocked-on-Edgar`; items with unmet `depends_on` wait.
3. Give each item to its owner's idle slot (target host first, then home host). Read-only items may be stolen by any idle bot; read-only bots (GbotQ1, GbotS1) only take read-only work.
4. Two items whose targets overlap on the same host never run together (single writer per folder).
5. Then queued master-list items, then own-lane upkeep (heartbeats, parity checks, tests) so no slot sits idle.
6. Local Ollama reviews the plan and adds a summary and concerns. It cannot change or dispatch anything.

## Bot tasks (Edgar, Dec 4, 2:45 PM ET)
One task per bot from the master task list: 1 oversee the Grok TUI terminals and move them forward, else 2 sweep the inbox and act on mail/quizzes, else 3 post the queued videos, else 4 create podcasts (voice-memo podcasts with the confirmed ElevenLabs voice). Owners keep their lanes first: email GbotE1, voice GbotV1, AGNG2 GbotM1. See `app.py roster`.

## Mirror with the website
The local app and the page read the same files. `app.py export` folds them into `export/agents-backlog.public.json`, with the sha256 of every source file. The website bundles that one file at build time (`scripts/sync-agents-backlog.sh` in the website repo) and renders it at `/agents`; `app.py serve` renders the same file locally. Sync path: commit here, push (GbotAR0 via the Studio), the site build pulls the pinned SHA, deploy. The page footer and the local page both show the source hashes, so a mismatch is visible.

## Honest limits
- **Spawn is local only.** `--spawn-local N` starts up to N Python workers on the host running `app.py`, capped at 60-80% of its CPUs (`AB_CAPACITY_FRACTION`, default 0.7) and its slot budget minus busy slots. Each worker asks local Ollama for a plan-only checklist, writes it to `runs/`, and sends beats to `beats/local-beats.jsonl`. It never edits a target folder.
- **It cannot start Grok Bot agents.** It writes `dispatch/queue.jsonl`; agents pick up their lines on their next turn.
- **Heartbeats are not wired yet**, so every bot and helper currently reads PENDING. The app never upgrades a state on its own.
- **The private seat** is owner-only behind Cloudflare Access; it is listed only as `private seat`, with no tasks or details.
- The website copy is a build-time snapshot until the next sync and deploy (deploy needs Edgar's Cloudflare sign-in).
