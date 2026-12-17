/* ==================== 单笔浮盈路径 ====================
 * 数据来自流水行的 fp_series：[[epoch_sec, 浮盈], ...]，程序每 3 秒真实
 * 观测一次（live/autotrade.py 的 _fp_append）。不用 K 线事后重建、不用报价
 * 估算浮盈——那两种都会把"摸到过但没成交"画成能拿到的钱。
 *
 * 升级前的单没有这个字段：按钮不出现，绝不拿合成数据补一张假的图。
 * 图里只放必要形状（一条线、三个点、两条参考线），完整读数在 SVG 外的
 * HTML 里：既方便复制去写复盘笔记，也不必在 svg 里跟坐标拉伸较劲。
 *
 * viewBox 按弹层实际像素 1:1 设置（同源做法见 chart-max.js），
 * 所以 preserveAspectRatio="none" 不会把文字和圆点拉变形。
 */
const PATH_ROWS = {};   // ticket -> 流水行，随每秒轮询更新

function pathMaskClose() {
  $('pathMask').classList.add('hidden');
}

function _pathPts(r) {
  const raw = r && r.fp_series;
  if (!Array.isArray(raw)) return [];
  return raw.filter(p => Array.isArray(p) && p.length === 2
    && Number.isFinite(Number(p[0])) && Number.isFinite(Number(p[1])))
    .map(p => [Number(p[0]), Number(p[1])]);
}

function _pathDur(sec) {
  const s = Math.max(0, Math.round(Number(sec) || 0));
  return Math.floor(s / 60) + '分' + String(s % 60).padStart(2, '0') + '秒';
}

