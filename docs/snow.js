// Snow country：用 .:-=+*#%@ 畫一層固定在背景的半色調字元；上方濃密、下方稀疏，像跑馬燈一樣逐格換字。
(function () {
  var RAMP = " .:-=+*#%@", cv = document.getElementById("ascii");
  var root = document.documentElement, btn = document.getElementById("ascii-toggle");
  var still = matchMedia("(prefers-reduced-motion: reduce)");
  function store(v) { try { if (v == null) return localStorage.getItem("ascii"); localStorage.setItem("ascii", v); } catch (e) {} return null; }
  function setOn(on) { root.dataset.ascii = on ? "on" : "off"; if (btn) btn.setAttribute("aria-pressed", on ? "true" : "false"); if (on) { size(); loop(); } }
  if (btn) btn.addEventListener("click", function () { var on = root.dataset.ascii === "off"; store(on ? "on" : "off"); setOn(on); });
  function hash(x, y) { var h = Math.imul(x + 374761393, 668265263) ^ Math.imul(y + 1274126177, 2246822519); h = Math.imul(h ^ (h >>> 13), 1274126177); return ((h ^ (h >>> 16)) >>> 0) / 4294967296; }
  var g, w, h, cw, ch;
  function size() {
    if (!cv) return;
    w = innerWidth; h = innerHeight; var dpr = Math.min(devicePixelRatio || 1, 2);
    cv.width = w * dpr; cv.height = h * dpr;
    g = cv.getContext("2d"); g.setTransform(dpr, 0, 0, dpr, 0, 0);
    cw = w < 600 ? 8 : 10; ch = cw * 1.5; g.font = cw * 1.4 + "px 'IBM Plex Mono', ui-monospace, monospace"; g.textBaseline = "top";
  }
  // 跑馬燈：每個字元固定在格子上不移動，只會換字。每一步整片圖樣往下遞一格，
  // 像 LED 跑馬燈；另有少數格子隨機換字。
  var STEP_MS = 250;
  function draw(step) {
    if (!g || root.dataset.ascii === "off") return;
    g.clearRect(0, 0, w, h);
    for (var r = 0, rows = Math.ceil(h / ch); r < rows; r++) {
      var y = r * ch, t = y / h;                            // 0 上 → 1 下（依格子位置決定濃淡）
      var heavy = 1 - t, p = Math.min(1, 0.15 + 1.6 * heavy);
      g.fillStyle = "rgba(255,255,255," + (0.62 - t * 0.38) + ")";
      var fr = r - step;                                    // 圖樣往下遞，格子本身不動
      for (var c = 0, cols = Math.ceil(w / cw); c < cols; c++) {
        var a = hash(c, fr); if (a > p) continue;
        var b = hash(c + 9973, fr + 7919);
        if (hash(c + step * 31, r - step * 17) < 0.05) b = hash(c, r + step);   // 隨機換字
        var i = Math.min(9, Math.max(1, Math.round(heavy * 9 * (0.55 + b * 0.7))));
        g.fillText(RAMP[i], c * cw, y);
      }
    }
  }
  var raf = 0, lastStep = -1, t0 = performance.now();
  function cur() { return Math.floor((performance.now() - t0) / STEP_MS); }
  function loop() {
    cancelAnimationFrame(raf);
    if (still.matches) { draw(0); return; }
    lastStep = -1;
    raf = requestAnimationFrame(function tick() {
      if (root.dataset.ascii === "off") return;
      var st = cur(); if (st !== lastStep) { lastStep = st; draw(st); }   // 只在換步時重畫，省電
      raf = requestAnimationFrame(tick);
    });
  }
  document.addEventListener("visibilitychange", function () { if (document.hidden) cancelAnimationFrame(raf); else loop(); });
  if (still.addEventListener) still.addEventListener("change", loop);
  var tm; addEventListener("resize", function () { clearTimeout(tm); tm = setTimeout(function () { size(); draw(still.matches ? 0 : cur()); }, 150); });

  // 標題逐字淡入
  var h1 = document.querySelector("h1[data-reveal]");
  if (h1 && !still.matches) {
    var txt = h1.textContent; h1.setAttribute("aria-label", txt); h1.textContent = "";
    Array.from(txt).forEach(function (ch, k) { var s = document.createElement("span"); s.className = "ch"; s.setAttribute("aria-hidden", "true"); s.textContent = ch; s.style.animationDelay = (k * 55) + "ms"; h1.appendChild(s); });
  }
  setOn(store() !== "off");
})();
