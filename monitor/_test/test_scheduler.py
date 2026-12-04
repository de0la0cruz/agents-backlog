"""Scheduler tests (python3 -m unittest discover -s _test). Stdlib only; uses _test/fixtures/backlog-min (EXAMPLE data)."""
import datetime as dt, http.server, json, os, shutil, sys, tempfile, threading, unittest
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import conductor as c  # noqa: E402

def rj(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def wj(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f)


def rb(path):
    with open(path, "rb") as f:
        return f.read()


FIX = os.path.join(HERE, "fixtures", "backlog-min")
NOW = dt.datetime(2026, 12, 4, 20, 0, 0, tzinfo=dt.timezone.utc)


for _k in ("OLLAMA_HOST", "CONDUCTOR_MODEL", "EDGAR_KEY", "CONDUCTOR_BEAT_BASE", "CONDUCTOR_OLLAMA_BOX", "CONDUCTOR_OLLAMA_STUDIO",
           "CONDUCTOR_OLLAMA_MINI", "CONDUCTOR_OLLAMA_AIR"):
    os.environ.pop(_k, None)  # tests must not reach the real Ollama or the real backend


class Env:
    def __init__(self, mutate=None, ollama="http://127.0.0.1:9"):
        self.tmp = tempfile.mkdtemp(prefix="conductor-test-")
        self.bl = os.path.join(self.tmp, "backlog")
        shutil.copytree(FIX, self.bl)
        self.docs = {n: rj(os.path.join(self.bl, n)) for n in ("agents.json", "critical-path.json", "tasks/public-tasks.json")}
        if mutate:
            mutate(self.docs)
        for n, d in self.docs.items():
            wj(os.path.join(self.bl, n), d)
        self.before = self.snapshot()
        self.store = c.Store(self.bl, os.path.join(self.tmp, "state"))
        c.init_state(self.store)
        cfg = self.store.config()
        cfg["hosts"]["box"]["ollama"] = ollama
        self.store._write(self.store.config_path, cfg)

    def snapshot(self):
        return {n: rb(os.path.join(self.bl, n)) for n in self.docs}

    def tasks(self):
        return {t["id"]: t for t in c.merged_tasks(self.store)}

    def close(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


def many_tasks(docs, n=5):
    docs["critical-path.json"]["stages"] = [{"stage": 1, "items": [
        {"id": "M-%d" % i, "title": "EXAMPLE many %d" % i, "owner": "gbotar0", "host": "studio", "targets": ["studio:/m/%d" % i],
         "mode": "write", "depends_on": [], "gate": None, "status": "open"} for i in range(1, n + 1)]}]
    docs["tasks/public-tasks.json"]["tasks"] = []


class SlotCap(unittest.TestCase):
    def test_four_slot_cap_and_overlimit_on_fifth(self):
        e = Env(many_tasks)
        self.addCleanup(e.close)
        r = c.tick(e.store, now=NOW, fill=False)
        self.assertEqual(len(r["assigned"]), 4)
        self.assertEqual(sorted(a["n"] for a in r["assigned"]), [1, 2, 3, 4])
        self.assertTrue(all(not a["overLimit"] for a in r["assigned"]))
        self.assertEqual(len(r["skipped"]), 1)
        self.assertIn("no free slot", r["skipped"][0]["reason"])
        self.assertEqual(e.tasks()[r["skipped"][0]["task"]]["status"], "queued")
        # a second tick must not exceed the cap either
        self.assertEqual(len(c.tick(e.store, now=NOW, fill=False)["assigned"]), 0)
        # forced fifth: slot 5, flagged
        fifth = r["skipped"][0]["task"]
        f = c.assign_manual(e.store, fifth, "studio", force=True, now=NOW)
        self.assertTrue(f["ok"])
        self.assertEqual(f["n"], 5)
        self.assertTrue(f["overLimit"])
        beat = next(b for b in e.store.beats()["beats"] if b["slug"] == "gbotar0--studio--5")
        self.assertTrue(beat["overLimit"])
        occ = c.occupancy(c.Roster(e.store.agents()), list(e.tasks().values()), e.store.beats()["beats"], NOW)
        self.assertTrue(occ[("gbotar0", "studio")]["overLimit"])
        self.assertEqual(occ[("gbotar0", "studio")]["count"], 5)

    def test_four_slots_per_host_even_when_planned_split_is_smaller(self):
        """r2: each agent keeps 4 helper slots per host; the old planned split / perAgentTotalCap is not a cap."""
        def m(d):
            many_tasks(d, 5)
            d["agents.json"]["agents"][0]["slots"] = {"studio": 2, "box": 2, "mini": 2, "air": 0}
            d["agents.json"]["perAgentTotalCap"] = 4
        e = Env(m)
        self.addCleanup(e.close)
        r = c.tick(e.store, now=NOW, fill=False)
        self.assertEqual(len(r["assigned"]), 4)
        self.assertTrue(all(a["host"] == "studio" for a in r["assigned"]))
        self.assertEqual(len(r["skipped"]), 1)
        self.assertIn("on studio", r["skipped"][0]["reason"])

    def test_slot_numbers_and_beat_shape(self):
        e = Env(many_tasks)
        self.addCleanup(e.close)
        c.tick(e.store, now=NOW, fill=False)
        beats = e.store.beats()
        self.assertEqual(beats["schema"], "heartbeat-monitor/beats@2")
        for b in beats["beats"]:
            self.assertEqual(b["kind"], "subagent")
            self.assertEqual(b["parent"], "gbotar0")
            self.assertRegex(b["slug"], r"^gbotar0--studio--[1-4]$")
            self.assertTrue(b["started"] and b["ended"] is None and b["task"])
            self.assertIn("at", b)
        self.assertEqual(e.before, e.snapshot())  # backlog files untouched


class Dependencies(unittest.TestCase):
    def test_dependency_blocking_and_release(self):
        e = Env()
        self.addCleanup(e.close)
        r = c.tick(e.store, now=NOW, fill=False)
        ids = {a["task"] for a in r["assigned"]}
        self.assertIn("EX-01", ids)
        self.assertNotIn("EX-02", ids)
        self.assertNotIn("EX-03", ids)
        t = e.tasks()
        by = {k: v for k, v in t.items()}
        self.assertEqual(c.effective_status(by["EX-02"], by), "blocked-on-deps")
        self.assertEqual(c.unmet(by["EX-03"], by), ["EX-02"])
        self.assertTrue(c.set_status(e.store, "EX-01", "done", now=NOW)["ok"])
        r2 = c.tick(e.store, now=NOW, fill=False)
        ids2 = {a["task"] for a in r2["assigned"]}
        self.assertIn("EX-02", ids2)
        self.assertNotIn("EX-03", ids2)

    def test_gate_is_blocked_on_edgar_and_never_dispatched(self):
        e = Env()
        self.addCleanup(e.close)
        r = c.tick(e.store, now=NOW, fill=False)
        self.assertNotIn("EX-04", {a["task"] for a in r["assigned"]})
        by = e.tasks()
        self.assertEqual(c.effective_status(by["EX-04"], by), "blocked-on-Edgar")
        self.assertFalse(c.assign_manual(e.store, "EX-04", now=NOW)["ok"])

    def test_non_dispatchable_public_task_is_not_assigned(self):
        e = Env()
        self.addCleanup(e.close)
        r = c.tick(e.store, now=NOW, fill=False)
        self.assertNotIn("EX-P2", {a["task"] for a in r["assigned"]})

    def test_overlapping_targets_run_one_at_a_time(self):
        def m(d):
            many_tasks(d, 2)
            for it in d["critical-path.json"]["stages"][0]["items"]:
                it["targets"] = ["studio:/shared/%s" % ("a" if it["id"] == "M-1" else "a/b")]
        e = Env(m)
        self.addCleanup(e.close)
        r = c.tick(e.store, now=NOW, fill=False)
        self.assertEqual([a["task"] for a in r["assigned"]], ["M-1"])
        self.assertIn("single writer", r["skipped"][0]["reason"])


class CriticalPath(unittest.TestCase):
    def tasks(self):
        def t(i, deps=None, prio=50, stage=1, status="queued"):
            return {"id": i, "depends_on": deps or [], "priority": prio, "stage": stage, "status": status, "targets": []}
        return [t("A"), t("B", ["A"]), t("C", ["B"]), t("D", prio=1), t("E", ["A"]), t("Z", ["Q"]), t("X", ["Y"]), t("Y", ["X"])]

    def test_gates_chain_order(self):
        cp = c.critical_path(self.tasks())
        gates = {i: g["gate"] for g in cp["gates"] for i in g["tasks"]}
        self.assertEqual((gates["A"], gates["B"], gates["C"], gates["D"], gates["E"]), (0, 1, 2, 0, 1))
        self.assertEqual(cp["chain"], ["A", "B", "C"])
        self.assertLess(cp["order"].index("A"), cp["order"].index("B"))
        self.assertLess(cp["order"].index("B"), cp["order"].index("C"))
        self.assertLess(cp["order"].index("A"), cp["order"].index("D"))  # critical chain before a lone high-priority task
        self.assertEqual(sorted(cp["cycles"]), ["X", "Y"])
        self.assertIn("Z", cp["unresolved"])  # unknown dependency
        self.assertNotIn("Z", gates)

    def test_done_tasks_leave_the_chain(self):
        ts = self.tasks()
        ts[0]["status"] = "done"
        cp = c.critical_path(ts)
        self.assertEqual(cp["chain"], ["B", "C"])

    def test_candidate_order_follows_critical_chain_then_priority(self):
        ts = [x for x in self.tasks() if x["id"] in ("A", "D", "B", "C")]
        r = c.Roster({"agents": []})
        self.assertEqual([x["id"] for x in c.candidates(ts, r)], ["A", "D"])


def seven_writers(docs, n=7):
    """n independent writing tasks on different (agent, host) pairs so the per-host slot cap is not the limit."""
    owners_hosts = [("gbotar0", "studio"), ("gbotar0", "box"), ("gbotr1", "studio"), ("gbotr1", "mini"),
                    ("gbotq1", "studio"), ("gbotq1", "box"), ("gbotr1", "box"), ("gbotar0", "mini")]
    items = []
    for i in range(1, n + 1):
        owner, host = owners_hosts[i - 1]
        items.append({"id": "W-%d" % i, "title": "EXAMPLE writer %d" % i, "owner": owner, "host": host,
                      "targets": ["%s:/w/%d" % (host, i)], "mode": "write", "depends_on": [], "gate": None, "status": "open"})
    docs["critical-path.json"]["stages"] = [{"stage": 1, "items": items}]
    docs["tasks/public-tasks.json"]["tasks"] = []


class WritingCapAndHost(unittest.TestCase):
    def test_seventh_writing_workstream_waits_at_head_of_queue(self):
        e = Env(seven_writers)
        self.addCleanup(e.close)
        self.assertEqual(e.store.config()["maxWritingWorkstreams"], 6)
        r = c.tick(e.store, now=NOW, fill=False)
        assigned = [a["task"] for a in r["assigned"]]
        self.assertEqual(assigned, ["W-1", "W-2", "W-3", "W-4", "W-5", "W-6"])
        self.assertEqual([s["task"] for s in r["skipped"]], ["W-7"])
        self.assertIn("writing cap reached (6)", r["skipped"][0]["reason"])
        self.assertEqual(e.tasks()["W-7"]["status"], "queued")
        self.assertTrue(all(a["host"] == {"W-1": "studio", "W-2": "box", "W-3": "studio", "W-4": "mini",
                                          "W-5": "studio", "W-6": "box"}[a["task"]] for a in r["assigned"]))
        # still waiting on a second tick
        self.assertEqual(c.tick(e.store, now=NOW, fill=False)["assigned"], [])
        # manual assign also refuses the 7th
        self.assertFalse(c.assign_manual(e.store, "W-7", now=NOW)["ok"])
        # when one writing workstream finishes, W-7 (head of the queue) is next
        self.assertTrue(c.set_status(e.store, "W-1", "done", now=NOW)["ok"])
        r2 = c.tick(e.store, now=NOW, fill=False)
        self.assertEqual([a["task"] for a in r2["assigned"]], ["W-7"])
        self.assertEqual(e.tasks()["W-7"]["host"], "box")
        self.assertTrue(e.tasks()["W-7"]["slot"].startswith("gbotr1--box--"))

    def test_writing_cap_is_configurable(self):
        e = Env(lambda d: seven_writers(d, 4))
        self.addCleanup(e.close)
        cfg = e.store.config()
        cfg["maxWritingWorkstreams"] = 2
        e.store._write(e.store.config_path, cfg)
        r = c.tick(e.store, now=NOW, fill=False)
        self.assertEqual([a["task"] for a in r["assigned"]], ["W-1", "W-2"])
        self.assertTrue(all("writing cap reached (2)" in s["reason"] for s in r["skipped"]))
        self.assertEqual([s["task"] for s in r["skipped"]], ["W-3", "W-4"])

    def test_task_with_no_slot_on_its_host_waits_and_is_never_placed_elsewhere(self):
        def m(d):
            # 4 writers already fill gbotar0's mini slots; a 5th mini writer must wait, not move to studio.
            items = [{"id": "M-%d" % i, "title": "EXAMPLE mini %d" % i, "owner": "gbotar0", "host": "mini",
                      "targets": ["mini:/m/%d" % i], "mode": "write", "depends_on": [], "gate": None, "status": "open"}
                     for i in range(1, 6)]
            d["critical-path.json"]["stages"] = [{"stage": 1, "items": items}]
            d["tasks/public-tasks.json"]["tasks"] = []
            d["agents.json"]["agents"][0]["slots"] = {"studio": 4, "mini": 0, "box": 0, "air": 0}  # old planned 0 on mini is ignored
        e = Env(m)
        self.addCleanup(e.close)
        r = c.tick(e.store, now=NOW, fill=False)
        self.assertEqual(len(r["assigned"]), 4)
        self.assertTrue(all(a["host"] == "mini" and a["slot"].startswith("gbotar0--mini--") for a in r["assigned"]))
        self.assertEqual(len(r["skipped"]), 1)
        self.assertEqual(r["skipped"][0]["task"], "M-5")
        self.assertIn("on mini", r["skipped"][0]["reason"])
        self.assertNotIn("studio", r["skipped"][0]["reason"])
        self.assertEqual(e.tasks()["M-5"]["status"], "queued")
        self.assertIsNone(e.tasks()["M-5"].get("slot"))
        # forcing a different host is refused
        refused = c.assign_manual(e.store, "M-5", "studio", force=True, now=NOW)
        self.assertFalse(refused["ok"])
        self.assertIn("pinned to mini", refused["reason"])

    def test_task_is_pinned_to_its_host_even_when_another_host_is_emptier(self):
        def m(d):
            d["critical-path.json"]["stages"] = [{"stage": 1, "items": [
                {"id": "P-1", "title": "EXAMPLE pinned to mini", "owner": "gbotar0", "host": "mini",
                 "targets": ["mini:/p/1"], "mode": "write", "depends_on": [], "gate": None, "status": "open"}]}]
            d["tasks/public-tasks.json"]["tasks"] = []
        e = Env(m)
        self.addCleanup(e.close)
        r = c.tick(e.store, now=NOW, fill=False)
        self.assertEqual(r["assigned"][0]["slot"], "gbotar0--mini--1")
        self.assertEqual(r["assigned"][0]["host"], "mini")

    def test_readonly_helpers_still_fill_slots_when_writing_cap_is_full(self):
        e = Env(seven_writers)
        self.addCleanup(e.close)
        r = c.tick(e.store, now=NOW, fill=True)
        self.assertEqual(len([a for a in r["assigned"] if a["task"].startswith("W-")]), 6)
        self.assertTrue(any(s["task"] == "W-7" and "writing cap reached" in s["reason"] for s in r["skipped"]))
        self.assertTrue(r["filled"], "read-only / upkeep helpers should still fill remaining slots")
        self.assertTrue(all(f["task"].startswith("UP-") for f in r["filled"]))
        # upkeep does not count toward the writing cap, so W-7 stays queued
        self.assertEqual(e.tasks()["W-7"]["status"], "queued")
        self.assertEqual(c.writing_count(list(e.tasks().values())), 6)
        # and at least one fill is read-only (UP-parity) or origin fill
        self.assertTrue(any(e.tasks()[f["task"]].get("origin") == "fill" for f in r["filled"]))
        self.assertTrue(any(e.tasks()[f["task"]].get("mode") == "read-only" for f in r["filled"]))


class Outbox(unittest.TestCase):
    def test_chat_assignments_go_to_outbox_and_private_seat_is_never_dispatched(self):
        e = Env()
        self.addCleanup(e.close)
        r = c.tick(e.store, now=NOW)
        self.assertTrue(r["assigned"])
        path = os.path.join(e.store.outbox, "gbotr1.jsonl")
        lines = [json.loads(l) for l in Path(path).read_text(encoding="utf-8").splitlines()]
        self.assertTrue(any(l["task_id"] == "EX-01" for l in lines))
        self.assertTrue(all(l["schema"] == "agent-conductor/outbox@1" and l["slot"].startswith("gbotr1--") for l in lines))
        self.assertFalse(os.path.exists(os.path.join(e.store.outbox, "private-seat.jsonl")))
        self.assertFalse(any(b["slug"].startswith("private-seat") for b in e.store.beats()["beats"]))
        pub = rj(os.path.join(e.store.pub, "agents.json"))
        seat = next(a for a in pub["agents"] if a["slug"] == "private-seat")
        self.assertEqual(set(seat) - {"slug", "private", "home_host", "slots", "rooms", "teams", "dispatch", "name"}, set())

    def test_fill_keeps_idle_agents_busy_with_upkeep(self):
        e = Env()
        self.addCleanup(e.close)
        r = c.tick(e.store, now=NOW)
        self.assertTrue(r["filled"])
        self.assertTrue(all(f["agent"] != "private-seat" for f in r["filled"]))
        # read-only agent never gets an own-lane upkeep task
        q1 = [f for f in r["filled"] if f["agent"] == "gbotq1"]
        self.assertTrue(all(not f["task"].startswith("UP-hb") for f in q1))
        # cooldown: finishing a fill does not respawn it right away
        again = c.tick(e.store, now=NOW)
        self.assertEqual(again["filled"], [])


class Beats(unittest.TestCase):
    def test_no_post_without_edgar_key(self):
        os.environ.pop("EDGAR_KEY", None)
        e = Env(many_tasks)
        self.addCleanup(e.close)
        r = c.tick(e.store, now=NOW, fill=False)
        self.assertTrue(all(a["beatSent"] is False for a in r["assigned"]))

    def test_post_goes_to_backend_path_with_key_header(self):
        seen = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                seen.append((self.path, self.headers.get("x-edgar-key"), json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(b"{}")

            def log_message(self, *a):
                pass
        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        os.environ["EDGAR_KEY"] = "test-key-not-real"
        os.environ["CONDUCTOR_BEAT_BASE"] = "http://127.0.0.1:%d" % srv.server_port
        try:
            e = Env(lambda d: many_tasks(d, 1))
            self.addCleanup(e.close)
            c.tick(e.store, now=NOW, fill=False)
        finally:
            os.environ.pop("EDGAR_KEY"); os.environ.pop("CONDUCTOR_BEAT_BASE"); srv.shutdown()
        self.assertEqual(len(seen), 1)
        path, key, body = seen[0]
        self.assertEqual(path, "/agents/app-heartbeat-agent/gbotar0--studio--1/beat")
        self.assertEqual(key, "test-key-not-real")
        self.assertEqual((body["kind"], body["parent"], body["n"]), ("subagent", "gbotar0", 1))
        self.assertIn("started", body); self.assertIn("ended", body); self.assertIn("task", body)


class Ollama(unittest.TestCase):
    def test_unreachable_degrades_and_logs(self):
        e = Env()
        self.addCleanup(e.close)
        r = c.spawn(e.store, "gbotr1", "box", now=NOW)
        self.assertFalse(r["ok"])
        self.assertIs(r["ollama"], False)
        self.assertTrue(any(ev["type"] == "ollama-unreachable" for ev in e.store.events()))
        r2 = c.spawn(e.store, "gbotr1", "air", now=NOW)  # no endpoint configured
        self.assertFalse(r2["ok"])
        self.assertIsNone(r2["ollama"])
        self.assertFalse(c.spawn(e.store, "private-seat", "studio", now=NOW)["ok"])

    def test_worker_with_fake_ollama_records_result_and_never_closes_real_tasks(self):
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                b = json.dumps({"models": [{"name": "fake:1b"}]}).encode()
                self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                b = json.dumps({"response": "1. look 2. plan 3. report"}).encode()
                self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

            def log_message(self, *a):
                pass
        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        e = Env(ollama="http://127.0.0.1:%d" % srv.server_port)
        self.addCleanup(e.close)
        os.environ["CONDUCTOR_MODEL"] = "fake:1b"
        self.addCleanup(lambda: os.environ.pop("CONDUCTOR_MODEL", None))
        c.tick(e.store, now=NOW)
        r = c.spawn(e.store, "gbotr1", "box")
        self.assertTrue(r["ok"], r)
        t = e.tasks()[r["task"]]
        self.assertEqual(t["status"], "done")
        self.assertEqual(t["origin"], "fill")
        self.assertIn("plan", t["result"])
        self.assertTrue(any(ev["type"] == "result" for ev in e.store.events()))
        self.assertTrue(any(b["slug"] == r["slot"] and b["ended"] for b in e.store.beats()["beats"]))
        self.assertEqual(e.tasks()["EX-01"]["status"], "dispatched")  # real task untouched by the worker


class Memory(unittest.TestCase):
    def test_memory_is_append_only_and_notes_redact_private(self):
        e = Env()
        self.addCleanup(e.close)
        c.tick(e.store, now=NOW)
        before = open(e.store.memory_path, encoding="utf-8").read()
        e.store.log_event("note", "hello")
        after = open(e.store.memory_path, encoding="utf-8").read()
        self.assertTrue(after.startswith(before))
        ids = [ev["id"] for ev in e.store.events()]
        self.assertEqual(ids, sorted(set(ids)))
        self.assertEqual(c.add_task(e.store, {"title": "x", "agent": "private-seat"})["ok"], False)


class Privacy(unittest.TestCase):
    def test_module_files_carry_no_private_terms(self):
        root = os.path.dirname(HERE)
        hits = []
        for d, dirs, files in os.walk(root):
            dirs[:] = [x for x in dirs if x not in ("__pycache__", "state", ".git")]
            for f in files:
                if f == "SHA256SUMS" or f.endswith(".pyc"):
                    continue
                with open(os.path.join(d, f), encoding="utf-8", errors="ignore") as fh:
                    txt = fh.read()
                if c.has_private(txt):
                    hits.append(os.path.join(d, f))
        self.assertEqual(hits, [])


if __name__ == "__main__":
    unittest.main()
