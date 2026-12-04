#!/usr/bin/env python3
"""Agents & Backlog: Edgar's control app for agents, sub-agents, tasks and the critical path.

Stdlib only (Python 3.9+). Reads agents.json, critical-path.json, tasks/*.json, memory/memory.jsonl,
beats/*.json(l) and dispatch/queue.jsonl, and produces an assignment plan: for every agent with an
idle sub-agent slot, the next critical-path item whose target paths do not collide with work already
in flight (SOP-WorkStealing: non-conflicting paths, single writer per folder).

Reasoning goes through LOCAL Ollama (default http://127.0.0.1:11434, model qwen3-coder:30b). The
deterministic planner stays authoritative: the model only adds a summary and concerns, it can never
create a collision or dispatch anything.

Honest limits:
  * "Spawn" starts LOCAL worker processes on THIS host only (--spawn-local N, capped at 60-80% of the
    host's CPUs and its slot budget). Each worker asks local Ollama for a plan-only checklist and writes
    it under runs/; it never edits any target folder.
  * It cannot start Grok Bot agents. For them it appends dispatch entries to dispatch/queue.jsonl,
    which the agents read on their next turn and close with `app.py done <id>`.
  * Nothing here is GREEN or LIVE. Status words: queued, dispatched, running, done, blocked-on-Edgar,
    asleep, down, not wired yet.

Commands:
  app.py plan [--no-llm] [--model M] [--ollama URL] [--write-dispatch] [--spawn-local N [--dry-run]] [--json]
  app.py status            app.py tasks            app.py queue
  app.py done <dispatch-id> [--by AGENT] [--note TEXT]
  app.py memory add "text"  |  app.py memory show [--last N]
  app.py export            (writes export/agents-backlog.public.json, the file the website bundles)
  app.py serve [PORT]      (local read-only mirror of the website /agents page, default 8799)
  app.py tick [--dry-run]  (F1 monitor tick: 6-writer cap, same-host slots, beats + queue.jsonl)
  app.py beats [--from FILE]  (refresh beats/beats.json, private seat masked)
  app.py dispatch          (plan --no-llm --write-dispatch)
  app.py verify            (JSON sanity, memory chain, ledger chain, privacy scan)
"""
import argparse, datetime as dt, hashlib, html, json, os, re, subprocess, sys, time, urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
from scripts.privacy_terms import has_private, EMAIL_RE, PHONE_RE, TOKEN_RE  # noqa: E402

VERSION = "1.0.0"
DEFAULT_MODEL = os.environ.get("AB_MODEL") or os.environ.get("OLLAMA_MODEL") or "qwen3-coder:30b"
DEFAULT_OLLAMA = (os.environ.get("OLLAMA_HOST") or "http://127.0.0.1:11434").rstrip("/")
if "://" not in DEFAULT_OLLAMA:
    DEFAULT_OLLAMA = "http://" + DEFAULT_OLLAMA
FALLBACK_MODELS = ["qwen3-coder:30b", "qwen2.5:7b-instruct", "qwen2.5-coder:7b", "qwen2.5:3b", "qwen2.5:1.5b-instruct", "qwen2.5:0.5b"]
ASLEEP_SEC, DOWN_SEC = 600, 21600
HOSTS = ("box", "studio", "mini", "air")
GENESIS = "0" * 64


def P(*parts):
    return os.path.join(ROOT, *parts)


def now_utc():
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def iso(t):
    return t.isoformat().replace("+00:00", "Z")


def et_label(t):
    try:
        from zoneinfo import ZoneInfo
        return t.astimezone(ZoneInfo("America/Detroit")).strftime("%b %-d, %-I:%M %p ET")
    except Exception:
        return iso(t)


def parse_time(s):
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def load_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def load_jsonl(path):
    out = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        pass
    except OSError:
        pass
    return out


