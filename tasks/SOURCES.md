# tasks/ — pointer imports (read-only on the sources)

| File | Built by | Source (canonical, single writer) |
|---|---|---|
| `public-tasks.json` | `scripts/import_tasks.py` | GbotAR0 `apps/master-task-list/master-task-list.json`, via GbotV1's sanitized export `v4-rhizome-rooms/src/public-tasks.json` when present |
| `q1-queue.json` | `scripts/import_tasks.py` | GbotQ1's board `GbotAR0/apps/gbotq1-queue-manager/QUEUE_STATE.md` (or a `queue.json` there when GbotQ1 adds one) |
| `bot-candidates.json` | `scripts/import_bot_candidates.py` | GbotAR0 `apps/master-task-list/master-task-list.json` |

Each file records the source path (host-neutral `workspace:` prefix) and its sha256. Rules: only public items; account, credential, payment, hold, personal and private items are dropped; Grok TUI lanes are named by lane number only. Re-run the scripts to refresh; never hand-edit.
