# SOP — Agents & Backlog

## Roles
- **Single writer:** GbotAR0 writes this repo, `beats/beats.json`, `critical-path.json` gates and the website copy. Other bots only append their own lines to `dispatch/queue.jsonl` (via `app.py done`) and to `memory/` (via `app.py memory add`).
- **GbotF1** owns the heartbeat monitor; this app reads it and never runs a second monitor.
- **GbotQ1** owns the queue board; this app imports it as a pointer and never edits it.
- **GbotE1** owns the parity audit that `mirror/app-mirror.json` is built from.

## Rules
1. Zero deletions, write-forward only. Mistakes are fixed by appending a `void` event or a newer entry, never by editing history.
2. One writer per folder at a time. A target locked by an open dispatch is not handed out again until it is `done`, `fail` or `void`.
3. Gates stay closed until Edgar clears them in his own words; an agent's approval never counts as Edgar's.
4. Mini keeps 5 GB free; big binaries stay off the Mini and Air (POINTER.md instead).
4b. At most 6 writing workstreams at once (`dispatch/workstreams.json`); a task's slot sits on the host where the work happens. Read-only helpers may still fill remaining slots.
5. No emails, phones, tokens, private repo names or the private seat's details in any file. `app.py verify` and `scripts/scan_private.sh` must be CLEAN before every commit. Private names live only in a host-local deny file (`$AB_PRIVATE_DENY` or `~/.git-mesh/private-deny.txt`, never committed; see `private-deny.example.txt`) plus a hashed fallback in `scripts/privacy_terms.py`; never write them into the repo, tests or docs.
6. Status words: ACTIVE, PENDING, OFFLINE, queued, dispatched, running, done, blocked-on-Edgar. Never GREEN or LIVE without a verified beat.

## Run loop
1. `python3 scripts/import_tasks.py && python3 scripts/import_bot_candidates.py && python3 scripts/import_mirror.py` (refresh pointers).
2. `python3 app.py plan` (Ollama review) or `--no-llm`. Read the plan; then `--write-dispatch` to hand it out.
3. Agents close their lines with `app.py done <id>`.
4. `python3 app.py verify` → commit → ledger entry naming the commit (below) → push from the Studio.

## Cosmos BFT double ledger (tailored to this app)
This app's ledger is `ledger/cosmos_chain.jsonl` (`agents-backlog-ledger-1`): a local, append-only SHA-256 hash chain with a Cosmos-SDK-shaped export. It is not a running validator and is not broadcast.

What makes it a *double* ledger here:
- **Git is entry one, the chain is entry two.** Every commit that changes `agents.json`, `critical-path.json`, `known-work.json`, `beats/beats.json`, `dispatch/queue.jsonl` or the website copy gets one chain block whose `source_ref` is that commit's SHA and whose `files_touched` lists those files. The pair is committed as a second, ledger-only commit, so `git log` and the chain always point at each other.
- **What gets a block:** a roster change (bots, slots, home hosts), a gate opened or closed (with Edgar's words as `source_type: text_message`), a dispatch batch written (one block per batch, naming the plan file hash), a spawn-local run (host, cap, how many), and every website sync (the export's sha256).
- **What never gets a block:** private seat details, task notes, contact data.
- **BFT-style check:** before a website deploy, three hosts (Studio, box, and one of Mini/Air) each run `python3 ledger/chain_cli.py verify` and `sha256sum export/agents-backlog.public.json`. The deploy goes ahead only when at least 2 of 3 report the same tip hash and export hash (more than two-thirds agreement with one host allowed to be asleep). The result is written as one `verification` block.
- **Memory chain:** `memory/memory.jsonl` is a second hash chain for the app's own recall (runs, notes, done events). `app.py verify` checks both chains.
