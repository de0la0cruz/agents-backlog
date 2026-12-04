#!/usr/bin/env python3
"""Build mirror/app-mirror.json: host presence of Edgar's AI Apps (53-app manifest) and Chaucer sub-apps.

Sources (read-only, pointers recorded with sha256):
  * GbotE1's parity audit markdown (matrix "app x host", rows 1-53): $AB_PARITY_SRC or
    /workspace/edgars-ai-applications-parity-2026-12-04.md
  * GbotV1's Ollama app audit sub-app menu (70 Chaucer sub-apps on the Studio): $AB_SUBAPPS_SRC or
    /workspace/ollama-app-audit-2026-12-04/menu-subapps.json
  * The box copy of Chaucer (apps/01-core-hubs/chaucer/Apps/<sub-app>) checked directly on this host.
Private app names are masked as private-app-NN / chaucer-private-NN. Nothing is called GREEN or LIVE.
"""
import hashlib, json, os, re, sys

HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
from scripts.privacy_terms import has_private  # noqa: E402

PARITY = os.environ.get("AB_PARITY_SRC") or "/workspace/edgars-ai-applications-parity-2026-12-04.md"
SUBAPPS = os.environ.get("AB_SUBAPPS_SRC") or "/workspace/ollama-app-audit-2026-12-04/menu-subapps.json"
BOX_CHAUCER = os.environ.get("AB_BOX_CHAUCER") or os.path.join(ROOT, "..", "apps", "01-core-hubs", "chaucer", "Apps")
HOSTS = ["box", "studio", "air", "mini", "icloud"]
# sub-app names that describe personal, legal, health, money or family matters are masked
SENSITIVE = re.compile(r"court|hearing|family|disab|personally|money|mental|boundar|contact|penpal|journal|conversation|edgareduardo|custod|medical|grill|two-chairs")


def sha(p):
    return hashlib.sha256(open(p, "rb").read()).hexdigest()


def cell(c):
    c = c.strip()
    if c.startswith("✓"):
        return "complete"
    if c.startswith("~"):
        return "partial"
    if c.startswith("✗"):
        return "missing"
    return "unknown"


def main():
    out = {"schema": "agents-backlog/app-mirror@1", "rule": "complete = files and bytes >= 98% of the largest copy (GbotE1's rule); mirrored = complete on all five locations (box, Studio, Air, Mini, iCloud). Big binaries kept off the Mini and Air by Edgar's decision count as partial there until POINTER.md rules are folded into the audit.",
           "sources": {}, "apps": [], "chaucer_subapps": [], "counts": {}}
    priv_n = 0
    if os.path.isfile(PARITY):
        txt = open(PARITY, encoding="utf-8").read()
        out["sources"]["parity"] = {"source": PARITY.replace("/workspace/", "workspace:"), "sha256": sha(PARITY),
                                    "generated": (re.search(r"Generated ([^\n]+?) by", txt) or [None, None])[1]}
        for m in re.finditer(r"^\|\s*(\d+)\s*\|\s*`([^`]+)`\s*\|([^\n]+)$", txt, re.M):
            n, slug, rest = int(m.group(1)), m.group(2), m.group(3)
            cols = [c for c in rest.split("|")]
            if len(cols) < 8 or n > 53:
                continue
            hosts = dict(zip(HOSTS, [cell(c) for c in cols[2:7]]))
            private = has_private(slug)
            if private:
                priv_n += 1
                slug = "private-app-%02d" % priv_n
            out["apps"].append({"n": n, "slug": slug, "private": private, "hosts": hosts,
                                "mirrored": all(v == "complete" for v in hosts.values())})
    if os.path.isfile(SUBAPPS):
        menu = json.load(open(SUBAPPS, encoding="utf-8")).get("apps", {})
        out["sources"]["chaucer_subapps"] = {"source": SUBAPPS.replace("/workspace/", "workspace:"), "sha256": sha(SUBAPPS)}
        parent = next((a["hosts"] for a in out["apps"] if a["slug"] == "chaucer"), {})
        k = 0
        for key in sorted(x for x in menu if x.startswith("chaucer/")):
            name = key.split("/", 1)[1]
            on_box = os.path.isdir(os.path.join(BOX_CHAUCER, name)) or os.path.isdir(os.path.join(os.path.dirname(BOX_CHAUCER), name))
            masked = bool(SENSITIVE.search(name)) or has_private(name)
            if masked:
                k += 1
            out["chaucer_subapps"].append({
                "slug": ("chaucer-private-%02d" % k) if masked else name, "private": masked,
                "hosts": {"studio": "present (source; Ollama-audited there)", "box": "present" if on_box else "missing",
                          "air": "not checked per sub-app (Chaucer parent: %s)" % parent.get("air", "unknown"),
                          "mini": "not checked per sub-app (Chaucer parent: %s)" % parent.get("mini", "unknown"),
                          "icloud": "not checked per sub-app (Chaucer parent: %s)" % parent.get("icloud", "unknown")},
                "verified_on": ["studio"] + (["box"] if on_box else []), "mirrored": False})
    apps = out["apps"]
    out["counts"] = {
        "manifest_apps_listed": len(apps),
        "mirrored_all_five": sum(a["mirrored"] for a in apps),
        "complete_by_host": {h: sum(a["hosts"][h] == "complete" for a in apps) for h in HOSTS},
        "present_by_host": {h: sum(a["hosts"][h] in ("complete", "partial") for a in apps) for h in HOSTS},
        "chaucer_subapps_listed": len(out["chaucer_subapps"]),
        "chaucer_subapps_on_studio_and_box": sum(len(s["verified_on"]) == 2 for s in out["chaucer_subapps"]),
        "chaucer_subapps_mirrored_verified": 0,
        "masked": {"apps": priv_n, "chaucer_subapps": sum(s["private"] for s in out["chaucer_subapps"])},
    }
    os.makedirs(os.path.join(ROOT, "mirror"), exist_ok=True)
    json.dump(out, open(os.path.join(ROOT, "mirror", "app-mirror.json"), "w"), indent=1, ensure_ascii=False)
    print(json.dumps(out["counts"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
