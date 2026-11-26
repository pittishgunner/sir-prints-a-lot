// Detailed charts: opened by tapping a graph tile. Two composed charts like
// Home Assistant's history graphs (hover/drag for the values at a moment,
// tap a legend entry to hide that line). Data: api/graph?hours=N.
// Self-contained (own helpers, own CSS in charts.css).

const NS = 'http://www.w3.org/2000/svg';
const E = (tag, cls, text) => {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = text;
    return e;
};
const S = (tag, attrs, style) => {
    const e = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs || {})) e.setAttribute(k, v);
    if (style) Object.assign(e.style, style);
    return e;
};
const store = {
    get(k, d) { try { const v = localStorage.getItem(k); return v === null ? d : JSON.parse(v); } catch (e) { return d; } },
    set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch (e) { /* private mode */ } },
};

const CHARTS = [
    {id: 'temps', title: 'Temperatures', axes: {left: '°C'}, series: [
        {k: 'nozzle', name: 'Nozzle', color: 'var(--n)'},
        {k: 'nozzle_target', name: 'Nozzle target', color: 'var(--n)', dash: true},
        {k: 'bed', name: 'Bed', color: 'var(--b)'},
        {k: 'bed_target', name: 'Bed target', color: 'var(--b)', dash: true},
        {k: 'chamber', name: 'Chamber', color: 'var(--c)'},
        {k: 'ams_temp', name: 'AMS', color: 'var(--a)', dec: 1},
    ]},
    {id: 'power', title: 'Power & AMS humidity', axes: {left: 'W', right: '%'}, series: [
        {k: 'power', name: 'Power', color: 'var(--p)', axis: 'left', area: true},
        {k: 'ams_humidity', name: 'AMS humidity', color: 'var(--h)', axis: 'right'},
    ]},
];
const RANGES = [[1, '1 h'], [6, '6 h'], [24, '24 h'], [72, '3 days']];
const unitOf = (chart, s) => chart.axes[s.axis || 'left'];

let hours = store.get('chartHours', 6);
if (!RANGES.some(r => r[0] === hours)) hours = 6;
const hidden = new Set(store.get('chartHidden', []));
let data = null, back, panel, body, seg, timer = null, pushed = false, ro = null;

// ---------------------------------------------------------------- scales

function niceStep(span, count) {
    const raw = span / Math.max(1, count);
    const mag = Math.pow(10, Math.floor(Math.log10(raw)));
    const n = raw / mag;
    return (n <= 1 ? 1 : n <= 2 ? 2 : n <= 2.5 ? 2.5 : n <= 5 ? 5 : 10) * mag;
}

function yScale(values, count) {
    let lo = Math.min(...values), hi = Math.max(...values);
    if (!isFinite(lo)) { lo = 0; hi = 1; }
    if (hi - lo < 2) { const m = (hi + lo) / 2; lo = m - 1; hi = m + 1; }
    const step = niceStep(hi - lo, count);
    lo = Math.floor(lo / step) * step;
    hi = Math.ceil(hi / step) * step;
    const ticks = [];
    for (let v = lo; v <= hi + step / 2; v += step) ticks.push(+v.toFixed(6));
    return {lo, hi, ticks, step};
}

const TIME_STEPS = [5, 10, 15, 30, 60, 120, 180, 360, 720, 1440].map(m => m * 60000);
const hhmm = d => d.toLocaleTimeString([], {hour: '2-digit', minute: '2-digit', hour12: false});
const dayShort = d => d.toLocaleDateString([], {weekday: 'short', day: 'numeric', month: 'short'});

function timeTicks(start, end, maxCount) {
    const step = TIME_STEPS.find(s => (end - start) / s <= maxCount) || TIME_STEPS[TIME_STEPS.length - 1];
    // Aligned to local midnight, so 6 h ticks fall on 00/06/12/18.
    const d0 = new Date(start); d0.setHours(0, 0, 0, 0);
    const out = [];
    for (let t = d0.getTime() + Math.ceil((start - d0.getTime()) / step) * step; t <= end; t += step) out.push(t);
    return out;
}

