#!/usr/bin/env python3
"""Dispatcher for agents-backlog, folded from GbotS1's control room.

Reuses dispatch/queue.jsonl and `app.py done`. Private names come only from
scripts.privacy_terms ($AB_PRIVATE_DENY, then ~/.git-mesh/private-deny.txt, then
the hashed fallback). The writing-workstream cap, same-host slot rule and Mini
5 GB floor match the folded F1 monitor (monitor/conductor.py, v3.2.0). Policy
for the current cap — four Studio Grok TUI lanes plus E1's action-needed email
run, the next two TUI lanes at the head of the queue, V1 held — lives in
dispatch/workstreams.json.
"""
from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if os.path.join(ROOT, "monitor") not in sys.path:
    sys.path.insert(0, os.path.join(ROOT, "monitor"))

from scripts.privacy_terms import has_private  # noqa: E402


def load_policy(root=ROOT):
    import json
    path = os.path.join(root, "dispatch", "workstreams.json")
    try:
        with open(path, encoding="utf-8") as fh:
            pol = json.load(fh)
    except (OSError, json.JSONDecodeError):
        pol = {}
    pol.setdefault("write_cap", 6)
    pol.setdefault("held_agents", [])
    pol.setdefault("preferred_writers", [])
    pol.setdefault("queue_head", [])
    pol.setdefault("mini_free_floor_gb", 5)
    pol.setdefault("same_host", True)
    return pol


def policy_ids(pol, key):
    out = []
    for row in pol.get(key) or []:
        i = row["id"] if isinstance(row, dict) else row
        if i and i not in out:
            out.append(i)
    return out


def is_write(item):
    if item.get("origin") == "fill" or item.get("source") == "per-agent-fill":
        return False
    iid = str(item.get("item_id") or item.get("id") or "")
    if iid.startswith("UP-"):
        return False
    if item.get("mode") in ("read-only", "watcher"):
        return False
    return item.get("mode") in ("write", "own-lane", "draft-only") and bool(item.get("targets"))


def workstream_items(data, policy):
    """Preferred and queue-head items from bot-candidates, for the planner."""
    import json
    cands = ((data.get("bot_candidates") or {}).get("candidates")
             or json.loads(open(os.path.join(ROOT, "tasks", "bot-candidates.json"), encoding="utf-8")).get("candidates", []))
    by = {c["id"]: c for c in cands}
    agents = [a for a in data["agents"].get("agents", []) if not a.get("private") and a.get("dispatch", True)
              and a["slug"] not in set(policy.get("held_agents") or [])]
    used = set()
    items = []
    si = 0
    for key in ("preferred_writers", "queue_head"):
        for row in policy.get(key) or []:
            tid = row["id"] if isinstance(row, dict) else row
            src = by.get(tid, {})
            owner = (row.get("owner") if isinstance(row, dict) else None) or src.get("owner_lock")
            host = (row.get("host") if isinstance(row, dict) else None) or "studio"
            if not owner:
                while si < len(agents) and agents[si]["slug"] in used:
                    si += 1
                if si < len(agents):
                    owner = agents[si]["slug"]
                    used.add(owner)
                    si += 1
            if not owner:
                continue
            used.add(owner)
            items.append({
                "id": tid, "title": src.get("title") or (row.get("role") if isinstance(row, dict) else tid),
                "owner": owner, "host": host, "targets": ["%s:workstream:%s" % (host, tid)],
                "mode": "write", "stealable": not bool(src.get("owner_lock") or (row.get("owner") if isinstance(row, dict) else None)),
                "stage": 0, "source": "workstream", "origin": "workstream", "priority": 0,
            })
    return items


def rank_key(item, policy, tail=None):
    pref = policy_ids(policy, "preferred_writers")
    head = policy_ids(policy, "queue_head")
    i = item["id"]
    if i in pref:
        return (0, pref.index(i))
    if i in head:
        return (1, head.index(i))
    return (2, -(tail or {}).get(i, 0), item.get("stage", 9), item.get("priority", 50) if isinstance(item.get("priority"), int) else 50, i)


