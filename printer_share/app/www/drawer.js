// Filament drawer: stock, spending, usage and records.
// Self-contained (own helpers, own CSS in drawer.css) so it does not depend on
// app.js internals. Data: api/filament (price table + stock) and api/history.

const E = (tag, cls, text) => {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = text;
    return e;
};
const NS = 'http://www.w3.org/2000/svg';
const S = (tag, attrs) => {
    const e = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs || {})) e.setAttribute(k, v);
    return e;
};
const NB = ' ';
let CUR = '';
const money = v => v === null || v === undefined || isNaN(v) ? '—' : `${Number(v).toFixed(2)}${NB}${CUR}`;
const grams = g => g === null || g === undefined || isNaN(g) ? '—'
    : Math.abs(g) >= 1000 ? `${(g / 1000).toFixed(2)}${NB}kg` : `${Math.round(g)}${NB}g`;
const kwh = v => v === null || v === undefined ? '—' : `${Number(v).toFixed(v < 10 ? 2 : 1)}${NB}kWh`;
const hrs = s => !s ? '—' : s >= 3600 ? `${Math.floor(s / 3600)} h ${Math.round(s % 3600 / 60)} min` : `${Math.round(s / 60)} min`;
const short = n => (n || 'Filament').replace(/^Bambu Lab /, '');
const title = t => (t || 'Unknown job').replace(/_/g, ' ');
const day = iso => { const d = new Date(iso); return isNaN(d) ? '' : d.toLocaleDateString([], {day: 'numeric', month: 'short'}); };
const dayKey = d => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;

function dot(color, big) {
    const d = E('i', 'fd-dot' + (big ? ' big' : ''));
    if (color) d.style.background = color;
    return d;
}

function card(h, ...children) {
    const c = E('div', 'card');
    const head = E('h3');
    if (typeof h === 'string') head.textContent = h; else head.append(...h);
    c.append(head, ...children.filter(Boolean));
    return c;
}

function tile(label, value, sub) {
    const t = E('div', 'fd-tile');
    t.append(E('small', '', label), E('b', '', value));
    if (sub) t.appendChild(E('em', '', sub));
    t.title = [label, value, sub].filter(Boolean).join(' · ');
    return t;
}

// ---------------------------------------------------------------- sections

function overview(r, entries) {
    const t = r.totals;
    const done = entries.filter(e => ['finish', 'failed', 'cancelled'].includes(e.result));
    const ok = done.filter(e => e.result === 'finish').length;
    const box = E('div', 'fd-tiles');
    box.append(
        tile('Spent on filament', money(t.spent), `${t.bought_kg} kg bought · avg ${money(t.avg_paid_per_kg)}/kg`),
        tile('Used so far', grams(t.used_g), `${money(t.used_cost)} · ${t.used_pct ?? 0}% of all bought`),
        tile('Left in stock (est.)', grams(t.left_g),
             `worth ${money(t.left_value)}` + (t.on_order_kg ? ` · +${t.on_order_kg} kg on the way` : '')),
        tile('Cost per kg printed', money(t.avg_used_per_kg), 'what the used filament cost'),
        tile('Average print', money(t.cost_per_print), `${t.prints_costed} prints costed`),
        tile('Per print hour', money(t.cost_per_hour), t.grams_per_hour ? `${t.grams_per_hour} g/h of filament` : null),
        tile('Energy (plug)', kwh(t.kwh_prints ? t.kwh : null),
             t.kwh_prints ? `${t.kwh_prints} prints · ~${t.avg_watts ?? '—'} W avg · ${kwh(t.kwh_per_print)}/print` : 'no plug data yet'),
        tile('Failed / cancelled', `${t.failed} print${t.failed === 1 ? '' : 's'}`,
             [`${done.length ? Math.round(100 * ok / done.length) : '—'}% success`,
              t.failed > t.failed_uncounted ? `${grams(t.failed_g)} · ${money(t.failed_cost)} wasted` : null,
              t.failed_uncounted ? `${t.failed_uncounted} not measured (before progress tracking)` : null].filter(Boolean).join(' · ')),
    );
    return card('Overview', box);
}

