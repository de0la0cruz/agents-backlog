# beats/

Heartbeats in GbotF1's `heartbeat-monitor/beats@2` shape (the monitor stays the one source; this app only reads it).

- `beats.json`: tracked copy of the latest beats. GbotAR0 is the only writer.
- `local-beats.jsonl`: untracked, written by `--spawn-local` workers on the host that runs `app.py`.
- Helper id: `<agent-slug>--<host>--<n>`, `kind: "subagent"`, `parent: <agent-slug>`.
- States: ACTIVE = beat within 10 min; PENDING = no beat yet, asleep (silent 10 min to 6 h) or ended; OFFLINE = down (error or silent over 6 h). Never GREEN or LIVE.
