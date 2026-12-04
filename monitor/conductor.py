#!/usr/bin/env python3
"""Agent Conductor (Heartbeat Monitor v3) - a module for the agents-backlog repo.  Python 3 stdlib only.

READS (never writes) the backlog repo:  agents.json, critical-path.json, tasks/public-tasks.json
WRITES only its own state dir (default ./state, or the backlog root itself when GbotAR0 runs it there):
  memory/events.jsonl          append-only event log (last run, assignments, results, notes)
  dispatch/assignments.json    status overlay for tasks (the backlog task files are never edited)
  dispatch/outbox/<agent>.jsonl  tasks for Grok Bot chat agents, for the relay to deliver
  beats/beats.json             heartbeat-monitor/beats@2 (sub-agent beats written by this module)
  monitor-data/*.json          public-safe static export the web page reads (same files local and on the site)
  monitor-config.json          Ollama endpoints per host, model, timeouts

Subcommands: serve | tick | spawn | loop | plan | export | status | init | add | done | note
"""
import argparse
import contextlib
import datetime as dt
import hashlib
import http.server
import json
import os
import re
import shutil
import socketserver
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    import fcntl
except ImportError:
    fcntl = None

VERSION = "3.2.0"
HERE = os.path.dirname(os.path.abspath(__file__))
SITE = os.path.join(HERE, "site")
# When this module lives inside agents-backlog, default the backlog and the state dir to that repo
# so beats are written to beats/beats.json (the file the app and website sync read).
_AB = os.path.dirname(HERE)
if os.path.isfile(os.path.join(_AB, "agents.json")):
    DEFAULT_BACKLOG = _AB
    DEFAULT_STATE = _AB
else:
    DEFAULT_BACKLOG = "/workspace/edgars-ai-applications/agents-backlog"
    DEFAULT_STATE = os.path.join(HERE, "state")
HOSTS = ["box", "studio", "mini", "air"]
SLOTS = 4
BEAT_SCHEMA = "heartbeat-monitor/beats@2"
DEFAULT_BEAT_BASE = "https://edgar-ai-apps.edgaraiapps.workers.dev"
ACTIVE = ("dispatched", "running")
DONE_WORDS = ("done", "cancelled")
# Status words follow agents-backlog/critical-path.json: queued, dispatched, running, done, blocked-on-Edgar,
# asleep, down. Added here: blocked-on-deps (waiting on depends_on) and cancelled.
SETTABLE = ("queued", "dispatched", "running", "done", "down", "cancelled")
# Privacy: one mechanism for the whole repo. Private names are never stored here.
# $AB_PRIVATE_DENY, then ~/.git-mesh/private-deny.txt, then the hashed fallback in scripts.privacy_terms.
if os.path.isfile(os.path.join(_AB, "scripts", "privacy_terms.py")):
    if _AB not in sys.path:
        sys.path.insert(0, _AB)
    from scripts.privacy_terms import has_private  # noqa: E402
else:
    def has_private(text):
        return False

_PROCESS_LOCK = threading.RLock()
_TLS = threading.local()


# ------------------------------------------------------------------ time
def utcnow():
    return dt.datetime.now(dt.timezone.utc)


