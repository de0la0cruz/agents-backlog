# Agent Conductor (Heartbeat Monitor v3)

A live, playable page plus a small local runner for Edgar's agents. It shows every agent, its sub-agent slots on
box, studio, mini and air, the master task list, the critical path and a memory log; it keeps each agent busy by
assigning the next unblocked task to an idle slot; and it can start a local Ollama worker for a sub-agent.
It is a **module for the `agents-backlog` repo**: it reads that repo's files and never writes into it.
GbotAR0 is the single writer of `agents-backlog`; see `INTEGRATION.md` (how to fold it in) and `WEBSITE-HANDOFF.md`
(how to publish the page).

Python 3 standard library only. No build step. The page is plain HTML, JS and CSS.

## Run it
```
cd monitor
python3 conductor.py serve --port 8787      # then open http://localhost:8787
```
By default it reads `/workspace/edgars-ai-applications/agents-backlog` (read-only). Point it elsewhere with
`--backlog DIR` or `AB_ROOT=DIR`. It writes only to `./state` (or `--state-dir DIR` / `CONDUCTOR_STATE=DIR`).

| Command | What it does |
|---|---|
| `conductor.py serve [--port 8787]` | Serves the page and a small JSON API on 127.0.0.1 (see API below). |
| `conductor.py tick [--run] [--no-fill]` | One scheduling pass. `--run` also starts Ollama workers for assigned Ollama tasks. |
| `conductor.py spawn <agent> <host> [--model M] [--task ID]` | Starts a local Ollama worker for that agent's sub-agent slot on that host. |
| `conductor.py loop --interval 60 [--run] [--count N]` | Runs `tick` every N seconds. |
| `conductor.py plan` / `export` | Recomputes gates and the critical path / rewrites `state/monitor-data/*.json`. |
| `conductor.py status` | One-screen summary. |
| `conductor.py add "title" --agent gbotr1 [--runner ollama --prompt "..."]` | Adds a **local** task (id `L-001`...) to this module's overlay. |
| `conductor.py done T-ID` / `note "text" [--agent A]` | Marks a task done / appends a note to memory. |
| `conductor.py init` | Creates `state/` (config, first memory event, first export). |

Tests: `python3 -m unittest discover -s _test` and `node _test/ui.test.js`.

## Where the data comes from (nothing parallel is invented)
| Need | Source (read-only, in `agents-backlog`) |
|---|---|
| Agents, slots per host, heartbeat thresholds | `agents.json` (`heartbeat-monitor/agents@2`: `slotsPerHost` is the 4-per-host helper cap; `heartbeat`). The planned `slots` split and `perAgentTotalCap` are not enforced. |
| Master task list, part 1 (stages, dependencies, gates, targets, mode) | `critical-path.json` (`agents-backlog/critical-path@1`) |
| Master task list, part 2 (the public list, `dispatchable`, `priority`) | `tasks/public-tasks.json` (`agents-backlog/tasks@1`) |
| Upkeep so no agent idles | `critical-path.json` -> `per_agent_fill.templates` |

What the module adds (in its own state folder only):
| File | Purpose |
|---|---|
| `memory/events.jsonl` | **Memory.** Append-only event log: init, run (last run), assign, spawn, result, status, notes. Never edited. |
| `dispatch/assignments.json` | Status overlay: which task sits in which slot, started/ended, results. The backlog task files are never edited. |
| `dispatch/outbox/<agent>.jsonl` | Tasks for Grok Bot chat agents (below). |
| `beats/beats.json` | `heartbeat-monitor/beats@2` sub-agent beats written by this module. |
| `monitor-data/*.json` | Public-safe export the page reads: `agents`, `tasks`, `critical-path`, `memory`, `beats`. |
| `monitor-config.json` | Ollama URL per host (`null` = not wired yet), model, timeouts, `maxWritingWorkstreams` (default 6), Mini 5 GB floor (`miniFreeGb`). |

## Scheduling rules (`tick`)
1. Candidates = tasks with status queued, `dispatchable` not false, no `gate`, every `depends_on` done, not a cycle.
   Gated items show as **blocked-on-Edgar** and are never dispatched; only GbotAR0 clears a gate in `critical-path.json`.
   Items waiting on a dependency show as **blocked-on-deps**.
2. Order: longest remaining dependency chain first (the critical path), then stage, then priority, then id.
3. **Host is where the work happens.** The sub-agent slot for a task sits on that same host. If the owner has no free
   slot there, the task waits; it is never placed on another host. Tasks with no host (some public-list items) may use
   any host, preferring the home host then the emptiest one.
4. **Slot cap.** Each agent keeps 4 helper slots per host (`slotsPerHost`). A forced assignment (`/api/assign` with
   `force`, or `assign_manual(force=True)`) can take slot 5 on that same host and the beat then carries `overLimit: true`.
