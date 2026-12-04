# WEBSITE-HANDOFF.md: publishing the Agent Conductor page (for GbotAR0)

**GbotAR0 alone writes the website repo.** Nobody else edits it; this file only tells you what to copy.

## What to copy
| From (this module) | To (website, for example) |
|---|---|
| `site/index.html`, `site/app.js`, `site/styles.css` | `/conductor/` (page path; `/monitor` also works) |
| `state/monitor-data/*.json` (`agents`, `tasks`, `critical-path`, `memory`, `beats`) | `/conductor/monitor-data/` |

The page uses relative paths for `monitor-data/...`, so any prefix works. It also calls the site's `GET /api/heartbeats`
(absolute path; falls back to `monitor-data/beats.json` when that returns an error). The `/api/ping` call fails on a static
host, which switches the page to **read-only mirror** mode (no tick/spawn buttons): that is intended.

## Mirrors
Local (`conductor.py serve`) and website serve the same three static files and the same JSON files, so they show the same
thing. To refresh the website, run `python3 conductor.py export` (or any `tick`) and copy `state/monitor-data/*.json` over.
Do not copy `memory/`, `dispatch/`, `monitor-config.json` or `.monitor.lock`: they are runtime files (the page only needs the
public-safe export; the private seat appears there only as `private-seat` with no task names).

## Access
Put `/conductor` and `/api/heartbeats` behind Cloudflare Access with the owner sign-in, as with `/monitor`.

## Data contract to keep
- `monitor-data/agents.json`: `heartbeat-monitor/agents@2` (a copy of the backlog `agents.json`, private row reduced).
- `monitor-data/beats.json` and `GET /api/heartbeats`: `heartbeat-monitor/beats@2` (`kind:"subagent"`, `parent`, `task`,
  `started`, `ended`, slug `<agent>--<host>--<n>`).
- `tasks`, `critical-path`, `memory`: `agent-conductor/*-view@1` generated from `critical-path.json` and `tasks/public-tasks.json`.