/* 画图并返回给 #pathReadout 的 HTML；数据不够时返回 null（弹层如实说没有）。 */
function drawTradePath(r, W, H) {
  const pts = _pathPts(r);
  if (pts.length < 2) return null;
  const padL = 48, padR = 16, padT = 18, padB = 24;
  const t0 = pts[0][0], tN = pts[pts.length - 1][0];
  const pnl = (r.pnl == null || !Number.isFinite(Number(r.pnl))) ? null : Number(r.pnl);
  const risk0 = (r.risk0 == null || !Number.isFinite(Number(r.risk0))) ? null : Number(r.risk0);
  const vals = pts.map(p => p[1]);
  if (pnl !== null) vals.push(pnl);
  // 值域只由浮盈和成交结果决定。SL 基线（最坏亏损）**不进值域**：
  // −100 的止损会把 0~12 的浮盈压成贴顶一条线，等于把这张图唯一要回答的
  // 「行情给了多少 / 我拿了多少」抹掉。风险读数放 readout 里，不抢纵轴。
  let lo = Math.min(0, ...vals), hi = Math.max(0, ...vals);
  if (hi - lo < 1e-9) hi = lo + 1;
  const pad = (hi - lo) * 0.10;
  lo -= pad; hi += pad;
  const x = t => padL + (tN > t0 ? (t - t0) / (tN - t0) : 0) * (W - padL - padR);
  const y = v => H - padB - (v - lo) / (hi - lo) * (H - padT - padB);
  const clampX = v => Math.min(W - padR - 34, Math.max(padL + 34, v));

  let pk = 0;
  for (let i = 1; i < pts.length; i++) if (pts[i][1] > pts[pk][1]) pk = i;
  const xp = x(pts[pk][0]), yp = y(pts[pk][1]);
  const xe = x(tN), ye = y(pts[pts.length - 1][1]);
  const endVal = pnl !== null ? pnl : pts[pts.length - 1][1];
  const lost = pts[pk][1] - endVal;
  const line = pts.map(p => `${x(p[0]).toFixed(1)},${y(p[1]).toFixed(1)}`).join(' ');
  const zeroY = y(0).toFixed(1);

  let h = `<line class="path-zero" x1="${padL}" y1="${zeroY}" x2="${W - padR}" y2="${zeroY}"/>`;
  h += `<text class="path-lbl" x="${padL - 8}" y="${Number(zeroY) + 3}" text-anchor="end">0</text>`;
  // 只有 SL 恰好落在当前窗口里才画那条线；在窗外就不画（别为它拉长纵轴），
  // 绝对额照常写进 readout。
  if (risk0 !== null && risk0 < 0 && risk0 >= lo) {
    const sy = y(risk0);
    h += `<line class="path-sl" x1="${padL}" y1="${sy.toFixed(1)}" x2="${W - padR}" y2="${sy.toFixed(1)}"/>`;
    h += `<text class="path-lbl" x="${padL - 8}" y="${(sy + 3).toFixed(1)}" text-anchor="end">SL ${money(risk0)}</text>`;
  }
  if (pk < pts.length - 1 && lost > 0.005) {
    const gy = y(endVal).toFixed(1);
    h += `<path class="path-guide" d="M${xp.toFixed(1)} ${yp.toFixed(1)} L${xp.toFixed(1)} ${gy} L${xe.toFixed(1)} ${gy}"/>`;
  }
  h += `<polyline class="path-line" points="${line}"/>`;
  h += `<circle class="path-dot-start" cx="${x(t0).toFixed(1)}" cy="${y(pts[0][1]).toFixed(1)}" r="3"/>`;
  h += `<circle class="path-dot-mark" cx="${xp.toFixed(1)}" cy="${yp.toFixed(1)}" r="4"/>`;
  h += `<circle class="path-dot-mark" cx="${xe.toFixed(1)}" cy="${ye.toFixed(1)}" r="4"/>`;
  h += `<text class="path-lbl path-lbl-warn" x="${clampX(xp).toFixed(1)}" y="${(yp - 9).toFixed(1)}" text-anchor="middle">峰 ${money(pts[pk][1])}</text>`;
  h += `<text class="path-lbl" x="${clampX(xe).toFixed(1)}" y="${(ye + 16).toFixed(1)}" text-anchor="middle">平 ${pnl === null ? '—' : money(pnl)}</text>`;
  h += `<text class="path-lbl" x="${padL}" y="${H - 5}">${hhmmss(t0)}</text>`;
  h += `<text class="path-lbl" x="${W - padR}" y="${H - 5}" text-anchor="end">${hhmmss(tN)}</text>`;
  $('pathSvg').innerHTML = h;

  const cap = (r.mfe_capture == null) ? null : Number(r.mfe_capture);
  const bits = [
    `开 <b>${hhmmss(t0)}</b>`,
    `峰 <b>${money(pts[pk][1])}</b> @ ${hhmmss(pts[pk][0])}`,
    `平 <b>${pnl === null ? '—' : money(pnl)}</b>`,
  ];
  if (cap !== null && Number.isFinite(cap)) bits.push(`捕获 <b>${(cap * 100).toFixed(0)}%</b>`);
  if (lost > 0.005) bits.push(`丢 <b>${fmt(lost)}</b>`);
  if (r.r_mult != null) bits.push(`<b>${fmt(r.r_mult)}R</b>`);
  if (risk0 !== null && risk0 < 0) bits.push(`SL 最坏 <b>${money(risk0)}</b>`);
  if (r.held_sec != null) bits.push(`持仓 <b>${_pathDur(r.held_sec)}</b>`);
  // 每项自己是一个 span：flex + 裸「 · 」会把分隔符拆成匿名 item，
  // 数字和间隔符被拉散，读数看起来像挤在一起。
  return bits.map(b => `<span class="path-bit">${b}</span>`).join('');
}

function openTradePath(ticket) {
  const r = PATH_ROWS[ticket];
  if (!r) return;
  $('pathTitle').textContent = `这一笔 · #${esc(r.ticket)} · ${r.kind === 'manual_close' ? '手工平仓' : '程序平仓'}`;
  $('pathNote').textContent = r.verdict
    ? `真实观测的浮盈序列（每 3 秒一点），不是 K 线重建。判语：${r.verdict}`
    : '真实观测的浮盈序列（每 3 秒一点），不是 K 线重建。';
  $('pathMask').classList.remove('hidden');
  // 弹层刚从 display:none 放出，同步读 clientWidth 就是真实尺寸
  const wrap = $('pathWrap');
  const W = Math.max(320, Math.round(wrap.clientWidth || 620)), H = 200;
  $('pathSvg').setAttribute('viewBox', `0 0 ${W} ${H}`);
  const readout = drawTradePath(r, W, H);
  $('pathReadout').innerHTML = readout
    || '<span>这笔没有浮盈路径记录（升级前的单）。只有峰值数字，没有逐点观测。</span>';
}