def build_plan(data, api):
    """Deterministic plan using the S1 queue shape and the F1 cap / same-host rules."""
    policy = load_policy(api.ROOT if hasattr(api, "ROOT") else ROOT)
    agents = {a["slug"]: a for a in data["agents"].get("agents", [])}
    held = set(policy.get("held_agents") or [])
    cands, blocked, waiting = api.candidate_items(data)
    # inject workstream items not already present
    have = {c["id"] for c in cands + blocked + waiting}
    for w in workstream_items(data, policy):
        if w["id"] not in have and w["id"] not in api.done_item_ids(data["cp"], data["dispatch"]) and w["id"] not in {d["item_id"] for d in api.open_dispatches(data["dispatch"])}:
            cands.append(w)
            have.add(w["id"])
    cands.sort(key=lambda t: rank_key(t, policy))
    slots = api.build_slots(data)
    idle = [s for s in slots if not s["busy"]]
    locked = [t for d in api.open_dispatches(data["dispatch"]) for t in d.get("targets", [])]
    n_writing = sum(1 for d in api.open_dispatches(data["dispatch"]) if is_write(d))
    max_w = int(policy.get("write_cap") or 6)
    assignments, deferred = [], []

    def take(slot, item, why):
        idle.remove(slot)
        locked.extend(item.get("targets", []))
        rec = {"slot": slot["slot"], "agent": slot["agent"], "host": slot["host"], "item_id": item["id"],
               "title": item["title"], "stage": item.get("stage"), "mode": item.get("mode", "write"),
               "targets": item.get("targets", []), "source": item.get("source"), "why": why,
               "origin": item.get("origin")}
        assignments.append(rec)
        return rec

    def can_do(agent_slug, item):
        a = agents.get(agent_slug, {})
        if a.get("private") or not a.get("dispatch", True) or agent_slug in held:
            return False
        if a.get("write_mode") == "read-only" and item.get("mode") not in ("read-only",):
            return False
        return True

    for item in cands:
        owner = item.get("owner")
        if owner in held or item.get("held"):
            deferred.append(dict(item, why="held (%s)" % (owner or "agent")))
            continue
        if has_private(item.get("title") or "") or owner == "private-seat":
            continue
        if api.collides(item.get("targets", []), locked):
            deferred.append(dict(item, why="single-writer: target busy (" + ", ".join(item.get("targets") or []) + ")"))
            continue
        pinned = item.get("host") if item.get("host") in api.HOSTS else None
        mine = [s for s in idle if s["agent"] == owner and (not pinned or s["host"] == pinned)]
        mine.sort(key=lambda s: (s["host"] != (agents.get(owner, {}).get("home_host")), s["host"], s["n"]))
        if pinned and owner and can_do(owner, item) and not mine and not item.get("stealable") and item.get("mode") != "read-only":
            deferred.append(dict(item, why="no free slot for %s on %s; pinned to %s" % (owner, pinned, pinned)))
            continue
        if is_write(item) and n_writing >= max_w:
            deferred.append(dict(item, why="writing cap reached (%d); waiting at head of queue" % max_w))
            continue
        if mine and can_do(owner, item):
            take(mine[0], item, "owner lane" if item.get("source") != "workstream" else "preferred workstream")
            if is_write(item):
                n_writing += 1
            continue
        if item.get("stealable") or item.get("mode") == "read-only":
            others = [s for s in idle if can_do(s["agent"], item) and (not pinned or s["host"] == pinned)]
            others.sort(key=lambda s: (s["host"] != (pinned or ""), s["agent"], s["n"]))
            if others:
                take(others[0], item, "work-steal (paths disjoint)")
                if is_write(item):
                    n_writing += 1
                continue
        deferred.append(dict(item, why="owner %s has no idle slot" % owner))

    # per-agent upkeep: does not count toward the writing cap
    fill = data["cp"].get("per_agent_fill", {}).get("templates", [])
    open_keys = {(d.get("agent"), d.get("item_id")) for d in api.open_dispatches(data["dispatch"])}
    done_ids = api.done_item_ids(data["cp"], data["dispatch"])
    fill = [t for t in fill if all(dep in done_ids for dep in t.get("depends_on", []))]
    for s in list(idle):
        a = agents[s["agent"]]
        if a.get("private") or s["agent"] in held and False:
            continue
        for t in fill:
            iid = "%s:%s:%s" % (t["id"], a["slug"], s["host"])
            if any(x["item_id"] == iid for x in assignments) or (a["slug"], iid) in open_keys:
                continue
            if t["mode"] != "read-only" and a.get("write_mode") == "read-only":
                continue
            fmt = {"agent": a.get("code") or a["slug"], "host": s["host"], "repo": (a.get("repo") or a["slug"]).split("/")[-1]}
            targets = [x.format(**fmt) for x in t.get("targets", [])]
            if api.collides(targets, locked):
                continue
            take(s, {"id": iid, "title": t["title"].format(**fmt), "mode": t["mode"], "targets": targets,
                     "stage": "upkeep", "source": "per-agent-fill", "origin": "fill"}, "idle slot upkeep (own lane)")
            break

    busy = [s for s in slots if s["busy"]]
    return {"assignments": assignments, "deferred": deferred, "blocked": blocked, "waiting": waiting,
            "slots": {"total": len(slots), "busy": len(busy), "assigned": len(assignments), "idle_after": len(idle)},
            "writing": {"open": n_writing, "cap": max_w},
            "policy": {"held_agents": list(held), "preferred": policy_ids(policy, "preferred_writers"),
                       "queue_head": policy_ids(policy, "queue_head")},
            "private_seat": "owner-only (Cloudflare Access); not planned here"}