5. **Writing cap.** At most `maxWritingWorkstreams` writing workstreams (default 6, set in `monitor-config.json`) may
   run at once across every agent and host. Extra writing tasks wait at the head of the queue in critical-path order.
   Read-only, upkeep and watcher helpers do not count toward the 6 and may fill the remaining slots.
6. **Single writer.** Two write-type tasks whose `targets` overlap on the same host/repo never run together.
7. **Upkeep.** If an agent still has idle slots on a host it gets upkeep from `per_agent_fill` (one active per
   template and host, one-hour cooldown) so every agent stays busy. Read-only agents never get own-lane upkeep.
8. **Mini 5 GB floor.** The Mini keeps 5 GB free; big binaries stay off the Mini and Air, which get a POINTER.md
   instead (the rule in `agents-backlog/critical-path.json`, also recorded as `miniFreeGb` / `miniFloor` in config).
9. Every assignment writes a memory event, a beat (below), and (chat agents) an outbox line. A `running` Ollama worker
   older than `runTimeoutSec` (900) is marked `down`.

Status words follow `critical-path.json`: queued, dispatched, running, done, blocked-on-Edgar, down; plus
blocked-on-deps and cancelled. Heartbeat words: **beating**, **asleep** (silent over 10 min), **down** (error or silent
over 6 h), **no heartbeat yet** (no beat) and **ended**. The page never shows a status it has no beat or task for, and
never uses the two forbidden status words.

## Grok Bot chat agents are not started by the app
All 11 agents are Grok Bot chat agents. The conductor cannot wake them. For them, **assignment means one JSON line
appended to `outbox/<agent>.jsonl`** (schema `agent-conductor/outbox@1`: task id, title, targets, mode, slot, stage,
dependencies). The relay (GbotAR0, with GbotQ1 planning) delivers it. The sub-agent slot `<agent>--<host>--<n>` is
reserved from the moment of assignment; the task stays `dispatched` until someone marks it done (`conductor.py done ID`,
or the page's "Mark done"), or GbotAR0 marks it done in the backlog files.
The beat written at assignment means "the conductor assigned this slot", not "the agent confirmed". Real agent beats
from the website replace it as they arrive.

## Ollama workers (`spawn`)
`spawn <agent> <host>` calls `POST <ollama>/api/generate` for that sub-agent's upkeep or local task (box default
`http://localhost:11434`; other hosts only if you set `hosts.<h>.ollama` in `monitor-config.json` or
`CONDUCTOR_OLLAMA_<HOST>`). The model is `--model`, else `CONDUCTOR_MODEL`, else config `model`, else the first row of
`ollama list`. The worker drafts a short plan, writes it to memory and the task, and sends an ended beat. It never marks a
real backlog item done: only upkeep and local tasks are eligible. If Ollama is unreachable, the model is missing, or the
host has no endpoint, nothing starts and a memory event says why (exit code 3). The private seat is never run.

## Heartbeats
Beats use `heartbeat-monitor/beats@2`: `slug` = `<agent>--<host>--<n>`, `kind:"subagent"`, `parent`, `host`, `task`,
`started`, `ended`, plus `version`, `userPlayable`, `ollamaPlayable`, `uptimeSec`, `error`, and `overLimit` on a 5th slot.
They are always kept in `beats/beats.json` (and the export). **Only if `EDGAR_KEY` is set** each beat is also sent:
`POST $CONDUCTOR_BEAT_BASE/agents/app-heartbeat-agent/<slug>/beat` with header `x-edgar-key: $EDGAR_KEY`
(`CONDUCTOR_BEAT_BASE` defaults to `https://edgar-ai-apps.edgaraiapps.workers.dev`; the backend is GbotAR0's and may not
be deployed yet; a failed POST is logged and never stops the scheduler). The key is read from the environment only.
The page reads `GET /api/heartbeats` first and falls back to `monitor-data/beats.json`.

## API (localhost only; POST needs `Content-Type: application/json` and no foreign Origin)
`GET /api/heartbeats | /api/tasks | /api/memory | /api/critical-path | /api/ping`
`POST /api/tick {run?}` · `/api/assign {task_id, host?, force?}` · `/api/spawn {agent, host, model?}` ·
`/api/tasks {title, agent, ...}` (add local) or `{id, status}` · `/api/memory {text, agent?}`.

## Privacy
The private seat is only `private-seat` / "the private seat", home host studio. It is never dispatched, never gets an
outbox or beats from this module, and its row shows only "private" plus a heartbeat status (no task names, details, lane
or repo). Tasks owned by it, or whose title contains a private term, are shown as "private". No contact, family name or
media is stored here. The server binds 127.0.0.1; put the website copy behind Cloudflare Access.