def iso(t):
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (t.microsecond // 1000)


def parse_iso(v):
    if not isinstance(v, str) or not v:
        return None
    try:
        t = dt.datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else None


# ------------------------------------------------------------------ store
class Store:
    def __init__(self, backlog=None, state=None):
        self.backlog = os.path.abspath(backlog or os.environ.get("AB_ROOT") or DEFAULT_BACKLOG)
        self.state = os.path.abspath(state or os.environ.get("CONDUCTOR_STATE") or DEFAULT_STATE)
        self.pub = os.path.join(self.state, "monitor-data")
        self.memory_path = os.path.join(self.state, "memory", "events.jsonl")
        self.overlay_path = os.path.join(self.state, "dispatch", "assignments.json")
        self.outbox = os.path.join(self.state, "dispatch", "outbox")
        self.beats_path = os.path.join(self.state, "beats", "beats.json")
        self.config_path = os.path.join(self.state, "monitor-config.json")
        if self.state == self.backlog or self.state.startswith(self.backlog + os.sep):
            self.in_backlog = True
        else:
            self.in_backlog = False

    # --- locking (re-entrant per thread, cross-process via flock)
    @contextlib.contextmanager
    def lock(self):
        os.makedirs(self.state, exist_ok=True)
        with _PROCESS_LOCK:
            depth = getattr(_TLS, "depth", 0)
            fh = None
            if depth == 0:
                fh = open(os.path.join(self.state, ".monitor.lock"), "a")
                if fcntl:
                    fcntl.flock(fh, fcntl.LOCK_EX)
            _TLS.depth = depth + 1
            try:
                yield
            finally:
                _TLS.depth = depth
                if fh:
                    if fcntl:
                        fcntl.flock(fh, fcntl.LOCK_UN)
                    fh.close()

    # --- json helpers
    @staticmethod
    def _read(path, default):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return default
        except json.JSONDecodeError as e:
            raise SystemExit("%s is not valid JSON: %s" % (path, e))

    @staticmethod
    def _write(path, obj):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp.%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, indent=2, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp, path)

    # --- backlog sources (read-only)
    def agents(self):
        return self._read(os.path.join(self.backlog, "agents.json"), {"agents": []})

    def cp_doc(self):
        return self._read(os.path.join(self.backlog, "critical-path.json"), {"stages": []})

    def public_doc(self):
        return self._read(os.path.join(self.backlog, "tasks", "public-tasks.json"), {"tasks": []})

    # --- own state
    def config(self):
        return self._read(self.config_path, {})

    def overlay(self):
        return self._read(self.overlay_path, {"schema": "agent-conductor/assignments@1", "tasks": {}})

    def save_overlay(self, doc):
        self._write(self.overlay_path, doc)

    def beats(self):
        return self._read(self.beats_path, {"schema": BEAT_SCHEMA, "example": False, "generatedAt": None, "beats": []})

    def events(self):
        out = []
        try:
            with open(self.memory_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            out.append(json.loads(line))
                        except json.JSONDecodeError:
                            pass
        except FileNotFoundError:
            pass
        return out

    def log_event(self, etype, text, agent=None, host=None, slot=None, task=None, now=None, **extra):
        """Append-only JSON line. Events are never edited or removed."""
        os.makedirs(os.path.dirname(self.memory_path), exist_ok=True)
        n = 1
        try:
            with open(self.memory_path, "rb") as f:
                n += sum(1 for _ in f)
        except FileNotFoundError:
            pass
        ev = {"id": "E-%06d" % n, "at": iso(now or utcnow()), "type": etype, "text": str(text)[:1200]}
        for k, v in (("agent", agent), ("host", host), ("slot", slot), ("task", task)):
            if v is not None:
                ev[k] = v
        ev.update(extra)
        with open(self.memory_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")
        return ev

    def outbox_append(self, agent, entry):
        os.makedirs(self.outbox, exist_ok=True)
        with open(os.path.join(self.outbox, "%s.jsonl" % agent), "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")


# ------------------------------------------------------------------ slugs and agents
def sub_slug(agent, host, n):
    return "%s--%s--%d" % (agent, host, n)


def parse_sub_slug(slug, hosts=HOSTS):
    if not slug:
        return None
    s = str(slug)
    if s.startswith("agent-"):
        s = s[6:]
    m = re.match(r"^([a-z0-9][a-z0-9-]*?)--(%s)--([0-9]+)$" % "|".join(map(re.escape, hosts)), s, re.I)
    if not m:
        return None
    return {"agent": m.group(1).lower(), "host": m.group(2).lower(), "n": int(m.group(3)), "slug": s}


class Roster:
    """Agent facts from agents.json (read-only)."""

    def __init__(self, doc):
        self.doc = doc
        self.hosts = doc.get("hosts") or HOSTS
        self.slots_per_host = int(doc.get("slotsPerHost") or SLOTS)
        self.total_cap = doc.get("perAgentTotalCap")
        hb = doc.get("heartbeat") or {}
        self.asleep_sec = int(hb.get("asleep_after_sec") or 600)
        self.down_sec = int(hb.get("down_after_sec") or 21600)
        self.agents = {a["slug"]: a for a in doc.get("agents", [])}
        self.slugs = [a["slug"] for a in doc.get("agents", [])]
        self.private = {a["slug"] for a in doc.get("agents", []) if a.get("private")}

    def dispatchable(self, slug):
        a = self.agents.get(slug)
        return bool(a) and slug not in self.private and a.get("dispatch", True) is not False

    def cap(self, agent, host):
        """Concurrent helpers allowed for this agent on this host: slotsPerHost (4), on every host.

        The planned `slots` split and `perAgentTotalCap` in agents.json are leftover from an earlier cap
        model and are not enforced. Writing work is capped separately by maxWritingWorkstreams (see config).
        """
        return self.slots_per_host

    def home(self, agent):
        return self.agents.get(agent, {}).get("home_host")


# ------------------------------------------------------------------ tasks
STATE_KEYS = ("status", "run_host", "slot", "started", "assigned_at", "ended", "result", "error", "model", "ran_slot", "runner")


def _deps(t):
    d = t.get("depends_on") or t.get("dependencies") or []
    return [x for x in d if isinstance(x, str)]


def base_tasks(store):
    """Tasks from the backlog sources, normalised. The source files are never modified."""
    out = []
    cp = store.cp_doc()
    for st in cp.get("stages", []):
        for it in st.get("items", []):
            s = it.get("status", "open")
            out.append({"id": it["id"], "title": it.get("title", ""), "agent": it.get("owner"), "host": it.get("host"),
                        "targets": it.get("targets") or [], "mode": it.get("mode"), "depends_on": _deps(it),
                        "gate": it.get("gate"), "priority": 0, "stage": st.get("stage", 9),
                        "status": "queued" if s in ("open", "queued") else s, "source_status": s,
                        "origin": "critical-path", "runner": "chat", "dispatchable": True})
    for t in store.public_doc().get("tasks", []):
        out.append({"id": t["id"], "title": t.get("title", ""), "agent": t.get("owner"), "host": None,
                    "targets": t.get("targets") or [], "mode": t.get("mode"), "depends_on": _deps(t), "gate": t.get("gate"),
                    "priority": t.get("priority") if isinstance(t.get("priority"), int) else 50,
                    "stage": t.get("stage", 9), "status": t.get("status", "queued"), "source_status": t.get("status"),
                    "origin": "public-tasks", "runner": "chat", "dispatchable": t.get("dispatchable", True) is not False,
                    "lane": t.get("lane", "")})
    return out



def load_policy(store):
    """Writing-workstream policy from the backlog (dispatch/workstreams.json). Missing file = defaults."""
    path = os.path.join(store.backlog, "dispatch", "workstreams.json")
    try:
        with open(path, encoding="utf-8") as fh:
            pol = json.load(fh)
    except (OSError, json.JSONDecodeError):
        pol = {}
    pol.setdefault("write_cap", 6)
    pol.setdefault("held_agents", [])
    pol.setdefault("preferred_writers", [])
    pol.setdefault("queue_head", [])
    return pol


def policy_ids(pol, key):
    out = []
    for row in pol.get(key) or []:
        i = row["id"] if isinstance(row, dict) else row
        if i and i not in out:
            out.append(i)
    return out


def inject_workstreams(store, tasks, roster):
    """Add preferred writers and queue-head items from workstreams.json + bot-candidates, if absent."""
    pol = load_policy(store)
    wanted = []
    for key in ("preferred_writers", "queue_head"):
        wanted.extend(pol.get(key) or [])
    if not wanted:
        return tasks
    cands = {}
    cp = os.path.join(store.backlog, "tasks", "bot-candidates.json")
    try:
        with open(cp, encoding="utf-8") as fh:
            for c in (json.load(fh) or {}).get("candidates") or []:
                cands[c["id"]] = c
    except (OSError, json.JSONDecodeError):
        pass
    have = {t["id"] for t in tasks}
    # studio-capable agents for unowned TUI lanes, skipping the private seat and held agents
    held = set(pol.get("held_agents") or [])
    studio_agents = [a["slug"] for a in roster.doc.get("agents", [])
                     if not a.get("private") and a.get("dispatch", True) and a["slug"] not in held
                     and (a.get("slots") or {}).get("studio", 0) >= 0]
    used_owners = {t.get("agent") for t in tasks if t.get("agent")}
    si = 0
    for row in wanted:
        if not isinstance(row, dict):
            row = {"id": row}
        tid = row["id"]
        if tid in have:
            continue
        src = cands.get(tid, {})
        owner = row.get("owner") or src.get("owner_lock")
        host = row.get("host") or "studio"
        if not owner:
            while si < len(studio_agents) and studio_agents[si] in used_owners:
                si += 1
            owner = studio_agents[si] if si < len(studio_agents) else None
            if owner:
                used_owners.add(owner)
                si += 1
        if not owner or owner in roster.private or owner in held:
            continue
        title = src.get("title") or row.get("role") or tid
        tasks.append({
            "id": tid, "title": title, "agent": owner, "host": host,
            "targets": ["%s:workstream:%s" % (host, tid)], "mode": "write",
            "depends_on": [], "gate": None, "status": "queued", "dispatchable": True,
            "origin": "workstream", "priority": 0, "stage": 0, "source": "workstreams",
        })
        have.add(tid)
    return tasks


def dispatch_id_for(slot, item_id):
    return "D-" + hashlib.sha256((slot + "|" + item_id).encode()).hexdigest()[:10]


def mirror_queue(store, event, task, agent=None, host=None, slot=None, now=None, note=""):
    """Write-forward into the backlog dispatch/queue.jsonl so agents can close lines with app.py done."""
    if not getattr(store, "in_backlog", False):
        return None
    if task.get("origin") == "fill":
        return None
    if (task.get("agent") or agent) in ("private-seat",) or task.get("title") == "private":
        return None
    slot = slot or task.get("slot")
    item = task.get("id")
    if not slot or not item:
        return None
    did = task.get("dispatch_id") or dispatch_id_for(slot, item)
    rec = {"event": event, "id": did, "at": iso(now or utcnow()), "by": "agents-backlog"}
    if event == "dispatch":
        rec.update({
            "slot": slot, "agent": agent or task.get("agent"), "host": host or task.get("run_host") or task.get("host"),
            "item_id": item, "title": task.get("title"), "mode": task.get("mode", "write"),
            "targets": task.get("targets") or [], "stage": task.get("stage"),
        })
    if note:
        rec["note"] = note
    path = os.path.join(store.backlog, "dispatch", "queue.jsonl")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    task["dispatch_id"] = did
    return did


def merged_tasks(store, roster=None):
    roster = roster or Roster(store.agents())
    ov = store.overlay().get("tasks", {})
    seen, out = set(), []
    for t in base_tasks(store):
        if t["id"] in seen:
            continue
        seen.add(t["id"])
        t = dict(t)
        if t["status"] not in DONE_WORDS:  # when GbotAR0 marks an item done in the backlog files, that wins
            t.update({k: v for k, v in (ov.get(t["id"]) or {}).items() if k in STATE_KEYS})
        out.append(t)
    for tid, rec in ov.items():
        if tid not in seen and rec.get("origin") in ("fill", "local"):
            out.append(dict(rec, id=tid))
    out = inject_workstreams(store, out, roster)
    for t in out:
        if t.get("agent") in roster.private or has_private(t.get("title")):
            t["title"] = "private"
            t["targets"] = []
            t.pop("lane", None)
        if t.get("agent") in set(load_policy(store).get("held_agents") or []) and t.get("origin") != "fill":
            t["held"] = True
    return out


def critical_path(tasks):
    """Ordered gates from depends_on (computed here; the backlog's own critical-path.json is only read).

    gate  = 0 with no dependency, else 1 + max(gate of dependencies); None for cycles or unknown dependencies.
    tail  = length of the longest chain of not-done tasks waiting on this one (itself included).
    chain = the longest remaining chain of not-done tasks.
    order = every not-done task by gate, longer tail, stage, priority, id.
    """
    by_id = {t["id"]: t for t in tasks}
    gate, state, cyc = {}, {}, set()

    def visit(tid, stack):
        if tid in gate:
            return gate[tid]
        if state.get(tid) == 1:
            cyc.update(stack[stack.index(tid):])
            return None
        state[tid] = 1
        g, bad = 0, False
        for d in _deps(by_id[tid]):
            if d not in by_id:
                bad = True
                continue
            dg = visit(d, stack + [tid])
            if dg is None:
                bad = True
            else:
                g = max(g, dg + 1)
        state[tid] = 2
        gate[tid] = None if (bad or tid in cyc) else g
        return gate[tid]

    for tid in sorted(by_id):
        visit(tid, [])
    for tid in cyc:
        gate[tid] = None
    open_ids = [t["id"] for t in tasks if t.get("status") not in DONE_WORDS]
    children = {i: [] for i in open_ids}
    for i in open_ids:
        for d in _deps(by_id[i]):
            if d in children:
                children[d].append(i)
    tail = {}

    def tl(i, seen=()):
        if i in tail:
            return tail[i]
        if i in seen:
            return 1
        tail[i] = 1 + max([tl(c, seen + (i,)) for c in children[i]] or [0])
        return tail[i]

    for i in open_ids:
        tl(i)

    def okey(i):
        t = by_id[i]
        g = gate.get(i)
        return (g if g is not None else 10 ** 6, -tail.get(i, 1), t.get("stage", 9), t.get("priority", 50), i)

    order = sorted(open_ids, key=okey)
    chain = []
    startable = [i for i in open_ids if gate.get(i) is not None]
    if startable:
        cur = sorted(startable, key=lambda i: (-tail[i], gate[i], by_id[i].get("stage", 9), by_id[i].get("priority", 50), i))[0]
        while cur:
            chain.append(cur)
            nxt = [c for c in children[cur] if gate.get(c) is not None]
            cur = sorted(nxt, key=lambda i: (-tail[i], by_id[i].get("priority", 50), i))[0] if nxt else None
    gates = {}
    for t in tasks:
        g = gate.get(t["id"])
        if g is not None:
            gates.setdefault(g, []).append(t["id"])
    return {"schema": "agent-conductor/critical-path-view@1", "source": "agents-backlog/critical-path@1 + tasks/public-tasks.json",
            "gates": [{"gate": g, "tasks": sorted(gates[g])} for g in sorted(gates)], "chain": chain, "order": order,
            "tail": {i: tail[i] for i in sorted(tail)},
            "unresolved": sorted(t["id"] for t in tasks if gate.get(t["id"]) is None), "cycles": sorted(cyc)}


def unmet(task, by_id):
    return [d for d in _deps(task) if d not in by_id or by_id[d].get("status") != "done"]


def effective_status(task, by_id):
    """What the page shows: blocked-on-Edgar when a gate is set, blocked-on-deps while a dependency is open."""
    if task.get("status") != "queued":
        return task.get("status")
    if task.get("gate"):
        return "blocked-on-Edgar"
    if unmet(task, by_id):
        return "blocked-on-deps"
    return "queued"


def _split_target(t):
    k, _, rest = str(t).partition(":")
    return k, rest


def targets_overlap(a, b):
    """SOP-WorkStealing: same key (host, repo or mtl) and one path is a prefix of the other."""
    for x in a or []:
        kx, px = _split_target(x)
        for y in b or []:
            ky, py = _split_target(y)
            if kx == ky and (px.startswith(py) or py.startswith(px)):
                return True
    return False


def write_like(t):
    """One-writer-per-folder: a task that writes (or drafts) to a named target."""
    return t.get("mode") in ("write", "own-lane", "draft-only") and bool(t.get("targets"))


def counts_as_writing(t):
    """A writing workstream that counts toward maxWritingWorkstreams.

    Read-only, watcher and upkeep (origin 'fill') helpers do not count and may fill remaining slots.
    """
    if t.get("origin") == "fill":
        return False
    if t.get("mode") in ("read-only", "watcher"):
        return False
    return write_like(t)


def writing_count(tasks):
    return sum(1 for t in tasks if t.get("status") in ACTIVE and counts_as_writing(t))


def writing_cap(cfg):
    try:
        n = int(cfg.get("maxWritingWorkstreams", 6))
    except (TypeError, ValueError):
        n = 6
    return max(0, n)


def conflicts(task, tasks):
    if not write_like(task):
        return None
    for o in tasks:
        if o["id"] != task["id"] and o.get("status") in ACTIVE and write_like(o) and targets_overlap(task["targets"], o["targets"]):
            return o["id"]
    return None


def candidates(tasks, roster, cp=None, policy=None):
    """Unblocked, dispatchable queued tasks, best first: preferred writers, queue head, then critical chain."""
    cp = cp or critical_path(tasks)
    by_id = {t["id"]: t for t in tasks}
    tail = cp["tail"]
    pol = policy or {}
    held = set(pol.get("held_agents") or [])
    pref = policy_ids(pol, "preferred_writers")
    head = policy_ids(pol, "queue_head")
    out = [t for t in tasks if t.get("status") == "queued" and t.get("dispatchable", True) and not t.get("gate")
           and not unmet(t, by_id) and t["id"] not in cp["unresolved"] and t.get("runner", "chat") != "human"
           and not t.get("held") and t.get("agent") not in held]
    def rank(t):
        if t["id"] in pref:
            return (0, pref.index(t["id"]))
        if t["id"] in head:
            return (1, head.index(t["id"]))
        return (2, -tail.get(t["id"], 1), t.get("stage", 9), t.get("priority", 50), t["id"])
    out.sort(key=rank)
    return out


# ------------------------------------------------------------------ slots
def occupancy(roster, tasks, beats, now=None):
    """{(agent, host): {"used": [n..], "count": int, "overLimit": bool}} from active tasks and un-ended recent beats."""
    now = now or utcnow()
    used = {(a, h): set() for a in roster.slugs for h in roster.hosts}
    for t in tasks:
        if t.get("status") in ACTIVE and t.get("slot"):
            p = parse_sub_slug(t["slot"], roster.hosts)
            if p and (p["agent"], p["host"]) in used:
                used[(p["agent"], p["host"])].add(p["n"])
    for b in beats or []:
        p = parse_sub_slug(b.get("slug") if isinstance(b, dict) else None, roster.hosts)
        if not p or (p["agent"], p["host"]) not in used or parse_iso(b.get("ended")):
            continue
        at = parse_iso(b.get("at"))
        if at is None or (now - at).total_seconds() > roster.down_sec:
            continue
        used[(p["agent"], p["host"])].add(p["n"])
    return {k: {"used": sorted(v), "count": len(v), "overLimit": len(v) > roster.slots_per_host or any(n > roster.slots_per_host for n in v)}
            for k, v in used.items()}


def total_count(occ, roster, agent):
    return sum(occ[(agent, h)]["count"] for h in roster.hosts)


def free_slot(occ, roster, agent, host, force=False):
    """Lowest free number within the 4-per-host cap. With force: the next number above slotsPerHost
    (flagged overLimit by the caller). There is no cross-host per-agent total cap."""
    taken = set(occ[(agent, host)]["used"])
    cap = roster.cap(agent, host)
    if len(taken) < cap:
        for n in range(1, roster.slots_per_host + 1):
            if n not in taken:
                return n
    if force:
        for n in range(1, roster.slots_per_host + 1):
            if n not in taken:
                return n
        n = roster.slots_per_host + 1
        while n in taken:
            n += 1
        return n
    return None


# ------------------------------------------------------------------ beats
def make_beat(task, agent, host, n, now, private=False, ended=None, error="", over=False, ollama=False, slots=SLOTS):
    started = task.get("started") or iso(now)
    b = {"slug": sub_slug(agent, host, n), "kind": "subagent", "parent": agent, "host": host, "at": iso(now),
         "task": "private" if private else str(task.get("title", ""))[:120], "started": started, "ended": ended,
         "version": VERSION, "userPlayable": False, "ollamaPlayable": bool(ollama),
         "uptimeSec": max(0, int((now - (parse_iso(started) or now)).total_seconds())),
         "error": "" if private else error}
    if over or n > slots:
        b["overLimit"] = True
    return b


def save_beat(store, beat):
    """Always keep the beat in the local beats file; also POST it when EDGAR_KEY is set."""
    doc = store.beats()
    doc.update({"schema": BEAT_SCHEMA, "example": False, "generatedAt": beat["at"]})
    doc["beats"] = [b for b in doc.get("beats", []) if b.get("slug") != beat["slug"]] + [beat]
    store._write(store.beats_path, doc)
    store._write(os.path.join(store.pub, "beats.json"), doc)
    key = os.environ.get("EDGAR_KEY")
    if not key:
        return {"sent": False, "reason": "EDGAR_KEY not set; local beats only"}
    base = os.environ.get("CONDUCTOR_BEAT_BASE", DEFAULT_BEAT_BASE).rstrip("/")
    url = "%s/agents/app-heartbeat-agent/%s/beat" % (base, urllib.parse.quote(beat["slug"], safe="-"))
    body = {k: v for k, v in beat.items() if k not in ("slug", "at")}
    n = (parse_sub_slug(beat["slug"]) or {}).get("n")
    if n:
        body["n"] = n
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST", headers={
        "content-type": "application/json", "x-edgar-key": key, "user-agent": "agent-conductor/%s" % VERSION})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return {"sent": True, "status": r.status}
    except Exception as e:
        store.log_event("beat-post-failed", "POST %s failed: %s" % (beat["slug"], type(e).__name__))
        return {"sent": False, "reason": "POST failed: %s" % type(e).__name__}