function stock(r) {
    const box = E('div');
    let mat = null;
    const byMat = Object.fromEntries((r.materials || []).map(m => [m.material, m]));
    for (const s of r.stock) {
        const m = s.material || '?';
        if (m !== mat) {
            mat = m;
            const tot = byMat[m] || {};
            const h = E('div', 'fd-mat');
            h.append(E('span', '', m), E('span', '', `${grams(tot.left_g)} here` + (tot.on_order_kg ? ` · ${tot.on_order_kg} kg on the way` : '')));
            box.appendChild(h);
        }
        const row = E('div', 'fd-spool');
        const here = s.here_kg * 1000;
        const pct = here ? Math.max(0, Math.min(100, 100 * s.left_g / here)) : 0;
        const coming = !s.here_kg;
        const nm = E('div', 'nm');
        nm.append(short(s.name));
        if (s.brand && s.brand !== 'Bambu Lab') { nm.title = s.name; }
        for (const l of s.loaded) {
            const has = l.pct !== null && l.pct !== undefined;
            const b = E('span', 'fd-badge', l.slot + (has ? ` · ${l.pct}%` : ''));
            b.title = `${l.spool ? `Spool ${l.spool}, l` : 'L'}oaded in ${l.slot}${l.active ? ', printing from it now' : ''}` +
                (has ? ` · ${l.pct}% (${grams(l.left_g)}) left by the print history` : '') +
                (l.ams_gap ? ` · the AMS says ${l.ams_pct}%` : '') +
                (l.guessed ? ' · spool guessed from the tray settings' : '');
            nm.appendChild(b);
        }
        if (coming) nm.appendChild(E('span', 'fd-badge idle', 'on the way'));
        else if (!s.used_g && !s.loaded.length) nm.appendChild(E('span', 'fd-badge idle', 'unopened'));
        if (coming) row.classList.add('coming');
        const rt = E('div', 'rt');
        rt.append(coming ? `${s.on_order_kg} kg` : `${grams(s.left_g)} left`, E('small', '', `${money(s.price_per_kg)}/kg`));
        const sub = E('div', 'sub');
        const meter = E('div', 'fd-meter');
        const bar = E('i', pct < 20 ? 'low' : '');
        bar.style.width = pct + '%';
        meter.appendChild(bar);
        const used = s.used_g ? `used ${grams(s.used_g)} (${money(s.used_cost)}) in ${s.prints} print${s.prints === 1 ? '' : 's'} · last ${day(s.last_used)}`
            : coming ? 'ordered, not here yet' : `${s.here_kg} kg, not used yet`;
        const extra = !coming && s.on_order_kg ? ` · +${s.on_order_kg} kg on the way` : '';
        if (!coming) sub.appendChild(meter);
        sub.appendChild(E('span', '', used + extra));
        sub.title = (s.purchases || []).map(p => `${p.shop || '?'}${p.date ? ' ' + p.date : ''}: ${p.kg} kg for ${money(p.price)}${p.arrived ? '' : ' (on the way)'}`).join('\n');
        row.append(dot(s.color, true), nm, rt, sub);
        box.appendChild(row);
    }
    const unknown = (r.trays || []).filter(t => !t.product);
    const notes = [];
    if (unknown.length) notes.push(`Loaded but not in the price table: ${unknown.map(t => `${t.slot} ${t.name || t.type || ''}`.trim()).join(', ')}.`);
    notes.push('Left = the spools here: full weight minus what the print history used from each spool, corrected when a spool is weighed. Hover a row for its purchases.');
    return card('What we have', box, E('div', 'fd-note', notes.join(' ')));
}

