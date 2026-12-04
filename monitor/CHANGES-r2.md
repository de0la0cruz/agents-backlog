# CHANGES-r2.md: what differs from `monitor/`

This folder is a patched copy of `/workspace/agents-backlog-inbox/monitor/` (v3.1.0). The original was left
untouched because GbotAR0 was folding it into `agents-backlog`. Version here is 3.2.0.

GbotAR0's two INTEGRATION.md decisions, applied:

## 1. Cap model
- Each agent keeps **4 helper slots per host** (`slotsPerHost`). The planned `slots` split and
  `perAgentTotalCap` in `agents.json` are no longer enforced (an agent may use all 4 slots on a host even if
  the old plan listed 0).
- At most **6 writing workstreams** may run at once across every agent and host. The number is
  `maxWritingWorkstreams` in `monitor-config.json` (default 6).
- One writer per target folder is unchanged.
- Read-only, upkeep (`origin: fill`) and watcher helpers do not count toward the 6 and may fill remaining slots.
- Extra writing tasks stay queued, at the head of the queue, in critical-path order. When a writing workstream
  finishes, the next one in that order is assigned. `assign_manual` also refuses a 7th writing workstream.
  Force still only means "a flagged over-limit slot on the same host," not a bypass of the writing cap.

## 2. Host is where the work happens
- The sub-agent slot for a task sits on that same host. A Mini copy uses a Mini slot, even if the owner has a
  freer slot on the Studio.
- If the agent has no free slot on that host, the task waits; it is never placed on another host.
- Asking `assign_manual` to use a different host is refused (the task is pinned).
- Tasks with no host (some public-list items) may still use any host, preferring the home host then the emptiest one.

## Mini 5 GB floor
Kept from `agents-backlog/critical-path.json`: Mini keeps 5 GB free; big binaries stay off the Mini and Air,
which get a POINTER.md instead. Recorded as `miniFreeGb: 5` and `miniFloor` in `monitor-config.json`, and noted
in the README and on the page.

## Tests
Replaced the old "per-agent total cap spreads across hosts" test. Added tests that: a 7th writing workstream
waits and is assigned once one finishes; the cap is configurable; a task with no slot on its host waits and
cannot be moved; a pinned task stays on its host; read-only helpers still fill slots when the writing cap is full.

## Files touched relative to `monitor/`
`conductor.py`, `_test/test_scheduler.py`, `site/app.js`, `README.md`, `INTEGRATION.md`,
`state/monitor-config.json`, this file, and a regenerated `SHA256SUMS`.

## Folded into agents-backlog (2026-12-04, America/Detroit)

Copied from `/workspace/agents-backlog-inbox/monitor-r2/` (SHA256SUMS file hash `1c375d5c5d24c2b1ee561cd7a407342787bd794560186bef1c92a718a521bda8`, 23 Python tests + UI test passing). The inbox `monitor/` folder was left untouched.

Privacy: `conductor.py` no longer stores a private word list. It imports `scripts.privacy_terms.has_private` (`$AB_PRIVATE_DENY`, then `~/.git-mesh/private-deny.txt`, then the hashed fallback). Default `--state-dir` is the agents-backlog root, so beats land in `beats/beats.json`. Assignments are also mirrored write-forward into `dispatch/queue.jsonl` (agents close them with `app.py done`). `dispatch/workstreams.json` is applied when present (preferred writers, queue head, held agents). Runtime overlays (`dispatch/assignments.json`, `dispatch/outbox/`, `monitor-data/`, `.monitor.lock`) are gitignored.
