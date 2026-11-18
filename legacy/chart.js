// Recovery chart shared by the back office and the "my trajectory" page. Pure SVG, no library.
// snap: the /api/back snapshot. opt: {w, h, ghost: bool, compact: bool}
function recoveryChart(snap, opt) {
  const f = snap.forecast, W = opt.w, H = opt.h, m = { l: 44, r: 18, t: 14, b: 34 };
  const d0 = f.history[0].day, d1 = f.day + 16 * 7, yMax = 3.5;
  const x = d => m.l + (d - d0) / (d1 - d0) * (W - m.l - m.r), y = v => m.t + (1 - Math.min(v, yMax) / yMax) * (H - m.t - m.b);
  const fs = opt.compact ? 11 : 13;
  let s = `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" xmlns="http://www.w3.org/2000/svg" style="font-family:inherit">`;
  for (let v = 0; v <= 3; v++) s += `<line x1="${m.l}" x2="${W - m.r}" y1="${y(v)}" y2="${y(v)}" stroke="#e6e9ef"/><text x="${m.l - 8}" y="${y(v) + 4}" text-anchor="end" font-size="${fs}" fill="#8791a1">${v}</text>`;
  for (let wk = Math.ceil(d0 / 7 / 4) * 4; wk * 7 <= d1; wk += 4) if (Math.abs(x(wk * 7) - x(f.day)) > 70) s += `<text x="${x(wk * 7)}" y="${H - 12}" text-anchor="middle" font-size="${fs}" fill="#8791a1">第 ${wk} 周</text>`;
  s += `<line x1="${m.l}" x2="${W - m.r}" y1="${y(1)}" y2="${y(1)}" stroke="#c9a227" stroke-dasharray="2 4"/><text x="${W - m.r}" y="${y(1) - 6}" text-anchor="end" font-size="${fs - 1}" fill="#a6851c">每天 1 片</text>`;
  const pts = (arr, off) => arr.map((v, i) => `${x(f.day + (i + (off || 0)) * 7).toFixed(1)},${y(v).toFixed(1)}`);
  const band = (r, fill) => `<polygon points="${pts(r.hi).concat(pts(r.lo).reverse()).join(' ')}" fill="${fill}"/>`;
  s += band(f.current, 'rgba(110,125,160,.20)') + band(f.scenario, 'rgba(34,160,107,.20)');
  if (opt.ghost && snap.prev_forecast) s += `<polyline points="${snap.prev_forecast.med.map((v, i) => `${x(snap.prev_forecast.day + i * 7).toFixed(1)},${y(v).toFixed(1)}`).join(' ')}" fill="none" stroke="#e8663d" stroke-width="2" stroke-dasharray="5 5"/>`;
  s += `<polyline points="${pts(f.current.med).join(' ')}" fill="none" stroke="#5d6c8f" stroke-width="2.5"/>`;
  s += `<polyline points="${pts(f.scenario.med).join(' ')}" fill="none" stroke="#1f9d68" stroke-width="2.5"/>`;
  s += f.history.map(p => `<circle cx="${x(p.day)}" cy="${y(p.pads)}" r="2.2" fill="#b9c0cf"/>`).join('');
  s += `<polyline points="${f.history.map(p => `${x(p.day).toFixed(1)},${y(p.roll).toFixed(1)}`).join(' ')}" fill="none" stroke="#18233f" stroke-width="2.5"/>`;
  s += `<line x1="${x(f.day)}" x2="${x(f.day)}" y1="${m.t}" y2="${H - m.b}" stroke="#e8663d" stroke-dasharray="4 4"/><circle cx="${x(f.day)}" cy="${y(f.level)}" r="4.5" fill="#18233f"/>`;
  s += `<text x="${x(f.day)}" y="${H - 12}" text-anchor="middle" font-size="${fs}" fill="#e8663d" font-weight="700">今天 · 第 ${f.day} 天</text>`;
  const mark = (r, col) => { const d = f.day + r.weeks_to_one_pad * 7; return d < d1 ? `<circle cx="${x(d)}" cy="${y(1)}" r="5" fill="#fff" stroke="${col}" stroke-width="2.5"/>` : ''; };
  s += mark(f.current, '#5d6c8f') + mark(f.scenario, '#1f9d68');
  s += `<text x="${m.l - 8}" y="${m.t + 6}" text-anchor="end" font-size="${fs - 1}" fill="#8791a1">片/天</text>`;
  return s + '</svg>';
}
