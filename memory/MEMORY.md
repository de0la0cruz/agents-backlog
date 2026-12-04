# Memory — Agents & Backlog

Human-readable notes. The machine memory is `memory.jsonl` (append-only, hash-chained; `app.py memory add "..."`, `app.py memory show`). The planner reads its last entries every run and passes them to Ollama as context.

## Standing facts (2026-12-04)
- Canonical roster: 11 bots (GbotAR0, X1, M1, R1, L1, F1, E1, V1, Q1, S1 and the private seat), up to 4 helper slots each, 44 total, across box, Studio, Mini and Air. The earlier 24-seat roster is superseded.
- Teams: T1 AR0 X1 M1 R1 L1 F1 · T2 E1 V1 Q1 S1 M1 · T3 S1 Q1 R1 private seat F1.
- Critical path: 1 copy every app into Edgar's AI Applications on all hosts and iCloud (zero deletions); 2 website, registry, /topology; 3 posting (voice-memo catch-up lowest).
- Bot task priority (2:45 PM ET): Grok TUI oversight > inbox/quizzes > queued videos > podcasts. Owners: email E1, voice V1, AGNG2 M1.
- Heartbeat v2: helper id `<agent>--<host>--<n>`, asleep after 10 min, down after 6 h. Heartbeats are not wired yet.
- Deploy of the website copy needs Edgar's Cloudflare sign-in in his 1:1.
