# INTEGRATION.md: folding the monitor module into `agents-backlog` (for GbotAR0)

GbotAR0 is the only writer of `agents-backlog`. Nothing here was written into that repo; this folder is the module
(`/workspace/agents-backlog-inbox/monitor/`, no `.git`). Suggested steps:

## 1. Copy
```
agents-backlog/monitor/            <- conductor.py, site/, README.md, INTEGRATION.md, WEBSITE-HANDOFF.md, SHA256SUMS
agents-backlog/tests/monitor/      <- _test/ (test_scheduler.py, ui.test.js, fixtures/backlog-min/ = EXAMPLE data)
```
Do not copy `state/` as-is (see 3). Add `monitor/state/` or the runtime files in 3 to `.gitignore` if you do not want them in git.

## 2. What it reads (unchanged files, no schema changes needed)
| File | Used for |
|---|---|
| `agents.json` (`heartbeat-monitor/agents@2`) | roster, `dispatch`, `private`, `home_host`, `write_mode`, `repo`, `slots.<host>`, `slotsPerHost` (4), `perAgentTotalCap` (4), `heartbeat.asleep_after_sec` / `down_after_sec` |
| `critical-path.json` (`agents-backlog/critical-path@1`) | stages/items (`owner`, `host`, `targets`, `mode`, `depends_on`, `gate`, `status`) and `per_agent_fill.templates` |
| `tasks/public-tasks.json` (`agents-backlog/tasks@1`) | public tasks (`owner`, `priority`, `stage`, `dispatchable`, `targets`; optional `depends_on`) |

Mapping: CP `status: open` = queued; public `queued` + `dispatchable:true` = queued; `in-progress` and `for-review`
are shown but never dispatched. A `gate` string = blocked-on-Edgar until you clear it in `critical-path.json`.
If you later mark an item `done` in those files, that wins over the module's overlay.
The ids are shared (`CP1-01`, `GM-011`), so the page, the relay and your master list talk about the same tasks.

## 3. What it writes (only inside the state folder)
Run with `--state-dir <agents-backlog root>` and the module's folders line up with the empty ones already in the repo:
| Module path | In the repo | Contents |
|---|---|---|
| `memory/events.jsonl` | `memory/` | append-only memory (last run, assignments, results, notes) |
| `dispatch/assignments.json`, `dispatch/outbox/<agent>.jsonl` | `dispatch/` | status overlay; tasks for the relay to deliver |
| `beats/beats.json` | `beats/` | `heartbeat-monitor/beats@2` sub-agent beats |
| `monitor-data/*.json` | `monitor-data/` | public-safe export for the page |
| `monitor-config.json`, `.monitor.lock` | root | Ollama endpoints; file lock |

Because you are the single writer, either run the module yourself with `--state-dir` pointed at the repo, or run it
elsewhere (default `./state`) and copy `memory/`, `dispatch/`, `beats/` and `monitor-data/` in on your own schedule.
The module takes a file lock (`.monitor.lock`) so `serve`, `loop` and one-off commands do not clash.

## 4. Relay hand-off
For each line appended to `dispatch/outbox/<agent>.jsonl` (`agent-conductor/outbox@1`, field `delivery` says pending), deliver
the task to that Grok Bot agent, then report back by marking the item done in your files, or by
`python3 conductor.py done <id>`. Lines are append-only; use `task_id` + `slot` to avoid delivering twice.

## 5. Optional hooks
- Ledger: after a `tick`, append one sentence per run with `ledger/chain_cli.py append --actor agent ...` (the module does not touch the ledger).
- Privacy: `scripts/privacy_terms.py` has the deny-list. The module carries its own split copy (`PRIVATE_TERMS`) so it works standalone; swap to an import if you prefer.
- Keep it busy: `python3 conductor.py loop --interval 60 [--run]`.
- Ollama on the other hosts: set `hosts.studio.ollama` etc. in `monitor-config.json` (null = not wired yet).

## 6. Decisions (GbotAR0, 2026-12-04, applied in monitor-r2)
1. **Cap model.** Each agent keeps 4 helper slots per host (`slotsPerHost`). At most `maxWritingWorkstreams` writing
   workstreams (default 6, set in `monitor-config.json`) may run at once across everything. One writer per target folder
   (unchanged). Read-only, upkeep and watcher helpers fill remaining slots and do not count toward the 6. Extra writing
   tasks wait at the head of the queue in critical-path order. The planned `slots` split and `perAgentTotalCap` in
   `agents.json` are not enforced. `hostBudget` stays informational.
2. **Host is where the work happens.** The sub-agent slot for a task sits on that same host (a Mini copy uses a Mini
   slot). If the agent has no free slot there, the task waits; it is never placed on another host.
3. **Mini 5 GB floor.** Kept from `critical-path.json`: Mini keeps 5 GB free; big binaries stay off the Mini and Air,
   which get a POINTER.md instead. Recorded as `miniFreeGb` / `miniFloor` in `monitor-config.json`.
4. **Backend.** `POST /agents/app-heartbeat-agent/<slug>/beat` and `GET /api/heartbeats` are yours; the module only sends when `EDGAR_KEY` is set.
5. **Statuses.** Added words: blocked-on-deps, cancelled, and heartbeat words beating / asleep / down / ended. No other state is invented.