# ------------------------------------------------------------------ ollama
def host_ollama(cfg, host):
    env = os.environ.get("CONDUCTOR_OLLAMA_%s" % host.upper())
    if env:
        return env.rstrip("/")
    if host == "box" and os.environ.get("OLLAMA_HOST"):
        v = os.environ["OLLAMA_HOST"]
        return (v if v.startswith("http") else "http://" + v).rstrip("/")
    v = ((cfg.get("hosts") or {}).get(host) or {}).get("ollama")
    return v.rstrip("/") if v else None


def ollama_tags(base, timeout=3):
    with urllib.request.urlopen(base + "/api/tags", timeout=timeout) as r:
        return [m.get("name") for m in json.load(r).get("models", [])]


def ollama_reachable(base):
    if not base:
        return {"reachable": None, "reason": "not wired yet", "models": []}
    try:
        return {"reachable": True, "models": ollama_tags(base)}
    except Exception as e:
        return {"reachable": False, "reason": type(e).__name__, "models": []}


def default_model(cfg, base=None, explicit=None):
    """Explicit, then CONDUCTOR_MODEL, then config.model, then the first row of `ollama list`, then the first tag."""
    if explicit:
        return explicit
    if os.environ.get("CONDUCTOR_MODEL"):
        return os.environ["CONDUCTOR_MODEL"]
    if cfg.get("model"):
        return cfg["model"]
    try:
        out = subprocess.run(["ollama", "list"], capture_output=True, text=True, timeout=10).stdout.splitlines()
        if len(out) > 1 and out[1].split():
            return out[1].split()[0]
    except Exception:
        pass
    try:
        names = ollama_tags(base) if base else []
        return names[0] if names else None
    except Exception:
        return None