function dailyChart(entries) {
    const today = new Date(); today.setHours(0, 0, 0, 0);
    // 14 to 30 days: a young history is not squeezed into one corner.
    const first = Math.min(...entries.filter(e => e.start).map(e => new Date(e.start).getTime()), today.getTime());
    const days = Math.max(14, Math.min(30, Math.ceil((today - first) / 86400000) + 1));
    const keys = [];
    for (let i = days - 1; i >= 0; i--) { const d = new Date(today); d.setDate(today.getDate() - i); keys.push(dayKey(d)); }
    const bins = Object.fromEntries(keys.map(k => [k, {g: 0, cost: 0, n: 0, kwh: 0, parts: {}}]));
    const colors = {};
    for (const e of entries) {
        if (!e.start) continue;
        const b = bins[dayKey(new Date(e.start))];
        if (!b) continue;
        b.n += 1;
        b.cost += e.cost || 0;
        b.kwh += e.kwh || 0;
        for (const f of e.filaments || []) {
            b.g += f.grams;
            b.parts[f.name] = (b.parts[f.name] || 0) + f.grams;
            colors[f.name] = f.color;
        }
    }
    let mode = 'g';
    const wrap = E('div');
    const svg = S('svg', {class: 'fd-chart', viewBox: '0 0 300 150', preserveAspectRatio: 'none'});
    const caption = E('div', 'fd-note');
    const legend = E('div', 'fd-legend');
    for (const [n, c] of Object.entries(colors)) { const s = E('span'); s.append(dot(c), short(n)); legend.appendChild(s); }
    function draw() {
        svg.replaceChildren();
        const val = b => mode === 'g' ? b.g : mode === 'cost' ? b.cost : b.kwh;
        const max = Math.max(...keys.map(k => val(bins[k])), mode === 'g' ? 10 : 0.1);
        const w = 300 / days, H = 130;
        keys.forEach((k, i) => {
            const b = bins[k];
            const x = i * w + 1, bw = w - 2;
            const total = val(b);
            const tip = S('title');
            tip.textContent = `${day(k + 'T12:00:00')}: ${b.n} print${b.n === 1 ? '' : 's'} · ${grams(b.g)} · ${money(b.cost)}${b.kwh ? ` · ${kwh(b.kwh)}` : ''}`;
            const g = S('g');
            g.appendChild(tip);
            g.appendChild(S('rect', {x, y: 0, width: bw, height: H, fill: 'transparent'}));
            if (total > 0) {
                if (mode === 'g') {
                    let y = H;
                    for (const [n, gr] of Object.entries(b.parts)) {
                        const h = gr / max * H;
                        y -= h;
                        g.appendChild(S('rect', {x, y, width: bw, height: Math.max(h, 0.5), fill: colors[n] || '#888', stroke: 'rgba(0,0,0,.35)', 'stroke-width': .5}));
                    }
                } else {
                    const h = total / max * H;
                    g.appendChild(S('rect', {x, y: H - h, width: bw, height: h, rx: 1.5, fill: mode === 'cost' ? 'var(--green)' : 'var(--p)'}));
                }
            }
            svg.appendChild(g);
            // Labels every 7 days from today backwards; edge ones kept inside.
            if ((days - 1 - i) % 7 === 0) {
                const edge = i === days - 1 ? ['end', 299] : i < 2 ? ['start', 1] : ['middle', x + bw / 2];
                const t = S('text', {x: edge[1], y: 146, 'text-anchor': edge[0]});
                t.textContent = day(k + 'T12:00:00');
                svg.appendChild(t);
            }
        });
        const top = S('text', {x: 2, y: 9});
        top.textContent = mode === 'g' ? grams(max) : mode === 'cost' ? money(max) : kwh(max);
        svg.appendChild(top);
        svg.appendChild(S('line', {x1: 0, x2: 300, y1: H + .5, y2: H + .5, stroke: 'var(--line)'}));
        const sum = keys.reduce((a, k) => a + val(bins[k]), 0);
        const active = keys.filter(k => val(bins[k]) > 0).length;
        caption.textContent = `${days} days: ${mode === 'g' ? grams(sum) : mode === 'cost' ? money(sum) : kwh(sum)} on ${active} day${active === 1 ? '' : 's'}`
            + (mode === 'kwh' ? ' (plug measured)' : '')
            + (active ? ` · ${mode === 'g' ? grams(sum / active) : mode === 'cost' ? money(sum / active) : kwh(sum / active)} per day with prints` : '');
        legend.style.display = mode === 'g' ? '' : 'none';
    }
    const seg = E('span', 'seg fd-seg');
    for (const [k, label] of [['g', 'Filament'], ['cost', 'Cost'], ['kwh', 'Energy']]) {
        const b = E('button', k === mode ? 'on' : '', label);
        b.type = 'button';
        b.addEventListener('click', () => { mode = k; for (const x of seg.children) x.classList.toggle('on', x === b); draw(); });
        seg.appendChild(b);
    }
    draw();
    wrap.append(svg, legend, caption);
    return card([E('span', '', `Last ${days} days`), seg], wrap);
}

function share(entries) {
    const tot = {};
    const colors = {};
    for (const e of entries) for (const f of e.filaments || []) {
        tot[f.name] = (tot[f.name] || 0) + f.grams;
        colors[f.name] = f.color;
    }
    const sum = Object.values(tot).reduce((a, b) => a + b, 0);
    if (!sum) return null;
    const list = Object.entries(tot).sort((a, b) => b[1] - a[1]);
    const bar = E('div', 'fd-share');
    const legend = E('div', 'fd-legend');
    for (const [n, g] of list) {
        const i = E('i');
        i.style.width = (100 * g / sum) + '%';
        i.style.background = colors[n] || '#888';
        i.title = `${n}: ${grams(g)} (${Math.round(100 * g / sum)}%)`;
        bar.appendChild(i);
        const s = E('span');
        s.append(dot(colors[n]), `${short(n)} ${Math.round(100 * g / sum)}%`);
        legend.appendChild(s);
    }
    return card('Usage by filament', bar, legend);
}