function valueAt(points, t) {
    if (!points || !points.length || t < points[0][0]) return null;
    let lo = 0, hi = points.length - 1;
    while (lo < hi) { const m = (lo + hi + 1) >> 1; if (points[m][0] <= t) lo = m; else hi = m - 1; }
    return points[lo][1];
}

function fmt(chart, s, v) {
    if (v === null || v === undefined) return '—';
    const u = unitOf(chart, s);
    return `${s.dec ? v.toFixed(s.dec) : Math.round(v)}${u === '°C' || u === '%' ? '' : ' '}${u}`;
}

// ---------------------------------------------------------------- one chart

function drawChart(chart, card) {
    const wrap = card.querySelector('.ch-plot');
    const legend = card.querySelector('.ch-legend');
    const W = Math.max(260, wrap.clientWidth);
    const H = W < 520 ? 190 : 240;
    const hasRight = !!chart.axes.right;
    const M = {l: 42, r: hasRight ? 40 : 12, t: 10, b: 24};
    const start = data.start, end = data.end;
    const x = t => M.l + (t - start) / (end - start) * (W - M.l - M.r);
    const series = chart.series.map(s => ({...s, points: (data.series || {})[s.k] || []}));
    const visible = series.filter(s => !hidden.has(s.k) && s.points.length);

    const svg = S('svg', {width: W, height: H, viewBox: `0 0 ${W} ${H}`, class: 'ch-svg'});
    const scales = {};
    for (const side of hasRight ? ['left', 'right'] : ['left']) {
        const vals = visible.filter(s => (s.axis || 'left') === side).flatMap(s => s.points.map(p => p[1]));
        if (!vals.length) continue;
        const sc = yScale(vals, H < 200 ? 4 : 5);
        sc.y = v => M.t + (1 - (v - sc.lo) / (sc.hi - sc.lo)) * (H - M.t - M.b);
        scales[side] = sc;
    }
    // Grid + y labels (left scale draws the grid).
    const grid = scales.left || scales.right;
    if (grid) for (const v of grid.ticks) {
        const y = grid.y(v);
        svg.appendChild(S('line', {x1: M.l, x2: W - M.r, y1: y, y2: y, class: 'ch-grid'}));
    }
    for (const [side, sc] of Object.entries(scales)) {
        const color = hasRight ? chart.series.find(s => (s.axis || 'left') === side).color : null;
        for (const v of sc.ticks) {
            const t = S('text', {x: side === 'left' ? M.l - 6 : W - M.r + 6, y: sc.y(v) + 3.5,
                                 'text-anchor': side === 'left' ? 'end' : 'start', class: 'ch-ax'}, color ? {fill: color} : null);
            t.textContent = `${+v.toFixed(2)}${sc.ticks.indexOf(v) === sc.ticks.length - 1 ? ` ${chart.axes[side]}` : ''}`;
            svg.appendChild(t);
        }
    }
    // Time axis.
    for (const t of timeTicks(start, end, Math.floor((W - M.l - M.r) / 70))) {
        const d = new Date(t), px = x(t);
        svg.appendChild(S('line', {x1: px, x2: px, y1: H - M.b, y2: H - M.b + 4, class: 'ch-grid'}));
        const lab = S('text', {x: px, y: H - 6, 'text-anchor': 'middle', class: 'ch-ax'});
        lab.textContent = d.getHours() === 0 && d.getMinutes() === 0 && hours > 1 ? dayShort(d) : hhmm(d);
        svg.appendChild(lab);
    }
    svg.appendChild(S('line', {x1: M.l, x2: W - M.r, y1: H - M.b + .5, y2: H - M.b + .5, class: 'ch-base'}));

    // Lines (step: a value holds until it changes), held up to now.
    for (const s of visible) {
        const sc = scales[s.axis || 'left'];
        const pts = [...s.points, [end, s.points[s.points.length - 1][1]]];
        let d = `M${x(pts[0][0]).toFixed(1)} ${sc.y(pts[0][1]).toFixed(1)}`;
        for (let i = 1; i < pts.length; i++) {
            const px = x(pts[i][0]).toFixed(1);
            d += `H${px}V${sc.y(pts[i][1]).toFixed(1)}`;
        }
        if (s.area) {
            svg.appendChild(S('path', {d: `${d}V${H - M.b}H${x(pts[0][0]).toFixed(1)}Z`}, {fill: s.color, opacity: .14}));
        }
        svg.appendChild(S('path', {d, fill: 'none', 'stroke-width': s.dash ? 1.4 : 1.8, 'stroke-linejoin': 'round',
                                   'stroke-dasharray': s.dash ? '5 4' : 'none'}, {stroke: s.color, opacity: s.dash ? .75 : 1}));
    }
    if (!visible.length) {
        const t = S('text', {x: W / 2, y: H / 2, 'text-anchor': 'middle', class: 'ch-ax'});
        t.textContent = 'No data for this range';
        svg.appendChild(t);
    }

    // Hover / drag: crosshair, dots and a tooltip with every visible value.
    const cross = S('line', {y1: M.t, y2: H - M.b, class: 'ch-cross', visibility: 'hidden'});
    const dots = S('g', {visibility: 'hidden'});
    svg.append(cross, dots);
    const hit = S('rect', {x: M.l, y: 0, width: W - M.l - M.r, height: H, fill: 'transparent', class: 'ch-hit'});
    svg.appendChild(hit);
    const tip = E('div', 'ch-tip');
    tip.hidden = true;
    const move = ev => {
        const r = svg.getBoundingClientRect();
        const px = Math.max(M.l, Math.min(W - M.r, ev.clientX - r.left));
        const t = start + (px - M.l) / (W - M.l - M.r) * (end - start);
        cross.setAttribute('x1', px); cross.setAttribute('x2', px);
        cross.setAttribute('visibility', 'visible'); dots.setAttribute('visibility', 'visible');
        dots.replaceChildren();
        tip.replaceChildren(E('div', 'ch-tt', new Date(t).toLocaleString([], {weekday: 'short', day: 'numeric', month: 'short',
                                                                               hour: '2-digit', minute: '2-digit', hour12: false})));
        for (const s of visible) {
            const v = valueAt(s.points, t);
            if (v === null) continue;
            dots.appendChild(S('circle', {cx: px, cy: scales[s.axis || 'left'].y(v), r: 3.5, 'stroke-width': 2},
                               {fill: s.color, stroke: 'var(--card)'}));
            const row = E('div', 'ch-tr');
            const sw = E('i', s.dash ? 'dash' : '');
            sw.style.setProperty('--sw', s.color);
            row.append(sw, E('span', '', s.name), E('b', '', fmt(chart, s, v)));
            tip.appendChild(row);
        }
        tip.hidden = false;
        const tw = tip.offsetWidth;
        tip.style.left = `${px + 14 + tw > W ? px - 14 - tw : px + 14}px`;
        tip.style.top = `${M.t}px`;
    };
    const leave = () => { cross.setAttribute('visibility', 'hidden'); dots.setAttribute('visibility', 'hidden'); tip.hidden = true; };
    hit.addEventListener('pointermove', move);
    hit.addEventListener('pointerdown', move);
    hit.addEventListener('pointerleave', leave);
    wrap.replaceChildren(svg, tip);

    // Legend: colour, name, latest value; tap to hide/show.
    legend.replaceChildren();
    for (const s of series) {
        const b = E('button', 'ch-lg' + (hidden.has(s.k) ? ' off' : ''));
        b.type = 'button';
        b.title = hidden.has(s.k) ? 'Show' : 'Hide';
        const sw = E('i', s.dash ? 'dash' : '');
        sw.style.setProperty('--sw', s.color);
        const last = s.points.length ? s.points[s.points.length - 1][1] : null;
        b.append(sw, E('span', '', s.name), E('b', '', fmt(chart, s, last)));
        b.addEventListener('click', () => {
            hidden.has(s.k) ? hidden.delete(s.k) : hidden.add(s.k);
            store.set('chartHidden', [...hidden]);
            drawChart(chart, card);
        });
        legend.appendChild(b);
    }
}