def ollama_generate(base, model, prompt, timeout=300, num_predict=256):
    body = json.dumps({"model": model, "prompt": prompt, "stream": False, "options": {"num_predict": num_predict}})
    req = urllib.request.Request(base + "/api/generate", data=body.encode(), method="POST",
                                 headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r).get("response", "").strip()


# ------------------------------------------------------------------ fill (read-only upkeep so no agent idles)
def fill_templates(store):
    return (store.cp_doc().get("per_agent_fill") or {}).get("templates", [])


def fill_task(tpl, agent, host, roster, cfg, seq):
    a = roster.agents[agent]
    fmt = {"agent": agent, "host": host, "repo": a.get("repo") or ""}
    targets = [x.format(**fmt) for x in tpl.get("targets", [])]
    ollama = bool(host_ollama(cfg, host))
    return {"id": "%s@%s@%s#%d" % (tpl["id"], agent, host, seq), "title": tpl["title"].format(**fmt), "agent": agent,
            "host": host, "targets": targets, "mode": tpl.get("mode", "read-only"), "depends_on": [], "gate": None,
            "priority": 90, "stage": 9, "status": "queued", "origin": "fill", "template": tpl["id"],
            "runner": "ollama" if ollama else "chat", "dispatchable": True}


# ------------------------------------------------------------------ scheduling
def commit(ov, task):
    if task.get("origin") in ("fill", "local"):
        ov["tasks"][task["id"]] = {k: v for k, v in task.items() if k not in ("effective", "blocked_by", "id")}
    else:
        ov["tasks"][task["id"]] = {k: task[k] for k in STATE_KEYS if k in task}


def place(store, ov, task, agent, host, n, now, roster, cfg, over=False):
    """Record one assignment: the task, an outbox line (chat work), a beat and a memory event."""
    slug = sub_slug(agent, host, n)
    private = agent in roster.private
    task.update({"run_host": host, "slot": slug, "status": "dispatched", "assigned_at": iso(now), "started": iso(now)})
    task.pop("ended", None)
    task.pop("error", None)
    runner = task.get("runner", "chat")
    delivered = None
    if runner != "ollama":
        delivered = {"schema": "agent-conductor/outbox@1", "at": iso(now), "task_id": task["id"], "agent": agent,
                     "host": host, "slot": slug, "title": "private" if private else task.get("title", ""),
                     "targets": [] if private else task.get("targets", []), "mode": task.get("mode"),
                     "stage": task.get("stage"), "depends_on": _deps(task), "origin": task.get("origin"),
                     "delivery": "pending: the relay delivers this; the conductor cannot start Grok Bot chat agents"}
        store.outbox_append(agent, delivered)
    beat = make_beat(task, agent, host, n, now, private=private, over=over, ollama=bool(host_ollama(cfg, host)) and runner == "ollama",
                     slots=roster.slots_per_host)
    sent = save_beat(store, beat)
    did = mirror_queue(store, "dispatch", task, agent=agent, host=host, slot=slug, now=now)
    if did:
        task["dispatch_id"] = did
    commit(ov, task)
    store.log_event("assign", "%s -> %s%s%s" % (task["id"], slug, " (OVER LIMIT)" if beat.get("overLimit") else "",
                                                 " via outbox" if delivered else " via ollama worker"),
                    agent=agent, host=host, slot=slug, task=task["id"], now=now, beatSent=sent["sent"])
    return {"task": task["id"], "agent": agent, "host": host, "n": n, "slot": slug, "overLimit": bool(beat.get("overLimit")),
            "outbox": bool(delivered), "runner": runner, "beatSent": sent["sent"]}


