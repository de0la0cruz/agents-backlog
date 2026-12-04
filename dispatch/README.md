# dispatch/queue.jsonl — how Grok Bot agents get work from this app

`app.py` cannot start a Grok Bot agent. It appends one JSON line per assignment instead:

```json
{"event":"dispatch","id":"D-1a2b3c4d5e","at":"...Z","by":"agents-backlog","slot":"gbotl1--box--1","agent":"gbotl1","host":"box","item_id":"CP3-01","title":"...","mode":"write","targets":["repo:latest-in-ai"],"stage":3}
```

An agent reads the file on its next turn, takes the lines whose `agent` is its own slug, and closes them write-forward:

- `python3 app.py done D-1a2b3c4d5e --by gbotl1 --note "digest pushed"` appends `{"event":"done",...}`.
- `claim`, `fail` and `void` events follow the same pattern. Nothing is ever edited or removed.

Open lines (`dispatched` or `running`) hold their slot and lock their targets, so the next plan never gives the same folder to two writers.
The private seat never appears in this file.

## Writing-workstream cap
At most 6 writing workstreams run at once (`dispatch/workstreams.json`). The 44 helper slots are capacity; a tick may fill up to 4 slots per agent. Read-only helpers and watchers may fill the rest. A task's slot sits on the computer where the work happens (so the Mini 5 GB floor can be enforced). One writer per target folder.

Current policy: four Studio Grok TUI lanes (MTL-57..60) plus E1's action-needed email run (MTL-56) occupy the cap; MTL-61 and MTL-62 sit at the head of the queue; GbotV1 is held. Agents close lines with `app.py done`. The private seat never appears in this file.
