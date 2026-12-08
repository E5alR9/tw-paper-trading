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
  // 盤中 15 檔的即時來源：Cloudflare Worker 的 /site/live（見下面 createLiveFeed）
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

  // ---------------------------------------------------------------- Cloudflare 盤中 15 檔（/site/live）
  // 2026-12-07 起盤中 15 檔由 Cloudflare Worker 記帳。/site/live 公開、CORS 只放行 https://e5alr9.github.io，
  // 回傳的就是 data.json 裡 books.live 那個物件（publish_site.py cloud_live_book() 也是原樣放進去，只拿掉
  // generated / generated_ts / runner 三個欄位、加上 _fetched），所以瀏覽器也照樣：驗證格式 → 拿掉那三個欄位 → 換成 books.live。
  var LIVE_URL = "https://tw-paper-live.e5alr9.workers.dev/site/live";
  var LIVE_POLL_MS = 12000;          // 盤中每 12 秒問一次 Cloudflare
  var LIVE_RETRY_MS = 5 * 60e3;      // 非盤中：Cloudflare 連不上時，最多 5 分鐘再試一次
  var LIVE_OPEN = 9 * 60, LIVE_CLOSE = 13 * 60 + 35;   // 平日 09:00～13:35（台北）才算盤中

  function taipeiParts(ms) {
    var t = new Date(ms + 8 * 3600e3);
    return { dow: t.getUTCDay(), min: t.getUTCHours() * 60 + t.getUTCMinutes(), sec: t.getUTCSeconds(),
      date: t.toISOString().slice(0, 10), hm: t.toISOString().slice(11, 16) };
  }
  function inLiveWindow(ms) {
    var p = taipeiParts(ms == null ? Date.now() : ms);
    return p.dow >= 1 && p.dow <= 5 && p.min >= LIVE_OPEN && p.min <= LIVE_CLOSE;
  }
  // 跟 publish_site.py cloud_live_book() 一樣的格式檢查
  function validLive(b) {
    return !!b && typeof b === "object" && !Array.isArray(b) && !!b.session && Array.isArray(b.accounts) && b.accounts.length > 0 &&
      !!b.curves && typeof b.curves === "object" && !Array.isArray(b.curves) && Array.isArray(b.trades) &&
      !!b.positions && typeof b.positions === "object" && !Array.isArray(b.positions);
  }
  // Worker 回傳 → 放進 books.live 的物件（拿掉 generated / generated_ts / runner）
  function toLiveBook(w) {
    if (!validLive(w)) return null;
    var b = {};
    Object.keys(w).forEach(function (k) { if (k !== "generated" && k !== "generated_ts" && k !== "runner") b[k] = w[k]; });
    return b;
  }
  // 把 Cloudflare 的盤中帳本換進 data.json 的複本（不動原本的物件）；沒有就不換，保留 site-data 那份
  function mergeLive(d, book) {
    if (!d || !book) return d;
    var out = Object.assign({}, d);
    out.books = Object.assign({}, d.books || {}, { live: book });
    return out;
  }
  // 資料有沒有變：比內容，不比時間
  function contentSig(b) { try { return b ? JSON.stringify(b) : ""; } catch (e) { return String(Math.random()); } }

  // 盤中帳本的「資料時間」：交易日＋最後報價（台北）。generated_ts 是 Worker 回應當下的時間，收盤後也會一直往前跑，不能拿來看新不新。
  function liveAsOfTs(b) {
    if (!b || !/^\d{4}-\d{2}-\d{2}$/.test(b.session || "")) return null;
    var t = b.last_poll || "13:30:00";
    var ms = Date.parse(b.session + "T" + (/^\d{2}:\d{2}(:\d{2})?$/.test(t) ? t : "13:30:00") + "+08:00");
    return isNaN(ms) ? null : Math.floor(ms / 1000);
  }

  // 共用的 Cloudflare 盤中來源：看板（index.html）和損益頁（pnl.html）各建一個，規則一樣。
  //   盤中（平日 09:00～13:35 台北）：每 12 秒抓一次
  //   其他時間：開頁時抓一次（拿到最後收盤；17:00 官方收盤價修正後也會拿到修正版），之後 site-data 有更新時順便再抓一次；
  //             連不上時最多 5 分鐘再試一次
  //   抓不到：沿用上一次抓到的 Cloudflare 版本；從來沒抓到就用 site-data 裡的 books.live
  function createLiveFeed(opts) {
    opts = opts || {};
    var enabled = !opts.local && opts.live !== false;
    var book = null, sig = "", okAt = 0, triedAt = 0, failed = false, inflight = null, error = null;

    function due(now, o) {
      if (!enabled) return false;
      if (o.force) return true;
      if (!triedAt) return true;                                   // 開頁第一次
      if (inLiveWindow(now)) return now - triedAt >= LIVE_POLL_MS - 500;
      if (o.siteUpdated) return true;                              // 非盤中：site-data 換新了，順便看 Cloudflare
      return failed && now - triedAt >= LIVE_RETRY_MS;
    }
    async function fetchLive() {
      triedAt = Date.now();
      try {
        var r = await withTimeout(function (signal) {
          return fetch(LIVE_URL, { mode: "cors", headers: { Accept: "application/json" }, cache: "no-store", signal: signal });
        }, 6000);
        if (!r.ok) throw new Error("Cloudflare HTTP " + r.status);
        var b = toLiveBook(await r.json());
        if (!b) throw new Error("Cloudflare 盤中資料格式不對");
        var s = contentSig(b), changed = s !== sig;
        book = b; sig = s; okAt = Date.now(); failed = false; error = null;
        return changed;
      } catch (e) { failed = true; error = e; return false; }
    }
    return {
      due: function (o) { return due(Date.now(), o || {}); },
      triedAt: function () { return triedAt; },
      // o: { force, siteUpdated }；回傳這次 Cloudflare 的盤中帳本內容有沒有變
      poll: function (o) {
        o = o || {};
        if (!due(Date.now(), o)) return Promise.resolve(false);
        if (!inflight) inflight = fetchLive().finally(function () { inflight = null; });
        return inflight;
      },
      book: function () { return book; },
      // 放進畫面的盤中帳本從哪來
      info: function () {
        var now = Date.now();
        return { source: book ? "cloudflare" : "site-data", in_window: inLiveWindow(now), failed: failed,
          ok_at: okAt ? Math.floor(okAt / 1000) : null, book: book, error: error,
          as_of: book ? (book.session + " " + (book.last_poll || "")).trim() : null, as_of_ts: liveAsOfTs(book) };
      },
    };
  }

  // ---------------------------------------------------------------- 連網
  function create(opts) {
    opts = opts || {};
    var local = !!opts.local;
    var snap = null, sig = "", raw = null, source = "", error = null;
    var etag = null, apiCache = null, apiBlockedUntil = 0, nextAt = 0, inflight = null;
    var live = createLiveFeed({ local: local, live: opts.live });
    var siteTs = null;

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
    // site：這一輪要不要去 GitHub 拿 site-data（照原本的額度節奏）；盤中每 12 秒只問 Cloudflare，不多打 GitHub
    async function run(o) {
      var got = null, wait = null, src = "", siteUpdated = false;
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
        if (got && (!raw || raw.generated_ts == null || got.generated_ts >= raw.generated_ts)) { raw = got; siteUpdated = siteTs == null || got.generated_ts > siteTs; siteTs = got.generated_ts; }
        else if (got) src = source;   // 舊的不蓋新的
        nextAt = Date.now() + (wait || 20000);
      }
      // 盤中帳本：Cloudflare /site/live 抓得到就用它（盤中每 12 秒），抓不到就用 site-data 裡的
      await live.poll({ force: !!o.force, siteUpdated: siteUpdated });
      if (!raw && live.book()) raw = { books: {} };   // site-data 讀不到，但 Cloudflare 有盤中帳本：至少顯示盤中
      if (raw) {
        var lb = live.book(), li = live.info();
        var siteLiveTs = liveAsOfTs(raw.books && raw.books.live);
        if (lb && li.failed && siteLiveTs && li.as_of_ts && siteLiveTs > li.as_of_ts) lb = null;
        var s = normalize(mergeLive(raw, lb), src || source);
        li.source = lb ? "cloudflare" : "site-data";
        var shown = lb || (raw.books && raw.books.live);   // 原始的 books.live（normalize 之後沒有 session / last_poll）
        li.as_of = shown && shown.session ? (shown.session + " " + (shown.last_poll || "")).trim() : null;
        li.as_of_ts = liveAsOfTs(shown);
        s.live = li;
        sig = signature(s) + "|" + li.source; snap = s; source = s.source;
      }
      return result(false);
    }
    function result(changed) { return { snapshot: snap, changed: changed, source: source, error: error, nextAt: nextAt }; }

    return {
      // 可以每 10～15 秒呼叫一次；還沒到下次連網時間就直接回傳目前的快照（changed 為 false）
      // force：這一輪一定連網（開頁、回到這一頁時用）
      poll: function (force) {
        if (inflight) return inflight;
        var siteDue = !!force || !snap || Date.now() >= nextAt;
        if (!siteDue && !live.due({})) return Promise.resolve(result(false));
        var before = sig;
        inflight = run({ site: siteDue, force: force }).then(function (r) { r.changed = sig !== before; return r; }).finally(function () { inflight = null; });
        return inflight;
      },
      last: function () { return snap; },
    };
  }

  root.PnlSource = { create: create, normalize: normalize, signature: signature, LIVE_URL: LIVE_URL, LIVE_POLL_MS: LIVE_POLL_MS,
    inLiveWindow: inLiveWindow, validLive: validLive, toLiveBook: toLiveBook, mergeLive: mergeLive, liveAsOfTs: liveAsOfTs,
    createLiveFeed: createLiveFeed };
})(window);
