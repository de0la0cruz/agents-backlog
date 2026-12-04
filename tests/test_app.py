"""Real tests for Agents & Backlog. Each test runs on a throwaway copy of the repo. Stdlib only."""
import datetime as dt, importlib.util, json, os, shutil, subprocess, sys, tempfile, threading, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FAKE_MAIL = "someone" + "@" + "example.com"
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def fresh_copy():
    d = tempfile.mkdtemp(prefix="ab-test-")
    dst = os.path.join(d, "agents-backlog")
    shutil.copytree(REPO, dst, ignore=shutil.ignore_patterns(".git", "runs", "__pycache__", "local-beats.jsonl"))
    open(os.path.join(dst, "dispatch", "queue.jsonl"), "w").close()
    return dst


def load_app(root):
    spec = importlib.util.spec_from_file_location("ab_app_%d" % id(root), os.path.join(root, "app.py"))
    m = importlib.util.module_from_spec(spec)
    sys.path.insert(0, root)
    spec.loader.exec_module(m)
    return m


class FakeOllama:
    """Minimal /api/tags + /api/generate server."""
    def __init__(self, models=("qwen2.5:0.5b",), reply='{"summary":"Plan follows the critical path.","concerns":["Mini disk floor","mail me at ' + FAKE_MAIL + '"]}'):
        outer = self
        self.prompts = []

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps({"models": [{"name": m} for m in models]}).encode()
                self.send_response(200); self.end_headers(); self.wfile.write(body)

            def do_POST(self):
                req = json.loads(self.rfile.read(int(self.headers["content-length"])))
                outer.prompts.append(req)
                r = reply if req.get("format") == "json" else ("roster" if "play id" in req["prompt"] else "1. read\n2. verify")
                self.send_response(200); self.end_headers(); self.wfile.write(json.dumps({"response": r}).encode())

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = "http://127.0.0.1:%d" % self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()


class Base(unittest.TestCase):
    def setUp(self):
        self.root = fresh_copy()
        self.app = load_app(self.root)

    def tearDown(self):
        shutil.rmtree(os.path.dirname(self.root), ignore_errors=True)

    def run_app(self, *args, env=None):
        e = dict(os.environ, **(env or {}))
        return subprocess.run([sys.executable, os.path.join(self.root, "app.py")] + list(args), capture_output=True, text=True, env=e, cwd=self.root, timeout=120)


class RosterData(Base):
    def test_eleven_bots_44_slots(self):
        a = json.load(open(os.path.join(self.root, "agents.json")))
        self.assertEqual(len(a["agents"]), 11)
        self.assertEqual(sum(sum(x["slots"].values()) for x in a["agents"]), 44)
        for x in a["agents"]:
            self.assertLessEqual(sum(x["slots"].values()), 4)
        self.assertEqual(a["seats"]["Master Team 1"], ["gbotar0", "gbotx1", "gbotm1", "gbotr1", "gbotl1", "gbotf1"])
        self.assertEqual(a["seats"]["Master Team 3"], ["gbots1", "gbotq1", "gbotr1", "private-seat", "gbotf1"])

    def test_private_seat_only_named_private_seat(self):
        p = [x for x in json.load(open(os.path.join(self.root, "agents.json")))["agents"] if x["private"]]
        self.assertEqual(len(p), 1)
        self.assertEqual(p[0]["name"], "private seat")
        self.assertEqual(p[0]["home_host"], "studio")
        self.assertEqual(sorted(p[0]["mirrors"]), ["air", "box", "mini"])
        self.assertFalse(p[0]["dispatch"])
        self.assertIsNone(p[0]["repo"])


class Collisions(Base):
    def test_overlap_rules(self):
        ov = self.app.overlaps
        self.assertTrue(ov("mini:~/Apps", "mini:~/Apps/x"))
        self.assertTrue(ov("repo:site", "repo:site/src/registry.json"))
        self.assertFalse(ov("mini:~/Apps", "air:~/Apps"))
        self.assertFalse(ov("mini:~/Apps", "mini:~/Apps2"))
        self.assertFalse(ov("repo:x/heartbeat@box", "repo:x/heartbeat@mini"))
        self.assertFalse(ov("mtl:GM-1", "mtl:GM-10"))