function spending(r) {
    const t = E('table', 'fd-table');
    const head = E('tr');
    for (const h of ['Shop', 'kg', 'Paid', 'per kg']) head.appendChild(E('th', '', h));
    t.appendChild(head);
    for (const s of r.shops) {
        const tr = E('tr');
        const name = E('td', '', s.shop);
        if (s.dates.length) name.append(' ', E('small', '', s.dates.map(d => day(d + 'T12:00:00')).join(', ')));
        tr.append(name, E('td', '', String(s.kg)), E('td', '', money(s.spent)), E('td', '', money(s.per_kg)));
        t.appendChild(tr);
    }
    const m = E('table', 'fd-table');
    const mh = E('tr');
    for (const h of ['Material', 'Bought', 'Used', 'Left', 'Paid']) mh.appendChild(E('th', '', h));
    m.appendChild(mh);
    for (const x of r.materials) {
        const tr = E('tr');
        tr.append(E('td', '', x.material), E('td', '', `${x.bought_kg} kg`), E('td', '', grams(x.used_g)),
                  E('td', '', grams(x.left_g)), E('td', '', money(x.spent)));
        m.appendChild(tr);
    }
    const gap = E('div'); gap.style.height = '12px';
    return card('Spending', t, gap, m, E('div', 'fd-note', 'Prices include VAT, shipping and order discounts, spread over the spools of each order.'));
}

function priceList(r) {
    const list = [...r.stock].filter(s => s.price_per_kg).sort((a, b) => a.price_per_kg - b.price_per_kg);
    if (!list.length) return null;
    const max = list[list.length - 1].price_per_kg;
    const box = E('div', 'fd-list');
    for (const s of list) {
        const row = E('div');
        const bar = E('span', 'fd-pbar');
        const i = E('i'); i.style.width = (100 * s.price_per_kg / max) + '%';
        bar.appendChild(i);
        row.append(dot(s.color), E('span', 't', short(s.name)), bar, E('b', '', `${money(s.price_per_kg)}/kg`));
        box.appendChild(row);
    }
    return card('Price per kg', box);
}

function topPrints(entries) {
    const costed = entries.filter(e => e.cost !== null && e.cost !== undefined);
    if (!costed.length) return null;
    const box = E('div', 'fd-list');
    for (const e of [...costed].sort((a, b) => b.cost - a.cost).slice(0, 6)) {
        const row = E('div');
        const t = E('span', 't', title(e.title)); t.title = title(e.title);
        row.append(t, E('small', '', [day(e.start), grams(e.used), e.kwh ? kwh(e.kwh) : null].filter(Boolean).join(' · ')),
                   E('b', '', money(e.cost)));
        box.appendChild(row);
    }
    return card('Most expensive prints', box);
}

function records(entries) {
    const pick = (list, key) => list.filter(e => e[key]).sort((a, b) => b[key] - a[key])[0];
    const heavy = pick(entries, 'used');
    const long = pick(entries.filter(e => e.result === 'finish'), 'duration');
    const watt = pick(entries, 'kwh');
    const colors = [...entries].filter(e => (e.filaments || []).length).sort((a, b) => b.filaments.length - a.filaments.length)[0];
    const box = E('div', 'fd-recs');
    if (heavy) box.appendChild(tile('Heaviest', grams(heavy.used), title(heavy.title)));
    if (long) box.appendChild(tile('Longest', hrs(long.duration), title(long.title)));
    if (watt) box.appendChild(tile('Most energy', kwh(watt.kwh), title(watt.title)));
    if (colors && colors.filaments.length > 1) box.appendChild(tile('Most colours', `${colors.filaments.length} filaments`, title(colors.title)));
    return box.children.length ? card('Records', box) : null;
}

function weekdays(entries) {
    const names = [...Array(7)].map((_, i) => new Date(2024, 0, 1 + i).toLocaleDateString([], {weekday: 'short'}));  // Mon..Sun
    const n = Array(7).fill(0), g = Array(7).fill(0);
    for (const e of entries) {
        if (!e.start) continue;
        const d = (new Date(e.start).getDay() + 6) % 7;
        n[d] += 1; g[d] += e.used || 0;
    }
    if (!n.some(Boolean)) return null;
    const max = Math.max(...n);
    const box = E('div', 'fd-week');
    n.forEach((c, i) => {
        const col = E('div');
        const bar = E('i'); bar.style.height = (c / max * 60) + 'px';
        col.title = `${names[i]}: ${c} prints · ${grams(g[i])}`;
        col.append(E('span', '', String(c || '')), bar, E('span', '', names[i]));
        box.appendChild(col);
    });
    return card('Prints by weekday', box);
}

// ---------------------------------------------------------------- drawer shell

let back, panel, body, sub, loadedAt = 0;
let pushed = false;  // we added the #filament history entry (so Back can remove it)

function build() {
    back = E('div', 'fd-back');
    panel = E('aside', 'fd');
    panel.setAttribute('aria-label', 'Filament statistics');
    panel.setAttribute('aria-hidden', 'true');
    const head = E('div', 'fd-head');
    const h = E('h2');
    sub = E('small');
    h.append('Filament', sub);
    const x = E('button', 'fd-x', '×');
    x.type = 'button'; x.title = 'Close'; x.setAttribute('aria-label', 'Close');
    x.addEventListener('click', close);
    head.append(h, x);
    body = E('div', 'fd-body');
    body.appendChild(E('div', 'fd-empty', 'Loading…'));
    panel.append(head, body);
    back.addEventListener('click', close);
    document.body.append(back, panel);
    document.addEventListener('keydown', e => { if (e.key === 'Escape' && panel.classList.contains('on')) close(); });
}

