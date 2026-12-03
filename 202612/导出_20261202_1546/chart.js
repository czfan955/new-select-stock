// -*- coding: utf-8 -*-
// 分时 / 日 K 绘图库（Canvas 2D，无依赖）。页面与导出的 HTML 报告共用。
// 颜色、字体从页面的 CSS 变量读取：--up --down --flat --ink --ink-3 --line --line-2 --panel --amber --blue --accent --hl --mono
(function (root) {
  'use strict';
const css = name => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

function setupCanvas(cv) {
  const dpr = Math.min(2, window.devicePixelRatio || 1);
  const W = cv.clientWidth || 446, H = cv.clientHeight || 236;
  if (cv.width !== Math.round(W * dpr) || cv.height !== Math.round(H * dpr)) { cv.width = Math.round(W * dpr); cv.height = Math.round(H * dpr); }
  const ctx = cv.getContext('2d');
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  return { ctx, W, H };
}
const font = (px, bold) => `${bold ? '700 ' : ''}${px}px ${getComputedStyle(document.documentElement).getPropertyValue('--mono') || 'Consolas'}`;

const pctOf = (p, prec) => (p - prec) / prec * 100;   // 相对昨收的涨幅（%），分时纵轴用
// 把半幅取成整齐的刻度步长（0.1 / 0.15 / 0.2 … 1 / 1.5 / 2 / 2.5 / 3 … ），纵轴上下各画两格
const niceStep = x => { const m = Math.pow(10, Math.floor(Math.log10(x))); for (const c of [1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10, 15]) if (c * m >= x - 1e-9) return c * m; return 20 * m; };
const fmtAxisPct = v => { const a = Math.abs(v); if (a < 0.005) return '0%'; return (v > 0 ? '+' : '-') + a.toFixed(2).replace(/\.?0+$/, '') + '%'; };
// 分时横轴按交易时刻定位：09:30–11:30、13:00–15:00 各 120 分钟，午休折叠到中线，全日固定 240 分钟跨度。
// 横坐标与“当天已有多少个点”无关：盘中查看最新交易日时分时线只走到当前时刻、右侧留白，不会把已有点拉伸到 15:00。
const SESS_OPEN = 9 * 60 + 30, SESS_NOON = 11 * 60 + 30, SESS_PM = 13 * 60, SESS_MINUTES = 240;
const timeFrac = hhmm => {
  const s = ('0000' + hhmm).slice(-4), t = +s.slice(0, 2) * 60 + (+s.slice(2) || 0);
  if (t <= SESS_NOON) return Math.max(0, (t - SESS_OPEN) / SESS_MINUTES);                       // 上午 0 → 0.5
  if (t < SESS_PM) return 0.5;                                                                 // 午休贴中线
  return Math.min(1, (SESS_NOON - SESS_OPEN + t - SESS_PM) / SESS_MINUTES);                    // 下午 0.5 → 1
};

function drawChart(cv, data) {
  const { ctx, W, H } = setupCanvas(cv);
  const m = data.minute, pts = m.points, n = pts.length; const prec = data.prec > 0 ? data.prec : (pts[0] ? pts[0][1] : 1);
  const flow = data.flow && data.flow.length ? data.flow : null;
  const padL = 44, padR = flow ? 54 : 10, padT = 4, padB = 16, gap = 20;
  const volH = Math.round((H - padT - padB - gap) * 0.26);
  const priceH = H - padT - padB - gap - volH;
  const PR = { x: padL, y: padT, w: W - padL - padR, h: priceH };
  const VR = { x: padL, y: padT + priceH + gap, w: PR.w, h: volH };
  // 纵轴为涨幅百分比：以昨收为 0% 上下对称，步长取整齐值（如 +2% / +1% / 0% / -1% / -2%），上下各留 5% 余量
  let absMax = 0;
  pts.forEach(p => { absMax = Math.max(absMax, Math.abs(pctOf(p[1], prec))); if (p[4] != null) absMax = Math.max(absMax, Math.abs(pctOf(p[4], prec))); });
  // 最大偏离离整齐值很近时（如涨停 10.01% → 10%）就吸附到整齐值，涨停/跌停股得到 ±5% / ±10% 的刻度
  const m10 = Math.pow(10, Math.floor(Math.log10(Math.max(absMax, 0.01))));
  for (const c of [1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10]) {
    const v = c * m10;
    if (v >= absMax * 0.98) { if (v <= absMax * 1.03) absMax = v; break; }
  }
  const stepPct = niceStep(Math.max(absMax, 0.2) / 2);
  const hi = prec * (1 + stepPct * 2 * 1.05 / 100), lo = prec * (1 - stepPct * 2 * 1.05 / 100);
  const X = i => PR.x + PR.w * timeFrac(pts[i][0]);
  const Y = p => PR.y + PR.h * (hi - p) / (hi - lo);
  const up = css('--up'), down = css('--down'), ink3 = css('--ink-3'), line = css('--line');
  ctx.clearRect(0, 0, W, H);
  // 网格与涨幅百分比刻度（中间一格即 0% = 昨收）
  ctx.font = font(10.5); ctx.textBaseline = 'middle'; ctx.fillStyle = ink3; ctx.lineWidth = 1;
  for (let k = 0; k <= 4; k++) {
    const v = (k - 2) * stepPct, y = Y(prec * (1 + v / 100));
    ctx.strokeStyle = line; ctx.beginPath(); ctx.moveTo(PR.x, y + .5); ctx.lineTo(PR.x + PR.w, y + .5); ctx.stroke();
    ctx.textAlign = 'right'; ctx.fillText(fmtAxisPct(v), PR.x - 6, y);
  }
  // 成交量
  let vmax = 1; const vols = [];
  for (let i = 0; i < n; i++) { const v = i ? pts[i][2] - pts[i - 1][2] : pts[i][2]; vols.push(Math.max(0, v)); if (v > vmax) vmax = v; }
  const bw = Math.max(1, PR.w / SESS_MINUTES - 1);   // 每分钟一格，柱宽不随当日点数变化
  for (let i = 0; i < n; i++) {
    const c = i === 0 ? (pts[0][1] >= prec ? up : down) : (pts[i][1] >= pts[i - 1][1] ? up : down);
    ctx.fillStyle = c; ctx.globalAlpha = .55; const h = vols[i] / vmax * VR.h; ctx.fillRect(X(i) - bw / 2, VR.y + VR.h - h, bw, h);
  }
  ctx.globalAlpha = 1;
  ctx.strokeStyle = line; ctx.beginPath(); ctx.moveTo(VR.x, VR.y + VR.h + .5); ctx.lineTo(VR.x + VR.w, VR.y + VR.h + .5); ctx.stroke();
  // 主力净流入（累计，右轴）
  if (flow) {
    const fl = flow.map(f => f[1]); let fmax = Math.max(1, ...fl.map(Math.abs)); const fy = v => PR.y + PR.h * (fmax - v) / (2 * fmax);
    const fx = hhmm => PR.x + PR.w * timeFrac(hhmm);   // 同样按时刻定位（资金流时间可能略超前于分时缓存）
    ctx.setLineDash([]); ctx.strokeStyle = ink3; ctx.globalAlpha = .35; ctx.beginPath(); ctx.moveTo(PR.x, fy(0) + .5); ctx.lineTo(PR.x + PR.w, fy(0) + .5); ctx.stroke(); ctx.globalAlpha = 1;
    ctx.strokeStyle = css('--blue'); ctx.lineWidth = 1.2; ctx.beginPath();
    flow.forEach((f, i) => { const x = fx(f[0]), y = fy(f[1]); i ? ctx.lineTo(x, y) : ctx.moveTo(x, y); });
    ctx.stroke(); ctx.lineWidth = 1;
    ctx.fillStyle = css('--blue'); ctx.textAlign = 'left';
    ctx.fillText((fmax / 1e8).toFixed(1) + '亿', PR.x + PR.w + 5, fy(fmax)); ctx.fillText((-fmax / 1e8).toFixed(1) + '亿', PR.x + PR.w + 5, fy(-fmax)); ctx.fillText('0', PR.x + PR.w + 5, fy(0));
  }
  // 均价线
  ctx.strokeStyle = css('--amber'); ctx.lineWidth = 1; ctx.beginPath(); let started = false;
  pts.forEach((p, i) => { if (p[4] == null) return; const x = X(i), y = Y(p[4]); started ? ctx.lineTo(x, y) : ctx.moveTo(x, y); started = true; });
  ctx.stroke();
  // 价格线
  const lastUp = pts[n - 1][1] >= prec;
  ctx.strokeStyle = lastUp ? up : down; ctx.lineWidth = 1.4; ctx.beginPath();
  pts.forEach((p, i) => { const x = X(i), y = Y(p[1]); i ? ctx.lineTo(x, y) : ctx.moveTo(x, y); });
  ctx.stroke(); ctx.lineWidth = 1;
  // 0%（昨收）虚线
  ctx.setLineDash([2, 3]); ctx.strokeStyle = ink3; ctx.globalAlpha = .7; ctx.beginPath(); ctx.moveTo(PR.x, Y(prec) + .5); ctx.lineTo(PR.x + PR.w, Y(prec) + .5); ctx.stroke(); ctx.setLineDash([]); ctx.globalAlpha = 1;
  // 时间刻度
  ctx.fillStyle = ink3; ctx.textAlign = 'center'; ctx.textBaseline = 'alphabetic';
  ctx.fillText('09:30', PR.x + 12, H - 3); ctx.fillText('11:30/13:00', PR.x + PR.w / 2, H - 3); ctx.fillText('15:00', PR.x + PR.w - 14, H - 3);
  cv._chart = { type: 'min', data, pts, X, Y, PR, VR, hi, lo, prec, stepPct, vols, n };
}

function drawDaily(cv, data) {
  const { ctx, W, H } = setupCanvas(cv);
  const bars = data.daily || [], n = bars.length, sel = data.date, sel2 = data.date2;
  if (!n) { ctx.clearRect(0, 0, W, H); ctx.fillStyle = css('--ink-3'); ctx.font = font(11); ctx.textAlign = 'center'; ctx.textBaseline = 'middle'; ctx.fillText('无日 K 数据', W / 2, H / 2); return; }
  const step0 = (W - 44 - 10) / n, bw = Math.max(3, Math.min(11, step0 * .62));
  const padL = 44, padR = 10 + bw / 2, padT = 6, padB = 18;
  const R = { x: padL + bw / 2, y: padT, w: W - padL - padR - bw / 2, h: H - padT - padB };   // 两端各留半个蜡烛宽，最后一根不被裁切
  let hi = -Infinity, lo = Infinity; bars.forEach(b => { if (b.high > hi) hi = b.high; if (b.low < lo) lo = b.low; });
  const span = hi - lo || 1; hi += span * .06; lo -= span * .06;
  const X = i => R.x + R.w * (n > 1 ? i / (n - 1) : .5), Y = p => R.y + R.h * (hi - p) / (hi - lo);
  const up = css('--up'), down = css('--down'), ink3 = css('--ink-3'), line = css('--line');
  ctx.clearRect(0, 0, W, H);
  ctx.font = font(10); ctx.fillStyle = ink3; ctx.lineWidth = 1;
  for (let k = 0; k <= 4; k++) {
    const p = lo + (hi - lo) * k / 4, y = Y(p);
    ctx.strokeStyle = line; ctx.beginPath(); ctx.moveTo(padL, y + .5); ctx.lineTo(padL + (W - padL - 10), y + .5); ctx.stroke();
    ctx.textAlign = 'right'; ctx.textBaseline = 'middle'; ctx.fillText(p.toFixed(2), padL - 6, y);
  }
  const step = (W - padL - padR) / n;
  if (sel2) { ctx.fillStyle = css('--accent'); ctx.globalAlpha = .14; const i2 = bars.findIndex(b => b.date === sel2); if (i2 >= 0) ctx.fillRect(X(i2) - step / 2, R.y, step, R.h); ctx.globalAlpha = 1; }
  bars.forEach((b, i) => {
    const c = b.close >= b.open ? up : down, x = X(i);
    if (b.date === sel) { ctx.fillStyle = css('--hl'); ctx.fillRect(x - step / 2, R.y, step, R.h); }
    ctx.strokeStyle = c; ctx.fillStyle = c; ctx.beginPath(); ctx.moveTo(x + .5, Y(b.high)); ctx.lineTo(x + .5, Y(b.low)); ctx.stroke();
    const yo = Y(b.open), yc = Y(b.close), top = Math.min(yo, yc), h = Math.max(1, Math.abs(yc - yo));
    ctx.fillRect(x - bw / 2, top, bw, h);
  });
  ctx.fillStyle = ink3; ctx.textBaseline = 'alphabetic'; ctx.textAlign = 'center';
  ctx.fillText(bars[0].date.slice(5), padL + 14, H - 3); ctx.fillText(bars[Math.floor(n / 2)].date.slice(5), W / 2, H - 3); ctx.fillText(bars[n - 1].date.slice(5), W - 10 - 14, H - 3);
  cv._chart = null;
}

function drawCrosshair(cv, e) {
  const ch = cv._chart; if (!ch) return;
  const r = cv.getBoundingClientRect(), mx = e.clientX - r.left, my = e.clientY - r.top;
  if (mx < ch.PR.x || mx > ch.PR.x + ch.PR.w) return;
  drawChart(cv, ch.data);
  const { ctx } = setupCanvas(cv);
  // 横轴按时刻定位（盘中右侧留白），不能按比例反推下标：取离鼠标最近的点
  let i = 0, best = Infinity;
  for (let k = 0; k < ch.n; k++) { const dx = Math.abs(ch.X(k) - mx); if (dx < best) { best = dx; i = k; } }
  const p = ch.pts[i];
  const x = ch.X(i), y = ch.Y(p[1]);
  const ink = css('--ink'), panel = css('--panel'), line = css('--line-2');
  ctx.strokeStyle = ink; ctx.setLineDash([2, 2]); ctx.globalAlpha = .5; ctx.beginPath(); ctx.moveTo(x + .5, ch.PR.y); ctx.lineTo(x + .5, ch.PR.y + ch.PR.h + 20 + ch.VR.h); ctx.stroke(); ctx.setLineDash([]); ctx.globalAlpha = 1;
  ctx.fillStyle = ink; ctx.beginPath(); ctx.arc(x, y, 2.6, 0, Math.PI * 2); ctx.fill();
  const vwap = p[4] != null ? p[4].toFixed(2) : '—';
  const flowTxt = (ch.data.flow && ch.data.flow.length) ? (() => { const f = ch.data.flow.find(f => f[0] >= p[0]) || ch.data.flow[ch.data.flow.length - 1]; return `  净入 ${(f[1] / 1e8).toFixed(2)}亿`; })() : '';
  const txt = `${p[0].slice(0, 2)}:${p[0].slice(2)}  价 ${p[1].toFixed(2)} ${fmtPct(pctOf(p[1], ch.prec))}  均 ${vwap}${flowTxt}`;
  ctx.font = font(10.5, true); const tw = ctx.measureText(txt).width + 14;
  const bx = Math.max(ch.PR.x, Math.min(x - tw / 2, ch.PR.x + ch.PR.w - tw)), by = ch.PR.y + 4;
  ctx.fillStyle = panel; ctx.strokeStyle = line; ctx.lineWidth = 1; ctx.beginPath(); ctx.roundRect(bx, by, tw, 20, 4); ctx.fill(); ctx.stroke();
  ctx.fillStyle = ink; ctx.textAlign = 'left'; ctx.textBaseline = 'middle'; ctx.fillText(txt, bx + 7, by + 10);
}

  const fmtPct = v => v == null || isNaN(v) ? '—' : (v > 0 ? '+' : '') + v.toFixed(2) + '%';
  root.ChartLib = { drawChart, drawDaily, drawCrosshair, setupCanvas, css, pctOf, fmtPct };
})(typeof window !== 'undefined' ? window : this);