class Planner(Base):
    def test_plan_is_collision_free_and_respects_modes(self):
        data = self.app.load_all()
        r = self.app.plan(data)
        agents = {a["slug"]: a for a in data["agents"]["agents"]}
        ts = [(x["slot"], t) for x in r["assignments"] for t in x["targets"]]
        for i, (s1, t1) in enumerate(ts):
            for s2, t2 in ts[i + 1:]:
                if s1 != s2:
                    self.assertFalse(self.app.overlaps(t1, t2), (t1, t2))
        self.assertEqual(len({x["slot"] for x in r["assignments"]}), len(r["assignments"]))
        for x in r["assignments"]:
            self.assertNotEqual(x["agent"], "private-seat")
            if agents[x["agent"]]["write_mode"] == "read-only":
                self.assertEqual(x["mode"], "read-only", x)
        self.assertEqual(r["slots"]["total"], 40)  # 44 minus the private seat's 4
        self.assertIn("CP2-04", [b["id"] for b in r["blocked"]])
        self.assertIn("CP1-05", [w["id"] for w in r["waiting"]])
        # stage 1 before stage 2 for the hub's own slots
        ar0 = [x["item_id"] for x in r["assignments"] if x["agent"] == "gbotar0"]
        self.assertEqual(ar0[0], "CP1-01")

    def test_dispatch_holds_slots_and_done_unlocks_dependencies(self):
        out = self.run_app("plan", "--no-llm", "--write-dispatch", "--no-write")
        self.assertEqual(out.returncode, 0, out.stderr)
        st = self.app.dispatch_state()
        self.assertEqual(len(st), 40)
        r2 = self.app.plan(self.app.load_all())
        self.assertEqual(r2["slots"]["busy"], 40)
        self.assertEqual(r2["assignments"], [])
        for d in st.values():
            if d["item_id"] in ("CP1-01", "CP1-02", "CP1-03", "CP1-04"):
                self.assertEqual(self.run_app("done", d["id"], "--by", "gbotar0").returncode, 0)
        r3 = self.app.plan(self.app.load_all())
        self.assertNotIn("CP1-05", [w["id"] for w in r3["waiting"]])
        self.assertIn("CP1-05", [x["item_id"] for x in r3["assignments"]])
        # the queue is append-only: 40 dispatch lines + 4 done lines
        self.assertEqual(sum(1 for _ in open(os.path.join(self.root, "dispatch", "queue.jsonl"))), 44)

    def test_unknown_done_id_refused(self):
        self.assertEqual(self.run_app("done", "D-nope").returncode, 2)


class Heartbeats(Base):
    def test_states(self):
        now = dt.datetime(2026, 12, 4, 20, 0, tzinfo=dt.timezone.utc)
        at = lambda s: (now - dt.timedelta(seconds=s)).isoformat()
        hs = lambda b: self.app.hb_state(b, now)[0]
        self.assertEqual(hs(None), "PENDING")
        self.assertEqual(hs({"at": at(60)}), "ACTIVE")
        self.assertEqual(hs({"at": at(601)}), "PENDING")
        self.assertEqual(hs({"at": at(21601)}), "OFFLINE")
        self.assertEqual(hs({"at": at(5), "error": "boom"}), "OFFLINE")
        self.assertEqual(hs({"at": at(5), "ended": at(1)}), "PENDING")

    def test_active_beat_holds_slot_and_shows_task(self):
        now = self.app.iso(self.app.now_utc())
        json.dump({"schema": "heartbeat-monitor/beats@2", "beats": [
            {"slug": "gbotl1", "kind": "agent", "host": "box", "at": now, "task": "digest run"},
            {"slug": "gbotl1--box--1", "kind": "subagent", "parent": "gbotl1", "host": "box", "at": now, "task": "scan feed", "ended": None}]},
            open(os.path.join(self.root, "beats", "beats.json"), "w"))
        data = self.app.load_all()
        r = self.app.plan(data)
        self.assertNotIn("gbotl1--box--1", [x["slot"] for x in r["assignments"]])
        ro = {b["slug"]: b for b in self.app.roster(data)["bots"]}
        self.assertEqual(ro["gbotl1"]["state"], "ACTIVE")
        self.assertEqual(ro["gbotl1"]["busy_on"], "digest run")
        h = {x["slot"]: x for x in ro["gbotl1"]["helpers"]}
        self.assertEqual(h["gbotl1--box--1"]["state"], "ACTIVE")
        self.assertEqual(h["gbotl1--box--2"]["busy_on"], "unknown (no heartbeat)")