async function load() {
    try {
        const [f, h, m] = await Promise.all([fetch('api/filament', {cache: 'no-store'}), fetch('api/history', {cache: 'no-store'}),
                                             fetch('api/me', {cache: 'no-store'}).catch(() => null)]);
        try { CAN_SPOOLS = !!(m && m.ok && ((await m.json()).perms || []).includes('spools.manage')); } catch (e) { CAN_SPOOLS = false; }
        if (f.status === 401 || h.status === 401) { location.href = '/login'; return; }
        if (!f.ok || !h.ok) throw new Error('HTTP');
        const r = await f.json(), hist = await h.json();
        CUR = r.currency || hist.currency || '';
        const entries = hist.entries || [];
        sub.textContent = r.totals.since ? `since ${day(r.totals.since)}` : '';
        // Deleted runs are hidden from the history, but their filament was used.
        const used = [...entries, ...(hist.deleted_entries || [])];
        body.replaceChildren(...[overview(r, used), stock(r), spoolsCard(r), nozzlesCard(r), dailyChart(used), share(used), spending(r),
                                 ordersCard(r), pastPrices(r), priceList(r), topPrints(entries), records(entries), weekdays(entries),
                                 E('div', 'fd-note', 'Grams come from Bambu Cloud (planned per slot); failed prints count by how far they got, unless the grams were set by hand. '
                                     + 'Energy is what the printer\'s smart plug measured during each print.')].filter(Boolean));
        loadedAt = Date.now();
    } catch (e) {
        body.replaceChildren(E('div', 'fd-empty', 'Could not load the filament statistics. Try again in a moment.'));
    }
}

function open() {
    if (!panel) build();
    panel.classList.add('on'); back.classList.add('on');
    panel.setAttribute('aria-hidden', 'false');
    document.body.classList.add('fd-lock');
    if (location.hash !== '#filament') { history.pushState(null, '', '#filament'); pushed = true; }
    if (Date.now() - loadedAt > 60000) load();
}

function close() {
    if (!panel) return;
    panel.classList.remove('on'); back.classList.remove('on');
    panel.setAttribute('aria-hidden', 'true');
    document.body.classList.remove('fd-lock');
    if (location.hash !== '#filament') return;
    if (pushed) { pushed = false; history.back(); }
    else history.replaceState(null, '', location.pathname + location.search);  // opened via a #filament link
}

// Back button / swipe-back closes the drawer.
window.addEventListener('popstate', () => {
    if (location.hash === '#filament') open();
    else if (panel && panel.classList.contains('on')) {
        pushed = false;
        panel.classList.remove('on'); back.classList.remove('on');
        panel.setAttribute('aria-hidden', 'true');
        document.body.classList.remove('fd-lock');
    }
});

const btn = document.getElementById('fd-open');
if (btn) btn.addEventListener('click', e => { e.preventDefault(); open(); });
if (location.hash === '#filament') open();

// ---------------------------------------------------------------- spools

let CAN_SPOOLS = false;      // may set grams left (spools.manage), from api/me

async function setLeft(s) {
    const v = prompt(`Grams of filament left on ${s.id} (${short(s.product)}).\n`
        + `Now counted: ${grams(s.left_g)}. Weigh it without the AMS holder and subtract the empty spool's own weight.`,
        String(s.left_g));
    if (v === null) return;
    const left = Number(v.trim().replace(',', '.').replace(/\s*g$/i, ''));
    if (!(left >= 0)) { alert('That is not a number of grams.'); return; }
    try {
        const r = await fetch('api/spool', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                            body: JSON.stringify({spool: s.id, left})});
        if (!r.ok) throw new Error(await r.text());
        load();
    } catch (e) { alert(`Could not save: ${String(e.message || e).slice(0, 120)}`); }
}

const SPOOL_GROUPS = [
    ['loaded', 'In the AMS'], ['open', 'Opened, in storage'], ['sealed', 'Sealed'], ['empty', 'Used up'], ['on_order', 'On order'],
];

function spoolLeft(s) {
    if (s.state === 'on_order') return `${s.kg} kg`;
    if (s.state === 'empty') return 'empty';
    return grams(s.left_g);
}