def canonical(o):
    return json.dumps(o, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def append_jsonl(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(canonical(obj) + "\n")


def sha256_file(path):
    try:
        with open(path, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        return None


def this_host():
    h = os.environ.get("AB_HOST", "").strip().lower()
    if h in HOSTS:
        return h
    if sys.platform.startswith("linux"):
        return "box"
    n = os.uname().nodename.lower()
    for k, v in (("studio", "studio"), ("mini", "mini"), ("air", "air")):
        if k in n:
            return v
    return "studio"


# ───────────────────────── memory (append-only, hash-chained)
def memory_entries():
    return load_jsonl(P("memory", "memory.jsonl"))


def memory_add(kind, text, data=None, at=None):
    entries = memory_entries()
    prev = entries[-1]["hash"] if entries else GENESIS
    e = {"n": len(entries), "at": iso(at or now_utc()), "kind": kind, "text": " ".join(str(text).split())[:600],
         "data": data or {}, "prev": prev}
    e["hash"] = hashlib.sha256(canonical(e).encode()).hexdigest()
    append_jsonl(P("memory", "memory.jsonl"), e)
    return e


def memory_verify(entries=None):
    entries = memory_entries() if entries is None else entries
    prev, problems = GENESIS, []
    for i, e in enumerate(entries):
        body = {k: v for k, v in e.items() if k != "hash"}
        if e.get("n") != i:
            problems.append("n at %d" % i)
        if e.get("prev") != prev:
            problems.append("prev break at %d" % i)
        if hashlib.sha256(canonical(body).encode()).hexdigest() != e.get("hash"):
            problems.append("hash at %d" % i)
        prev = e.get("hash")
    return not problems, problems


# ───────────────────────── heartbeats (beats@2, GbotF1 monitor shape)
def load_beats():
    beats = {}
    d = load_json(P("beats", "beats.json"), {}) or {}
    for b in d.get("beats", []):
        if isinstance(b, dict) and b.get("slug"):
            beats[b["slug"]] = b
    for b in load_jsonl(P("beats", "local-beats.jsonl")):  # written by --spawn-local workers (untracked)
        if b.get("slug"):
            beats[b["slug"]] = {**beats.get(b["slug"], {}), **b}
    return beats


def beat_status(b, now=None):
    if not b:
        return "not wired yet"
    if b.get("ended"):
        return "ended"
    if b.get("error"):
        return "down"
    t = parse_time(b.get("at"))
    if t is None:
        return "not wired yet"
    age = ((now or now_utc()) - t).total_seconds()
    if age > DOWN_SEC:
        return "down"
    if age > ASLEEP_SEC:
        return "asleep"
    return "running"


def helper_slug(agent, host, n):
    return "%s--%s--%d" % (agent, host, n)


# ───────────────────────── dispatch queue (append-only event log)
def dispatch_state():
    state = {}
    for ev in load_jsonl(P("dispatch", "queue.jsonl")):
        i = ev.get("id")
        if not i:
            continue
        kind = ev.get("event")
        if kind == "dispatch":
            state[i] = {**ev, "state": "dispatched"}
        elif i in state and kind in ("claim", "done", "void", "fail"):
            state[i]["state"] = {"claim": "running", "done": "done", "void": "void", "fail": "failed"}[kind]
            state[i]["last_event_at"] = ev.get("at")
            if ev.get("note"):
                state[i]["note"] = ev["note"]
    return state


def open_dispatches(state=None):
    return [d for d in (state or dispatch_state()).values() if d["state"] in ("dispatched", "running")]


def done_item_ids(cp, state):
    done = {d["item_id"] for d in state.values() if d["state"] == "done"}
    for st in cp.get("stages", []):
        for it in st["items"]:
            if it.get("status") == "done":
                done.add(it["id"])
    return done


# ───────────────────────── collision rules
def split_target(t):
    if t.startswith(("repo:", "mtl:")):
        k, rest = t.split(":", 1)
        return k, rest.split("@", 1)[0].rstrip("/"), (rest.split("@", 1)[1] if "@" in rest else None)
    if ":" in t:
        h, path = t.split(":", 1)
        return h, path.rstrip("/"), None
    return "any", t.rstrip("/"), None


def overlaps(a, b):
    ha, pa, xa = split_target(a)
    hb, pb, xb = split_target(b)
    if ha != hb:
        return False
    if xa and xb and xa != xb:  # same repo sub-path but pinned to different hosts
        return False
    return pa == pb or pa.startswith(pb + "/") or pb.startswith(pa + "/")


def collides(targets, locked):
    return any(overlaps(t, l) for t in targets for l in locked)


# ───────────────────────── planner
def load_all():
    return {
        "agents": load_json(P("agents.json"), {}),
        "cp": load_json(P("critical-path.json"), {}),
        "tasks": load_json(P("tasks", "public-tasks.json"), {"tasks": []}),
        "q1": load_json(P("tasks", "q1-queue.json"), {"rows": []}),
        "bot_candidates": load_json(P("tasks", "bot-candidates.json"), {"candidates": []}),
        "beats": load_beats(),
        "dispatch": dispatch_state(),
        "memory": memory_entries(),
    }


def candidate_items(data):
    cp, state = data["cp"], data["dispatch"]
    done = done_item_ids(cp, state)
    open_items = {d["item_id"] for d in open_dispatches(state)}
    cands, blocked, waiting = [], [], []
    for st in cp.get("stages", []):
        for it in st["items"]:
            if it["id"] in done or it["id"] in open_items or it.get("status") == "done":
                continue
            row = dict(it, stage=st["stage"], source="critical-path")
            if it.get("gate"):
                blocked.append(dict(row, why="blocked-on-Edgar: " + it["gate"]))
            elif any(d not in done for d in it.get("depends_on", [])):
                waiting.append(dict(row, why="waiting on " + ", ".join(d for d in it["depends_on"] if d not in done)))
            else:
                cands.append(row)
    tasks = sorted([t for t in data["tasks"].get("tasks", []) if t.get("dispatchable")],
                   key=lambda t: (t.get("stage", 4), t.get("priority") if isinstance(t.get("priority"), int) else 999, t["id"]))
    for t in tasks:
        if t["id"] in done or t["id"] in open_items:
            continue
        cands.append({"id": t["id"], "title": t["title"], "owner": t.get("owner", "gbotar0"), "host": None,
                      "targets": t.get("targets") or ["mtl:" + t["id"]], "mode": "write", "stealable": False,
                      "stage": t.get("stage", 4), "source": "master-task-list"})
    return cands, blocked, waiting


def build_slots(data):
    agents = data["agents"].get("agents", [])
    beats, state = data["beats"], data["dispatch"]
    busy = {}
    for d in open_dispatches(state):
        busy[d["slot"]] = "dispatched:" + d["id"]
    slots = []
    for a in agents:
        if not a.get("dispatch", True) or a.get("private"):
            continue
        for h in HOSTS:
            for n in range(1, int(a.get("slots", {}).get(h, 0)) + 1):
                s = helper_slug(a["slug"], h, n)
                bs = beat_status(beats.get(s))
                occ = busy.get(s) or ("beat:" + bs if bs in ("running", "asleep") else None)
                slots.append({"slot": s, "agent": a["slug"], "host": h, "n": n, "busy": occ})
    return slots


def _plan_api():
    mod = sys.modules.get(__name__)
    if mod is not None:
        return mod
    import types
    api = types.SimpleNamespace()
    g = globals()
    for k in ("ROOT", "HOSTS", "candidate_items", "done_item_ids", "open_dispatches", "build_slots", "collides"):
        setattr(api, k, g[k])
    return api


def plan(data):
    import importlib.util
    path = P("scripts", "dispatcher.py")
    spec = importlib.util.spec_from_file_location("ab_dispatcher_%s" % id(data), path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.build_plan(data, api=_plan_api())


# ───────────────────────── Ollama
def ollama_models(base, timeout=5):
    try:
        with urllib.request.urlopen(base + "/api/tags", timeout=timeout) as r:
            return [m.get("name") for m in json.load(r).get("models", [])]
    except Exception:
        return None


def pick_model(want, installed):
    if want in installed:
        return want, None
    for m in [want] + FALLBACK_MODELS:
        if m in installed:
            return m, "requested model %s is not installed here; used %s" % (want, m)
    return (installed[0], "requested model %s is not installed here; used %s" % (want, installed[0])) if installed else (None, "no models installed")


def ollama_generate(base, model, prompt, timeout=180, fmt="json"):
    body = {"model": model, "prompt": prompt, "stream": False, "keep_alive": "1m",
            "options": {"temperature": 0, "num_ctx": int(os.environ.get("AB_NUM_CTX", "4096")), "num_predict": int(os.environ.get("AB_NUM_PREDICT", "300"))}}
    if fmt:
        body["format"] = fmt
    req = urllib.request.Request(base + "/api/generate", data=json.dumps(body).encode(), headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r).get("response", "")


def clean_text(s, n=300):
    s = " ".join(str(s).split())[:n]
    if has_private(s) or EMAIL_RE.search(s) or PHONE_RE.search(s) or TOKEN_RE.search(s):
        return "[removed by privacy filter]"
    return s


def llm_review(result, data, base, model, timeout):
    stages = [{"stage": s["stage"], "title": s["title"]} for s in data["cp"].get("stages", [])]
    compact = [{"agent": a["agent"], "host": a["host"], "item": a["item_id"], "title": a["title"][:90]} for a in result["assignments"] if a.get("source") != "per-agent-fill"][:24]
    mem = [m["text"][:160] for m in data["memory"][-5:]]
    prompt = ("You review a work plan for a team of AI agents. Priorities in order: " + json.dumps(stages) +
              ". Recent memory: " + json.dumps(mem) + ". Plan (agent, host, item): " + json.dumps(compact) +
              ". Blocked on the owner: " + json.dumps([b["id"] + " " + b["why"] for b in result["blocked"]]) +
              '. Reply ONLY as JSON: {"summary": "<one sentence>", "concerns": ["<short concern>", ...]}. '
              "Do not invent tasks. Do not call anything GREEN or LIVE.")
    t0 = time.time()
    raw = ollama_generate(base, model, prompt, timeout=timeout)
    took = round(time.time() - t0, 1)
    try:
        j = json.loads(raw)
    except ValueError:
        m = re.search(r"\{.*\}", raw, re.S)
        j = json.loads(m.group(0)) if m else {}
    concerns = j.get("concerns") if isinstance(j.get("concerns"), list) else []
    return {"model": model, "seconds": took, "summary": clean_text(j.get("summary", "") or "(no summary)"),
            "concerns": list(dict.fromkeys(clean_text(c, 200) for c in concerns if isinstance(c, (str, int, float))))[:8],
            "authority": "advisory only; the deterministic plan is unchanged"}


# ───────────────────────── spawn (local workers only)
def host_capacity(host, data, frac=None):
    frac = float(os.environ.get("AB_CAPACITY_FRACTION", frac or 0.7))
    frac = min(0.8, max(0.6, frac))
    cpus = os.cpu_count() or 1
    budget = int(data["agents"].get("hostBudget", {}).get(host, 0))
    busy = sum(1 for s in build_slots(data) if s["host"] == host and s["busy"])
    cap = max(0, min(int(cpus * frac), budget - busy))
    return {"host": host, "cpus": cpus, "fraction": frac, "budget": budget, "busy": busy, "cap": cap}


def write_dispatch(assignments, actor="agents-backlog"):
    out = []
    for a in assignments:
        did = "D-" + hashlib.sha256((a["slot"] + a["item_id"] + iso(now_utc())).encode()).hexdigest()[:10]
        ev = {"event": "dispatch", "id": did, "at": iso(now_utc()), "by": actor, **{k: a[k] for k in ("slot", "agent", "host", "item_id", "title", "mode", "targets", "stage") if k in a}}
        if a.get("origin"):
            ev["origin"] = a["origin"]
        if a.get("source"):
            ev["source"] = a["source"]
        append_jsonl(P("dispatch", "queue.jsonl"), ev)
        out.append(ev)
    return out


def spawn_local(n, data, result, base, model, dry_run=False, wait=True, timeout=600):
    host = this_host()
    cap = host_capacity(host, data)
    n_eff = min(n, cap["cap"])
    picks = [a for a in result["assignments"] if a["host"] == host][:n_eff]
    report = {"host": host, "requested": n, "capacity": cap, "spawned": [], "note": ""}
    if n_eff < n:
        report["note"] = "capped at %d (60-80%% of %d CPUs and host budget %d minus %d busy)" % (n_eff, cap["cpus"], cap["budget"], cap["busy"])
    if not picks:
        report["note"] += "; no assignments on this host to run"
        return report
    if dry_run:
        report["spawned"] = [{"slot": a["slot"], "item_id": a["item_id"], "dry_run": True} for a in picks]
        return report
    if not model:
        report["note"] += "; Ollama not available, nothing spawned"
        return report
    evs = write_dispatch(picks, actor="agents-backlog/spawn-local")
    procs = []
    os.makedirs(P("runs"), exist_ok=True)
    for ev in evs:
        f = P("runs", ev["id"] + ".item.json")
        with open(f, "w", encoding="utf-8") as fh:
            json.dump(ev, fh)
        cmd = [sys.executable, P("app.py"), "worker", f, "--ollama", base, "--model", model, "--timeout", str(timeout)]
        procs.append((ev, subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)))
        report["spawned"].append({"slot": ev["slot"], "dispatch_id": ev["id"], "pid": procs[-1][1].pid})
    if wait:
        for ev, p in procs:
            rc = p.wait()
            for s in report["spawned"]:
                if s["dispatch_id"] == ev["id"]:
                    s["exit"] = rc
    return report


def worker(item_file, base, model, timeout):
    ev = load_json(item_file)
    slug, start = ev["slot"], iso(now_utc())
    beat = {"slug": slug, "kind": "subagent", "parent": ev["agent"], "host": ev["host"], "at": start,
            "task": ev["title"][:120], "started": start, "ended": None, "version": VERSION,
            "userPlayable": False, "ollamaPlayable": True, "uptimeSec": 0, "error": ""}
    append_jsonl(P("beats", "local-beats.jsonl"), beat)
    append_jsonl(P("dispatch", "queue.jsonl"), {"event": "claim", "id": ev["id"], "at": start, "by": slug})
    err, text = "", ""
    try:
        text = ollama_generate(base, model, "You are a careful helper. Write a short numbered, plan-only checklist (max 8 steps) "
                               "for this task. Rules: write-forward only, zero deletions, single writer per folder, never call anything "
                               "GREEN or LIVE. Task: " + ev["title"] + ". Targets: " + ", ".join(ev.get("targets") or ["none (read-only)"]),
                               timeout=timeout, fmt=None)
    except Exception as e:  # noqa: BLE001
        err = type(e).__name__
    end = iso(now_utc())
    with open(P("runs", ev["id"] + ".md"), "w", encoding="utf-8") as fh:
        fh.write("# %s · %s\n\nSlot `%s` on %s, model `%s`, %s → %s. Plan only; no files outside runs/ were changed.\n\n%s\n"
                 % (ev["id"], ev["title"], slug, ev["host"], model, start, end, clean_text(text, 4000) if text else "(no output: %s)" % err))
    append_jsonl(P("beats", "local-beats.jsonl"), {**beat, "at": end, "ended": end, "error": err})
    # A worker's checklist is a plan, not the work itself: the dispatch stays open for the owning agent.
    append_jsonl(P("dispatch", "queue.jsonl"), {"event": "fail" if err else "claim", "id": ev["id"], "at": end, "by": slug,
                                               "note": ("worker error " + err) if err else "plan-only checklist in runs/%s.md" % ev["id"]})
    return 1 if err else 0



# ───────────────────────── roster view (Edgar 2:45 PM ET: 11 bots x up to 4 helper slots)
IMPACT = {
    ("ACTIVE", "running"): "Beat within 10 min: its work is moving and its slot is held.",
    ("PENDING", "not wired yet"): "No heartbeat yet: its work can't be confirmed, so the plan treats the slot as free and waits for a first beat or a manual done.",
    ("PENDING", "asleep"): "Silent 10 min to 6 h (host asleep?): held work pauses and resumes on wake; counts against LIVE.",
    ("PENDING", "ended"): "Last task ended: the slot is free for the next critical-path item.",
    ("OFFLINE", "down"): "Down (error or silent over 6 h): its slot is freed and its items go back to the queue for work-stealing.",
}


def hb_state(b, now=None):
    st = beat_status(b, now)
    state = {"running": "ACTIVE", "down": "OFFLINE"}.get(st, "PENDING")
    return state, st, IMPACT.get((state, st), "")


def assign_bots(data):
    cands = (load_json(P("tasks", "bot-candidates.json"), {}) or {}).get("candidates", [])
    agents = [a for a in data["agents"].get("agents", []) if not a.get("private")]
    taken, out = set(), {}

    def give(a, c, why):
        taken.add(c["id"])
        mode = "oversee (read-only: watch the lane, report stalls to GbotAR0)" if a.get("write_mode") == "read-only" else "act"
        out[a["slug"]] = {"task_id": c["id"], "category": c["category"], "title": c["title"], "mode": mode, "why": why}

    # 1) owners keep their own lanes (email = GbotE1, voice = GbotV1, AGNG2 = GbotM1)
    for a in agents:
        mine = [c for c in cands if c.get("owner_lock") == a["slug"] and c["id"] not in taken]
        if mine:
            c = min(mine, key=lambda c: c["category"])
            give(a, c, "owner lane (priority %d)" % c["category"])
    # 2) everyone else takes the highest-priority free item: TUI > inbox > videos > podcasts
    for a in agents:
        if a["slug"] in out:
            continue
        free = [c for c in cands if c["id"] not in taken and not c.get("owner_lock")]
        if a.get("write_mode") == "read-only":
            free = [c for c in free if c["category"] == 1] or free
        if free:
            c = min(free, key=lambda c: (c["category"], int(re.sub(r"\D", "", c["id"]) or 0)))
            give(a, c, "priority %d" % c["category"])
        else:
            out[a["slug"]] = {"task_id": None, "category": None, "title": "none free in priorities 1-4", "mode": "-", "why": "all candidates taken"}
    left = [c for c in cands if c["id"] not in taken]
    return {"by_agent": out, "unassigned": left,
            "rule": "Owners keep their own lanes first (email GbotE1, voice GbotV1, AGNG2 GbotM1); every other bot takes the highest free priority: 1 Grok TUI oversight, 2 inbox/quizzes, 3 queued videos, 4 podcasts. Read-only bots oversee only."}


def roster(data):
    kw = (load_json(P("known-work.json"), {}) or {}).get("agents", {})
    beats, bots = data["beats"], assign_bots(data)
    rows = []
    for a in data["agents"].get("agents", []):
        if a.get("private"):
            rows.append({"slug": a["slug"], "name": "private seat", "private": True, "state": "private",
                         "busy_on": "private", "impact": "Owner-only behind Cloudflare Access; not shown here.", "helpers": [], "assignment": None})
            continue
        state, st, impact = hb_state(beats.get(a["slug"]))
        k = kw.get(a["slug"], {})
        b = beats.get(a["slug"]) or {}
        busy = clean_text(b["task"], 160) if b.get("task") and st == "running" else (k.get("busy_on") or "unknown")
        helpers = []
        for h in HOSTS:
            for n in range(1, int(a.get("slots", {}).get(h, 0)) + 1):
                s = helper_slug(a["slug"], h, n)
                hb = beats.get(s) or {}
                hs, hst, himp = hb_state(hb or None)
                helpers.append({"slot": s, "host": h, "state": hs, "detail": hst, "impact": himp,
                                "busy_on": clean_text(hb["task"], 120) if hb.get("task") and hst == "running" else "unknown (no heartbeat)"})
        rows.append({"slug": a["slug"], "name": a.get("name"), "private": False, "home_host": a.get("home_host"), "state": state, "detail": st,
                     "busy_on": busy, "busy_basis": "heartbeat" if b.get("task") and st == "running" else k.get("basis", "none"),
                     "busy_as_of": b.get("at") if b.get("task") and st == "running" else k.get("as_of"),
                     "impact": impact, "assignment": bots["by_agent"].get(a["slug"]), "helpers": helpers})
    counts = {"bots": len(rows), "helper_slots": sum(len(r["helpers"]) for r in rows) + sum(sum(a.get("slots", {}).values()) for a in data["agents"].get("agents", []) if a.get("private")),
              "ACTIVE": sum(r["state"] == "ACTIVE" for r in rows), "PENDING": sum(r["state"] == "PENDING" for r in rows), "OFFLINE": sum(r["state"] == "OFFLINE" for r in rows),
              "helpers_ACTIVE": sum(h["state"] == "ACTIVE" for r in rows for h in r["helpers"]),
              "helpers_PENDING": sum(h["state"] == "PENDING" for r in rows for h in r["helpers"]),
              "helpers_OFFLINE": sum(h["state"] == "OFFLINE" for r in rows for h in r["helpers"])}
    return {"canonical": "11 bots (supersedes the earlier 24-seat roster)", "counts": counts, "bots": rows, "assignments": bots}


# ───────────────────────── public view (shared with the website)
def public_beats(data=None):
    """Public-safe beats@2 copy: the private seat is omitted, states are derived here for the website sync."""
    data = data or load_all()
    now = now_utc()
    out = []
    for slug, b in (data.get("beats") or {}).items():
        if not b or slug == "private-seat" or slug.startswith("private-seat--") or b.get("parent") == "private-seat":
            continue
        if has_private(json.dumps(b, ensure_ascii=False)):
            continue
        st = hb_state(b, now)
        row = {k: b.get(k) for k in ("slug", "kind", "parent", "host", "at", "task", "started", "ended",
                                     "version", "userPlayable", "ollamaPlayable", "uptimeSec", "error", "overLimit") if k in b or k in ("slug", "kind", "at")}
        row["state"], row["detail"] = st[0], st[1]
        out.append(row)
    return {"schema": "heartbeat-monitor/beats@2", "generatedAt": iso(now),
            "rule": "ACTIVE = beat within 10 min; PENDING = no beat yet, asleep (10 min to 6 h) or ended; OFFLINE = down (error or silent over 6 h).",
            "beats": out}


def public_view(data=None, result=None):
    data = data or load_all()
    result = result if result is not None else (load_json(P("plans", "latest-plan.json"), {}) or {}).get("plan") or plan(data)
    beats = data["beats"]
    agents = []
    for a in data["agents"].get("agents", []):
        if a.get("private"):
            agents.append({"slug": a["slug"], "name": "private seat", "private": True, "rooms": a.get("rooms", []),
                           "home_host": a.get("home_host"), "mirrors": a.get("mirrors", []),
                           "access": "owner-only (Cloudflare Access)", "status": "private", "slots_total": sum(a.get("slots", {}).values())})
            continue
        helpers = {}
        for h in HOSTS:
            row = []
            for n in range(1, int(a.get("slots", {}).get(h, 0)) + 1):
                s = helper_slug(a["slug"], h, n)
                row.append({"slot": s, "status": beat_status(beats.get(s))})
            if row:
                helpers[h] = row
        agents.append({"slug": a["slug"], "code": a.get("code"), "name": a.get("name"), "private": False, "rooms": a.get("rooms", []),
                       "home_host": a.get("home_host"), "lane": a.get("lane"), "repo": a.get("repo"), "write_mode": a.get("write_mode"),
                       "status": beat_status(beats.get(a["slug"])), "slots": a.get("slots", {}), "helpers": helpers})
    priv = {a["slug"] for a in data["agents"].get("agents", []) if a.get("private")}
    strip = lambda rows: [r for r in rows if r.get("agent") not in priv and r.get("owner") not in priv]
    disp = sorted(strip(list(data["dispatch"].values())), key=lambda d: d.get("at", ""), reverse=True)
    cp = data["cp"]
    files = ["agents.json", "known-work.json", "critical-path.json", "tasks/bot-candidates.json", "mirror/app-mirror.json", "tasks/public-tasks.json", "tasks/q1-queue.json", "dispatch/queue.jsonl", "dispatch/workstreams.json", "plans/latest-plan.json", "beats/beats.json"]
    return {
        "schema": "agents-backlog/public@1", "app": "agents-backlog", "version": VERSION, "generatedAt": iso(now_utc()),
        "statusWords": "Never GREEN or LIVE. queued, dispatched, running, done, blocked-on-Edgar, asleep, down, not wired yet.",
        "teams": data["agents"].get("seats", {}), "hosts": list(HOSTS), "hostBudget": data["agents"].get("hostBudget", {}),
        "heartbeat": data["agents"].get("heartbeat", {}), "agents": agents,
        "criticalPath": {"authority": cp.get("authority"), "rules": cp.get("rules", []),
                         "stages": [{"stage": s["stage"], "title": s["title"],
                                     "items": [{k: it.get(k) for k in ("id", "title", "owner", "host", "mode", "gate", "depends_on", "status")} for it in s["items"] if it.get("owner") not in priv]}
                                    for s in cp.get("stages", [])]},
        "plan": {"assignments": strip(result.get("assignments", [])), "blocked": strip(result.get("blocked", [])),
                 "waiting": strip(result.get("waiting", [])), "deferred": len(result.get("deferred", [])), "slots": result.get("slots", {})},
        "dispatch": disp[:200],
        "tasks": {"count": data["tasks"].get("count", 0), "pointer": data["tasks"].get("pointer"),
                  "byStatus": _count(data["tasks"].get("tasks", []), "status")},
        "q1": {"found": data["q1"].get("found", False), "pointer": data["q1"].get("pointer"), "rows": data["q1"].get("rows", [])[:30]},
        "roster": roster(data),
        "mirror": load_json(P("mirror", "app-mirror.json"), {}),
        "beats": public_beats(data),
        "workstreams": (load_json(P("dispatch", "workstreams.json"), {}) or {}),
        "sources": {f: sha256_file(P(*f.split("/"))) for f in files},
        "limits": ["Spawn starts local Ollama workers on the host running app.py only (60-80% of CPUs, within the host budget).",
                   "Grok Bot agents are not started by this app; they read dispatch/queue.jsonl on their next turn.",
                   "Writing workstreams are capped at 6 (dispatch/workstreams.json); a task's slot sits on the host where the work happens; Mini keeps 5 GB free.",
                   "The private seat is owner-only behind Cloudflare Access; its tasks never appear here."],
    }


def _count(rows, key):
    out = {}
    for r in rows:
        out[r.get(key)] = out.get(r.get(key), 0) + 1
    return out


def export(data=None):
    v = public_view(data)
    os.makedirs(P("export"), exist_ok=True)
    with open(P("export", "agents-backlog.public.json"), "w", encoding="utf-8") as fh:
        json.dump(v, fh, indent=1, ensure_ascii=False)
        fh.write("\n")
    return v


# ───────────────────────── local page (mirror of the website /agents page)
def render_html(v):
    e = lambda s: html.escape(str(s if s is not None else ""))
    rows = []
    for a in v["agents"]:
        if a["private"]:
            rows.append("<tr><td>private seat</td><td>%s</td><td>%s</td><td colspan=3>owner-only (Cloudflare Access)</td></tr>" % (e(", ".join(a["rooms"])), e(a["home_host"])))
            continue
        slots = " ".join("%s %d" % (h, n) for h, n in a["slots"].items() if n)
        rows.append("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (e(a["name"]), e(", ".join(a["rooms"])), e(a["home_host"]), e(slots), e(a["write_mode"]), e(a["status"])))
    stages = "".join("<h3>%d · %s</h3><ol>%s</ol>" % (s["stage"], e(s["title"]), "".join(
        "<li><b>%s</b> %s <span class=m>%s · %s%s</span></li>" % (e(i["id"]), e(i["title"]), e(i["owner"]), e(i["mode"]), (" · gate: " + e(i["gate"])) if i.get("gate") else "")
        for i in s["items"])) for s in v["criticalPath"]["stages"])
    asg = "".join("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (e(x["slot"]), e(x["item_id"]), e(x["title"]), e(x["why"])) for x in v["plan"]["assignments"])
    disp = "".join("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (e(d["id"]), e(d.get("slot")), e(d.get("title")), e(d.get("state"))) for d in v["dispatch"]) or "<tr><td colspan=4>empty</td></tr>"
    ro = v.get("roster", {})
    rrows = "".join("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>%s" % (
        e(b["name"]), e(b["state"]), e(b["busy_on"]), e(((b.get("assignment") or {}).get("task_id") or "") + " " + ((b.get("assignment") or {}).get("title") or "")), e(b["impact"]),
        "".join("<tr class=m><td>&nbsp;&nbsp;%s</td><td>%s</td><td>%s</td><td></td><td>%s</td></tr>" % (e(h["slot"]), e(h["state"]), e(h["busy_on"]), e(h["impact"])) for h in b["helpers"]))
        for b in ro.get("bots", []))
    mi = v.get("mirror", {}) or {}
    mrows = "".join("<tr><td>%s</td>%s<td>%s</td></tr>" % (e(a["slug"]), "".join("<td>%s</td>" % e(a["hosts"][h]) for h in ("box", "studio", "air", "mini", "icloud")), "yes" if a["mirrored"] else "no") for a in mi.get("apps", []))
    srows = "".join("<tr><td>%s</td><td>%s</td></tr>" % (e(x["slug"]), e(", ".join(x["verified_on"]))) for x in mi.get("chaucer_subapps", []))
    extra = ("<h2>Roster: %s</h2><p class=m>%s</p><table><tr><th>Bot / helper</th><th>State</th><th>Busy on</th><th>Assigned task</th><th>Impact</th></tr>%s</table>"
             "<h2>App mirror</h2><p class=m>%s</p><table><tr><th>App</th><th>box</th><th>studio</th><th>air</th><th>mini</th><th>icloud</th><th>mirrored</th></tr>%s</table>"
             "<h3>Chaucer sub-apps</h3><table><tr><th>Sub-app</th><th>Verified on</th></tr>%s</table>") % (
        e(ro.get("canonical")), e(json.dumps(ro.get("counts", {}))), rrows, e(json.dumps(mi.get("counts", {}))), mrows, srows)
    return ("<!doctype html><meta charset=utf-8><title>Agents &amp; Backlog</title><style>body{font:14px system-ui;background:#0b0d12;color:#e6e8ee;margin:20px}"
            "table{border-collapse:collapse;width:100%%}td,th{border-bottom:1px solid #222838;padding:4px 6px;text-align:left}.m{color:#8b93a7}</style>"
            "<h1>Agents &amp; Backlog</h1><p class=m>Local mirror of edgaraiapps.com/agents · %s · %s</p>"
            "<h2>Agents</h2><table><tr><th>Agent</th><th>Teams</th><th>Home</th><th>Slots</th><th>Mode</th><th>Heartbeat</th></tr>%s</table>"
            "<h2>Critical path</h2>%s<h2>Plan (%d assignments)</h2><table>%s</table><h2>Dispatch queue</h2><table>%s</table>"
            "%s<p class=m>%s</p>") % (e(v["generatedAt"]), e(v["statusWords"]), "".join(rows), stages, len(v["plan"]["assignments"]), asg, disp, extra, e(" ".join(v["limits"])))


def serve(port):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            v = public_view()
            if self.path.startswith("/api/agents-backlog"):
                body, ctype = json.dumps(v, indent=1).encode(), "application/json"
            elif self.path in ("/", "/agents", "/agents/"):
                body, ctype = render_html(v).encode(), "text/html; charset=utf-8"
            else:
                self.send_response(404); self.end_headers(); return
            self.send_response(200); self.send_header("content-type", ctype); self.end_headers(); self.wfile.write(body)

        def log_message(self, *a):
            pass

    print("serving read-only on http://127.0.0.1:%d/agents" % port)
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()


# ───────────────────────── verify
def privacy_scan(paths=None):
    hits = []
    skip = {".git", "runs", "__pycache__"}
    for dp, dns, fns in os.walk(ROOT):
        dns[:] = [d for d in dns if d not in skip]
        for f in fns:
            fp = os.path.join(dp, f)
            try:
                txt = open(fp, encoding="utf-8").read()
            except (OSError, UnicodeDecodeError):
                continue
            for name, rx in (("email", EMAIL_RE), ("phone", PHONE_RE), ("token", TOKEN_RE)):
                for m in rx.finditer(txt):
                    hits.append((os.path.relpath(fp, ROOT), name, m.group(0)[:40]))
            if has_private(txt):
                hits.append((os.path.relpath(fp, ROOT), "private-term", "?"))
    return hits


def verify():
    ok = True
    for f in ("agents.json", "critical-path.json", "tasks/public-tasks.json", "ollama-plays.json", "app.manifest.json"):
        if load_json(P(*f.split("/"))) is None:
            print("FAIL json", f); ok = False
    a = load_json(P("agents.json"), {})
    if len(a.get("agents", [])) != 11 or sum(sum(x["slots"].values()) for x in a["agents"]) != 44:
        print("FAIL agents: expected 11 agents and 44 slots"); ok = False
    m_ok, m_p = memory_verify()
    print("memory chain:", "VALID" if m_ok else "INVALID " + "; ".join(m_p[:3])); ok &= m_ok
    r = subprocess.run([sys.executable, P("ledger", "chain_cli.py"), "verify"], capture_output=True, text=True)
    print("ledger chain:", json.loads(r.stdout or "{}").get("status", "INVALID")); ok &= r.returncode == 0
    hits = privacy_scan()
    print("privacy scan:", "CLEAN" if not hits else hits[:10]); ok &= not hits
    return 0 if ok else 1


# ───────────────────────── CLI
def summarize(result, review, spawn_rep, mode):
    lines = ["Agents & Backlog plan · %s · mode: %s" % (et_label(now_utc()), mode),
             "slots: %(total)d total, %(busy)d busy, %(assigned)d assigned now, %(idle_after)d idle after" % result["slots"]]
    by_agent = {}
    for x in result["assignments"]:
        by_agent.setdefault(x["agent"], []).append(x)
    for ag, xs in by_agent.items():
        lines.append("  %s: %s" % (ag, "; ".join("%s@%s %s" % (x["item_id"], x["host"], x["title"][:60]) for x in xs)))
    for b in result["blocked"]:
        lines.append("  BLOCKED %s %s (%s)" % (b["id"], b["title"][:60], b["why"]))
    for w in result["waiting"]:
        lines.append("  WAITING %s (%s)" % (w["id"], w["why"]))
    lines.append("  deferred (single writer / no idle owner slot): %d" % len(result["deferred"]))
    lines.append("  private seat: owner-only, not planned here")
    if review:
        lines.append("Ollama review (%s, %ss, advisory): %s" % (review.get("model"), review.get("seconds"), review.get("summary")))
        for c in review.get("concerns", []):
            lines.append("  concern: " + c)
    if spawn_rep:
        lines.append("spawn-local: " + json.dumps(spawn_rep))
    lines.append("Nothing here is GREEN or LIVE.")
    return "\n".join(lines)


def cmd_plan(args):
    data = load_all()
    result = plan(data)
    review, model, note, mode = None, None, None, "deterministic (--no-llm)"
    if not args.no_llm:
        installed = ollama_models(args.ollama)
        if installed is None:
            mode = "deterministic (Ollama not reachable at %s)" % args.ollama
        else:
            model, note = pick_model(args.model, installed)
            if model:
                try:
                    review = llm_review(result, data, args.ollama, model, args.timeout)
                    mode = "Ollama-reviewed (%s)" % model
                except Exception as e:  # noqa: BLE001
                    mode = "deterministic (Ollama error: %s)" % type(e).__name__
            if note:
                mode += "; " + note
    spawn_rep = None
    if args.write_dispatch and not args.spawn_local:
        write_dispatch(result["assignments"])
    if args.spawn_local:
        spawn_rep = spawn_local(args.spawn_local, data, result, args.ollama, model, dry_run=args.dry_run, timeout=args.timeout)
    out = {"schema": "agents-backlog/plan@1", "at": iso(now_utc()), "host": this_host(), "mode": mode, "plan": result,
           "review": review, "spawn": spawn_rep, "wrote_dispatch": bool(args.write_dispatch or (args.spawn_local and not args.dry_run))}
    if not args.no_write:
        os.makedirs(P("plans"), exist_ok=True)
        with open(P("plans", "latest-plan.json"), "w", encoding="utf-8") as fh:
            json.dump(out, fh, indent=1, ensure_ascii=False); fh.write("\n")
        memory_add("run", "plan on %s, %s: %d assigned, %d blocked-on-Edgar, %d waiting, %d deferred" % (
            this_host(), mode, len(result["assignments"]), len(result["blocked"]), len(result["waiting"]), len(result["deferred"])),
            {"assigned": [x["item_id"] for x in result["assignments"]][:60], "blocked": [b["id"] for b in result["blocked"]]})
        export(load_all())
    print(json.dumps(out, indent=1) if args.json else summarize(result, review, spawn_rep, mode))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("plan")
    p.add_argument("--no-llm", action="store_true")
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--ollama", default=DEFAULT_OLLAMA)
    p.add_argument("--timeout", type=int, default=int(os.environ.get("OLLAMA_TIMEOUT", "180")))
    p.add_argument("--write-dispatch", action="store_true", help="append assignments to dispatch/queue.jsonl")
    p.add_argument("--spawn-local", type=int, default=0, metavar="N", help="start up to N local Ollama workers on this host")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--no-write", action="store_true", help="print only; no plan file, memory entry or export")
    p.add_argument("--json", action="store_true")
    sub.add_parser("status"); sub.add_parser("roster"); sub.add_parser("tasks"); sub.add_parser("queue"); sub.add_parser("export"); sub.add_parser("verify")
    tk = sub.add_parser("tick", help="F1 monitor tick: assign under the 6-writer cap, write beats and queue.jsonl")
    tk.add_argument("--run", action="store_true"); tk.add_argument("--no-fill", action="store_true")
    tk.add_argument("--dry-run", action="store_true")
    bt = sub.add_parser("beats", help="refresh beats/beats.json from local-beats and optional files, then export")
    bt.add_argument("--from", dest="src", action="append", default=[], help="extra beats.json to merge")
    sub.add_parser("dispatch", help="plan and append assignments to dispatch/queue.jsonl (same as plan --write-dispatch --no-llm)")
    d = sub.add_parser("done"); d.add_argument("id"); d.add_argument("--by", default="agent"); d.add_argument("--note", default="")
    m = sub.add_parser("memory"); m.add_argument("action", choices=["add", "show"]); m.add_argument("text", nargs="?"); m.add_argument("--last", type=int, default=10)
    s = sub.add_parser("serve"); s.add_argument("port", nargs="?", type=int, default=8799)
    w = sub.add_parser("worker"); w.add_argument("item"); w.add_argument("--ollama", default=DEFAULT_OLLAMA); w.add_argument("--model", default=DEFAULT_MODEL); w.add_argument("--timeout", type=int, default=600)
    args = ap.parse_args(argv)
    if args.cmd in (None, "plan"):
        if args.cmd is None:
            args = ap.parse_args(["plan"] + list(argv or sys.argv[1:]))
        return cmd_plan(args)
    if args.cmd == "status":
        v = public_view()
        for a in v["agents"]:
            print("%-14s %-28s home=%-6s %s" % (a["slug"], a["name"], a["home_host"], a["status"]))
        print("plan:", v["plan"]["slots"], "| dispatch open:", sum(1 for x in v["dispatch"] if x["state"] in ("dispatched", "running")))
        return 0
    if args.cmd == "roster":
        r = roster(load_all())
        print("roster:", r["canonical"], r["counts"])
        for b in r["bots"]:
            asg = b.get("assignment") or {}
            print("%-13s %-8s busy: %s\n              task: %s %s [%s]\n              impact: %s" % (b["slug"], b["state"], b["busy_on"], asg.get("task_id") or "-", asg.get("title", ""), asg.get("mode", ""), b["impact"]))
        print("unassigned candidates:", [c["id"] for c in r["assignments"]["unassigned"]])
        return 0
    if args.cmd == "tasks":
        t = load_json(P("tasks", "public-tasks.json"), {})
        for x in t.get("tasks", []):
            print(x["id"], x["status"], "stage", x["stage"], x["title"])
        return 0
    if args.cmd == "queue":
        for x in dispatch_state().values():
            print(x["id"], x["state"], x["slot"], x["item_id"], x["title"][:70])
        return 0
    if args.cmd == "done":
        st = dispatch_state()
        if args.id not in st:
            print("unknown dispatch id", args.id, file=sys.stderr); return 2
        append_jsonl(P("dispatch", "queue.jsonl"), {"event": "done", "id": args.id, "at": iso(now_utc()), "by": args.by, "note": clean_text(args.note, 200)})
        memory_add("done", "%s closed %s (%s)" % (args.by, args.id, st[args.id]["item_id"]))
        return 0
    if args.cmd == "memory":
        if args.action == "add":
            if not args.text:
                print("memory add needs text", file=sys.stderr); return 2
            if clean_text(args.text, 600) != " ".join(args.text.split())[:600]:
                print("refused: text failed the privacy filter", file=sys.stderr); return 3
            print(canonical(memory_add("note", args.text)))
        else:
            for e in memory_entries()[-args.last:]:
                print("#%d %s [%s] %s" % (e["n"], e["at"], e["kind"], e["text"]))
        return 0
    if args.cmd == "export":
        v = export(); print("export/agents-backlog.public.json", len(v["agents"]), "agents"); return 0
    if args.cmd == "serve":
        serve(args.port); return 0
    if args.cmd == "tick":
        if args.dry_run:
            r = plan(load_all())
            print(json.dumps({"dry_run": True, "assignments": r["assignments"], "deferred": r.get("deferred", [])[:20],
                              "writing": r.get("writing"), "slots": r["slots"]}, indent=1))
            return 0
        from scripts.dispatcher import tick as _tick, refresh_beats
        res = _tick(ROOT, run=args.run, fill=not args.no_fill)
        refresh_beats(ROOT)
        export(load_all())
        print(json.dumps({k: res[k] for k in ("assigned", "filled", "skipped", "reaped", "idleAgents") if k in res}, indent=1, default=str))
        return 0
    if args.cmd == "beats":
        from scripts.dispatcher import refresh_beats
        doc = refresh_beats(ROOT, extra=args.src)
        export(load_all())
        print("beats/beats.json", len(doc.get("beats") or []), "beats")
        return 0
    if args.cmd == "dispatch":
        args.write_dispatch, args.no_llm, args.no_write = True, True, False
        args.spawn_local = 0
        args.json = False
        args.dry_run = False
        args.model = DEFAULT_MODEL
        args.ollama = DEFAULT_OLLAMA
        args.timeout = 180
        return cmd_plan(args)
    if args.cmd == "verify":
        return verify()
    if args.cmd == "worker":
        return worker(args.item, args.ollama, args.model, args.timeout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