class BotAssignments(Base):
    def test_one_task_per_bot_owners_and_priority(self):
        r = self.app.roster(self.app.load_all())
        self.assertEqual(r["counts"]["bots"], 11)
        self.assertEqual(r["counts"]["helper_slots"], 44)
        by = r["assignments"]["by_agent"]
        self.assertEqual(len(by), 10)
        ids = [v["task_id"] for v in by.values() if v["task_id"]]
        self.assertEqual(len(ids), len(set(ids)))
        cands = {c["id"]: c for c in json.load(open(os.path.join(self.root, "tasks", "bot-candidates.json")))["candidates"]}
        for slug, v in by.items():
            c = cands.get(v["task_id"])
            if c and c.get("owner_lock"):
                self.assertEqual(c["owner_lock"], slug)
        if any(c.get("owner_lock") == "gbote1" for c in cands.values()):
            self.assertEqual(by["gbote1"]["category"], 2)
        self.assertIn("oversee", by["gbotq1"]["mode"])
        # nobody gets a lower priority while a higher free one is left
        left = [c["category"] for c in r["assignments"]["unassigned"] if not c.get("owner_lock")]
        for slug, v in by.items():
            if v["category"] and "owner" not in v["why"] and left:
                self.assertLessEqual(v["category"], min(left))
        priv = [b for b in r["bots"] if b["private"]][0]
        self.assertEqual(priv["busy_on"], "private")
        self.assertIsNone(priv["assignment"])

    def test_known_work_never_makes_active(self):
        r = self.app.roster(self.app.load_all())
        self.assertEqual(r["counts"]["ACTIVE"], 0)
        for b in r["bots"]:
            self.assertNotEqual(b["busy_on"], "")


class MemoryAndLedger(Base):
    def test_memory_chain_and_tamper(self):
        self.app.memory_add("note", "test entry")
        ok, _ = self.app.memory_verify()
        self.assertTrue(ok)
        p = os.path.join(self.root, "memory", "memory.jsonl")
        lines = open(p).read().splitlines()
        lines[0] = lines[0].replace("Edgar", "Someone")
        open(p, "w").write("\n".join(lines) + "\n")
        ok, problems = self.app.memory_verify()
        self.assertFalse(ok)
        self.assertTrue(problems)

    def test_memory_refuses_private_text(self):
        self.assertEqual(self.run_app("memory", "add", "write to " + FAKE_MAIL).returncode, 3)

    def test_ledger_valid_and_append(self):
        cli = os.path.join(self.root, "ledger", "chain_cli.py")
        self.assertEqual(subprocess.run([sys.executable, cli, "verify"], capture_output=True).returncode, 0)
        subprocess.run([sys.executable, cli, "append", "--actor", "agent", "--source-type", "action", "--sentence", "test block"], check=True, capture_output=True)
        self.assertEqual(subprocess.run([sys.executable, cli, "verify"], capture_output=True).returncode, 0)