function spoolsCard(r) {
    const list = r.spools || [];
    if (!list.length) return null;
    const box = E('div');
    const pend = Object.entries(r.pending || {});
    for (const [slot, p] of pend) {
        const w = E('div', 'fd-pend');
        const g = (p.guesses || []).map(id => {
            const s = list.find(x => x.id === id);
            return s ? `${id} ${short(s.product)}` : id;
        });
        w.append(E('b', '', `${slot}: new spool${p.product ? ` (${short(p.product)})` : p.type ? ` (${p.type})` : ''}. Which one?`),
                 E('span', '', `Answer it under the AMS on the main page${g.length ? ` (maybe ${g.slice(0, 4).join(', ')})` : ''}. Prints from ${slot} are counted to it once named.`));
        box.appendChild(w);
    }
    const group = s => s.slot ? 'loaded' : s.state;
    for (const [key, label] of SPOOL_GROUPS) {
        const rows = list.filter(s => group(s) === key);
        if (!rows.length) continue;
        const h = E('div', 'fd-mat');
        const kg = rows.reduce((n, s) => n + (key === 'on_order' ? s.kg * 1000 : s.left_g || 0), 0);
        h.append(E('span', '', `${label} · ${rows.length}`), E('span', '', key === 'empty' ? '' : grams(kg)));
        box.appendChild(h);
        if (key === 'on_order') {
            // One line: they are all full and identical until they arrive.
            const counts = {};
            for (const s of rows) counts[short(s.product)] = (counts[short(s.product)] || 0) + 1;
            box.appendChild(E('div', 'fd-note fd-onorder', Object.entries(counts).map(([n, c]) => c > 1 ? `${n} ×${c}` : n).join(' · ')));
            continue;
        }
        if (key === 'loaded') rows.sort((a, b) => (a.slot || '').localeCompare(b.slot || ''));
        for (const s of rows) box.appendChild(spoolRow(s));
    }
    return card('Spools', box, E('div', 'fd-note',
        'Every roll, tracked by id. Left = full weight minus what the print history used from it, corrected when weighed; '
        + 'the AMS reading is only a hint (shown when it differs). RFID spools are followed automatically; when a spool without RFID goes in, tell Claude which one.'));
}

function spoolRow(s) {
    const row = E('div', 'fd-spool' + (s.state === 'empty' ? ' coming' : ''));
    const nm = E('div', 'nm');
    nm.append(E('small', 'fd-sid', s.id + ' '), short(s.product));
    if (s.slot) {
        const b = E('span', 'fd-badge', s.slot + (s.guessed ? '?' : ''));
        b.title = s.active ? 'Printing from it now' : `In ${s.slot}` + (s.guessed ? ' (guessed from the tray settings: tell Claude if wrong)' : '');
        nm.appendChild(b);
    }
    if (s.note) nm.appendChild(E('span', 'fd-badge idle', s.note));
    const rt = E('div', 'rt');
    const pct = s.pct === null || s.pct === undefined ? '' : `${s.pct}%`;
    rt.append(spoolLeft(s), E('small', '', s.state === 'empty' || s.state === 'on_order' ? '' : pct));
    if (s.ams_gap) rt.appendChild(E('small', 'fd-ams', `AMS says ${s.ams_pct}%`));
    rt.title = [`${grams(s.kg * 1000)} − ${grams(s.used_g)} used` + (s.corrected_g ? ` ${s.corrected_g > 0 ? '+' : '−'} ${grams(Math.abs(s.corrected_g))} corrected` : '')
                + ` = ${grams(s.left_g)} left`,
                ...(s.corrections || []).map(c => `${day(c.at)}: set to ${grams(c.set_to_g)}`),
                s.ams_pct !== null && s.ams_pct !== undefined ? `The AMS reads ${s.ams_pct}% (RFID${s.ams_live ? ', live' : ', last seen'}): only a hint` : null]
        .filter(Boolean).join('\n');
    if (CAN_SPOOLS && !['empty', 'on_order'].includes(s.state)) {
        rt.classList.add('fd-edit');
        rt.title += '\nClick to set the grams left (e.g. after weighing the spool without its holder).';
        rt.addEventListener('click', () => setLeft(s));
    }
    const sub = E('div', 'sub');
    if (s.state !== 'empty') {
        const meter = E('div', 'fd-meter');
        const bar = E('i', (s.pct ?? 100) < 20 ? 'low' : '');
        bar.style.width = Math.max(0, Math.min(100, s.pct ?? 100)) + '%';
        meter.appendChild(bar);
        sub.appendChild(meter);
    }
    const bits = [];
    if (s.prints) bits.push(`used ${grams(s.used_g)} in ${s.prints} print${s.prints === 1 ? '' : 's'}`, `last ${day(s.last_used)}`);
    else bits.push(s.state === 'sealed' ? 'not opened' : 'not used yet');
    if (s.opened) bits.push(`opened ${day(s.opened)}`);
    if (s.emptied) bits.push(`used up ${day(s.emptied)}`);
    sub.appendChild(E('span', '', bits.join(' · ')));
    const where = (s.loads || []).map(l => `${l.slot}: ${day(l.from)} – ${l.to ? day(l.to) : 'now'}${l.by && l.by !== 'claude' ? ` (${l.by})` : ''}`);
    row.title = [`${s.id} · ${s.product}`, [s.shop, s.bought].filter(Boolean).join(' '), s.price_per_kg ? `${money(s.price_per_kg)}/kg` : null,
                 s.rfid ? 'RFID tag known' : 'no RFID tag', ...where].filter(Boolean).join('\n');
    row.append(dot(s.color, true), nm, rt, sub);
    return row;
}

