"use strict";
(function () {
  var RANGES = ["6h", "24h", "7d"];
  var POLL_MS = 30000;
  var SHOW_FIRST = 12;
  var range = pickRange();
  var state = null;
  var open = {};
  var expanded = {};
  var timer = null;
  var inflight = false;

  var $ = function (id) { return document.getElementById(id); };

  function pickRange() {
    var h = location.hash.replace("#", "");
    if (RANGES.indexOf(h) >= 0) return h;
    try { var s = localStorage.getItem("sysview.range"); if (RANGES.indexOf(s) >= 0) return s; } catch (e) {}
    return "24h";
  }

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }

  var hourFmt = new Intl.DateTimeFormat("en-US", { timeZone: "Asia/Tokyo", hour: "numeric" });
  var tipFmt = new Intl.DateTimeFormat("en-US", { timeZone: "Asia/Tokyo", month: "2-digit", day: "2-digit", hour: "numeric", minute: "2-digit" });
  var dayFmt = new Intl.DateTimeFormat("en-US", { timeZone: "Asia/Tokyo", weekday: "short" });

  function axisLabels(t0, t1) {
    var box = $("axislabels");
    box.textContent = "";
    var span = t1 - t0;
    var JST = 9 * 3600;
    var step = range === "6h" ? 3600 : range === "24h" ? 4 * 3600 : 86400;
    var first = Math.ceil((t0 + JST) / step) * step - JST;
    for (var t = first; t < t1 - span * 0.12; t += step) {
      var x = (t - t0) / span;
      if (x < 0.03) continue;
      var lab = range === "7d" ? dayFmt.format(new Date(t * 1000)) : hourFmt.format(new Date(t * 1000)).replace(" ", " ");
      var s = el("span", null, lab);
      s.style.left = (x * 100) + "%";
      box.appendChild(s);
    }
    var now = el("span", "edge", "now");
    now.style.left = "100%";
    box.appendChild(now);
  }

  function laneEl(lane, status, t0, t1) {
    var tr = el("div", "tr");
    if (!lane) return tr;
    var span = t1 - t0;
    if (lane.kind === "bars") {
      var cls = lane.color || (status === "bad" ? "warn" : status);
      lane.bars.forEach(function (b) {
        var e = el("span", "bar " + (b[2] ? "bad" : cls));
        e.style.left = "min(" + (b[0] * 100) + "%, calc(100% - 3px))";
        e.style.width = Math.max(0, (b[1] - b[0]) * 100) + "%";
        e.title = tipFmt.format(new Date((t0 + b[0] * span) * 1000)) + " to " +
          (b[1] >= 0.999 ? "now" : tipFmt.format(new Date((t0 + b[1] * span) * 1000)));
        tr.appendChild(e);
      });
      (lane.marks || []).forEach(function (m) {
        var e = el("span", "mark " + m[1]);
        e.style.left = "calc(" + (m[0] * 100) + "% - 1px)";
        e.title = (m[1] === "bad" ? "failed " : "restart ") + tipFmt.format(new Date((t0 + m[0] * span) * 1000));
        tr.appendChild(e);
      });
    } else {
      var n = lane.n;
      var w = (100 / n) + "%";
      (lane.expected || []).forEach(function (i) {
        var e = el("span", "tick exp");
        e.style.left = (i / n * 100) + "%";
        e.style.width = w;
        e.title = "scheduled " + tipFmt.format(new Date((t0 + i / n * span) * 1000));
        tr.appendChild(e);
      });
      lane.ticks.forEach(function (t) {
        var e = el("span", "tick" + (t[2] ? " bad" : ""));
        e.style.left = "min(" + (t[0] / n * 100) + "%, calc(100% - 2px))";
        e.style.width = "calc(" + w + " - 0.5px)";
        e.title = tipFmt.format(new Date((t0 + t[0] / n * span) * 1000)) + " · " + t[1] + (t[1] === 1 ? " run" : " runs") + (t[2] ? ", failed" : "");
        tr.appendChild(e);
      });
    }
    return tr;
  }

  function rowEl(row, grp) {
    var frag = document.createDocumentFragment();
    var r = el("div", "row" + (open[row.id] ? " open" : ""));
    r.dataset.id = row.id;
    var dotc = el("span");
    dotc.appendChild(el("span", "dot " + row.status));
    r.appendChild(dotc);
    var n = el("span", "n", row.name);
    n.title = row.name;
    r.appendChild(n);
    var d = el("span", "d", row.desc || "");
    d.title = row.desc || "";
    r.appendChild(d);
    var s = el("span", "s" + (row.status === "bad" ? " bad" : ""), row.state || "");
    s.title = row.state || "";
    r.appendChild(s);
    var lc = el("div", "lanecell");
    lc.appendChild(laneEl(row.lane, row.status, state.t0, state.t1));
    r.appendChild(lc);
    var notes = (row.flags || []).slice();
    if (row.link) notes.push({ level: "note", text: "→ container " + row.link });
    if (row.note) notes.push({ level: "note", text: row.note });
    if (notes.length) {
      var f = el("div", "flags");
      notes.forEach(function (x) {
        var sp = el("span", x.level, (x.level === "note" ? "" : "▲ ") + x.text);
        sp.title = x.text;
        f.appendChild(sp);
      });
      r.appendChild(f);
    }
    r.addEventListener("click", function () { toggle(row); });
    frag.appendChild(r);
    if (open[row.id]) frag.appendChild(detailEl(row));
    return frag;
  }

  function detailEl(row) {
    var box = el("div", "detail");
    box.id = "detail-" + row.id;
    if (row.sessions) {
      var tb = el("table", "sess");
      row.sessions.forEach(function (s) {
        var tr = el("tr");
        var st = el("td");
        st.appendChild(el("span", "dot " + (s.running ? "ok" : s.failed ? "bad" : "idle")));
        tr.appendChild(st);
        tr.appendChild(el("td", null, s.name));
        tr.appendChild(el("td", "dim", s.start));
        tr.appendChild(el("td", "dim", s.running ? "running " + s.dur : s.dur));
        tr.appendChild(el("td", "c", s.desc));
        tb.appendChild(tr);
      });
      if (!row.sessions.length) box.appendChild(el("div", "dim", "No agent sessions in this range."));
      box.appendChild(tb);
      return box;
    }
    var cached = open[row.id];
    if (cached && cached !== true) fillDetail(box, cached);
    else box.appendChild(el("div", "dim", "loading…"));
    return box;
  }

  function fillDetail(box, data) {
    box.textContent = "";
    if (data.error) { box.appendChild(el("div", "err", data.error)); return; }
    var dl = el("dl", "kv");
    data.info.forEach(function (kv) {
      dl.appendChild(el("dt", null, kv[0]));
      dl.appendChild(el("dd", null, kv[1]));
    });
    box.appendChild(dl);
    if (data.empty) box.appendChild(el("div", "dim", data.empty));
    if (data.lines && data.lines.length) {
      var lg = el("div", "logs");
      data.lines.forEach(function (l) {
        var line = el("div");
        line.appendChild(el("span", "t", l.t));
        var x = el("span", "x", l.text);
        if (l.n > 1) {
          x.appendChild(document.createTextNode("  "));
          x.appendChild(el("span", "rep", "×" + l.n + " since " + l.since));
        }
        line.appendChild(x);
        lg.appendChild(line);
      });
      box.appendChild(lg);
      requestAnimationFrame(function () { lg.scrollTop = lg.scrollHeight; });
    } else if (!data.empty && data.lines) {
      box.appendChild(el("div", "dim", "No log lines."));
    }
  }

  function toggle(row) {
    if (open[row.id]) { delete open[row.id]; render(); return; }
    open[row.id] = true;
    render();
    if (!row.sessions) loadDetail(row.id);
  }

  function loadDetail(id) {
    fetch("api/logs?id=" + encodeURIComponent(id), { cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(function (data) {
        if (!open[id]) return;
        open[id] = data;
        var box = document.getElementById("detail-" + id);
        if (box) fillDetail(box, data);
      })
      .catch(function (e) {
        if (!open[id]) return;
        open[id] = { error: "Could not load logs: " + e };
        render();
      });
  }

  function render() {
    if (!state) return;
    var main = $("groups");
    var keep = window.scrollY;
    main.textContent = "";
    var flagged = 0;
    state.groups.forEach(function (grp) {
      var box = el("section", "grpbox");
      var h = el("div", "grp");
      var left = el("span", null, grp.title);
      left.appendChild(el("span", "cnt", "· " + grp.rows.length));
      var nf = grp.rows.filter(function (r) { return r.status === "bad" || r.status === "warn"; }).length;
      flagged += nf;
      if (nf) left.appendChild(el("span", "fl", nf + " to look at"));
      h.appendChild(left);
      h.appendChild(el("span", null, grp.right));
      box.appendChild(h);
      var rows = grp.rows;
      var limit = expanded[grp.id] || rows.length <= SHOW_FIRST + 4 ? rows.length : SHOW_FIRST;
      rows.slice(0, limit).forEach(function (row) { box.appendChild(rowEl(row, grp)); });
      if (rows.length > limit) {
        var more = el("button", "more", "Show " + (rows.length - limit) + " more");
        more.addEventListener("click", function () { expanded[grp.id] = true; render(); });
        box.appendChild(more);
      } else if (expanded[grp.id] && rows.length > SHOW_FIRST) {
        var less = el("button", "more", "Show fewer");
        less.addEventListener("click", function () { delete expanded[grp.id]; render(); });
        box.appendChild(less);
      }
      if (!rows.length) {
        var empty = el("div", "row");
        empty.appendChild(el("span"));
        empty.appendChild(el("span", "d", "none"));
        box.appendChild(empty);
      }
      main.appendChild(box);
    });
    var meta = $("meta");
    meta.textContent = "updated " + state.now + " JST · " + state.took + " s";
    if (flagged) {
      meta.appendChild(document.createTextNode(" · "));
      meta.appendChild(el("span", "warn", flagged + " to look at"));
    }
    $("host").textContent = state.host;
    $("notes").textContent = (state.notes || []).join(" ");
    axisLabels(state.t0, state.t1);
    window.scrollTo(0, keep);
  }

  function load() {
    if (inflight) return;
    inflight = true;
    fetch("api/state?range=" + range, { cache: "no-store" })
      .then(function (r) { if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); })
      .then(function (data) {
        state = data;
        render();
        Object.keys(open).forEach(function (id) {
          if (!document.getElementById("detail-" + id)) { delete open[id]; return; }
          if (id !== "agents") loadDetail(id);
        });
      })
      .catch(function (e) {
        var meta = $("meta");
        meta.textContent = "";
        meta.appendChild(el("span", "bad", "update failed: " + e.message + " (retrying)"));
      })
      .then(function () { inflight = false; });
  }

  function setRange(r) {
    range = r;
    try { localStorage.setItem("sysview.range", r); } catch (e) {}
    if (location.hash !== "#" + r) history.replaceState(null, "", "#" + r);
    Array.prototype.forEach.call(document.querySelectorAll("#range button"), function (b) {
      b.classList.toggle("on", b.dataset.r === r);
    });
    load();
  }

  function placeAxis() {
    $("axis").style.top = document.querySelector(".top").offsetHeight + "px";
  }

  document.querySelectorAll("#range button").forEach(function (b) {
    b.addEventListener("click", function () { setRange(b.dataset.r); });
  });
  window.addEventListener("resize", placeAxis);
  document.addEventListener("visibilitychange", function () { if (!document.hidden) load(); });
  setRange(range);
  placeAxis();
  timer = setInterval(function () { if (!document.hidden) load(); }, POLL_MS);
})();
