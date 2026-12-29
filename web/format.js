/* Latidos: number, money and date formatting in the page's language (English or Spanish,
   web/i18n.js). Shared with format.test.js. */
(function (root) {
  "use strict";

  var I = typeof module !== "undefined" && module.exports ? require("./i18n.js") : root.LatidosI18n;
  function es() { return I.getLang() === "es"; }

  // Thousands separator of the current language: "1.234" in Spanish, "1,234" in English.
  function groupSep() { return es() ? "." : ","; }

  // Always group thousands (es-ES skips 4-digit numbers, which reads oddly in a column of
  // figures): a dot and a decimal comma in Spanish, a comma and a decimal point in English.
  function num(v, decimals) {
    decimals = decimals || 0;
    if (!isFinite(v)) return "–";
    var neg = v < 0;
    var s = Math.abs(v).toFixed(decimals);
    var parts = s.split(".");
    var int = parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, groupSep());
    return (neg ? "-" : "") + int + (parts[1] ? (es() ? "," : ".") + parts[1] : "");
  }

  // "1,2 mil" / "4,5 M" in Spanish, "1.2K" / "4.5M" in English.
  function tokens(v) {
    if (!isFinite(v)) return "–";
    var a = Math.abs(v), k = es() ? " mil" : "K", m = es() ? " M" : "M";
    if (a < 1000) return num(v, 0);
    if (a < 1e6) return num(v / 1e3, a < 1e4 ? 1 : 0) + k;
    if (a < 1e8) return num(v / 1e6, 1) + m;
    return num(v / 1e6, 0) + m;
  }

  // The symbol after the amount in Spanish ("6.400,86 €"), before it in English ("€6,400.86").
  function withSym(text, cur, neg) {
    var sym = cur === "USD" ? "$" : "€";
    return es() ? (neg ? "-" : "") + text + " " + sym : (neg ? "-" : "") + sym + text;
  }

  function money(v, cur) {
    if (!isFinite(v)) return "–";
    var a = Math.abs(v);
    if (a > 0 && a < 0.01) return es() ? withSym("<0,01", cur) : "<" + withSym("0.01", cur);
    return withSym(num(a, a >= 10000 ? 0 : 2), cur, v < 0);
  }

  // Whole units for narrow cells: "12 €" / "€12", under one "<1 €" / "<€1".
  function moneyRound(v, cur) {
    if (!isFinite(v)) return "–";
    if (Math.abs(v) < 1) return es() ? withSym("<1", cur) : "<" + withSym("1", cur);
    return withSym(num(Math.round(Math.abs(v))), cur, v < 0);
  }

  function pct(v, decimals) {
    if (!isFinite(v)) return "–";
    return num(v * 100, decimals || 0) + (es() ? " %" : "%");
  }

  function date(ms, opts, nowMs) {
    opts = opts || {};
    var d = new Date(ms);
    var now = nowMs || Date.now();
    var s = (opts.weekday ? I.list("fmt.days")[d.getDay()] + " " : "") + d.getDate() + " " + month(ms);
    if (now - ms > 300 * 86400000 || new Date(now).getFullYear() !== d.getFullYear() && opts.year !== false) {
      s += " " + d.getFullYear();
    }
    if (opts.time) s += " · " + pad(d.getHours()) + ":" + pad(d.getMinutes());
    return s;
  }

  // Short month name of ms ("oct" / "Oct").
  function month(ms) { return I.list("fmt.months")[new Date(ms).getMonth()]; }

  function hour(ms) {
    var d = new Date(ms);
    return pad(d.getHours()) + ":" + pad(d.getMinutes());
  }

  function pad(n) { return (n < 10 ? "0" : "") + n; }

  function ago(ms, nowMs) {
    var s = Math.max(0, Math.round(((nowMs || Date.now()) - ms) / 1000));
    if (s < 45) return I.t("fmt.now");
    if (s < 3600) return I.t("fmt.min.ago", { n: Math.round(s / 60) });
    if (s < 86400) return I.t("fmt.h.ago", { n: Math.round(s / 3600) });
    var d = Math.round(s / 86400);
    return d === 1 ? I.t("fmt.yesterday") : I.t("fmt.days.ago", { n: d });
  }

  // Monday 00:00 local of the week holding ms, as YYYY-MM-DD (matches latidos.py week_key).
  function weekKey(ms) {
    var d = new Date(ms);
    d.setHours(0, 0, 0, 0);
    var wd = (d.getDay() + 6) % 7;
    d.setDate(d.getDate() - wd);
    return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate());
  }

  // Same algorithm as latidos.py coverage(): replay every block of the history so weekly
  // balances carry over; blocks are [start, usd, usdInRange] (usdInRange defaults to usd).
  function coverage(blocks, planMain, proBlock, proWeek) {
    var capBlock = planMain * proBlock, capWeek = planMain * proWeek;
    var left = {}, wTake = {}, wUsd = {}, touched = {};
    var main = 0, total = 0, short = 0, count = 0;
    for (var i = 0; i < blocks.length; i++) {
      var start = blocks[i][0], usd = blocks[i][1];
      var part = blocks[i].length > 2 ? blocks[i][2] : usd;
      var wk = weekKey(start);
      var rem = wk in left ? left[wk] : capWeek;
      var take = Math.min(usd, capBlock, rem);
      left[wk] = rem - take;
      wTake[wk] = (wTake[wk] || 0) + take;
      wUsd[wk] = (wUsd[wk] || 0) + usd;
      if (!(part > 0) || !(usd > 0)) continue;
      touched[wk] = 1; count++;
      main += take * (part / usd);
      total += part;
      if (usd > take + 1e-9) short++;
    }
    var weeks = Object.keys(touched), wMain = 0, wRest = 0;
    weeks.forEach(function (w) { wMain += wTake[w]; wRest += wUsd[w] - wTake[w]; });
    return { main: main, total: total, short: short, blocks: count, weeks: weeks.length,
             share: total ? main / total : 0, weekMain: wMain, weekRest: wRest };
  }

  // Live calls shown on top of a summary: keep those the summary does not count yet. Matched
  // by ingest sequence (seqAt = last sequence the summary includes), never by timestamp:
  // calls reach the logs out of order.
  function pendingExtras(extras, seqAt) {
    return extras.filter(function (e) { return e.seq > (seqAt || 0); });
  }

  // An answer applies only to the range it was asked for.
  function answerApplies(askedKey, currentKey) { return askedKey === currentKey; }

  // A load asked while another runs is queued; its reset must survive the queue.
  function queueReset(pending, reset) { return !!pending || !!reset; }

  // Version the page should remember after a summary answer (a cached answer may be older
  // than one already seen; a range change takes the answer as it is).
  function nextVersion(seen, got, reset) {
    return reset || seen == null ? got : Math.max(seen, got);
  }

  // The server restarted (its live sequence starts again): drop what was numbered before.
  function bootChanged(known, boot) { return known != null && boot != null && known !== boot; }

  // Where the page starts reading live events after a summary: the last sequence the
  // summary counts (a cached summary may be behind the server's current sequence).
  function startSeq(d) { return d.seq_at != null ? d.seq_at : (d.seq || 0); }

  // After a summary answer: never read past what it counts (0 = nothing read yet).
  function rewindSeq(current, d) {
    var s = startSeq(d);
    return current > 0 ? Math.min(current, s) : s;
  }

  // Add a live call once, however many times a rewind replays it.
  function addExtra(extras, ev) {
    for (var i = 0; i < extras.length; i++) if (extras[i].seq === ev.seq) return extras;
    var out = extras.concat([{ seq: ev.seq, tokens: ev.tokens, usd: ev.usd, project: ev.project, session: ev.session, t: ev.t }]);
    return out.length > 500 ? out.slice(-500) : out;
  }

  // Spacing between live calls so a batch plays out evenly before the next poll lands:
  // never faster than minMs, never slower than maxMs.
  function pace(queued, msLeft, minMs, maxMs) {
    if (queued <= 0) return maxMs;
    return Math.max(minMs, Math.min(maxMs, msLeft / queued));
  }

  // Live cost per project from pending calls: {project: {tokens, usd}}.
  // The bubble a live Claude call lands in: its full project name when that bubble is on
  // screen, else what the summary's fold says (a grouped client project shows in its
  // client's bubble), else its client (a project new to the range starts grouped).
  function liveBubble(ev, data) {
    var name = ev.project, fold = data && data.fold;
    if (fold && Object.prototype.hasOwnProperty.call(fold, name)) return fold[name];
    var shown = data && data.projects && data.projects.some(function (p) { return p.name === name; });
    if (!shown && ev.client) return ev.client;
    return name;
  }
  function byProject(extras) {
    var out = {};
    extras.forEach(function (e) {
      var p = out[e.project] || (out[e.project] = { tokens: 0, usd: 0 });
      p.tokens += e.tokens; p.usd += e.usd;
    });
    return out;
  }

  // What a Cursor item counted when it has no cost: API requests if any, else local turns.
  function cursorCount(x) {
    var req = x.requests || 0, turns = x.turns || 0;
    if (req) return count("n.requests", req);
    return count("n.turns", turns);
  }

  // A counted noun in the current language: count("n.sessions", 3) = "3 sessions".
  function count(key, n) {
    return I.t(key, { n: n, nText: num(n) });
  }

  // How fresh a cell is, 1 (tokens in the last 10 minutes) down to 0 (a month idle), on a
  // log scale so every step reads apart: 1 h ~0.79, 6 h ~0.57, 1 day ~0.41, 4 days ~0.24,
  // 2 weeks ~0.09.
  var FRESH_MIN = 600000, FRESH_MAX = 30 * 86400000;
  function freshness(last, now) {
    if (!last) return 0;
    var age = now - last;
    if (age <= FRESH_MIN) return 1;
    return Math.max(0, 1 - Math.log(age / FRESH_MIN) / Math.log(FRESH_MAX / FRESH_MIN));
  }

  // How grey a cell is: 0 up to 10 min after its last call, 1 (fully grey) after a week,
  // log time in between and eased, so a few hours already show and a day is nearly grey.
  var STALE_MIN = 600000, STALE_MAX = 7 * 86400000;
  function staleness(last, now) {
    if (!last) return 1;
    var age = now - last;
    if (age <= STALE_MIN) return 0;
    if (age >= STALE_MAX) return 1;
    return Math.pow(Math.log(age / STALE_MIN) / Math.log(STALE_MAX / STALE_MIN), 0.8);
  }

  // The glow after a hit: a bright flare (~0.75 s) then a slow tail, visible for ~10 s,
  // so you can still tell which cell received tokens after looking away for a moment.
  var AFTERGLOW_MS = 11000;
  function afterglow(age) {
    if (!(age >= 0) || age >= AFTERGLOW_MS) return 0;
    var tail = 0.38 * Math.pow(1 - age / AFTERGLOW_MS, 1.5);
    return Math.min(1, 0.62 * Math.exp(-age / 750) + tail);
  }

  // The project sheet's tasks with the live calls the summary does not count yet: each
  // call joins the task holding its session, or a "session in progress" row of its own.
  // Returns new objects; the summary's tasks are never touched.
  // [[origin, tokens], ...] plus n tokens from `key`, biggest first; never mutates `list`.
  function addOrigin(list, key, n) {
    var out = (list || []).map(function (x) { return [x[0], x[1]]; }), hit = null;
    if (!key || !(n > 0)) return out;
    out.forEach(function (x) { if (x[0] === key) hit = x; });
    if (hit) hit[1] += n; else out.push([key, n]);
    out.sort(function (a, b) { return b[1] - a[1]; });
    return out;
  }
  // The origins worth a label: up to `max`, each at least `min` of the total, in order.
  function mainOrigins(list, min, max) {
    var total = 0;
    (list || []).forEach(function (x) { total += x[1]; });
    if (!total) return [];
    return (list || []).filter(function (x) { return x[1] / total >= min; }).slice(0, max)
      .map(function (x) { return { key: x[0], share: x[1] / total }; });
  }

  function liveTasks(tasks, calls) {
    var out = (tasks || []).map(function (t) {
      var c = {}; for (var k in t) c[k] = t[k]; c.liveAt = 0; return c;
    });
    (calls || []).forEach(function (e) {
      var t = null;
      // Of the rows holding this session (a classified session has one per segment), the
      // most recent one: that is the segment a live call continues.
      // Compared by that session's own last call in each row (slast), not the row's.
      var best = -1;
      for (var i = 0; i < out.length; i++) {
        if ((out[i].sids || []).indexOf(e.session) < 0) continue;
        var at = (out[i].slast && out[i].slast[e.session]) || out[i].last || 0;
        if (!t || at > best) { t = out[i]; best = at; }
      }
      if (!t) {
        t = { key: "live:" + e.session, ticket: null, title: I.t("sheet.live.session"), tokens: 0, usd: 0, sessions: 1,
              last: 0, sids: [e.session], liveAt: 0, fresh: true, origins: [] };
        out.unshift(t);
      }
      t.tokens += e.tokens || 0; t.usd += e.usd || 0;
      t.origins = addOrigin(t.origins, e.origin || (e.account ? "acct:" + e.account : "claude"), e.tokens || 0);
      t.last = Math.max(t.last || 0, e.t || 0); t.liveAt = Math.max(t.liveAt, e.t || 0);
    });
    return out;
  }

  // Sheet order: by cost (default) or most recent first; ties keep the cost order.
  function sortTasks(tasks, mode) {
    var out = tasks.slice();
    out.sort(mode === "recent" ? function (a, b) { return (b.last || 0) - (a.last || 0) || (b.usd || 0) - (a.usd || 0); }
                               : function (a, b) { return (b.usd || 0) - (a.usd || 0); });
    return out;
  }

  // A task's title without its ticket key when the key is shown as a badge anyway
  // ("[CB-1] Fix x" with ticket CB-1 reads "Fix x").
  function taskTitle(t) {
    var title = t.title || "";
    if (t.ticket) title = title.replace(new RegExp("^\\s*\\[?" + t.ticket.replace(/[-]/g, "\\-") + "\\]?[\\s:·-]*", "i"), "");
    // In a client's bubble, the project a task belongs to goes first.
    if (t.sub) title = t.sub + " · " + title;
    return title;
  }

  // The task that last received tokens.
  function latestTask(tasks) {
    var best = null;
    (tasks || []).forEach(function (t) { if (t.last && (!best || t.last > best.last)) best = t; });
    return best;
  }

  // One odometer wheel per frame. pos only grows (a drum turns one way); it chases the
  // target digit (0-10, fractional for the last wheel) forward, plus `owed` whole extra
  // steps (a slot spin), easing with time constant tau: small tau for the right-hand wheels,
  // large for the left. Returns { pos, owed, speed } with speed in steps per frame.
  function wheelStep(pos, owed, target, dt, tau) {
    var at = ((pos % 10) + 10) % 10;
    var d = ((target - at) % 10 + 10) % 10;
    if (d > 9.999) d = 0;
    var left = d + owed;
    if (left < 0.0005) return { pos: pos + left, owed: 0, speed: 0 };
    var move = Math.min(left, Math.max(left * (1 - Math.exp(-dt / tau)), dt / 4000));
    return { pos: pos + move, owed: Math.max(0, owed - move), speed: move };
  }

  // "45 min", "4 h 15 min", "2 d 15 h" until a reset (never under a minute).
  function untilText(ms) {
    var min = Math.max(1, Math.round(ms / 60000));
    if (min < 60) return min + " min";
    var h = Math.floor(min / 60);
    // From 10 hours on the minutes add nothing and would not fit a narrow card.
    if (h < 24) return h + " h" + (h < 10 && min % 60 ? " " + (min % 60) + " min" : "");
    return Math.floor(h / 24) + " d" + (h % 24 ? " " + (h % 24) + " h" : "");
  }

  // Cursor spend that grew between two summaries of the same view: one entry per project
  // whose cost went up (a new summary of Cursor's API), the delta in tokens and dollars.
  function cursorGrowth(prev, projects) {
    var out = [];
    if (!prev) return out;
    (projects || []).forEach(function (p) {
      var o = prev[p.name];
      if (!o) return;
      var du = (p.usd || 0) - o.usd, dt = (p.tokens || 0) - o.tokens;
      if (du > 0.0005) out.push({ name: p.name, usd: du, tokens: Math.max(0, dt) });
    });
    return out;
  }

  // Other agents (L-182): each has a hue family of its own, apart from Cursor's cool range
  // where it can be; a project picks one of five close hues of its agent (h in [0, 1)).
  var AGENT_HUES = { codex: 330, gemini: 46, antigravity: 92, copilot: 292, windsurf: 172, cline: 14,
                     roo: 352, kilo: 62, aider: 122, opencode: 30 };
  function agentHue(id, h) {
    var base = AGENT_HUES[id];
    if (base == null) {
      base = 0;
      for (var i = 0; i < String(id).length; i++) base = (base * 31 + String(id).charCodeAt(i)) % 360;
    }
    if (h == null) return base;
    var off = [-12, -6, 0, 6, 12][Math.min(4, Math.floor(Math.max(0, h) * 5))];
    return (base + off + 360) % 360;
  }

  // What an agent item counts when it has no cost: active days (tools whose files keep no
  // tokens), requests (Copilot) or calls.
  function agentCount(x, unit) {
    var n = (x && x.requests) || 0;
    return count(unit === "days" ? "n.active.days" : unit === "requests" ? "n.requests" : "n.calls", n);
  }

  // The river with the shown agents added: bins summed by start time, kept in order.
  function mergeTimeline(base, extras) {
    var by = {}, out = [];
    function add(x) {
      if (!x || typeof x.t !== "number") return;
      var b = by[x.t];
      if (!b) { b = by[x.t] = { t: x.t, usd: 0, tokens: 0, calls: 0 }; out.push(b); }
      b.usd += x.usd || 0;
      b.tokens += x.tokens || 0;
      b.calls += x.calls != null ? x.calls : (x.requests || 0) + (x.turns || 0);
    }
    (base || []).forEach(add);
    (extras || []).forEach(function (list) { (list || []).forEach(add); });
    return out.sort(function (p, q) { return p.t - q.t; });
  }

  // A range change spins the drums like a slot machine: wheel j (from the right) owes
  // 1 + floor(j / 3) whole turns, paid off over a fixed time (0.6 s plus 0.1 s per place,
  // at most 1.5 s, easing out), so every wheel has landed within 1.5 s. Returns the steps
  // still owed at `ms` after the change (0 once it landed).
  function spinLeft(ms, j) {
    var dur = Math.min(1500, 600 + 100 * j), k = Math.max(0, Math.min(1, ms / dur));
    return 10 * (1 + Math.floor(j / 3)) * Math.pow(1 - k, 3);
  }

  // Frame governor (L-288): how long the page waits before drawing its next frame. With
  // glass panels on screen every drawn frame re-blurs all of them, so frames cost GPU in
  // proportion to how many there are. While something moves fast (a spark, a hit, the
  // counter rolling, a drag, the pointer at work) every display frame is drawn; at rest the
  // gentle motion (wobble, drift, the ECG sweep) runs at CALM_FPS, and on a window that is
  // not focused (a second screen) at BLUR_FPS, never frozen. A hidden tab draws nothing.
  // Returns milliseconds: 0 = the next display frame, Infinity = wait for a wake-up.
  var CALM_FPS = 30, BLUR_FPS = 6;
  function frameGap(o) {
    if (o.hidden) return Infinity;
    if (o.busy) return 0;
    return 1000 / (o.focused ? api.CALM_FPS : api.BLUR_FPS);
  }
  // A long gap between frames is simulated in slices of at most `max` ms, so the physics
  // (tuned per 16.7 ms and capped at 3 frames per step) runs at the same speed at any rate.
  function slices(dt, max) {
    var out = [];
    dt = Math.max(0, Math.min(dt, 1000));  // a tab coming back does not replay its absence
    while (dt > max) { out.push(max); dt -= max; }
    if (dt > 0 || !out.length) out.push(dt);
    return out;
  }

  // ----- Days and stretches (L-302): local calendar days, DST safe (setDate, never +24 h).
  function dayStart(ms) { var d = new Date(ms); d.setHours(0, 0, 0, 0); return d.getTime(); }
  // A day start stays a day start: where clocks jump at midnight (Chile, Paraguay, Cuba)
  // that day starts at 01:00, and setDate would carry the 01:00 to every other day.
  function addDays(ms, n) {
    var mid = isMidnight(ms), d = new Date(ms);
    d.setDate(d.getDate() + n);
    return mid ? dayStart(d.getTime()) : d.getTime();
  }
  function isMidnight(ms) { return dayStart(ms) === ms; }
  // Whole days between two midnights (23 and 25 hour days round to one).
  function dayCount(from, to) { return Math.round((to - from) / 86400000); }
  // The whole days from day a to day b, in either order: {from, to} with `to` exclusive.
  function daySpan(a, b) {
    return { from: dayStart(Math.min(a, b)), to: addDays(dayStart(Math.max(a, b)), 1) };
  }
  // Named stretches of the calendar: yesterday, this week (Monday first), last week, this
  // month, last month. "This" ones end tomorrow at 00:00, so today counts whole.
  function presetDays(name, nowMs) {
    var today = dayStart(nowMs), mon = addDays(today, -((new Date(today).getDay() + 6) % 7));
    var first = new Date(today); first.setDate(1);
    var m1 = first.getTime();
    if (name === "yesterday") return { from: addDays(today, -1), to: today };
    if (name === "week") return { from: mon, to: addDays(today, 1) };
    if (name === "lastweek") return { from: addDays(mon, -7), to: mon };
    if (name === "month") return { from: m1, to: addDays(today, 1) };
    if (name === "lastmonth") { var p = new Date(m1); p.setMonth(p.getMonth() - 1); return { from: p.getTime(), to: m1 }; }
    return null;
  }
  // The same stretch one length back (dir -1) or forward (+1): whole days move by whole
  // days, anything else by its length in ms.
  // Like addDays: a day start stays a day start where a month's 1st starts at 01:00.
  function addMonths(ms, n) {
    var mid = isMidnight(ms), d = new Date(ms);
    d.setMonth(d.getMonth() + n);
    return mid ? dayStart(d.getTime()) : d.getTime();
  }
  // Whole months from the 1st: {from, months} when the stretch starts on a 1st and ends on
  // a later 1st, or on tomorrow inside the same month (this month so far); else null.
  function monthSpan(from, to, nowMs) {
    if (!(isMidnight(from) && isMidnight(to)) || new Date(from).getDate() !== 1) return null;
    var k = 0, m = from;
    while (m < to) { m = addMonths(from, ++k); if (k > 240) return null; }
    if (m === to) return { from: from, months: k };
    // Months so far: the last month is the current one, cut at today. The end is today
    // or tomorrow 00:00 (picked today, or kept past midnight); a stretch from the 1st
    // ending today at 00:00 counts as months so far too, by design (audit of 135).
    var last = new Date(addDays(to, -1)), lastMonth = new Date(addMonths(from, k - 1));
    if (nowMs != null && to >= dayStart(nowMs) && to <= addDays(dayStart(nowMs), 1) &&
        last.getMonth() === lastMonth.getMonth() && last.getFullYear() === lastMonth.getFullYear()) return { from: from, months: k };
    return null;
  }
  // The step the arrows take (audit of 134): the same stretch one length back or forward,
  // never past now and never shorter. A step that would run past now ends now instead
  // (whole days: at tomorrow 00:00) and keeps its length, so forward then back returns
  // to the same days; a month is cut at today (this month so far). Null when forward
  // would not move at least a day (whole days), a minute or half the length (others).
  function stepPast(from, to, dir, nowMs) {
    var next = stepRange(from, to, dir, nowMs);
    var whole = isMidnight(from) && isMidnight(to);
    var limit = whole ? addDays(dayStart(nowMs), 1) : nowMs;
    // Months end with this month so far and keep their count (audit of 135), also when
    // the stretch ends today at 00:00 and its plain step starts in the future (audit of 136).
    var mo = next.to > limit ? monthSpan(from, to, nowMs) : null;
    if (mo) {
      var m1 = new Date(dayStart(nowMs)); m1.setDate(1);
      var t = { from: addMonths(m1.getTime(), 1 - mo.months), to: limit };
      return dir > 0 && t.from === from && t.to === to ? null : t;
    }
    if (next.to > limit) {
      if (next.from >= nowMs) return null;
      next = whole ? { from: addDays(limit, -Math.max(1, dayCount(next.from, next.to))), to: limit }
        : { from: limit - (next.to - next.from), to: limit };
    }
    if (dir > 0 && next.from - from < (whole ? 1 : Math.max(60000, (to - from) / 2))) return null;
    return next;
  }
  function stepRange(from, to, dir, nowMs) {
    // A month (or this month so far) steps by calendar months (audit of 133).
    var mo = monthSpan(from, to, nowMs);
    if (mo) { var f = addMonths(from, dir * mo.months); return { from: f, to: addMonths(f, mo.months) }; }
    if (isMidnight(from) && isMidnight(to)) {
      var n = Math.max(1, dayCount(from, to));
      return { from: addDays(from, dir * n), to: addDays(to, dir * n) };
    }
    var len = to - from;
    return { from: from + dir * len, to: to + dir * len };
  }
  // One step back from a standard range: its length in whole days just before today
  // (today and 24 h give yesterday). All history has no step.
  var PRESET_DAYS = { hoy: 1, "24h": 1, "7d": 7, "30d": 30, "90d": 90 };
  function presetBack(range, nowMs) {
    var n = PRESET_DAYS[range];
    if (!n) return null;
    var t = dayStart(nowMs);
    return { from: addDays(t, -n), to: t };
  }
  // A whole-day stretch as people say it: "Tue 24 Nov", "24 - 27 Nov", "28 Oct - 3 Nov";
  // null when the ends are not midnights (the caller shows times then).
  function dayLabel(from, to, nowMs) {
    if (!(isMidnight(from) && isMidnight(to)) || to <= from) return null;
    var last = addDays(to, -1);
    if (last === from) return date(from, { weekday: true }, nowMs);
    var a = new Date(from), b = new Date(last);
    var tail = date(last, {}, nowMs);
    if (a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth()) return a.getDate() + " – " + tail;
    return date(from, { year: a.getFullYear() !== b.getFullYear() ? undefined : false }, nowMs) + " – " + tail;
  }
  // Day totals for the calendar: [{t, usd, tokens}] lists added up per day start.
  function sumDays(lists) {
    var by = {};
    lists.forEach(function (l) {
      (l || []).forEach(function (x) {
        var o = by[x.t] || (by[x.t] = { t: x.t, usd: 0, tokens: 0 });
        o.usd += x.usd || 0; o.tokens += x.tokens || 0;
      });
    });
    return by;
  }
  // What a stretch of days adds up to in a day map from sumDays.
  function spanTotal(by, from, to) {
    var t = { usd: 0, tokens: 0, days: 0 };
    for (var d = from; d < to; d = addDays(d, 1)) {
      var x = by[d];
      if (x) { t.usd += x.usd; t.tokens += x.tokens; if (x.usd > 0 || x.tokens > 0) t.days++; }
    }
    return t;
  }

  // L-322: a cap from a pointer position on a bar (5..100 in steps of 5), and back.
  var CAP_STEP = 5, CAP_MIN = 5;
  function capSnap(pct) {
    if (!isFinite(pct)) return 100;
    return Math.max(CAP_MIN, Math.min(100, Math.round(pct / CAP_STEP) * CAP_STEP));
  }
  function capFromX(x, left, width) {
    return width > 0 ? capSnap((x - left) / width * 100) : 100;
  }
  // A drag moves the cap by how far the pointer went, never to where it was grabbed.
  function capDrag(start, dx, width) {
    return width > 0 ? capSnap(start + dx / width * 100) : capSnap(start);
  }
  // Arrow keys and Home / End on a cap handle; null for any other key.
  function capKey(key, cap) {
    if (key === "ArrowLeft" || key === "ArrowDown") return capSnap(cap - CAP_STEP);
    if (key === "ArrowRight" || key === "ArrowUp") return capSnap(cap + CAP_STEP);
    if (key === "PageDown") return capSnap(cap - 4 * CAP_STEP);
    if (key === "PageUp") return capSnap(cap + 4 * CAP_STEP);
    if (key === "Home") return CAP_MIN;
    if (key === "End") return 100;
    return null;
  }

  var api = { capSnap: capSnap, capFromX: capFromX, capDrag: capDrag, capKey: capKey, dayStart: dayStart, addDays: addDays, isMidnight: isMidnight, dayCount: dayCount, daySpan: daySpan,
              presetDays: presetDays, stepRange: stepRange, stepPast: stepPast, monthSpan: monthSpan, presetBack: presetBack, dayLabel: dayLabel,
              sumDays: sumDays, spanTotal: spanTotal,
              frameGap: frameGap, slices: slices, CALM_FPS: CALM_FPS, BLUR_FPS: BLUR_FPS, setLang: I.setLang, lang: I.getLang, t: I.t, count: count, groupSep: groupSep, month: month,
              moneyRound: moneyRound, spinLeft: spinLeft, untilText: untilText, cursorGrowth: cursorGrowth, agentHue: agentHue, agentCount: agentCount, mergeTimeline: mergeTimeline, AGENT_HUES: AGENT_HUES, wheelStep: wheelStep, taskTitle: taskTitle, liveTasks: liveTasks, sortTasks: sortTasks, latestTask: latestTask, freshness: freshness, staleness: staleness, addOrigin: addOrigin, mainOrigins: mainOrigins, afterglow: afterglow, AFTERGLOW_MS: AFTERGLOW_MS, cursorCount: cursorCount, pace: pace, byProject: byProject, liveBubble: liveBubble, rewindSeq: rewindSeq, addExtra: addExtra, startSeq: startSeq, bootChanged: bootChanged, num: num, tokens: tokens, money: money, pct: pct, date: date, hour: hour,
              ago: ago, weekKey: weekKey, coverage: coverage, pendingExtras: pendingExtras,
              nextVersion: nextVersion, answerApplies: answerApplies, queueReset: queueReset };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.LatidosFormat = api;
})(this);
