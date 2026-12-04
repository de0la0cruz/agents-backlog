#!/usr/bin/env python3
"""Build tasks/bot-candidates.json: master-task-list items sorted into Edgar's 2:45 PM ET bot-task priority.

(1) oversee Grok TUI terminals on the Macs and move them forward
(2) sweep the inbox and act on new mail / quizzes          (owner: GbotE1)
(3) post the queued videos
(4) create podcasts, incl. voice-memo podcasts with the confirmed ElevenLabs voice (voice owner: GbotV1)

Reads the canonical GbotAR0 master-task-list.json (all folders: hub list plus the Chaucer list when present).
Public-safe: TUI lanes are listed by lane number only; notes, contacts and job details are never copied.
"""
import hashlib, json, os, re, sys

HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
from scripts.privacy_terms import deny_task  # noqa: E402

SOURCES = [os.environ.get("AB_MTL_SRC", ""),
           os.path.join(ROOT, "..", "..", "GbotAR0", "apps", "master-task-list", "master-task-list.json"),
           "/workspace/GbotAR0/apps/master-task-list/master-task-list.json"]
LIVE = {"queued", "in-progress"}


def classify(t):
    title, owner = t.get("title", ""), str(t.get("owner", ""))
    low = (title + " " + owner).lower()
    if "grok tui" in low:
        m = re.search(r"lane\s*(\d+)", title.lower())
        return 1, "Grok TUI lane %s on the Studio: oversee and move forward" % (m.group(1) if m else "?"), None
    if re.search(r"actionable email|inbox|quiz", low):
        return 2, re.sub(r"\s+", " ", title)[:90], "gbote1"
    if re.search(r"video|reel", low) and t.get("status") == "queued":
        return 3, title[:90], None
    if re.search(r"podcast|voice memo", low):
        return 4, title[:90], ("gbotv1" if "voice memo" in low else None)
    return None, None, None


def main():
    src = next((os.path.abspath(p) for p in SOURCES if p and os.path.isfile(p)), None)
    if not src:
        print("no master task list found", file=sys.stderr); return 2
    d = json.load(open(src, encoding="utf-8"))
    rows = []
    for t in d.get("tasks", []):
        if t.get("status") not in LIVE:
            continue
        cat, title, owner = classify(t)
        if not cat:
            continue
        if cat != 1 and deny_task(title):
            continue
        rows.append({"id": "MTL-%s" % t["id"], "category": cat, "title": title, "status": t["status"], "owner_lock": owner})
    rows.sort(key=lambda r: (r["category"], int(r["id"].split("-")[1])))
    out = {"schema": "agents-backlog/bot-candidates@1",
           "priority": {"1": "oversee Grok TUI terminals on the Macs and move them forward", "2": "sweep inbox and act on new mail/quizzes",
                        "3": "post the queued videos", "4": "create podcasts, incl. voice-memo podcasts with the confirmed ElevenLabs voice"},
           "owners": {"agng2": "gbotm1", "voice": "gbotv1", "email": "gbote1"},
           "pointer": {"source": src.replace("/workspace/", "workspace:"), "sha256": hashlib.sha256(open(src, "rb").read()).hexdigest(),
                       "updatedAt": d.get("updatedAt")},
           "count": len(rows), "candidates": rows}
    json.dump(out, open(os.path.join(ROOT, "tasks", "bot-candidates.json"), "w"), indent=1, ensure_ascii=False)
    print("bot candidates:", len(rows), {c: sum(1 for r in rows if r["category"] == c) for c in (1, 2, 3, 4)})
    return 0


if __name__ == "__main__":
    sys.exit(main())