// ---------------------------------------------------------------- nozzles (2.2)

const nozzleType = n => [n.type ? n.type.replace(/_/g, ' ').replace(/^./, c => c.toUpperCase()) : null,
                         n.flow === 'high_flow' ? 'high flow' : null].filter(Boolean).join(', ');

function nozzlesCard(r) {
    const list = r.nozzles || [];
    if (!list.length) return null;
    const box = E('div');
    const info = r.nozzle_info || {};
    if (info.mismatch) {
        const w = E('div', 'fd-pend');
        w.append(E('b', '', info.mismatch),
                 E('span', '', 'Tell Claude which nozzle is on. Prints are counted to the one recorded.'));
        box.appendChild(w);
    }
    const groups = [['on', 'On the printer', n => n.installed], ['spare', 'Spare', n => !n.installed && n.state !== 'retired'],
                    ['retired', 'Retired', n => n.state === 'retired']];
    for (const [, label, test] of groups) {
        const rows = list.filter(test);
        if (!rows.length) continue;
        const h = E('div', 'fd-mat');
        h.append(E('span', '', `${label} · ${rows.length}`), E('span'));
        box.appendChild(h);
        for (const n of rows) box.appendChild(nozzleRow(n));
    }
    return card('Nozzles', box, E('div', 'fd-note',
        'Every nozzle, tracked by id. A print counts to the nozzle that was on when it started; '
        + 'when you swap nozzles, tell Claude. The printer\'s own nozzle reading is only checked, not trusted.'));
}

function nozzleRow(n) {
    const row = E('div', 'fd-spool' + (n.state === 'retired' ? ' coming' : ''));
    const size = E('i', 'fd-nz', `${n.size}`);
    size.title = `${n.size} mm nozzle`;
    const nm = E('div', 'nm');
    nm.append(E('small', 'fd-sid', n.id + ' '), `${n.size} mm`);
    const kind = nozzleType(n);
    if (kind) nm.append(E('small', '', ` · ${kind}`));
    if (n.installed) {
        const b = E('span', 'fd-badge', 'On');
        b.title = 'On the printer now';
        nm.appendChild(b);
    }
    if (n.note) nm.appendChild(E('span', 'fd-badge idle', n.note));
    const rt = E('div', 'rt');
    rt.append(n.prints ? `${n.prints} print${n.prints === 1 ? '' : 's'}` : 'unused', E('small', '', n.print_s ? hrs(n.print_s) : ''));
    const sub = E('div', 'sub');
    const cur = (n.installs || []).find(x => !x.to);
    const bits = [];
    if (cur) bits.push(`on since ${day(cur.from)}`);
    if (n.prints) bits.push(`${grams(n.used_g)} through it`, `last ${day(n.last_used)}`);
    else if (!cur) bits.push('not used yet');
    if (n.retired) bits.push(`retired ${day(n.retired)}`);
    sub.appendChild(E('span', '', bits.join(' · ')));
    row.title = [`${n.id} · ${n.size} mm${kind ? ` · ${kind}` : ''}`, [n.shop, n.bought].filter(Boolean).join(' '),
                 ...(n.installs || []).map(x => `On: ${day(x.from)} – ${x.to ? day(x.to) : 'now'}`)].filter(Boolean).join('\n');
    row.append(size, nm, rt, sub);
    return row;
}

// ---------------------------------------------------------------- orders (2.8)

const SYM = {EUR: '€', USD: '$', GBP: '£'};
const cash = (v, cur) => v === null || v === undefined || isNaN(v) ? '—'
    : SYM[cur] ? `${SYM[cur]}${Number(v).toFixed(2)}` : cur ? `${Number(v).toFixed(2)}${NB}${cur}` : money(v);
const KIND_LABEL = {filament: 'Filament', printer: 'Printer', hotend: 'Hotend', accessory: 'Accessory', part: 'Part', other: 'Other'};