def tick(root=ROOT, run=False, fill=True, write_dispatch=True):
    """Run the folded F1 monitor tick (beats + cap + same-host) at the repo root, reusing queue.jsonl."""
    import conductor as mon
    store = mon.Store(root, root)
    mon.init_state(store)
    return mon.tick(store, run=run, fill=fill)


def refresh_beats(root=ROOT, extra=None):
    """Re-read beats/beats.json + local-beats.jsonl, mask the private seat, rewrite beats.json."""
    import json, datetime as dt
    from scripts.privacy_terms import has_private as _hp  # already imported

    def mask(b):
        if not isinstance(b, dict):
            return None
        slug = b.get("slug") or ""
        parent = b.get("parent") or ""
        if slug == "private-seat" or slug.startswith("private-seat--") or parent == "private-seat":
            return {**{k: b.get(k) for k in ("slug", "kind", "parent", "at", "started", "ended")},
                    "host": b.get("host") or "", "task": "private", "version": "", "error": "",
                    "userPlayable": False, "ollamaPlayable": False}
        # drop beats whose task text trips the deny list (should not appear)
        if _hp(json.dumps(b, ensure_ascii=False)):
            return None
        return b

    path = os.path.join(root, "beats", "beats.json")
    try:
        doc = json.load(open(path, encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        doc = {"schema": "heartbeat-monitor/beats@2", "beats": []}
    beats = {}
    for b in doc.get("beats") or []:
        if isinstance(b, dict) and b.get("slug"):
            beats[b["slug"]] = b
    local = os.path.join(root, "beats", "local-beats.jsonl")
    if os.path.isfile(local):
        for line in open(local, encoding="utf-8"):
            line = line.strip()
            if not line:
                continue
            try:
                b = json.loads(line)
            except json.JSONDecodeError:
                continue
            if b.get("slug"):
                beats[b["slug"]] = {**beats.get(b["slug"], {}), **b}
    if extra:
        for src in extra:
            try:
                d = json.load(open(src, encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            for b in (d.get("beats") if isinstance(d, dict) else d) or []:
                if isinstance(b, dict) and b.get("slug"):
                    beats[b["slug"]] = b
    out = [mask(b) for b in beats.values()]
    out = [b for b in out if b]
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    doc = {"schema": "heartbeat-monitor/beats@2", "example": False, "generatedAt": now, "beats": out,
           "note": "Private-seat details stripped. ACTIVE = beat within 10 min; PENDING = no beat, asleep (10 min to 6 h) or ended; OFFLINE = error or silent over 6 h."}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=1, ensure_ascii=False)
        fh.write("\n")
    return doc