function drawAll() {
    if (!data || !body) return;
    for (const chart of CHARTS) drawChart(chart, body.querySelector(`[data-id="${chart.id}"]`));
}

// ---------------------------------------------------------------- modal shell

function build() {
    back = E('div', 'ch-back');
    panel = E('div', 'ch');
    panel.setAttribute('role', 'dialog');
    panel.setAttribute('aria-label', 'Detailed charts');
    const head = E('div', 'ch-head');
    const h = E('h2', '', 'History');
    seg = E('span', 'seg ch-seg');
    for (const [hrs, label] of RANGES) {
        const b = E('button', hrs === hours ? 'on' : '', label);
        b.type = 'button';
        b.addEventListener('click', () => {
            hours = hrs;
            store.set('chartHours', hours);
            for (const x of seg.children) x.classList.toggle('on', x === b);
            load();
        });
        seg.appendChild(b);
    }
    const x = E('button', 'ch-x', '×');
    x.type = 'button'; x.title = 'Close'; x.setAttribute('aria-label', 'Close');
    x.addEventListener('click', close);
    head.append(h, seg, x);
    body = E('div', 'ch-body');
    for (const chart of CHARTS) {
        const card = E('div', 'card ch-card');
        card.dataset.id = chart.id;
        card.append(E('h3', '', chart.title), E('div', 'ch-plot'), E('div', 'ch-legend'));
        body.appendChild(card);
    }
    body.appendChild(E('div', 'ch-note', 'From Home Assistant\'s recorder (about 10 days kept). Hover or drag across a chart for the values at that moment; tap a legend entry to hide or show its line.'));
    panel.append(head, body);
    back.addEventListener('click', close);
    document.body.append(back, panel);
    document.addEventListener('keydown', e => { if (e.key === 'Escape' && panel.classList.contains('on')) close(); });
    ro = new ResizeObserver(() => { if (panel.classList.contains('on')) drawAll(); });
    ro.observe(body);
}