def reap_stale(store, ov, tasks, roster, cfg, now):
    limit = int(cfg.get("runTimeoutSec", 900))
    out = []
    for t in tasks:
        if t.get("status") != "running":
            continue
        s = parse_iso(t.get("started"))
        p = parse_sub_slug(t.get("slot"), roster.hosts)
        if s and p and (now - s).total_seconds() > limit:
            t.update({"status": "down", "error": "worker timed out or the conductor stopped", "ended": iso(now)})
            save_beat(store, make_beat(t, p["agent"], p["host"], p["n"], now, p["agent"] in roster.private, ended=iso(now),
                                       error="worker timed out", slots=roster.slots_per_host))
            t["ran_slot"], t["slot"] = t["slot"], None
            commit(ov, t)
            store.log_event("reap", "%s marked down: running longer than %ds" % (t["id"], limit), agent=t.get("agent"), task=t["id"], now=now)
            out.append(t["id"])
    return out


def pick_host(task, agent, roster, occ, cfg, strict_host=None):
    """The slot sits on the host where the work happens.

    If the task names a host (or strict_host is set), only that host is considered. If the agent has
    no free slot there, the task waits; it is never placed on another host. Tasks with no host (for
    example a public-tasks item) may use any host, preferring the home host then the emptiest one.
    """
    pinned = strict_host or (task.get("host") if task.get("host") in roster.hosts else None)
    if pinned:
        if task.get("runner") == "ollama" and not host_ollama(cfg, pinned):
            return None, None
        n = free_slot(occ, roster, agent, pinned)
        return (pinned, n) if n else (None, None)
    hosts = list(roster.hosts)
    if task.get("runner") == "ollama":
        hosts = [h for h in hosts if host_ollama(cfg, h)]
    home = roster.home(agent)

    def key(h):
        return (occ[(agent, h)]["count"], 0 if h == home else 1, list(roster.hosts).index(h))
    for h in sorted(hosts, key=key):
        n = free_slot(occ, roster, agent, h)
        if n:
            return h, n
    return None, None


def schedule(store, now=None, fill=True):
    now = now or utcnow()
    cfg = store.config()
    roster = Roster(store.agents())
    ov = store.overlay()
    tasks = merged_tasks(store, roster)
    reaped = reap_stale(store, ov, tasks, roster, cfg, now)
    cp = critical_path(tasks)
    occ = occupancy(roster, tasks, store.beats().get("beats", []), now)
    pol = load_policy(store)
    if "maxWritingWorkstreams" not in cfg and pol.get("write_cap") is not None:
        cfg["maxWritingWorkstreams"] = pol["write_cap"]
    max_w = writing_cap(cfg)
    n_writing = writing_count(tasks)
    assigned, skipped = [], []
    for task in candidates(tasks, roster, cp, policy=pol):
        agent = task.get("agent")
        if not roster.dispatchable(agent):
            skipped.append({"task": task["id"], "reason": "agent %s is not dispatchable (private or unknown)" % agent})
            continue
        c = conflicts(task, tasks)
        if c:
            skipped.append({"task": task["id"], "reason": "single writer: targets overlap with active %s" % c})
            continue
        if counts_as_writing(task) and n_writing >= max_w:
            skipped.append({"task": task["id"], "reason": "writing cap reached (%d); waiting at head of queue in critical-path order" % max_w})
            continue
        h, n = pick_host(task, agent, roster, occ, cfg)
        if not h:
            pinned = task.get("host") if task.get("host") in roster.hosts else None
            if pinned:
                skipped.append({"task": task["id"], "reason": "no free slot for %s on %s; the work stays on that host" % (agent, pinned)})
            else:
                skipped.append({"task": task["id"], "reason": "no free slot for %s on any host" % agent})
            continue
        assigned.append(place(store, ov, task, agent, h, n, now, roster, cfg))
        occ[(agent, h)]["used"] = sorted(set(occ[(agent, h)]["used"]) | {n})
        occ[(agent, h)]["count"] += 1
        if counts_as_writing(task):
            n_writing += 1
    filled = []
    if fill:
        tpls = fill_templates(store)
        cool = int(cfg.get("fillCooldownSec", 3600))
        for agent in roster.slugs:
            if not roster.dispatchable(agent):
                continue
            for host in roster.hosts:
                while occ[(agent, host)]["count"] < roster.cap(agent, host):
                    pick = None
                    for tpl in tpls:
                        if tpl.get("mode") != "read-only" and roster.agents[agent].get("write_mode") == "read-only":
                            continue
                        if not roster.agents[agent].get("repo") and "{repo}" in json.dumps(tpl):
                            continue
                        same = [t for t in tasks if t.get("template") == tpl["id"] and t.get("agent") == agent and t.get("host") == host]
                        if any(t["status"] in ACTIVE for t in same):
                            continue
                        last = max([parse_iso(t.get("ended")) for t in same if parse_iso(t.get("ended"))] or [None], key=lambda x: x or dt.datetime.min.replace(tzinfo=dt.timezone.utc))
                        if last and (now - last).total_seconds() < cool:
                            continue
                        pick = tpl
                        break
                    if not pick:
                        break
                    seq = 1 + sum(1 for t in tasks if t.get("template") == pick["id"] and t.get("agent") == agent and t.get("host") == host)
                    ft = fill_task(pick, agent, host, roster, cfg, seq)
                    c = conflicts(ft, tasks)
                    n = free_slot(occ, roster, agent, host)
                    if c or not n:
                        break
                    tasks.append(ft)
                    filled.append(place(store, ov, ft, agent, host, n, now, roster, cfg))
                    occ[(agent, host)]["used"] = sorted(set(occ[(agent, host)]["used"]) | {n})
                    occ[(agent, host)]["count"] += 1
    store.save_overlay(ov)
    idle = [a for a in roster.slugs if roster.dispatchable(a) and total_count(occ, roster, a) == 0]
    return {"assigned": assigned, "filled": filled, "skipped": skipped, "reaped": reaped, "idleAgents": idle}


def assign_manual(store, task_id, host=None, force=False, now=None):
    now = now or utcnow()
    cfg = store.config()
    roster = Roster(store.agents())
    ov = store.overlay()
    tasks = merged_tasks(store, roster)
    task = next((t for t in tasks if t["id"] == task_id), None)
    if not task:
        return {"ok": False, "reason": "unknown task %s" % task_id}
    if task.get("status") != "queued" or not task.get("dispatchable", True):
        return {"ok": False, "reason": "task is %s, not a dispatchable queued task" % task.get("status")}
    by_id = {t["id"]: t for t in tasks}
    if task.get("gate"):
        return {"ok": False, "reason": "blocked-on-Edgar: gate is cleared in the backlog critical-path.json by GbotAR0"}
    if unmet(task, by_id):
        return {"ok": False, "reason": "blocked by %s" % ", ".join(unmet(task, by_id))}
    agent = task.get("agent")
    if not roster.dispatchable(agent):
        return {"ok": False, "reason": "agent %s is not dispatchable" % agent}
    pinned = task.get("host") if task.get("host") in roster.hosts else None
    if host and host not in roster.hosts:
        return {"ok": False, "reason": "host must be one of %s" % ", ".join(roster.hosts)}
    if pinned and host and host != pinned:
        return {"ok": False, "reason": "host means where the work happens; this task is pinned to %s" % pinned}
    c = conflicts(task, tasks)
    if c and not force:
        return {"ok": False, "reason": "single writer: targets overlap with active %s" % c}
    if counts_as_writing(task) and writing_count(tasks) >= writing_cap(cfg):
        return {"ok": False, "reason": "writing cap reached (%d); waiting at head of queue in critical-path order" % writing_cap(cfg)}
    occ = occupancy(roster, tasks, store.beats().get("beats", []), now)
    want = host or pinned
    if want:
        n = free_slot(occ, roster, agent, want, force=bool(force))
        h = want
    else:
        h, n = pick_host(task, agent, roster, occ, cfg)
        if not h and force:
            h = roster.home(agent) or roster.hosts[0]
            n = free_slot(occ, roster, agent, h, force=True)
    if not n:
        return {"ok": False, "reason": "no free slot for %s on %s (use force for a flagged over-limit slot on that same host)" % (agent, want or "any host")}
    over = n > roster.slots_per_host
    res = place(store, ov, task, agent, h, n, now, roster, cfg, over=over)
    store.save_overlay(ov)
    return dict(res, ok=True)