function orderRow(o) {
    const d = E('details', 'fd-order');
    const s = E('summary');
    const nm = E('span', 't');
    nm.append(E('b', '', o.shop), ' ', E('small', '', day(o.placed)));
    const st = E('span', 'fd-badge' + (o.status === 'arrived' ? '' : ' idle'),
                 o.status === 'arrived' ? `arrived ${day(o.arrived)}` : o.status === 'cancelled' ? 'cancelled' : 'on the way');
    nm.appendChild(st);
    const paid = o.charged;
    const rt = E('span', 'rt', cash(paid, o.currency));
    if (o.rate) rt.appendChild(E('small', '', money(o.paid_local)));
    s.append(nm, rt);
    d.appendChild(s);

    const t = E('table', 'fd-table fd-olines');
    const head = E('tr');
    for (const h of ['Item', 'Qty', 'Each', 'Line', 'Landed']) head.appendChild(E('th', '', h));
    t.appendChild(head);
    for (const x of o.lines) {
        const tr = E('tr');
        const td = E('td');
        td.append(short(x.product));
        if (x.kind !== 'filament') td.append(' ', E('span', 'fd-badge idle', KIND_LABEL[x.kind] || x.kind));
        if (x.gift) td.append(' ', E('span', 'fd-badge', 'gift'));
        if (x.refill) td.append(' ', E('span', 'fd-badge idle', 'refill'));
        const subl = [x.variant, (x.spools || []).join(' '), (x.nozzles || []).join(' '), x.note].filter(Boolean).join(' · ');
        if (subl) td.append(E('br'), E('small', '', subl));
        const each = E('td', '', cash(x.each, o.currency));
        if (x.list !== undefined && x.list !== null && x.list > x.price) {
            each.append(E('br'), E('small', 'fd-was', cash(x.list / x.qty, o.currency)));
        }
        const landed = E('td', '', money(x.landed));
        if (x.landed_per_kg) landed.append(E('br'), E('small', '', `${money(x.landed_per_kg)}/kg`));
        tr.append(td, E('td', '', String(x.qty)), each, E('td', '', cash(x.price, o.currency)), landed);
        t.appendChild(tr);
    }
    d.appendChild(t);

    const sum = E('div', 'fd-osum');
    const add = (label, v, neg) => {
        if (v === null || v === undefined) return;
        const r = E('div');
        r.append(E('span', '', label), E('span', '', (neg && v ? '−' : '') + cash(v, o.currency)));
        sum.appendChild(r);
    };
    const late = o.discount_after_total;      // invoice for the full amount, discount at payment
    add('Subtotal', o.subtotal);
    if (!late) add('Discount', o.discount, true);
    add('Shipping', o.shipping);
    if (!late) add('Credit', o.credit, true);
    add(`VAT${o.vat_rate ? ` ${o.vat_rate}%` : ''}${o.vat_included === false ? '' : ' (included)'}`, o.vat);
    add('Total', o.total);
    if (late) { add('Discount', o.discount, true); add('Credit', o.credit, true); }
    if (o.paid !== undefined && o.paid !== o.total) add('Paid', o.paid);
    d.appendChild(sum);
    const facts = [o.order_no ? `Order ${o.order_no}` : null, `placed ${new Date(o.placed).toLocaleString([], o.placed.length > 10
                       ? {day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit'} : {day: 'numeric', month: 'short', year: 'numeric'})}`,
                   o.rate ? `1 ${o.currency} = ${o.rate} ${CUR}${o.rate_note ? ` (${o.rate_note})` : ''}` : null,
                   `${o.pieces} item${o.pieces === 1 ? '' : 's'}${o.kg ? ` · ${o.kg} kg filament` : ''}`, o.note].filter(Boolean);
    d.appendChild(E('div', 'fd-note', facts.join(' · ')));
    for (const w of o.warnings || []) d.appendChild(E('div', 'fd-note fd-warn', `Doesn't add up: ${w}`));
    return d;
}

function ordersCard(r) {
    const list = (r.orders && r.orders.orders) || [];
    if (!list.length) return null;
    const box = E('div');
    for (const o of list) box.appendChild(orderRow(o));
    return card(`Orders · ${list.length}`, box, E('div', 'fd-note',
        `Prices as on the receipt, in the shop's currency. Landed = the line's share of what was paid in the end (shipping and credits spread by price), in ${CUR}.`));
}

function pastPrices(r) {
    const list = (r.orders && r.orders.prices) || [];
    if (!list.length) return null;
    const box = E('div', 'fd-list');
    for (const p of list) {
        const b = p.buys[0];
        const row = E('div');
        const t = E('span', 't', short(p.product));
        t.title = p.buys.map(x => `${day(x.placed)} ${x.shop}: ${cash(x.each, x.currency)}${x.list_each ? ` (list ${cash(x.list_each, x.currency)})` : ''}`
                                  + ` = ${money(x.landed_each)} landed${x.qty > 1 ? ` · ×${x.qty}` : ''}`).join('\n');
        const older = p.buys.slice(1, 3).map(x => `${cash(x.each, x.currency)} ${day(x.placed)}`).join(' · ');
        row.append(t, E('small', '', older ? `before: ${older}` : `${b.shop} · ${day(b.placed)}`), E('b', '', cash(b.each, b.currency)));
        box.appendChild(row);
    }
    return card('Past prices', box, E('div', 'fd-note', 'What one piece cost in the latest order (hover for every order). Gifts are left out.'));
}