class Privacy(Base):
    def test_export_has_no_private_terms_and_no_green_live(self):
        v = self.app.export(self.app.load_all())
        txt = json.dumps(v)
        self.assertFalse(self.app.has_private(txt))
        self.assertIsNone(self.app.EMAIL_RE.search(txt))
        vals = []
        def walk(o):
            if isinstance(o, dict):
                [walk(x) for k, x in o.items() if k not in ("statusWords", "rules", "limits", "authority", "note", "status", "rule")]
            elif isinstance(o, list):
                [walk(x) for x in o]
            elif isinstance(o, str):
                vals.append(o)
        walk(v["roster"]); walk(v["plan"])
        for s in vals:
            self.assertNotIn("GREEN", s); self.assertNotRegex(s, r"\bLIVE\b")

    def test_deny_task(self):
        from scripts.privacy_terms import deny_task
        self.assertTrue(deny_task("Rotate GitHub PATs"))
        self.assertTrue(deny_task("Card checkout for the shop"))
        self.assertFalse(deny_task("AI rap video"))

    def test_privacy_terms_has_no_literals_and_reads_external_file(self):
        import tempfile
        from scripts import privacy_terms as pt
        src = open(os.path.join(self.root, "scripts", "privacy_terms.py"), encoding="utf-8").read()
        self.assertFalse(pt.has_private(src))
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as fh:
            fh.write("# comment\nzzz-example-private\n")
        old = os.environ.get("AB_PRIVATE_DENY")
        os.environ["AB_PRIVATE_DENY"] = fh.name
        pt._reload_external()
        try:
            self.assertTrue(pt.has_private("see ZZZ-Example-Private here"))
            self.assertTrue(pt.deny_task("zzz-example-private chores"))
        finally:
            if old is None:
                del os.environ["AB_PRIVATE_DENY"]
            else:
                os.environ["AB_PRIVATE_DENY"] = old
            pt._reload_external(); os.unlink(fh.name)
        self.assertFalse(pt.has_private("see ZZZ-Example-Private here"))
        import hashlib
        old_h, old_l = pt._HASHES, pt._LENS
        pt._HASHES = frozenset([hashlib.sha256(b"zzz-hashed-term").hexdigest()]); pt._LENS = (15,)
        try:
            self.assertTrue(pt.has_private("a ZZZ hashed TERM b"))
            self.assertFalse(pt.has_private("a zzz hashed other"))
        finally:
            pt._HASHES, pt._LENS = old_h, old_l
        self.assertGreaterEqual(len(pt._HASHES), 10)

    def test_scan_script_clean(self):
        r = subprocess.run(["bash", os.path.join(self.root, "scripts", "scan_private.sh"), self.root], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_mirror_counts_and_masking(self):
        m = json.load(open(os.path.join(self.root, "mirror", "app-mirror.json")))
        self.assertEqual(m["counts"]["manifest_apps_listed"], len(m["apps"]))
        self.assertEqual(m["counts"]["mirrored_all_five"], sum(a["mirrored"] for a in m["apps"]))
        self.assertFalse(self.app.has_private(json.dumps(m)))


class OllamaPaths(Base):
    def test_llm_review_is_advisory_and_filtered(self):
        f = FakeOllama()
        try:
            data = self.app.load_all()
            before = self.app.plan(data)
            out = self.run_app("plan", "--ollama", f.url, "--model", "qwen3-coder:30b", "--json", "--no-write")
            self.assertEqual(out.returncode, 0, out.stderr)
            j = json.loads(out.stdout)
            self.assertIn("Ollama-reviewed (qwen2.5:0.5b)", j["mode"])
            self.assertIn("not installed", j["mode"])
            self.assertEqual(j["review"]["summary"], "Plan follows the critical path.")
            self.assertIn("[removed by privacy filter]", j["review"]["concerns"])
            self.assertEqual([x["item_id"] for x in j["plan"]["assignments"]], [x["item_id"] for x in before["assignments"]])
            self.assertEqual(f.prompts[0]["format"], "json")
        finally:
            f.close()

    def test_no_ollama_falls_back(self):
        out = self.run_app("plan", "--ollama", "http://127.0.0.1:9", "--no-write")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("Ollama not reachable", out.stdout)

    def test_spawn_local_capped_and_plan_only(self):
        f = FakeOllama()
        try:
            env = {"AB_HOST": "box", "AB_CAPACITY_FRACTION": "0.95"}
            out = self.run_app("plan", "--ollama", f.url, "--spawn-local", "99", "--json", env=env)
            self.assertEqual(out.returncode, 0, out.stderr)
            sp = json.loads(out.stdout)["spawn"]
            self.assertEqual(sp["capacity"]["fraction"], 0.8)  # clamped to 60-80%
            self.assertLessEqual(len(sp["spawned"]), sp["capacity"]["cap"])
            self.assertLessEqual(len(sp["spawned"]), 8)
            self.assertTrue(sp["spawned"])
            for s in sp["spawned"]:
                self.assertEqual(s["exit"], 0)
                self.assertTrue(os.path.exists(os.path.join(self.root, "runs", s["dispatch_id"] + ".md")))
                self.assertTrue(s["slot"].split("--")[1] == "box")
            beats = [json.loads(l) for l in open(os.path.join(self.root, "beats", "local-beats.jsonl"))]
            self.assertTrue(all(b["kind"] == "subagent" and b["slug"].count("--") == 2 for b in beats))
            self.assertTrue(any(b["ended"] for b in beats))
        finally:
            f.close()

    def test_spawn_dry_run_writes_no_dispatch(self):
        out = self.run_app("plan", "--no-llm", "--spawn-local", "2", "--dry-run", "--no-write", env={"AB_HOST": "box"})
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(os.path.getsize(os.path.join(self.root, "dispatch", "queue.jsonl")), 0)

    def test_run_exe_lets_ollama_pick_a_play(self):
        f = FakeOllama()
        try:
            r = subprocess.run([os.path.join(self.root, "run.exe")], capture_output=True, text=True, env=dict(os.environ, OLLAMA_HOST=f.url), timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("play roster", r.stderr)
            self.assertIn("roster: 11 bots", r.stdout)
        finally:
            f.close()


class Page(Base):
    def test_local_page_renders_roster_and_mirror(self):
        h = self.app.render_html(self.app.public_view())
        for s in ("Agents &amp; Backlog", "Roster", "App mirror", "Chaucer sub-apps", "private seat", "gbotl1--box--1"):
            self.assertIn(s, h)


if __name__ == "__main__":
    unittest.main()