def set_status(store, task_id, status, now=None, result=None):
    now = now or utcnow()
    if status not in SETTABLE:
        return {"ok": False, "reason": "status must be one of %s" % ", ".join(SETTABLE)}
    roster = Roster(store.agents())
    ov = store.overlay()
    tasks = merged_tasks(store, roster)
    task = next((t for t in tasks if t["id"] == task_id), None)
    if not task:
        return {"ok": False, "reason": "unknown task %s" % task_id}
    p = parse_sub_slug(task.get("slot"), roster.hosts)
    was_active = task.get("status") in ACTIVE
    slot = task.get("slot")
    task["status"] = status
    if result:
        task["result"] = str(result)[:2000]
    if status in ("done", "down", "cancelled"):
        task["ended"] = iso(now)
    if p and was_active and status not in ACTIVE:
        save_beat(store, make_beat(task, p["agent"], p["host"], p["n"], now, p["agent"] in roster.private, ended=iso(now),
                                   error="" if status == "done" else status, slots=roster.slots_per_host))
        task["ran_slot"], task["slot"] = task["slot"], None
    ev = {"done": "done", "down": "fail", "cancelled": "void"}.get(status)
    if ev:
        mirror_queue(store, ev, dict(task, slot=slot or task.get("ran_slot")), agent=task.get("agent"),
                     host=task.get("run_host") or task.get("host"), slot=slot or task.get("ran_slot"), now=now,
                     note=status if status != "done" else "")
    commit(ov, task)
    store.save_overlay(ov)
    store.log_event("status", "%s -> %s" % (task_id, status), agent=task.get("agent"), task=task_id, now=now)
    return {"ok": True, "task": task_id, "status": status}


def add_task(store, spec, now=None):
    """Local task (origin 'local'): lives only in this module's overlay, never in the backlog task files."""
    now = now or utcnow()
    roster = Roster(store.agents())
    agent = spec.get("agent")
    title = str(spec.get("title", "")).strip()[:200]
    if not title:
        return {"ok": False, "reason": "title is required"}
    if not roster.dispatchable(agent):
        return {"ok": False, "reason": "agent must be a dispatchable roster slug"}
    if has_private(title):
        return {"ok": False, "reason": "title contains a private term; keep it out of the repo"}
    ov = store.overlay()
    n = 1 + max([int(re.sub(r"\D", "", k) or 0) for k in ov["tasks"] if k.startswith("L-")] or [0])
    t = {"id": "L-%03d" % n, "title": title, "agent": agent, "host": spec.get("host") if spec.get("host") in roster.hosts else None,
         "targets": [], "mode": spec.get("mode") or "read-only", "depends_on": [d for d in (spec.get("depends_on") or []) if isinstance(d, str)],
         "gate": None, "priority": int(spec.get("priority", 50)), "stage": 9, "status": "queued", "origin": "local",
         "runner": spec.get("runner") if spec.get("runner") in ("chat", "ollama") else "chat", "dispatchable": True, "created": iso(now)}
    if spec.get("prompt"):
        t["prompt"] = str(spec["prompt"])[:1000]
    commit(ov, t)
    store.save_overlay(ov)
    store.log_event("task-added", "%s added (local task)" % t["id"], agent=agent, task=t["id"], now=now)
    return {"ok": True, "task": t}


def spawn(store, agent, host, model=None, task_id=None, now=None):
    """Start a local Ollama worker for one sub-agent. Ollama only drafts a short plan; it never marks a real
    backlog task done. Eligible: dispatched fill/local tasks with runner 'ollama' on this agent and host."""
    now = now or utcnow()
    cfg = store.config()
    roster = Roster(store.agents())
    if agent not in roster.agents or host not in roster.hosts:
        return {"ok": False, "reason": "unknown agent or host"}
    if not roster.dispatchable(agent):
        return {"ok": False, "reason": "the private seat is never run by the conductor"}
    base = host_ollama(cfg, host)
    if not base:
        store.log_event("spawn-skipped", "no ollama endpoint for host %s (not wired yet)" % host, agent=agent, host=host, now=now)
        return {"ok": False, "reason": "host %s has no ollama endpoint (not wired yet)" % host, "ollama": None}
    probe = ollama_reachable(base)
    if not probe["reachable"]:
        store.log_event("ollama-unreachable", "%s unreachable (%s); nothing started" % (base, probe.get("reason")), agent=agent, host=host, now=now)
        return {"ok": False, "reason": "ollama unreachable at %s (%s)" % (base, probe.get("reason")), "ollama": False}
    mdl = default_model(cfg, base, model)
    if not mdl or (probe["models"] and mdl not in probe["models"]):
        store.log_event("ollama-no-model", "model %s not found on %s" % (mdl, base), agent=agent, host=host, now=now)
        return {"ok": False, "reason": "model %s not available at %s" % (mdl, base), "ollama": True}
    with store.lock():
        ov = store.overlay()
        tasks = merged_tasks(store, roster)
        pool = [t for t in tasks if t.get("agent") == agent and t.get("run_host") == host and t.get("status") == "dispatched"
                and t.get("runner") == "ollama" and t.get("origin") in ("fill", "local")]
        if task_id:
            pool = [t for t in pool if t["id"] == task_id]
        if not pool:  # make one: an upkeep or local task for this agent on this host
            q = [t for t in tasks if t.get("agent") == agent and t.get("status") == "queued" and t.get("origin") in ("local",)
                 and t.get("runner") == "ollama"]
            if q:
                r = assign_manual(store, q[0]["id"], host, now=now)
                if not r.get("ok"):
                    return r
            else:
                r = schedule_fill_one(store, agent, host, now)
                if not r.get("ok"):
                    return r
            ov = store.overlay()
            tasks = merged_tasks(store, roster)
            pool = [t for t in tasks if t.get("agent") == agent and t.get("run_host") == host and t.get("status") == "dispatched"
                    and t.get("runner") == "ollama" and t.get("origin") in ("fill", "local")]
        if not pool:
            return {"ok": False, "reason": "no ollama-eligible task for %s on %s" % (agent, host), "ollama": True}
        task = sorted(pool, key=lambda t: t.get("slot") or "")[0]
        p = parse_sub_slug(task["slot"], roster.hosts)
        task.update({"status": "running", "started": iso(now)})
        commit(ov, task)
        store.save_overlay(ov)
        save_beat(store, make_beat(task, agent, host, p["n"], now, ollama=True, slots=roster.slots_per_host))
        store.log_event("spawn", "ollama worker %s started with model %s" % (task["slot"], mdl), agent=agent, host=host,
                        slot=task["slot"], task=task["id"], now=now, model=mdl)
    prompt = task.get("prompt") or ("You are sub-agent worker %s in Edgar's Agent Conductor. Task: %s. Write a 3-step plan, at most "
                                    "100 words. Say what you would do; do not claim to have done anything." % (task["slot"], task["title"]))
    err, text = None, None
    try:
        text = ollama_generate(base, mdl, prompt, timeout=int(cfg.get("generateTimeoutSec", 300)), num_predict=int(cfg.get("numPredict", 200)))
    except Exception as e:
        err = "%s: %s" % (type(e).__name__, str(e)[:120])
    end = utcnow()
    with store.lock():
        ov = store.overlay()
        task = next(t for t in merged_tasks(store, roster) if t["id"] == task["id"])
        slot = task["slot"]
        if err:
            task.update({"status": "down", "error": err, "ended": iso(end)})
        else:
            task.update({"status": "done", "result": text[:2000], "ended": iso(end), "model": mdl})
        task["ran_slot"], task["slot"] = slot, None
        commit(ov, task)
        store.save_overlay(ov)
        save_beat(store, make_beat(task, agent, host, p["n"], end, ended=iso(end), error=err or "", ollama=True, slots=roster.slots_per_host))
        store.log_event("result" if not err else "ollama-error", (text or "")[:800] if not err else err, agent=agent, host=host,
                        slot=slot, task=task["id"], now=end, model=mdl)
    return {"ok": not err, "task": task["id"], "slot": slot, "model": mdl, "ollama": True, "result": text if not err else None, "error": err}


