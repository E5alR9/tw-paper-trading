// 損益頁的資料來源：抓資料（含限流處理）＋整理成每個帳戶一份固定格式的快照。
// UI 只看 snapshot，之後要換成更快的來源（例如 Cloudflare Worker）只要改這支。
//
//   const src = PnlSource.create({ local: false });
//   const r = await src.poll();       // 可以很常呼叫（每 10～15 秒），真正連網的頻率由這裡自己控制
//   r.snapshot  // { generated, generated_ts, source, books: { key: { title, currency, capital, as_of, accounts: [...] } } }
//
// 每個帳戶：name, label, bench, principal, equity, return, pnl, today_pct, today_pnl,
//           realized, unrealized, cash, position_value, n_positions, as_of
// 算不出來、或數字對不上的欄位一律是 null（畫面顯示「—」），不會編數字。
(function (root) {
  "use strict";
  var API = "https://api.github.com/repos/E5alR9/tw-paper-trading/contents/data.json?ref=site-data";
  var RAW = "https://raw.githubusercontent.com/E5alR9/tw-paper-trading/site-data/data.json";
  // 之後才會有的更快來源：可有可無，連不上（沒部署、被 CORS 擋、逾時）就安靜地繼續用 site-data
  var WORKER = "https://tw-paper-live.e5alr9.workers.dev/status";   // （舊的，留著當說明）
  var WORKER_SITES = { live: "https://tw-paper-live.e5alr9.workers.dev/site/live", wide: "https://tw-paper-wide.e5alr9.workers.dev/site/wide" };
  var BENCH = { daily: "BuyHold_0050", rank: "BuyHold_0050", news: "BuyHold_0050", live: "Hold", wide: "Hold", crypto: "Hold",
    us: "BuyHold_SPY", usnews: "BuyHold_SPY", macro: "Hold_0050" };

  function num(x) { return typeof x === "number" && isFinite(x) ? x : null; }
  function sum(list, k) { return list.reduce(function (a, p) { return a + (Number(p[k]) || 0); }, 0); }
  function tpeTime(ms) { return new Date(ms + 8 * 3600e3).toISOString().slice(5, 16).replace("T", " "); }
  function withTimeout(p, ms) {   // fetch 加逾時
    var ac = new AbortController(), t = setTimeout(function () { ac.abort(); }, ms);
    return p(ac.signal).finally(function () { clearTimeout(t); });
  }

  // ---------------------------------------------------------------- 整理
  function account(key, b, a, cur) {
    var name = a.name, list = b.positions && b.positions[name], hasList = Array.isArray(list);
    var equity = num(a.equity != null ? a.equity : a.value);
    var principal = num(a.capital != null ? a.capital : b.capital);
    var pnl = equity != null && principal != null ? equity - principal : null;
    var ret = num(a.return);
    if (ret == null && pnl != null && principal) ret = pnl / principal;
    var today = num(a.today);
    var todayPnl = today != null && equity != null && today > -1 ? equity * today / (1 + today) : null;
    var n = typeof a.positions === "number" ? a.positions : typeof a.holdings === "number" ? a.holdings : hasList ? list.length : null;

    var unreal = null, posVal = null;
    if (n === 0) { unreal = 0; posVal = 0; }
    else if (hasList && list.length > 0 && (n == null || n === list.length)) { unreal = sum(list, "pnl"); posVal = sum(list, "value"); }
    var realized = pnl != null && unreal != null ? pnl - unreal : null;
    // 現金 ≈ 現值 − 持倉市值；有空單、期貨（混合幣別）或差太多（報價時間不同步）就不顯示
    var cash = null;
    if (equity != null && posVal != null && cur !== "MIXED" && !(hasList && list.some(function (p) { return p.side === "short"; }))) {
      var c = equity - posVal;
      if (c >= -0.0005 * equity) cash = Math.max(0, c); else posVal = null;   // 差太多＝報價時間不同步，兩個都不顯示
    }
    if (cur === "MIXED") posVal = null;
    return { name: name, label: a.label || name, bench: name === BENCH[key],
      principal: principal, equity: equity, "return": ret, pnl: pnl,
      today_pct: today, today_pnl: todayPnl, realized: realized, unrealized: unreal,
      cash: cash, position_value: posVal, n_positions: n };
  }

  function book(key, b, generated) {
    var cur = b.currency || (key === "crypto" ? "USDT" : "TWD");
    var asOf = b.session ? b.session + " " + (b.last_poll || "") : b.last_ts ? tpeTime(b.last_ts) : b.last ? "記到 " + b.last : generated;
    var accounts = (b.accounts || []).map(function (a) { return account(key, b, a, cur); });
    accounts.forEach(function (a) { a.as_of = asOf.trim(); });
    return { key: key, title: b.title || key, currency: cur, capital: num(b.capital), as_of: asOf.trim(), bench: BENCH[key] || null, accounts: accounts };
  }

  function normalize(d, source) {
    var books = {};
    Object.keys(d.books || {}).forEach(function (k) { books[k] = book(k, d.books[k], d.generated); });
    return { generated: d.generated, generated_ts: d.generated_ts, runner: d.runner || null, source: source, books: books };
  }

  // 資料有沒有變：generated_ts ＋ 每個帳戶的數字與成交數（帳戶資料變了就重畫）
  function signature(s) {
    var parts = [s.generated_ts];
    Object.keys(s.books).forEach(function (k) {
      s.books[k].accounts.forEach(function (a) { parts.push(k, a.name, a.equity, a["return"], a.today_pct, a.n_positions, a.unrealized); });
    });
    return parts.join("|");
  }

  // 選用的 worker：預期回傳跟 data.json 同形（books.<key>.accounts[]，欄位 value/return/positions/trades），
  // 或只有 {generated_ts, accounts:[…]}（視為盤中）。只在比 site-data 新時才蓋上去。
  function overlay(base, w) {
    if (!w || typeof w !== "object") return null;
    var ts = num(w.generated_ts) || num(w.ts);
    if (ts == null || ts < base.generated_ts) return null;
    var wb = w.books || (Array.isArray(w.accounts) ? { live: { accounts: w.accounts } } : null);
    if (!wb) return null;
    var out = JSON.parse(JSON.stringify(base)), hit = false;
    Object.keys(wb).forEach(function (k) {
      var ob = out.books[k]; if (!ob || !wb[k] || !Array.isArray(wb[k].accounts)) return;
      wb[k].accounts.forEach(function (wa) {
        var a = (ob.accounts || []).find(function (x) { return x.name === wa.name; }); if (!a) return;
        var eq = num(wa.equity != null ? wa.equity : wa.value);
        if (eq != null) { a.value = eq; a.equity = eq; }
        ["return", "today", "positions", "trades"].forEach(function (f) { if (wa[f] != null) a[f] = wa[f]; });
        hit = true;
      });
    });
    if (!hit) return null;
    out.generated_ts = ts; if (w.generated) out.generated = w.generated;
    return out;
  }

  // ---------------------------------------------------------------- 盤中兩本：Cloudflare 整本換上（PR #7 的做法，補到 main 的兩本版本）
  // Cloudflare /site/live、/site/wide 回傳的就是 data.json 裡 books.live / books.wide 那個物件，只多 generated / generated_ts / runner。
  // 舊的 overlay() 只抄帳戶的幾個欄位，而且把 Worker 回應當下的 generated_ts 當成資料時間（收盤後也一直往前跑），所以不再用。
  var LIVE_POLL_MS = 12000;          // 盤中每 12 秒問一次 Cloudflare（只問 Cloudflare，不多打 GitHub）
  var LIVE_RETRY_MS = 5 * 60e3;      // 非盤中 Cloudflare 連不上時，最多 5 分鐘再試一次
  var LIVE_OPEN = 9 * 60, LIVE_CLOSE = 13 * 60 + 35;   // 平日 09:00～13:35（台北）才算盤中
  var CLOUD_KEYS = ["live", "wide"];

  function inLiveWindow(ms) {
    var t = new Date((ms == null ? Date.now() : ms) + 8 * 3600e3);
    var dow = t.getUTCDay(), min = t.getUTCHours() * 60 + t.getUTCMinutes();
    return dow >= 1 && dow <= 5 && min >= LIVE_OPEN && min <= LIVE_CLOSE;
  }
  function validLive(b) {
    return !!b && typeof b === "object" && !Array.isArray(b) && !!b.session && Array.isArray(b.accounts) && b.accounts.length > 0 &&
      !!b.curves && typeof b.curves === "object" && !Array.isArray(b.curves) && Array.isArray(b.trades) &&
      !!b.positions && typeof b.positions === "object" && !Array.isArray(b.positions);
  }
  function toLiveBook(w) {
    if (!validLive(w)) return null;
    var b = {};
    Object.keys(w).forEach(function (k) { if (k !== "generated" && k !== "generated_ts" && k !== "runner") b[k] = w[k]; });
    return b;
  }
  function liveAsOfTs(b) {
    if (!b || !/^\d{4}-\d{2}-\d{2}$/.test(b.session || "")) return null;
    var t = b.last_poll || "13:30:00";
    var ms = Date.parse(b.session + "T" + (/^\d{2}:\d{2}(:\d{2})?$/.test(t) ? t : "13:30:00") + "+08:00");
    return isNaN(ms) ? null : Math.floor(ms / 1000);
  }

  // ---------------------------------------------------------------- 連網
  function create(opts) {
    opts = opts || {};
    var local = !!opts.local;
    var snap = null, sig = "", raw = null, source = "", error = null;
    var etag = null, apiCache = null, apiBlockedUntil = 0, nextAt = 0, inflight = null;
    // 每一本 Cloudflare 盤中帳本的狀態：book＝上一次抓到的（已拿掉 generated 等欄位）、failed＝最近一次有沒有失敗、triedAt
    var cloud = { live: { book: null, failed: false, triedAt: 0, okAt: 0 }, wide: { book: null, failed: false, triedAt: 0, okAt: 0 } };

    function json(url, init, ms) {
      return withTimeout(function (signal) { init.signal = signal; return fetch(url, init); }, ms || 8000);
    }
    function rate(r) {   // 根據剩餘額度決定多久問一次；額度快沒了就先改讀 raw
      var rem = parseInt(r.headers.get("x-ratelimit-remaining"), 10), rst = parseInt(r.headers.get("x-ratelimit-reset"), 10) * 1000;
      if (isNaN(rem) || isNaN(rst)) return 20000;
      if (rem <= 3) { apiBlockedUntil = Math.min(rst, Date.now() + 30 * 60e3); return 60000; }
      return Math.min(120000, Math.max(15000, Math.ceil((rst - Date.now()) / (rem - 3))));
    }
    async function viaApi() {
      var h = { Accept: "application/vnd.github.raw+json" };
      if (etag && apiCache) h["If-None-Match"] = etag;
      var r = await json(API, { headers: h, cache: "no-store" });
      if (r.status === 403 || r.status === 429) {
        var rst = parseInt(r.headers.get("x-ratelimit-reset"), 10) * 1000;
        apiBlockedUntil = Date.now() + (rst > Date.now() ? Math.min(rst - Date.now(), 30 * 60e3) : 30 * 60e3);   // 沒有 reset 時間就等 30 分鐘（跟看板一樣）
        throw new Error("API 限流");
      }
      var wait = rate(r);
      if (r.status === 304 && apiCache) return { data: apiCache, wait: wait };
      if (!r.ok) throw new Error("API HTTP " + r.status);
      etag = r.headers.get("ETag");
      apiCache = await r.json();
      return { data: apiCache, wait: wait };
    }
    async function viaRaw() {
      var r = await json(RAW + "?t=" + Math.floor(Date.now() / 300000), {});
      if (!r.ok) throw new Error("raw HTTP " + r.status);
      return { data: await r.json(), wait: 60000 };
    }
    // 2026-12-09：盤中 15 檔（tw-paper-live）和盤中多盯（tw-paper-wide）都從 Cloudflare 拿；每一本各自成功或失敗
    function cloudDue(now) {
      if (local) return false;
      var any = false;
      CLOUD_KEYS.forEach(function (k) {
        var c = cloud[k];
        if (!c.triedAt) any = true;                                                   // 開頁第一次
        else if (inLiveWindow(now) && now - c.triedAt >= LIVE_POLL_MS - 500) any = true;   // 盤中每 12 秒
        else if (!inLiveWindow(now) && c.failed && now - c.triedAt >= LIVE_RETRY_MS) any = true;
      });
      return any;
    }
    async function fetchCloud(siteUpdated) {
      if (local) return;
      var now = Date.now();
      await Promise.all(CLOUD_KEYS.map(async function (k) {
        var c = cloud[k];
        var due = !c.triedAt || (inLiveWindow(now) && now - c.triedAt >= LIVE_POLL_MS - 500) ||
          (!inLiveWindow(now) && (siteUpdated || (c.failed && now - c.triedAt >= LIVE_RETRY_MS)));
        if (!due) return;
        c.triedAt = Date.now();
        try {
          var r = await json(WORKER_SITES[k], { mode: "cors", headers: { Accept: "application/json" }, cache: "no-store" }, 6000);
          if (!r.ok) throw new Error("Cloudflare HTTP " + r.status);
          var b = toLiveBook(await r.json());
          if (!b) throw new Error("Cloudflare 盤中資料格式不對");
          c.book = b; c.failed = false; c.okAt = Date.now();
        } catch (e) { c.failed = true; }   // 這一本讀不到：沿用上一次抓到的，沒有就用 site-data 的
      }));
    }
    // 要顯示的那一本：Cloudflare 抓到的；但若 Cloudflare 最近失敗、而且 site-data 那本比較新（交易日＋最後報價），就用 site-data 的
    function pickCloud(k, base) {
      var c = cloud[k], b = c.book, siteB = base && base.books && base.books[k];
      var siteTs = liveAsOfTs(siteB), cloudTs = liveAsOfTs(b);
      if (b && c.failed && siteTs && cloudTs && siteTs > cloudTs) b = null;
      var shown = b || siteB;
      return { book: b, info: { source: b ? "cloudflare" : "site-data", in_window: inLiveWindow(), failed: c.failed,
        ok_at: c.okAt ? Math.floor(c.okAt / 1000) : null,
        as_of: shown && shown.session ? (shown.session + " " + (shown.last_poll || "")).trim() : null, as_of_ts: liveAsOfTs(shown) } };
    }

    // site：這一輪要不要去 GitHub 拿 site-data（照原本的額度節奏）；盤中每 12 秒那一輪只問 Cloudflare
    async function run(o) {
      o = o || { site: true };
      var got = null, wait = 20000, src = "", siteUpdated = false;
      if (o.site) {
      error = null;
      try {
        if (local) { got = await (await fetch("data.local.json", { cache: "no-store" })).json(); src = "local"; wait = 5000; }
        else {
          if (Date.now() >= apiBlockedUntil) {
            try { var a = await viaApi(); got = a.data; wait = a.wait; src = "GitHub API"; } catch (e) { error = e; }
          }
          if (!got) { var w = await viaRaw(); got = w.data; wait = w.wait; src = "raw（約晚 5 分鐘）"; error = null; }
        }
      } catch (e) { error = e; wait = 30000; }
      if (got && (!raw || got.generated_ts >= raw.generated_ts)) { siteUpdated = !raw || got.generated_ts > raw.generated_ts; raw = got; }
      else if (got) src = source;   // 舊的不蓋新的
      nextAt = Date.now() + wait;
      }
      await fetchCloud(siteUpdated || !!o.force);
      if (!raw && (cloud.live.book || cloud.wide.book)) raw = { books: {} };   // site-data 讀不到，但 Cloudflare 有盤中帳本：至少顯示盤中
      if (raw) {
        var merged = raw, infos = {};
        CLOUD_KEYS.forEach(function (k) {
          var p = pickCloud(k, raw);
          infos[k] = p.info;
          if (p.book) { var add = {}; add[k] = p.book; merged = Object.assign({}, merged, { books: Object.assign({}, merged.books || {}, add) }); }
        });
        var s = normalize(merged, src || source);
        s.live = infos.live; s.wide = infos.wide;
        var g = signature(s) + "|" + infos.live.source + "|" + infos.wide.source;
        sig = g; snap = s; source = s.source;
      }
      return result(false);
    }
    function result(changed) { return { snapshot: snap, changed: changed, source: source, error: error, nextAt: nextAt }; }

    return {
      // 可以每 10～15 秒呼叫一次；還沒到下次連網時間就直接回傳目前的快照（changed 為 false）
      poll: function (force) {
        if (inflight) return inflight;
        var siteDue = !!force || !snap || Date.now() >= nextAt;
        if (!siteDue && (local || !cloudDue(Date.now()))) return Promise.resolve(result(false));
        {
          var before = sig;
          inflight = run({ site: siteDue, force: force }).then(function (r) { r.changed = sig !== before; return r; }).finally(function () { inflight = null; });
        }
        return inflight;
      },
      last: function () { return snap; },
    };
  }

  root.PnlSource = { create: create, normalize: normalize, signature: signature, LIVE_POLL_MS: LIVE_POLL_MS, inLiveWindow: inLiveWindow,
    validLive: validLive, toLiveBook: toLiveBook, liveAsOfTs: liveAsOfTs };
})(window);
