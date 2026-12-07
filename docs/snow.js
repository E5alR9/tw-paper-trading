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
    cv.width = w * dpr; cv.height = h * dpr;
    var g = cv.getContext("2d"); g.setTransform(dpr, 0, 0, dpr, 0, 0); g.clearRect(0, 0, w, h);
    var cw = w < 600 ? 9 : 11, ch = cw * 1.6; g.font = cw * 1.45 + "px 'IBM Plex Mono', ui-monospace, monospace"; g.textBaseline = "top";
    for (var r = 0, rows = Math.ceil(h / ch); r < rows; r++) {
      var t = r / rows, p = 0.03 + 0.95 * Math.pow(t, 1.5);        // 出現機率
      g.fillStyle = t < 0.5 ? "rgba(89,96,104," + (0.30 + t * 0.4) + ")" : "rgba(214,218,223," + (0.14 + (t - 0.5) * 0.45) + ")";
      for (var c = 0, cols = Math.ceil(w / cw); c < cols; c++) {
        var a = hash(c, r), b = hash(c + 9973, r + 7919);
        if (a > p) continue;
        var i = Math.min(9, Math.max(1, Math.round(t * 9 * (0.45 + b * 0.9))));
        g.fillText(RAMP[i], c * cw, r * ch);
      }
    }
  }
  var tm; addEventListener("resize", function () { clearTimeout(tm); tm = setTimeout(draw, 150); });
  setOn(store() !== "off");
})();