def schedule_fill_one(store, agent, host, now):
    """Spawn helper: create and place one upkeep task for agent on host if the agent has room."""
    cfg = store.config()
    roster = Roster(store.agents())
    ov = store.overlay()
    tasks = merged_tasks(store, roster)
    occ = occupancy(roster, tasks, store.beats().get("beats", []), now)
    n = free_slot(occ, roster, agent, host)
    if not n:
        return {"ok": False, "reason": "no free planned slot for %s on %s" % (agent, host)}
    for tpl in fill_templates(store):
        if tpl.get("mode") != "read-only" and roster.agents[agent].get("write_mode") == "read-only":
            continue
        if not roster.agents[agent].get("repo") and "{repo}" in json.dumps(tpl):
            continue
        if any(t.get("template") == tpl["id"] and t.get("agent") == agent and t.get("host") == host and t["status"] in ACTIVE for t in tasks):
            continue
        seq = 1 + sum(1 for t in tasks if t.get("template") == tpl["id"] and t.get("agent") == agent and t.get("host") == host)
        ft = fill_task(tpl, agent, host, roster, cfg, seq)
        ft["runner"] = "ollama"
        if conflicts(ft, tasks):
            continue
        r = place(store, ov, ft, agent, host, n, now, roster, cfg)
        store.save_overlay(ov)
        return dict(r, ok=True)
    return {"ok": False, "reason": "no upkeep template free for %s on %s" % (agent, host)}


def tick(store, run=False, now=None, log_idle=True, fill=True):
    now = now or utcnow()
    with store.lock():
        res = schedule(store, now, fill=fill)
        if res["assigned"] or res["filled"] or res["skipped"] or res["reaped"] or log_idle:
            store.log_event("run", "tick: %d assigned, %d upkeep, %d skipped, %d idle agents" %
                            (len(res["assigned"]), len(res["filled"]), len(res["skipped"]), len(res["idleAgents"])), now=now,
                            assigned=[a["task"] for a in res["assigned"] + res["filled"]])
        export(store, now)
    res["spawned"] = []
    if run:
        for a in res["assigned"] + res["filled"]:
            if a["runner"] == "ollama":
                res["spawned"].append(spawn(store, a["agent"], a["host"]))
        with store.lock():
            export(store)
    return res


# ------------------------------------------------------------------ export (public-safe JSON the page reads)
def public_agents(roster):
    doc = json.loads(json.dumps(roster.doc))
    for a in doc.get("agents", []):
        if a.get("private"):
            for k in list(a):
                if k not in ("slug", "private", "home_host", "slots", "rooms", "teams", "dispatch"):
                    del a[k]
            a["name"] = "private seat"
    return doc


def export(store, now=None):
    now = now or utcnow()
    roster = Roster(store.agents())
    tasks = merged_tasks(store, roster)
    by_id = {t["id"]: t for t in tasks}
    cp = critical_path(tasks)
    cp["generatedAt"] = iso(now)
    view = []
    for t in tasks:
        v = {k: t.get(k) for k in ("id", "title", "agent", "host", "run_host", "slot", "targets", "mode", "depends_on", "gate",
                                   "priority", "stage", "status", "origin", "runner", "dispatchable", "started", "ended", "source_status")}
        v["effective"] = effective_status(t, by_id)
        v["blocked_by"] = unmet(t, by_id) if t.get("status") == "queued" else []
        if t.get("result") and t.get("agent") not in roster.private:
            v["result"] = t["result"][:600]
        view.append(v)
    ev = store.events()
    runs = [e for e in ev if e["type"] == "run"]
    mem = {"schema": "agent-conductor/memory-view@1", "note": "Tail of memory/events.jsonl (append-only). Full log stays in the state folder.",
           "generatedAt": iso(now), "total": len(ev), "lastRun": runs[-1]["at"] if runs else None, "events": ev[-300:]}
    pub = store.pub
    store._write(os.path.join(pub, "agents.json"), public_agents(roster))
    store._write(os.path.join(pub, "tasks.json"), {"schema": "agent-conductor/tasks-view@1", "generatedAt": iso(now), "count": len(view), "tasks": view})
    store._write(os.path.join(pub, "critical-path.json"), cp)
    store._write(os.path.join(pub, "memory.json"), mem)
    store._write(os.path.join(pub, "beats.json"), store.beats())
    return {"tasks": len(view), "events": len(ev)}


def init_state(store):
    os.makedirs(store.state, exist_ok=True)
    if not os.path.exists(store.config_path):
        store._write(store.config_path, {
            "schema": "agent-conductor/config@1",
            "note": "hosts.<name>.ollama is the Ollama URL for that computer; null means not wired yet. model null means the first row of `ollama list`. maxWritingWorkstreams caps writing work across every agent and host; read-only, upkeep and watcher helpers do not count. Mini keeps miniFreeGb GB free.",
            "model": None, "runTimeoutSec": 900, "generateTimeoutSec": 300, "numPredict": 200, "idleLogSec": 600, "fillCooldownSec": 3600,
            "maxWritingWorkstreams": 6, "miniFreeGb": 5,
            "miniFloor": "Mini keeps 5 GB free; big binaries stay off the Mini and Air, which get a POINTER.md instead.",
            "hosts": {"box": {"ollama": "http://localhost:11434"}, "studio": {"ollama": None}, "mini": {"ollama": None}, "air": {"ollama": None}}})
    else:
        cfg = store.config()
        changed = False
        if "maxWritingWorkstreams" not in cfg:
            cfg["maxWritingWorkstreams"] = 6
            changed = True
        if "miniFreeGb" not in cfg:
            cfg["miniFreeGb"] = 5
            changed = True
        if "miniFloor" not in cfg:
            cfg["miniFloor"] = "Mini keeps 5 GB free; big binaries stay off the Mini and Air, which get a POINTER.md instead."
            changed = True
        if changed:
            store._write(store.config_path, cfg)
    if not store.events():
        store.log_event("init", "Agent Conductor %s state created. Nothing assigned yet; no heartbeats recorded." % VERSION)
    return export(store)


def ping(store):
    cfg = store.config()
    base = host_ollama(cfg, "box")
    probe = ollama_reachable(base)
    return {"runner": True, "version": VERSION, "ollama": {"reachable": probe["reachable"], "reason": probe.get("reason"),
            "model": default_model(cfg, base) if probe["reachable"] else None},
            "hostsWithOllama": {h: bool(host_ollama(cfg, h)) for h in HOSTS}, "beatPost": bool(os.environ.get("EDGAR_KEY")),
            "maxWritingWorkstreams": writing_cap(cfg), "miniFreeGb": cfg.get("miniFreeGb", 5)}


