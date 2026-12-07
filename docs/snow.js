// Snow country：用 .:-=+*#%@ 畫一層固定在背景的半色調字元；上方稀疏、下方濃密。
(function () {
  var RAMP = " .:-=+*#%@", cv = document.getElementById("ascii");
  var root = document.documentElement, btn = document.getElementById("ascii-toggle");
  function store(v) { try { if (v == null) return localStorage.getItem("ascii"); localStorage.setItem("ascii", v); } catch (e) {} return null; }
  function setOn(on) { root.dataset.ascii = on ? "on" : "off"; if (btn) btn.setAttribute("aria-pressed", on ? "true" : "false"); if (on) draw(); }
  if (btn) btn.addEventListener("click", function () { var on = root.dataset.ascii === "off"; store(on ? "on" : "off"); setOn(on); });
  function hash(x, y) { var h = Math.imul(x + 374761393, 668265263) ^ Math.imul(y + 1274126177, 2246822519); h = Math.imul(h ^ (h >>> 13), 1274126177); return ((h ^ (h >>> 16)) >>> 0) / 4294967296; }
  function draw() {
    if (!cv || root.dataset.ascii === "off") return;
    var w = innerWidth, h = innerHeight, dpr = Math.min(devicePixelRatio || 1, 2);
    var x0 = w < 760 ? 48 : 72;
    cv.width = w * dpr; cv.height = h * dpr;
    var g = cv.getContext("2d"); g.setTransform(dpr, 0, 0, dpr, 0, 0); g.clearRect(0, 0, w, h);
    var cw = w < 600 ? 8 : 10, ch = cw * 1.5; g.font = cw * 1.4 + "px 'IBM Plex Mono', ui-monospace, monospace"; g.textBaseline = "top";
    for (var r = 0, rows = Math.ceil(h / ch); r < rows; r++) {
      var t = r / rows;                                  // 0 上 → 1 下
      var heavy = 1 - t, p = Math.min(1, 0.15 + 1.6 * heavy);   // 越往下越稀疏
      g.fillStyle = "rgba(255,255,255," + (0.62 - t * 0.38) + ")";
      for (var c = 0, cols = Math.ceil((w - x0) / cw); c < cols; c++) {
        var a = hash(c, r), b = hash(c + 9973, r + 7919);
        if (a > p) continue;
        var i = Math.min(9, Math.max(1, Math.round(heavy * 9 * (0.55 + b * 0.7))));  // 上方 @%#，下方 .:-
        g.fillText(RAMP[i], x0 + c * cw, r * ch);
      }
    }
  }
  var tm; addEventListener("resize", function () { clearTimeout(tm); tm = setTimeout(draw, 150); });
  setOn(store() !== "off");
})();
