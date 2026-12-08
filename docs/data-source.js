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

  // ---------------------------------------------------------------- 連網
  function create(opts) {
    opts = opts || {};
    var local = !!opts.local;
    var snap = null, sig = "", raw = null, source = "", error = null;
    var etag = null, apiCache = null, apiBlockedUntil = 0, workerBlockedUntil = 0, nextAt = 0, inflight = null;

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
    // 2026-12-09：盤中 15 檔（tw-paper-live）和盤中多盯（tw-paper-wide）都從 Cloudflare 拿；兩邊都讀不到才算失敗
    async function viaWorker(base) {
      var urls = { live: WORKER_SITES.live, wide: WORKER_SITES.wide }, books = {}, ts = 0;
      await Promise.all(Object.keys(urls).map(async function (k) {
        try {
          var r = await json(urls[k], { mode: "cors", headers: { Accept: "application/json" }, cache: "no-store" }, 4000);
          if (!r.ok) return;
          var b = await r.json();
          if (b && Array.isArray(b.accounts) && b.accounts.length) { books[k] = b; ts = Math.max(ts, num(b.generated_ts) || 0); }
        } catch (e) { /* 這一本讀不到就用 data.json 的 */ }
      }));
      if (!Object.keys(books).length) { workerBlockedUntil = Date.now() + 15 * 60e3; return null; }   // 都沒有就算了，15 分鐘後再試
      return overlay(base, { generated_ts: Math.max(ts, base.generated_ts), books: books });
    }

    async function run() {
      var got = null, wait = 20000, src = "";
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
      if (got && (!raw || got.generated_ts >= raw.generated_ts)) raw = got; else if (got) src = source;   // 舊的不蓋新的
      if (raw) {
        var s = normalize(raw, src || source);
        if (!local && Date.now() >= workerBlockedUntil) {
          var o = await viaWorker(raw);
          if (o) { s = normalize(o, "worker"); }
        }
        var g = signature(s);
        sig = g; snap = s; source = s.source;
      }
      nextAt = Date.now() + wait;
      return result(false);
    }
    function result(changed) { return { snapshot: snap, changed: changed, source: source, error: error, nextAt: nextAt }; }

    return {
      // 可以每 10～15 秒呼叫一次；還沒到下次連網時間就直接回傳目前的快照（changed 為 false）
      poll: function (force) {
        if (!force && snap && Date.now() < nextAt) return Promise.resolve(result(false));
        if (!inflight) {
          var before = sig;
          inflight = run().then(function (r) { r.changed = sig !== before; return r; }).finally(function () { inflight = null; });
        }
        return inflight;
      },
      last: function () { return snap; },
    };
  }

  root.PnlSource = { create: create, normalize: normalize, signature: signature };
})(window);