async function load() {
    clearTimeout(timer);
    panel.classList.add('loading');
    try {
        const resp = await fetch(`api/graph?hours=${hours}`, {cache: 'no-store'});
        if (resp.status === 401) { location.href = '/login'; return; }
        if (resp.ok) { data = await resp.json(); drawAll(); }
    } catch (e) { /* keep the last charts */ }
    panel.classList.remove('loading');
    if (panel.classList.contains('on')) timer = setTimeout(load, 60000);
}

function open(focus) {
    if (!panel) build();
    panel.classList.add('on'); back.classList.add('on');
    document.body.classList.add('ch-lock');
    if (location.hash !== '#charts') { history.pushState(null, '', '#charts'); pushed = true; }
    load();
    const target = body.querySelector(`[data-id="${focus}"]`);
    if (target) requestAnimationFrame(() => target.scrollIntoView({block: 'nearest'}));
}

function hide() {
    clearTimeout(timer);
    panel.classList.remove('on'); back.classList.remove('on');
    document.body.classList.remove('ch-lock');
}

function close() {
    if (!panel) return;
    hide();
    if (location.hash !== '#charts') return;
    if (pushed) { pushed = false; history.back(); }
    else history.replaceState(null, '', location.pathname + location.search);
}

// Back button / swipe-back closes the charts.
window.addEventListener('popstate', () => {
    if (panel && panel.classList.contains('on') && location.hash !== '#charts') { pushed = false; hide(); }
});

for (const tile of document.querySelectorAll('.temp')) {
    tile.addEventListener('click', () => open(tile.dataset.chart || 'temps'));
    tile.addEventListener('keydown', e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); open(tile.dataset.chart || 'temps'); } });
}
if (location.hash === '#charts') open('temps');