# ------------------------------------------------------------------ http
class Handler(http.server.SimpleHTTPRequestHandler):
    store = None
    server_version = "AgentConductor/" + VERSION

    def __init__(self, *a, **kw):
        super().__init__(*a, directory=SITE, **kw)

    def log_message(self, fmt, *args):
        sys.stderr.write("[serve] " + fmt % args + "\n")

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def translate_path(self, path):
        p = urllib.parse.unquote(urllib.parse.urlparse(path).path)
        if p.startswith("/monitor-data/"):
            full = os.path.normpath(os.path.join(self.store.pub, p[len("/monitor-data/"):]))
            if full.startswith(self.store.pub + os.sep) and full.endswith(".json"):
                return full
            return os.path.join(SITE, "__none__")
        return super().translate_path(path)

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 65536:
            raise ValueError("body too large")
        if n == 0:
            return {}
        if "json" not in (self.headers.get("Content-Type") or ""):
            raise ValueError("Content-Type must be application/json")
        v = json.loads(self.rfile.read(n).decode())
        if not isinstance(v, dict):
            raise ValueError("JSON object expected")
        return v

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        s = self.store
        if path == "/api/heartbeats":
            return self._json(s.beats())
        if path == "/api/ping" or path == "/api/ollama":
            return self._json(ping(s))
        if path == "/api/tasks":
            return self._json(json.load(open(os.path.join(s.pub, "tasks.json"))))
        if path == "/api/memory":
            return self._json(json.load(open(os.path.join(s.pub, "memory.json"))))
        if path == "/api/critical-path":
            return self._json(json.load(open(os.path.join(s.pub, "critical-path.json"))))
        if path.startswith("/api/"):
            return self._json({"error": "unknown endpoint"}, 404)
        return super().do_GET()

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        origin = self.headers.get("Origin")
        if origin and urllib.parse.urlparse(origin).hostname not in ("localhost", "127.0.0.1", "::1"):
            return self._json({"error": "cross-origin POST refused"}, 403)
        s = self.store
        try:
            body = self._body()
            if path == "/api/tasks":
                with s.lock():
                    if body.get("id"):
                        r = set_status(s, body["id"], body.get("status", ""), result=body.get("result"))
                    else:
                        r = add_task(s, body)
                    export(s)
                return self._json(r, 200 if r.get("ok") else 400)
            if path == "/api/memory":
                text = str(body.get("text", "")).strip()[:1000]
                if not text:
                    return self._json({"ok": False, "reason": "text is required"}, 400)
                agent = body.get("agent") or None
                roster = Roster(s.agents())
                if agent in roster.private or has_private(text):
                    text = "private"
                with s.lock():
                    ev = s.log_event("note", text, agent=agent)
                    export(s)
                return self._json({"ok": True, "event": ev})
            if path == "/api/assign":
                with s.lock():
                    r = assign_manual(s, body.get("task_id", ""), body.get("host"), bool(body.get("force")))
                    export(s)
                return self._json(r, 200 if r.get("ok") else 409)
            if path == "/api/tick":
                return self._json(tick(s, run=bool(body.get("run"))))
            if path == "/api/spawn":
                r = spawn(s, body.get("agent", ""), body.get("host", ""), model=body.get("model"), task_id=body.get("task_id"))
                with s.lock():
                    export(s)
                return self._json(r, 200 if r.get("ok") else 409)
            return self._json({"error": "unknown endpoint"}, 404)
        except (ValueError, json.JSONDecodeError) as e:
            return self._json({"ok": False, "reason": str(e)}, 400)


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_server(store, host, port):
    return Server((host, port), type("BoundHandler", (Handler,), {"store": store}))


# ------------------------------------------------------------------ cli
def cmd_status(store):
    roster = Roster(store.agents())
    tasks = merged_tasks(store, roster)
    by_id = {t["id"]: t for t in tasks}
    counts = {}
    for t in tasks:
        e = effective_status(t, by_id)
        counts[e] = counts.get(e, 0) + 1
    cp = critical_path(tasks)
    print("tasks:", json.dumps(counts, sort_keys=True))
    print("critical chain:", " -> ".join(cp["chain"]) or "(none)")
    p = ping(store)
    print("ollama (box):", json.dumps(p["ollama"]))
    runs = [e for e in store.events() if e["type"] == "run"]
    print("last run:", runs[-1]["at"] if runs else "never")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Agent Conductor (Heartbeat Monitor v3)")
    ap.add_argument("--backlog", help="agents-backlog root, read-only (default $AB_ROOT or %s)" % DEFAULT_BACKLOG)
    ap.add_argument("--state-dir", help="where this module writes (default: the agents-backlog root when this module lives there, else ./state)")
    sp = ap.add_subparsers(dest="cmd", required=True)
    s = sp.add_parser("serve"); s.add_argument("--port", type=int, default=8787); s.add_argument("--bind", default="127.0.0.1")
    s = sp.add_parser("tick"); s.add_argument("--run", action="store_true"); s.add_argument("--no-fill", action="store_true")
    s = sp.add_parser("spawn"); s.add_argument("agent"); s.add_argument("host"); s.add_argument("--model"); s.add_argument("--task")
    s = sp.add_parser("loop"); s.add_argument("--interval", type=float, default=60); s.add_argument("--run", action="store_true")
    s.add_argument("--count", type=int, default=0)
    sp.add_parser("plan"); sp.add_parser("export"); sp.add_parser("status"); sp.add_parser("init")
    s = sp.add_parser("add"); s.add_argument("title"); s.add_argument("--agent", required=True); s.add_argument("--host")
    s.add_argument("--priority", type=int, default=50); s.add_argument("--runner", default="chat"); s.add_argument("--prompt")
    s = sp.add_parser("done"); s.add_argument("task_id")
    s = sp.add_parser("note"); s.add_argument("text"); s.add_argument("--agent")
    a = ap.parse_args(argv)
    store = Store(a.backlog, a.state_dir)
    if not os.path.exists(os.path.join(store.backlog, "agents.json")):
        print("agents.json not found under %s (use --backlog or AB_ROOT)" % store.backlog, file=sys.stderr)
        return 2
    if a.cmd == "init":
        with store.lock():
            print(json.dumps(init_state(store)))
    elif a.cmd in ("plan", "export"):
        with store.lock():
            init_state(store)
        if a.cmd == "plan":
            with open(os.path.join(store.pub, "critical-path.json"), encoding="utf-8") as f:
                print(json.dumps(json.load(f), indent=2))
        else:
            print(json.dumps({"ok": True, "exported_to": store.pub}))
    elif a.cmd == "status":
        cmd_status(store)
    elif a.cmd == "tick":
        with store.lock():
            init_state(store)
        print(json.dumps(tick(store, run=a.run, fill=not a.no_fill), indent=2))
    elif a.cmd == "spawn":
        with store.lock():
            init_state(store)
        r = spawn(store, a.agent, a.host, a.model, a.task)
        with store.lock():
            export(store)
        print(json.dumps(r, indent=2))
        return 0 if r.get("ok") else 3
    elif a.cmd == "loop":
        with store.lock():
            init_state(store)
        n, last_idle, idle_every = 0, 0.0, int(store.config().get("idleLogSec", 600))
        try:
            while True:
                n += 1
                idle_ok = time.time() - last_idle >= idle_every
                r = tick(store, run=a.run, log_idle=idle_ok)
                if idle_ok:
                    last_idle = time.time()
                print("[loop %d] assigned=%d upkeep=%d skipped=%d idle=%d" % (n, len(r["assigned"]), len(r["filled"]), len(r["skipped"]), len(r["idleAgents"])), flush=True)
                if a.count and n >= a.count:
                    break
                time.sleep(a.interval)
        except KeyboardInterrupt:
            print("loop stopped")
    elif a.cmd == "add":
        with store.lock():
            init_state(store)
            r = add_task(store, {"title": a.title, "agent": a.agent, "host": a.host, "priority": a.priority, "runner": a.runner, "prompt": a.prompt})
            export(store)
        print(json.dumps(r, indent=2))
    elif a.cmd == "done":
        with store.lock():
            init_state(store)
            r = set_status(store, a.task_id, "done")
            export(store)
        print(json.dumps(r))
    elif a.cmd == "note":
        roster = Roster(store.agents())
        with store.lock():
            init_state(store)
            text = "private" if (a.agent in roster.private or has_private(a.text)) else a.text
            ev = store.log_event("note", text, agent=a.agent)
            export(store)
        print(json.dumps(ev))
    elif a.cmd == "serve":
        with store.lock():
            init_state(store)
            store.log_event("run", "serve started on %s:%d" % (a.bind, a.port))
            export(store)
        srv = make_server(store, a.bind, a.port)
        print("Agent Conductor on http://%s:%d (backlog %s read-only; state %s). Ctrl-C to stop." % (a.bind, a.port, store.backlog, store.state), flush=True)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
