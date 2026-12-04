/* Agent Conductor page (Heartbeat Monitor v3). Plain JS, no build, no keys.
 * Reads (relative to this page): monitor-data/{agents,tasks,critical-path,memory,beats}.json
 * Heartbeats: GET /api/heartbeats first, then monitor-data/beats.json.
 * Controls (tick, spawn, assign, notes) appear only when GET /api/ping answers, i.e. when conductor.py serve is running.
 * The static copy on the website is read-only and shows the same JSON. Never invents a beat or a status. */
(function (root) {
  "use strict";
  var TZ = "America/Detroit";
  var HOSTS = ["box", "studio", "mini", "air"];
  var REFRESH_MS = 20000;

  /* ---------- pure logic (also used by _test/ui.test.js) ---------- */
  function parseAt(v) { var t = typeof v === "string" ? Date.parse(v) : NaN; return isFinite(t) ? t : null; }

  function classify(beat, nowMs, asleepSec, downSec) {
    asleepSec = asleepSec || 600; downSec = downSec || 21600;
    if (!beat) return { status: "none", label: "no heartbeat yet" };
    var t = parseAt(beat.at);
    if (t === null) return { status: "none", label: "no heartbeat yet" };
    if (parseAt(beat.ended)) return { status: "ended", label: "ended" };
    var age = Math.max(0, (nowMs - t) / 1000);
    var err = typeof beat.error === "string" ? beat.error.trim() : (beat.error ? "error" : "");
    if (err || age > downSec) return { status: "down", label: err ? "down (error)" : "down (silent over 6 h)" };
    if (age > asleepSec) return { status: "asleep", label: "asleep (silent over 10 min)" };
    return { status: "beating", label: "beating" };
  }

  function parseSubSlug(slug) {
    var m = String(slug || "").replace(/^agent-/, "").match(/^([a-z0-9][a-z0-9-]*?)--(box|studio|mini|air)--([0-9]+)$/i);
    return m ? { agent: m[1].toLowerCase(), host: m[2].toLowerCase(), n: parseInt(m[3], 10) } : null;
  }

  function indexBeats(doc) {
    var list = Array.isArray(doc) ? doc : (doc && Array.isArray(doc.beats) ? doc.beats : []);
    var map = {};
    list.forEach(function (b) {
      if (!b || !b.slug) return;
      var key = (b.kind === "subagent" || parseSubSlug(b.slug)) ? String(b.slug).replace(/^agent-/, "") : "agent:" + String(b.slug).replace(/^agent-/, "");
      var prev = map[key];
      if (!prev || (parseAt(b.at) || 0) >= (parseAt(prev.at) || 0)) map[key] = b;
    });
    return map;
  }

  /* slots for one agent on one host: cells 1..max(cap, highest used) */
  function slotCells(agent, host, beatMap, tasks, cap, perHost) {
    perHost = perHost || 4;
    var bySlot = {};
    (tasks || []).forEach(function (t) { if (t.slot && (t.status === "dispatched" || t.status === "running")) bySlot[t.slot] = t; });
    var maxN = Math.max(cap, 0);
    Object.keys(beatMap).forEach(function (k) { var p = parseSubSlug(k); if (p && p.agent === agent && p.host === host) maxN = Math.max(maxN, p.n); });
    Object.keys(bySlot).forEach(function (k) { var p = parseSubSlug(k); if (p && p.agent === agent && p.host === host) maxN = Math.max(maxN, p.n); });
    var cells = [];
    for (var n = 1; n <= maxN; n++) {
      var slug = agent + "--" + host + "--" + n;
      cells.push({ n: n, slug: slug, beat: beatMap[slug] || null, task: bySlot[slug] || null, planned: n <= cap, over: n > perHost || !!(beatMap[slug] && beatMap[slug].overLimit) });
    }
    return cells;
  }

  /* gate = 0 with no dependency else 1 + max(gate of dependencies); null for cycles or unknown dependencies */
  function computeGates(tasks) {
    var by = {}, gate = {}, st = {};
    tasks.forEach(function (t) { by[t.id] = t; });
    function visit(id) {
      if (id in gate) return gate[id];
      if (st[id] === 1) return null;
      st[id] = 1;
      var g = 0, bad = false;
      (by[id].depends_on || []).forEach(function (d) {
        if (!by[d]) { bad = true; return; }
        var dg = visit(d);
        if (dg === null) bad = true; else g = Math.max(g, dg + 1);
      });
      st[id] = 2; gate[id] = bad ? null : g; return gate[id];
    }
    tasks.forEach(function (t) { visit(t.id); });
    return gate;
  }

  var logic = { classify: classify, parseSubSlug: parseSubSlug, indexBeats: indexBeats, slotCells: slotCells, computeGates: computeGates };
  if (typeof module !== "undefined" && module.exports) module.exports = logic;
  if (typeof document === "undefined") return;

  /* ---------- page ---------- */
  var S = { agents: null, tasks: [], cp: null, mem: null, beats: null, beatSrc: "", runner: null, now: Date.now(), tab: "tree", filt: { status: "all", agent: "all", q: "" } };

  function h(tag, attrs, kids) {
    var el = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) {
      if (k === "class") el.className = attrs[k]; else if (k === "text") el.textContent = attrs[k];
      else if (k.slice(0, 2) === "on") el.addEventListener(k.slice(2), attrs[k]); else el.setAttribute(k, attrs[k]);
    });
    [].concat(kids || []).forEach(function (c) { if (c != null) el.appendChild(typeof c === "string" ? document.createTextNode(c) : c); });
    return el;
  }
  function badge(cls, text) { return h("span", { class: "badge " + cls, text: text }); }
  function fmt(v) {
    var t = parseAt(v); if (t === null) return "";
    return new Date(t).toLocaleString("en-US", { timeZone: TZ, month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) + " ET";
  }
  function getJSON(url) {
    return fetch(url, { cache: "no-store" }).then(function (r) { if (!r.ok) throw new Error(url + " " + r.status); return r.json(); });
  }
  function post(url, body) {
    return fetch(url, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body || {}) })
      .then(function (r) { return r.json(); });
  }
  function agentName(slug) { var a = S.agents && S.agents.agents.filter(function (x) { return x.slug === slug; })[0]; return a ? (a.private ? "private seat" : (a.name || slug)) : (slug || "Edgar (human)"); }
  function isPrivate(slug) { var a = S.agents && S.agents.agents.filter(function (x) { return x.slug === slug; })[0]; return !!(a && a.private); }
  function thresholds() { var hb = (S.agents && S.agents.heartbeat) || {}; return [hb.asleep_after_sec || 600, hb.down_after_sec || 21600]; }
  function cls(beat) { var th = thresholds(); return classify(beat, S.now, th[0], th[1]); }

  function load() {
    S.now = Date.now();
    var p = [
      getJSON("monitor-data/agents.json").then(function (d) { S.agents = d; }),
      getJSON("monitor-data/tasks.json").then(function (d) { S.tasks = d.tasks || []; }).catch(function () { S.tasks = []; }),
      getJSON("monitor-data/critical-path.json").then(function (d) { S.cp = d; }).catch(function () { S.cp = null; }),
      getJSON("monitor-data/memory.json").then(function (d) { S.mem = d; }).catch(function () { S.mem = null; }),
      getJSON("/api/heartbeats").then(function (d) { S.beats = d; S.beatSrc = "/api/heartbeats"; }).catch(function () {
        return getJSON("monitor-data/beats.json").then(function (d) { S.beats = d; S.beatSrc = "monitor-data/beats.json (local file)"; }).catch(function () { S.beats = { beats: [] }; S.beatSrc = "none"; });
      }),
      getJSON("/api/ping").then(function (d) { S.runner = d; }).catch(function () { S.runner = null; })
    ];
    return Promise.all(p).then(render).catch(function (e) {
      var b = document.getElementById("banner"); b.hidden = false; b.textContent = "Could not load monitor-data/agents.json: " + e.message;
    });
  }

  function render() {
    document.getElementById("banner").hidden = true;
    renderSummary(); renderControls(); renderTree(); renderTasks(); renderPath(); renderMemory();
    ["tree", "tasks", "path", "memory"].forEach(function (t) {
      document.getElementById("view-" + t).hidden = S.tab !== t;
      document.querySelector('[data-tab="' + t + '"]').className = S.tab === t ? "on" : "";
    });
    document.getElementById("foot").textContent = "Heartbeats from " + S.beatSrc + ". Page generated " + fmt(new Date(S.now).toISOString()) +
      ". Task data " + (S.cp && S.cp.generatedAt ? "exported " + fmt(S.cp.generatedAt) : "not exported yet") + ". " +
      (S.runner ? "Local runner connected." : "Read-only mirror: run conductor.py serve to start agents.");
  }

  function renderSummary() {
    var beats = indexBeats(S.beats), counts = { beating: 0, asleep: 0, down: 0, none: 0 }, subs = 0;
    S.agents.agents.forEach(function (a) { var c = cls(beats["agent:" + a.slug]); counts[c.status === "ended" ? "none" : c.status]++; });
    Object.keys(beats).forEach(function (k) { if (parseSubSlug(k) && !parseAt(beats[k].ended)) subs++; });
    var by = {}; S.tasks.forEach(function (t) { by[t.effective] = (by[t.effective] || 0) + 1; });
    var el = document.getElementById("summary"); el.textContent = "";
    [["Agents", S.agents.agents.length], ["beating", counts.beating], ["asleep", counts.asleep], ["down", counts.down], ["no heartbeat yet", counts.none],
     ["active sub-agents", subs], ["tasks", S.tasks.length], ["queued", by.queued || 0], ["dispatched/running", (by.dispatched || 0) + (by.running || 0)],
     ["blocked-on-Edgar", by["blocked-on-Edgar"] || 0]].forEach(function (x) { el.appendChild(h("div", { class: "tile" }, [h("b", { text: String(x[1]) }), x[0]])); });
  }

  function renderControls() {
    var el = document.getElementById("controls");
    if (!S.runner) { el.hidden = true; return; }
    el.hidden = false; el.textContent = "";
    var msg = h("span", { class: "muted", id: "msg" });
    var ol = S.runner.ollama || {};
    el.appendChild(h("span", {}, ["Ollama on box: ", badge(ol.reachable ? "beating" : (ol.reachable === false ? "down" : "none"), ol.reachable ? "reachable" + (ol.model ? " (" + ol.model + ")" : "") : (ol.reachable === false ? "unreachable" : "not wired yet"))]));
    function act(label, url, body) { return h("button", { text: label, onclick: function () { msg.textContent = "working..."; post(url, body).then(function (r) { msg.textContent = summarize(r); return load(); }).catch(function (e) { msg.textContent = "failed: " + e.message; }); } }); }
    el.appendChild(act("Tick now", "/api/tick", {}));
    el.appendChild(act("Tick and run Ollama workers", "/api/tick", { run: true }));
    var ag = h("select", {}, S.agents.agents.filter(function (a) { return a.dispatch !== false && !a.private; }).map(function (a) { return h("option", { value: a.slug, text: a.slug }); }));
    var ho = h("select", {}, HOSTS.map(function (x) { return h("option", { value: x, text: x }); }));
    el.appendChild(ag); el.appendChild(ho);
    el.appendChild(h("button", { text: "Spawn Ollama worker", onclick: function () { msg.textContent = "working..."; post("/api/spawn", { agent: ag.value, host: ho.value }).then(function (r) { msg.textContent = summarize(r); return load(); }); } }));
    el.appendChild(msg);
  }
  function summarize(r) {
    if (r.assigned) return r.assigned.length + " assigned, " + (r.filled || []).length + " upkeep, " + (r.skipped || []).length + " skipped, " + (r.spawned || []).length + " Ollama runs";
    if (r.ok === false) return "refused: " + r.reason;
    if (r.slot) return "ok: " + r.slot + (r.model ? " (" + r.model + ")" : "");
    return "ok";
  }

  function renderTree() {
    var el = document.getElementById("view-tree"); el.textContent = "";
    var beats = indexBeats(S.beats), perHost = S.agents.slotsPerHost || 4;
    var capNote = "Each agent has up to " + perHost + " helper slots per host. At most " + ((S.runner && S.runner.maxWritingWorkstreams) || 6) + " writing workstreams may run at once; read-only, upkeep and watcher helpers can fill the remaining slots and do not count toward that cap. A task's slot sits on the host where the work happens. The Mini keeps 5 GB free. Grok Bot chat agents are not started by this app: their tasks go to an outbox for the relay.";
    el.appendChild(h("p", { class: "muted", text: capNote }));
    S.agents.agents.forEach(function (a) {
      var st = cls(beats["agent:" + a.slug]);
      if (a.private) {
        el.appendChild(h("details", { class: "agent" }, [h("summary", {}, [h("span", { class: "dot " + st.status }), h("b", { text: "private-seat" }), badge("private", "private"), badge(st.status, st.label), h("span", { class: "muted", text: "home host " + (a.home_host || "studio") })])]));
        return;
      }
      var mySubs = Object.keys(beats).filter(function (k) { var p = parseSubSlug(k); return p && p.agent === a.slug && !parseAt(beats[k].ended); }).length;
      var d = h("details", { class: "agent" });
      d.open = mySubs > 0;
      d.appendChild(h("summary", {}, [h("span", { class: "dot " + st.status }), h("b", { text: a.name || a.slug }), h("span", { class: "muted", text: a.slug }), badge(st.status, st.label),
        h("span", { class: "muted", text: mySubs + " active sub-agents" + (a.home_host ? " · home " + a.home_host : "") + (a.lane ? " · " + a.lane : "") })]));
      HOSTS.forEach(function (host) {
        var cap = perHost;
        var cells = slotCells(a.slug, host, beats, S.tasks, cap, perHost);
        var used = cells.filter(function (c) { return c.beat && !parseAt(c.beat.ended) || c.task; }).length;
        var hd = h("details", { class: "host" }); hd.open = used > 0;
        hd.appendChild(h("summary", {}, [h("b", { text: host }), h("span", { class: "muted", text: used + "/" + perHost + " slots busy" }), cells.some(function (c) { return c.over; }) ? badge("over", "over limit") : null]));
        if (!cells.length) hd.appendChild(h("p", { class: "muted small", text: "no slots planned on this host" }));
        var ul = h("ul", { class: "slots" });
        cells.forEach(function (c) {
          var bs = cls(c.beat), task = c.beat && c.beat.task ? c.beat.task : (c.task ? c.task.title : "");
          ul.appendChild(h("li", {}, [h("code", { text: c.slug }), badge(c.beat ? bs.status : "none", c.beat ? bs.label : "no heartbeat yet"),
            c.task ? badge(c.task.status, c.task.status) : (c.beat && !parseAt(c.beat.ended) ? null : badge("none", "empty slot")),
            c.over ? badge("over", "over limit") : null, task ? h("span", { text: task }) : null,
            c.beat && c.beat.started ? h("span", { class: "muted small", text: "started " + fmt(c.beat.started) + (parseAt(c.beat.ended) ? ", ended " + fmt(c.beat.ended) : "") }) : null]));
        });
        hd.appendChild(ul); d.appendChild(hd);
      });
      el.appendChild(d);
    });
  }

  function renderTasks() {
    var el = document.getElementById("view-tasks"); el.textContent = "";
    var statuses = {}; S.tasks.forEach(function (t) { statuses[t.effective] = 1; });
    function sel(key, vals, label) {
      var s = h("select", { onchange: function () { S.filt[key] = s.value; renderTasks(); } }, [h("option", { value: "all", text: label })].concat(vals.map(function (v) { return h("option", { value: v, text: v }); })));
      s.value = S.filt[key]; return s;
    }
    var q = h("input", { type: "search", placeholder: "search id or title", oninput: function () { S.filt.q = q.value; renderRows(); } }); q.value = S.filt.q;
    el.appendChild(h("div", { class: "controls" }, [sel("status", Object.keys(statuses).sort(), "all statuses"), sel("agent", S.agents.agents.map(function (a) { return a.slug; }), "all agents"), q]));
    var wrap = h("div", { class: "wrap" }), tb = h("tbody");
    var head = ["id", "title", "agent", "stage", "priority", "status", "waiting on", "slot", "origin"];
    if (S.runner) head.push("");
    wrap.appendChild(h("table", {}, [h("thead", {}, [h("tr", {}, head.map(function (x) { return h("th", { text: x }); }))]), tb]));
    el.appendChild(wrap);
    function renderRows() {
      tb.textContent = "";
      var order = {}; ((S.cp && S.cp.order) || []).forEach(function (id, i) { order[id] = i; });
      S.tasks.filter(function (t) {
        return (S.filt.status === "all" || t.effective === S.filt.status) && (S.filt.agent === "all" || t.agent === S.filt.agent) &&
          (!S.filt.q || (t.id + " " + t.title).toLowerCase().indexOf(S.filt.q.toLowerCase()) >= 0);
      }).sort(function (a, b) { return (order[a.id] === undefined ? 1e6 : order[a.id]) - (order[b.id] === undefined ? 1e6 : order[b.id]); }).forEach(function (t) {
        var wait = t.gate ? "Edgar: " + t.gate : (t.blocked_by || []).join(", ");
        var tr = h("tr", {}, [h("td", { text: t.id }), h("td", { text: isPrivate(t.agent) ? "private" : t.title }), h("td", { text: t.agent ? (isPrivate(t.agent) ? "private-seat" : t.agent) : "Edgar (human)" }),
          h("td", { text: String(t.stage == null ? "" : t.stage) }), h("td", { text: t.priority ? String(t.priority) : "" }), h("td", {}, [badge(t.effective, t.effective)]),
          h("td", { text: isPrivate(t.agent) ? "" : wait }), h("td", { text: isPrivate(t.agent) ? "" : (t.slot || "") }), h("td", { text: t.origin || "" })]);
        if (S.runner) {
          var c = h("td");
          if (t.effective === "queued" && t.dispatchable !== false && !isPrivate(t.agent)) c.appendChild(h("button", { text: "Assign", onclick: function () { post("/api/assign", { task_id: t.id }).then(function (r) { document.getElementById("msg").textContent = summarize(r); return load(); }); } }));
          if (t.status === "dispatched" || t.status === "running") c.appendChild(h("button", { text: "Mark done", onclick: function () { post("/api/tasks", { id: t.id, status: "done" }).then(load); } }));
          tr.appendChild(c);
        }
        tb.appendChild(tr);
      });
    }
    renderRows();
  }

  function renderPath() {
    var el = document.getElementById("view-path"); el.textContent = "";
    if (!S.cp) { el.appendChild(h("p", { class: "muted", text: "critical-path.json has not been exported yet." })); return; }
    var byId = {}; S.tasks.forEach(function (t) { byId[t.id] = t; });
    var mine = computeGates(S.tasks), stale = false;
    S.cp.gates.forEach(function (g) { g.tasks.forEach(function (id) { if (byId[id] && mine[id] !== g.gate) stale = true; }); });
    if (stale) el.appendChild(h("div", { class: "banner", text: "critical-path.json does not match tasks.json. Run conductor.py export to refresh." }));
    el.appendChild(h("h2", { text: "Critical chain (longest chain of unfinished tasks)" }));
    var ol = h("ol", { class: "chain" });
    (S.cp.chain || []).forEach(function (id) { var t = byId[id]; ol.appendChild(h("li", {}, [id + " ", t ? (isPrivate(t.agent) ? "private" : t.title) : "", " ", t ? badge(t.effective, t.effective) : null])); });
    el.appendChild(S.cp.chain && S.cp.chain.length ? ol : h("p", { class: "muted", text: "No open tasks." }));
    el.appendChild(h("h2", { text: "Gates (a task waits for every task in an earlier gate it depends on)" }));
    var row = h("div", { class: "gates" });
    var chain = {}; (S.cp.chain || []).forEach(function (i) { chain[i] = 1; });
    S.cp.gates.forEach(function (g) {
      var open = g.tasks.filter(function (id) { return byId[id] && byId[id].status !== "done" && byId[id].status !== "cancelled"; });
      if (!open.length) return;
      row.appendChild(h("div", { class: "gate" }, [h("b", { text: "Gate " + g.gate + " (" + open.length + " open)" })].concat(open.map(function (id) {
        var t = byId[id]; return h("span", { class: "chip" + (chain[id] ? " chain" : "") }, [id + " ", isPrivate(t.agent) ? "private" : t.title, " ", badge(t.effective, t.effective)]);
      }))));
    });
    el.appendChild(row);
    if ((S.cp.unresolved || []).length) el.appendChild(h("p", { class: "muted", text: "Unresolved (cycle or unknown dependency): " + S.cp.unresolved.join(", ") }));
  }

  function renderMemory() {
    var el = document.getElementById("view-memory"); el.textContent = "";
    if (!S.mem) { el.appendChild(h("p", { class: "muted", text: "No memory exported yet." })); return; }
    el.appendChild(h("p", {}, ["Last run: ", S.mem.lastRun ? fmt(S.mem.lastRun) : "never", " · ", String(S.mem.total), " events in memory/events.jsonl (append-only). Showing the latest ", String((S.mem.events || []).length), "."]));
    if (S.runner) {
      var t = h("input", { type: "text", placeholder: "add a note to memory", size: "50" });
      el.appendChild(h("div", { class: "controls" }, [t, h("button", { text: "Save note", onclick: function () { if (t.value.trim()) post("/api/memory", { text: t.value }).then(load); } })]));
    }
    (S.mem.events || []).slice().reverse().forEach(function (e) {
      el.appendChild(h("div", { class: "ev" }, [h("span", { class: "muted small", text: fmt(e.at) + " · " + e.type + (e.slot ? " · " + e.slot : e.agent ? " · " + e.agent : "") + " · " }), isPrivate(e.agent) ? "private" : e.text]));
    });
  }

  function route() { var t = (location.hash || "#tree").slice(1); S.tab = ["tree", "tasks", "path", "memory"].indexOf(t) >= 0 ? t : "tree"; if (S.agents) render(); }
  window.addEventListener("hashchange", route);
  route();
  load();
  setInterval(load, REFRESH_MS);
})(typeof window !== "undefined" ? window : this);
