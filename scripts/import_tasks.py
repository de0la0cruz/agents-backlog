#!/usr/bin/env python3
"""Pointer-import of the public master task list and GbotQ1's queue board.

Writes tasks/public-tasks.json and tasks/q1-queue.json. Read-only on the
sources; never writes back to them. Stdlib only.

Sources (first one found wins for each):
  master list : $AB_TASKS_SRC, /workspace/v4-rhizome-rooms/src/public-tasks.json (GbotV1's sanitized
                export), ../GbotAR0/apps/master-task-list/master-task-list.json, /workspace/GbotAR0/...
  GbotQ1 queue: $AB_Q1_SRC, then any QUEUE_STATE.md / queue*.json under a gbotq1-queue-manager folder.
"""
import datetime as dt, glob, hashlib, json, os, re, sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
from scripts.privacy_terms import deny_task  # noqa: E402

DISPATCH_STATUSES = {"queued"}
SHOW_STATUSES = {"queued", "in-progress", "for-review"}

MASTER_CANDIDATES = [
    os.environ.get("AB_TASKS_SRC", ""),
    "/workspace/v4-rhizome-rooms/src/public-tasks.json",
    os.path.join(ROOT, "..", "..", "GbotAR0", "apps", "master-task-list", "master-task-list.json"),
    "/workspace/GbotAR0/apps/master-task-list/master-task-list.json",
]
Q1_CANDIDATES = [
    os.environ.get("AB_Q1_SRC", ""),
    os.path.join(ROOT, "..", "..", "GbotAR0", "apps", "gbotq1-queue-manager", "queue.json"),
    os.path.join(ROOT, "..", "..", "GbotAR0", "apps", "gbotq1-queue-manager", "QUEUE_STATE.md"),
    "/workspace/GbotAR0/apps/gbotq1-queue-manager/queue.json",
    "/workspace/GbotAR0/apps/gbotq1-queue-manager/QUEUE_STATE.md",
]


def q1_fallback():
    """Slow path: any GbotQ1 board on this host."""
    return sorted(glob.glob("/workspace/*/**/gbotq1-queue-manager/QUEUE_STATE.md", recursive=True))

STAGE_WORDS = [
    (1, ["copy", "mirror", "offload", "parity", "sync", "replication", "catch-up", "chaucer", "consolidat", "verbatim"]),
    (2, ["website", "site", "ui", "registry", "topology", "control room", "page", "open-source", "readiness", "github"]),
    (3, ["post", "posts", "video", "videos", "podcast", "reels", "bluesky", "threads", "truth social", "instagram",
         "episode", "voice memo", "publishing", "film", "rap", "engagement"]),
]


def sha256(path):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def stage_for(title):
    t = title.lower()
    for stage, words in STAGE_WORDS:
        for w in words:
            if re.search(r"(?<![a-z])" + re.escape(w), t):
                return stage
    return 4


def first(paths):
    for p in paths:
        if p and os.path.isfile(p):
            return os.path.abspath(p)
    return None


def import_master(src):
    d = json.load(open(src, encoding="utf-8"))
    items = d.get("tasks", d) if isinstance(d, dict) else d
    keep, dropped = [], {"status": 0, "privacy": 0}
    for t in items:
        st = t.get("status", "")
        if st not in SHOW_STATUSES:
            dropped["status"] += 1
            continue
        if deny_task(t.get("title", "")):
            dropped["privacy"] += 1
            continue
        owner = t.get("owner") or "gbotar0"
        if owner == "owner":  # decisions for Edgar are not agent work
            dropped["status"] += 1
            continue
        keep.append({
            "id": t["id"], "title": t["title"], "status": st, "owner": owner,
            "priority": t.get("priority"), "lane": t.get("lane", ""), "stage": stage_for(t["title"]),
            "dispatchable": st in DISPATCH_STATUSES, "targets": ["mtl:" + t["id"]],
        })
    return keep, dropped, d.get("sourceUpdatedAt") if isinstance(d, dict) else None


def import_q1(src):
    rows, section = [], ""
    if src.endswith(".json"):
        d = json.load(open(src, encoding="utf-8"))
        for t in (d.get("queue") or d.get("tasks") or []) if isinstance(d, dict) else []:
            if isinstance(t, dict) and not deny_task(t.get("title", "")):
                rows.append({"id": str(t.get("id", "")), "title": t.get("title", ""), "section": t.get("status", "")})
        return rows
    for line in open(src, encoding="utf-8"):
        if line.startswith("#"):
            section = line.lstrip("#").strip()
            continue
        m = re.match(r"\|\s*(GAR-\d+)\s*\|\s*([^|]+)\|", line)
        if m:
            title = re.sub(r"\(.*?\)", "", m.group(2)).strip()
            if not deny_task(title) and not deny_task(line):
                rows.append({"id": m.group(1), "title": title, "section": section})
    return rows


def main():
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    msrc = first(MASTER_CANDIDATES)
    if not msrc:
        print("import_tasks: no master task list source found", file=sys.stderr)
        return 2
    tasks, dropped, upd = import_master(msrc)
    out = {"schema": "agents-backlog/tasks@1", "importedAt": now, "pointer": {
        "source": msrc.replace("/workspace/", "workspace:"), "sha256": sha256(msrc), "sourceUpdatedAt": upd,
        "canonical": "GbotAR0 apps/master-task-list/master-task-list.json (GbotAR0 is the single writer)"},
        "rules": "Public items only: statuses queued / in-progress / for-review; account, credential, payment, hold, personal and private items dropped. Only 'queued' items are dispatchable.",
        "dropped": dropped, "count": len(tasks), "tasks": tasks}
    json.dump(out, open(os.path.join(ROOT, "tasks", "public-tasks.json"), "w"), indent=1, ensure_ascii=False)
    qsrc = first(Q1_CANDIDATES) or first(q1_fallback())
    q = {"schema": "agents-backlog/q1-queue@1", "importedAt": now, "found": bool(qsrc), "rows": []}
    if qsrc:
        st = os.stat(qsrc)
        q.update({"pointer": {"source": qsrc.replace("/workspace/", "workspace:"), "sha256": sha256(qsrc),
                  "mtime": dt.datetime.fromtimestamp(st.st_mtime, dt.timezone.utc).isoformat()},
                  "use": "reference only: shown next to the plan and used to confirm the priority order; rows are not dispatched (the board predates the current master list)",
                  "rows": import_q1(qsrc)})
    json.dump(q, open(os.path.join(ROOT, "tasks", "q1-queue.json"), "w"), indent=1, ensure_ascii=False)
    print("tasks: %d kept (%s dropped) from %s; q1 rows: %d from %s" % (len(tasks), dropped, msrc, len(q["rows"]), qsrc))
    return 0


if __name__ == "__main__":
    sys.exit(main())
