const $ = id => document.getElementById(id);

// ---------------------------------------------------------------- helpers

const ACTIVE = ['running', 'prepare', 'init', 'slicing', 'pause'];
const nice = s => (s || '').replace(/_/g, ' ').replace(/^\w/, c => c.toUpperCase());
const num = v => (v === null || v === undefined || v === '' || isNaN(Number(v))) ? null : Number(v);
const el = (tag, cls, text) => {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = text;
    return e;
};
const toDate = iso => { if (!iso) return null; const d = new Date(iso); return isNaN(d) ? null : d; };
const clock = d => d ? d.toLocaleTimeString([], {hour: '2-digit', minute: '2-digit', hour12: false}) : null;
const dayClock = d => {
    if (!d) return null;
    const now = new Date();
    if (now.toDateString() === d.toDateString()) return `Today ${clock(d)}`;
    const y = new Date(now); y.setDate(now.getDate() - 1);
    if (y.toDateString() === d.toDateString()) return `Yesterday ${clock(d)}`;
    return `${d.toLocaleDateString([], {day: 'numeric', month: 'short'})} ${clock(d)}`;
};
// Short for the queue's per-plate "done ~": the time today, else the weekday too (Fri 08:40).
const weekClock = d => d && new Date().toDateString() === d.toDateString() ? clock(d)
    : d ? `${d.toLocaleDateString([], {weekday: 'short'})} ${clock(d)}` : null;
const duration = mins => {
    if (mins === null || mins === undefined || mins < 0) return null;
    mins = Math.round(mins);
    return mins >= 60 ? `${Math.floor(mins / 60)} h ${mins % 60} min` : `${mins} min`;
};
const NBSP = ' ';
const money = (v, cur) => v === null || v === undefined ? null : `${v.toFixed(2)}${NBSP}${cur || ''}`.trim();
const grams = g => g === null || g === undefined ? null : g >= 1000 ? `${(g / 1000).toFixed(2)}${NBSP}kg` : `${Math.round(g)}${NBSP}g`;
const pct = v => num(v) !== null ? `${Math.round(num(v))}%` : null;

function rows(box, list) {
    box.replaceChildren();
    for (const [label, value, cls] of list) {
        const r = el('div', 'row');
        const b = el('b', cls || '', value === null || value === undefined || value === '' ? '—' : value);
        r.append(el('span', '', label), b);
        box.appendChild(r);
    }
}

// The nozzle recorded as on the printer (2.2: tracked by id, the Filament drawer
// lists them); the printer's own reading only when nothing is recorded, as it glitches.
function nozzleText(s, nz) {
    const n = (s.nozzle_info || {}).installed;
    if (!n) return [nz ? `${nz} mm` : null, s.nozzle_type ? nice(s.nozzle_type) : null].filter(Boolean).join(' · ');
    const t = [`${n.size} mm`, n.type ? nice(n.type) : null, n.flow === 'high_flow' ? 'High flow' : null, n.id].filter(Boolean).join(' · ');
    const says = [nz ? `${nz} mm` : null, s.nozzle_type ? nice(s.nozzle_type).toLowerCase() : null].filter(Boolean).join(' ');
    return (s.nozzle_info || {}).mismatch ? `${t} (printer reports ${says || 'something else'})` : t;
}

// ---------------------------------------------------------------- video

customElements.whenDefined('video-stream').then(() => {
    const video = document.createElement('video-stream');
    video.mode = 'mse,hls';   // no WebRTC: it can't pass through the tunnel
    video.media = 'video';
    $('video').appendChild(video);
    video.src = new URL('api/ws?src=printer', location.href);
    // LIVE badge only while frames actually arrive.
    setInterval(() => {
        const v = video.querySelector('video');
        const playing = v && v.readyState >= 2 && !v.paused && v.videoWidth > 0;
        $('live').hidden = !playing;
        $('camoff').style.display = playing ? 'none' : '';
    }, 1000);
});
$('cam').addEventListener('click', () => $('cam').classList.toggle('full'));

// ---------------------------------------------------------------- lightbox

const lb = $('lb');
function openLightbox(src, title, link, sub) {
    $('lbimg').src = src;
    $('lbtitle').textContent = title || '';
    $('lbsub').textContent = sub || '';
    $('lblink').hidden = !link;
    if (link) $('lblink').href = link;
    lb.hidden = false;
}
lb.addEventListener('click', e => { if (e.target !== $('lblink')) lb.hidden = true; });
document.addEventListener('keydown', e => {
    if (e.key === 'Escape') { lb.hidden = true; $('cam').classList.remove('full'); }
});

let lastCover = null, lastStatus = {};
$('thumb').addEventListener('click', () => {
    const job = jobInfo(lastStatus);
    if (lastCover) openLightbox(`api/cover?v=${encodeURIComponent(lastCover)}`, nice(lastStatus.task_name), job.makerworld, job.profile);
});

// ---------------------------------------------------------------- status

const STATUS = {
    running: ['Printing', ''], prepare: ['Preparing', ''], init: ['Starting', ''], slicing: ['Slicing', ''],
    pause: ['Paused', 'pause'], finish: ['Finished', 'idle'], failed: ['Failed', 'fail'],
    idle: ['Idle', 'idle'], offline: ['Offline', 'fail'],
};

function renderSteps(s) {
    const st = s.print_status;
    const printing = st === 'running' && (!s.current_stage || s.current_stage === 'printing');
    let state;   // index of the current step: 0 prepare, 1 print, 2 done
    if (st === 'finish') state = 3;
    else if (printing || st === 'pause') state = 1;
    else if (ACTIVE.includes(st)) state = 0;
    else state = -1;
    const box = $('steps');
    box.replaceChildren();
    ['Prepare', 'Print', 'Done'].forEach((label, i) => {
        let cls = '';
        if (i < state) cls = 'done';
        else if (i === state) cls = 'now' + (st === 'pause' ? ' paused' : '');
        if (st === 'failed' && i === 1) cls = 'now fail';
        if (st === 'failed' && i === 0) cls = 'done';
        const step = el('div', 'step ' + cls);
        step.append(el('i', '', cls.startsWith('done') ? '✓' : (cls.includes('fail') ? '✕' : String(i + 1))), label);
        box.appendChild(step);
    });
    $('substage').textContent = ACTIVE.includes(st) ? nice(s.current_stage || '') : '';
}

// The AMS colour is #RRGGBBAA. AA below ~F0 = translucent filament; Bambu sends clear
// (e.g. PETG Translucent) as #00000000, black with no alpha, so that gets a pale glass tint.
function filamentLook(raw) {
    const m = /^#([0-9a-f]{6})([0-9a-f]{2})?/i.exec(raw || '');
    if (!m) return {color: '#888888', clear: false};
    const a = m[2] ? parseInt(m[2], 16) : 255;
    if (a >= 0xf0) return {color: `#${m[1]}`, clear: false};
    const rgb = m[1].toLowerCase();
    // No tint (or black with no alpha): show it as frosted clear.
    const color = a < 0x20 || rgb === '000000' ? '#dce6ee' : `#${rgb}`;
    return {color, clear: true, alpha: String(Math.max(0.28, Math.min(0.6, a / 255)).toFixed(2))};
}

// pct: the spool's ledger % (Printer Share's own count); without a known
// spool the AMS reading (RFID) is drawn, else a "?".
function spoolSvg(t, pct = null) {
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('width', '54'); svg.setAttribute('height', '62'); svg.setAttribute('viewBox', '0 0 54 62');
    const rect = (x, y, w, h, attrs) => {
        const r = document.createElementNS(ns, 'rect');
        Object.entries({x, y, width: w, height: h, ...attrs}).forEach(([k, v]) => r.setAttribute(k, v));
        svg.appendChild(r);
    };
    rect(2, 2, 50, 6, {rx: 3, fill: '#3a3b41'});
    rect(2, 54, 50, 6, {rx: 3, fill: '#3a3b41'});
    rect(9, 9, 36, 44, {rx: 4, fill: '#2a2b30'});
    const fil = filamentLook(t.color);
    const color = fil.color;
    const r = pct !== null && pct !== undefined ? pct : num(t.remain);
    if (!t.empty) {
        if (r !== null && r >= 0) {
            const h = Math.max(3, Math.round(44 * Math.min(100, r) / 100));
            if (fil.clear) {
                // Translucent filament: the core shows through a glassy fill with an outline
                // and a light streak, so it doesn't read as black (the AMS sends #00000000).
                rect(23, 53 - h, 8, h, {fill: '#15161a'});
                rect(9, 53 - h, 36, h, {rx: 4, fill: color, opacity: fil.alpha});
                rect(9.5, 53.5 - h, 35, h - 1, {rx: 4, fill: 'none', stroke: color, 'stroke-opacity': '.85'});
                if (h > 12) {
                    rect(13, 56 - h, 4, h - 6, {rx: 2, fill: '#fff', opacity: '.35'});
                    rect(37, 56 - h, 2, h - 6, {rx: 1, fill: '#fff', opacity: '.18'});
                }
            } else rect(9, 53 - h, 36, h, {rx: 4, fill: color});
        } else {
            // No RFID: amount unknown, dashed outline with a "?"
            rect(9, 9, 36, 44, {rx: 4, fill: color, opacity: '.45'});
            rect(9.5, 9.5, 35, 43, {rx: 4, fill: 'none', stroke: color, 'stroke-dasharray': '3 3'});
            const q = document.createElementNS(ns, 'text');
            Object.entries({x: 27, y: 36, 'text-anchor': 'middle', 'font-size': 15, 'font-weight': 700, fill: '#fff', opacity: '.85'})
                .forEach(([k, v]) => q.setAttribute(k, v));
            q.textContent = '?';
            svg.appendChild(q);
        }
    }
    rect(23, 9, 8, 44, {fill: '#0003'});
    return svg;
}

function renderAms(s) {
    const box = $('spools');
    box.replaceChildren();
    const trays = ['tray_1', 'tray_2', 'tray_3', 'tray_4'].map((k, i) => ({label: `A${i + 1}`, t: s[k]})).filter(x => x.t);
    if (s.tray_ext && !s.tray_ext.empty) trays.push({label: 'Ext', t: s.tray_ext});
    box.classList.toggle('five', trays.length > 4);
    for (const {label, t} of trays) {
        const sp = el('div', 'spool' + (t.active ? ' active' : '') + (t.empty ? ' empty' : ''));
        if (t.active) sp.appendChild(el('div', 'tag', 'IN USE'));
        const info = ((s.spools || {}).slots || {})[label];
        const pend = ((s.spools || {}).pending || {})[label];
        const led = info && info.pct !== null && info.pct !== undefined ? info.pct : null;
        sp.appendChild(spoolSvg(t, led));
        const name = t.empty ? 'Empty' : (t.type || t.name || '?');
        const full = t.empty ? 'Empty' : (t.name || t.type || '');
        const nm = el('div', 'nm', (t.name || '').startsWith('Bambu ') ? t.name.replace('Bambu ', '') : name);
        nm.title = full;
        const r = num(t.remain);
        let pc = '', pcTitle = '', hint = null;
        if (!t.empty) {
            if (pend) {
                pc = 'Which spool?';
                pcTitle = 'A new spool: say which one it is below the AMS';
            } else if (led !== null) {
                pc = `${led}% · ${grams(info.left_g)}`;
                pcTitle = `Spool ${info.id}: full weight minus what the print history used from it (and any weighing).`
                    + (info.ams_pct !== null && info.ams_pct !== undefined ? ` The AMS reads ${info.ams_pct}% (RFID, only a hint).` : '');
                if (info.ams_gap) hint = `AMS says ${info.ams_pct}%`;
            } else if (r !== null && r >= 0) {
                pc = `${r}%`;
                pcTitle = 'Read by the AMS from the spool\'s RFID tag (spool not known yet)';
            } else pc = 'No RFID';
        }
        const pcEl = el('div', 'pc' + (pend ? ' warn' : ''), pc);
        if (pcTitle) pcEl.title = pcTitle;
        const slotEl = el('div', 'slot', label);
        if (info && info.id) {
            slotEl.append(el('span', 'sid', ` · ${info.id}`));
            slotEl.title = `Spool ${info.id}${info.product ? ': ' + info.product : ''}${info.guessed ? ' (guessed from the tray settings)' : ''}`;
        }
        if (info && info.bambu) {
            const b = info.bambu;
            slotEl.title += `\nIn Bambu: ${b.preset || '?'}${b.rgb ? `, colour R ${b.rgb[0]} G ${b.rgb[1]} B ${b.rgb[2]} (#${b.hex})` : ''}`
                + (b.ok ? ' (set)' : '');
        }
        if (!t.empty && can('spools.manage')) {
            slotEl.classList.add('pick');
            slotEl.title = (slotEl.title ? slotEl.title + '\n' : '') + 'Click: say which spool is in this slot';
            slotEl.onclick = () => openSlotMenu(label, info);
        }
        sp.append(slotEl, nm, pcEl);
        if (hint) {
            const h = el('div', 'amsh', hint);
            h.title = 'The AMS reading differs by more than 10 points from what the print history says is left. '
                + 'The AMS resets its estimate when it re-reads a tag (e.g. after a restart), so the history count is shown.';
            sp.appendChild(h);
        }
        box.appendChild(sp);
    }
    renderBambu((s.spools || {}).slots);
    const foot = $('amsfoot');
    foot.replaceChildren();
    const idx = num(s.ams_humidity_index), hum = num(s.ams_humidity), at = num(s.ams_temp);
    if (idx !== null) foot.appendChild(el('span', '', `Humidity ${idx}/5${hum !== null ? ` · ${Math.round(hum)}%` : ''}`));
    else if (hum !== null) foot.appendChild(el('span', '', `Humidity ${Math.round(hum)}%`));
    if (at !== null) foot.appendChild(el('span', '', `${at.toFixed(1)}°C`));
}

// 2.12.1: a spool without RFID only counts as itself while its tray shows its
// filament and colour, which someone sets in Bambu (printer screen, Handy or
// Studio). Bambu's colour picker takes R, G, B, so both are shown.
let bambuKey = null;
function renderBambu(slots) {
    const box = $('bambuset');
    const list = can('spools.manage') ? Object.entries(slots || {}).filter(([, i]) => i.bambu && i.bambu.ok === false) : [];
    const key = JSON.stringify(list);
    if (key === bambuKey) return;
    bambuKey = key;
    box.replaceChildren();
    box.hidden = !list.length;
    for (const [slot, i] of list) {
        const b = i.bambu;
        const w = el('div', 'swap bset');
        const q = el('div', 'swq');
        q.append(`${slot} · ${i.id}: set this ${slot === 'Ext' ? 'external spool' : 'tray'} in Bambu (printer, Handy or Studio) to `);
        q.appendChild(el('b', '', b.preset || 'its filament'));
        if (b.rgb) {
            q.append(', colour');
            const sw = el('span', 'sw');
            sw.style.background = `#${b.hex}`;
            q.appendChild(sw);
            q.appendChild(el('b', 'rgb', `R ${b.rgb[0]} · G ${b.rgb[1]} · B ${b.rgb[2]}`));
            q.append(` (#${b.hex})`);
        }
        q.append(`, so its prints keep counting to ${i.id}.`);
        w.appendChild(q);
        box.appendChild(w);
    }
}

// Slot menu (2.12.1, spools.manage): click a slot's label to say which spool
// went in, or that it came out. Kept outside the AMS grid, which the poll rebuilds.
let slotMenuFor = null;
function closeSlotMenu() {
    slotMenuFor = null;
    const box = $('slotmenu');
    box.replaceChildren();
    box.hidden = true;
}

async function openSlotMenu(slot, info) {
    if (slotMenuFor === slot) { closeSlotMenu(); return; }
    slotMenuFor = slot;
    const box = $('slotmenu');
    box.replaceChildren(el('div', 'swap smenu', 'Loading the spools…'));
    box.hidden = false;
    let list;
    try {
        const r = await fetch('api/spool', {cache: 'no-store'});
        if (!r.ok) throw new Error(await r.text());
        list = (await r.json()).spools || [];
    } catch (e) {
        if (slotMenuFor === slot) box.replaceChildren(el('div', 'swap smenu', `Could not load the spools: ${String(e.message || e).slice(0, 120)}`));
        return;
    }
    if (slotMenuFor !== slot) return;
    const here = info && info.id;
    const w = el('div', 'swap smenu');
    w.appendChild(el('div', 'swq', here ? `${slot} holds ${here}. Another spool went in?` : `${slot}: which spool went in?`));
    const row = el('div', 'swa');
    const sel = el('select');
    sel.appendChild(new Option('Pick the spool…', ''));
    for (const sp of list) {
        if (sp.id === here) continue;
        const where = sp.slot ? ` (now in ${sp.slot})` : sp.state === 'open' ? '' : ` (${String(sp.state).replace('_', ' ')})`;
        sel.appendChild(new Option(`${sp.id} ${sp.product || '?'}${where}`, sp.id));
    }
    sel.onchange = () => {
        if (!sel.value) return;
        if (confirm(`${slot}: ${sel.options[sel.selectedIndex].text}. Save?`)) slotOp({op: 'load', spool: sel.value, slot}, row);
        else sel.value = '';
    };
    row.appendChild(sel);
    if (here) {
        const out = el('button', 'btn ghost', `${here} came out`);
        out.title = 'Taken out and back in storage (not used up)';
        out.onclick = () => { if (confirm(`${here} came out of ${slot} and is back in storage?`)) slotOp({op: 'unload', slot}, row); };
        row.appendChild(out);
    }
    const c = el('button', 'btn ghost', 'Close');
    c.onclick = closeSlotMenu;
    row.appendChild(c);
    w.appendChild(row);
    box.replaceChildren(w);
}

async function slotOp(body, row) {
    const ctl = row.querySelectorAll('button, select');
    ctl.forEach(x => { x.disabled = true; });
    try {
        const r = await fetch('api/spool', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
        if (!r.ok) {
            alert(`Not saved: ${(await r.text()).slice(0, 200)}`);
            ctl.forEach(x => { x.disabled = false; });
            return;
        }
    } catch (e) {
        alert('Not saved (no connection).');
        ctl.forEach(x => { x.disabled = false; });
        return;
    }
    closeSlotMenu();
    bambuKey = null;
    swapKey = null;
    poll();
}

// Swap questions (2.3): spool/nozzle changes the app made on its own, for
// someone with spools.manage to confirm or correct (also pushed to the phone,
// whose "Other…" button opens /#swap-<id>). Rebuilt only when they change, so
// an open dropdown isn't reset by the 5 s poll.
let swapKey = null;
function renderSwaps(list) {
    const box = $('swaps');
    list = can('spools.manage') ? (list || []) : [];
    const key = JSON.stringify(list);
    if (key === swapKey) return;
    swapKey = key;
    box.replaceChildren();
    box.hidden = !list.length;
    for (const q of list) {
        const w = el('div', 'swap');
        w.id = `swap-${q.id}`;
        w.appendChild(el('div', 'swq', q.text));
        const row = el('div', 'swa');
        for (const o of q.options || []) {
            const b = el('button', 'btn', o.label);
            b.onclick = () => answerSwap(q.id, o.value, row);
            row.appendChild(b);
        }
        if ((q.choices || []).length) {
            const sel = el('select');
            sel.appendChild(new Option(q.options.length ? 'Another spool…' : 'Pick the spool…', ''));
            for (const c of q.choices) sel.appendChild(new Option(c.label, c.value));
            sel.onchange = () => {
                if (!sel.value) return;
                if (confirm(`${q.slot}: ${sel.options[sel.selectedIndex].text}. Save?`)) answerSwap(q.id, sel.value, row);
                else sel.value = '';
            };
            row.appendChild(sel);
        }
        if (q.kind !== 'nozzle') {
            const d = el('button', 'btn ghost', 'Dismiss');
            d.title = 'Leave it as the app has it and stop asking';
            d.onclick = () => answerSwap(q.id, 'dismiss', row);
            row.appendChild(d);
        }
        w.appendChild(row);
        box.appendChild(w);
    }
    if (location.hash.startsWith('#swap-')) {
        const t = document.getElementById(location.hash.slice(1));
        history.replaceState(null, '', location.pathname + location.search);
        if (t) { t.classList.add('hl'); t.scrollIntoView({block: 'center', behavior: 'smooth'}); }
    }
}

async function answerSwap(id, answer, row) {
    row.querySelectorAll('button, select').forEach(x => { x.disabled = true; });
    try {
        const resp = await fetch('api/swap', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                              body: JSON.stringify({id, answer})});
        if (!resp.ok) alert(`Not saved: ${(await resp.text()).slice(0, 200)}`);
    } catch (e) {
        alert('Not saved (no connection).');
    }
    swapKey = null;
    poll();
}

function tempText(id, now, target) {
    const b = $(id);
    b.replaceChildren();
    const n = num(now), t = num(target);
    if (n === null) { b.textContent = '—'; return; }
    b.append(String(Math.round(n)));
    b.appendChild(el('small', '', t ? ` / ${Math.round(t)}°C` : '°C'));
}

// Profile and MakerWorld link of the job on screen: the running cloud task,
// or the history entry that started at the same time (finished job).
function jobInfo(s) {
    const start = toDate(s && s.start_time);
    if (!start || !historyData) return {};
    const near = iso => toDate(iso) && Math.abs(toDate(iso) - start) <= 600000;
    const cur = historyData.current;
    if (cur && near(cur.start)) return {profile: cur.profile, makerworld: cur.makerworld};
    const e = (historyData.entries || []).find(x => near(x.start));
    return e ? {profile: e.profile, makerworld: e.makerworld} : {};
}

// Who is looking and what they may change (from /api/status "me"; the server
// checks every change anyway, this only hides the buttons they can't use).
let ME = null, meKey = '';
const can = p => !!(ME && (ME.perms || []).includes(p));
function applyMe(me) {
    if (!me) return;
    const key = JSON.stringify(me);
    if (key === meKey) return;
    meKey = key; ME = me;
    const a = $('me-link');
    if (a) {
        a.querySelector('span').textContent = me.name || 'Account';
        a.title = `${me.name} (${me.role_label}): your account${can('users.manage') ? ', users and activity' : ' and devices'}`;
    }
    $('qadd').style.display = can('queue.edit') ? '' : 'none';
    $('qfilebtn').hidden = !can('queue.upload');
    if (lastQueue) renderQueue();
    if (historyData) { if (editing) closeNote(false); renderHistory(); }
}

// Live countdown next to the %: ticks every second towards the end time
// (the stable end-time helper, minute-precise), or from the printer's
// remaining time when there is none. Paused: frozen at what is left.
let cdTarget = null, cdPaused = null, cdHoursSeen = null, cdTimer = null;
function setCountdown(s, end, hours) {
    const running = ['running', 'prepare', 'init', 'slicing'].includes(s.print_status) && s.online === 'on';
    cdPaused = s.print_status === 'pause' && hours !== null ? hours * 3600000 : null;
    if (running && end) cdTarget = end.getTime();
    else if (running && hours !== null) {
        // No end helper: restart from the remaining time only when it changes.
        if (hours !== cdHoursSeen || cdTarget === null) cdTarget = Date.now() + hours * 3600000;
    } else cdTarget = null;
    cdHoursSeen = hours;
    tickCountdown();
    if ((cdTarget !== null || cdPaused !== null) && !cdTimer) cdTimer = setInterval(tickCountdown, 1000);
    else if (cdTarget === null && cdPaused === null && cdTimer) { clearInterval(cdTimer); cdTimer = null; }
}
function tickCountdown() {
    const cd = $('cd');
    const ms = cdPaused !== null ? cdPaused : cdTarget !== null ? cdTarget - Date.now() : null;
    cd.hidden = ms === null;
    if (ms === null) return;
    const sec = Math.max(0, Math.round(ms / 1000));
    const h = Math.floor(sec / 3600), m = Math.floor(sec / 60) % 60, ss = String(sec % 60).padStart(2, '0');
    cd.className = 'cd' + (cdPaused !== null ? ' pause' : sec === 0 ? ' soon' : '');
    // The end time is only minute-precise: at 0 the print is still finishing.
    cd.textContent = sec === 0 && cdPaused === null ? 'any moment' : h ? `${h}:${String(m).padStart(2, '0')}:${ss}` : `${m}:${ss}`;
    cd.title = cdPaused !== null ? 'Paused: time left when it resumes' : 'Time left (live, from the printer’s estimate)';
    // Digits are tabular, so the width only changes with the number of characters.
    const key = `${cd.className}|${cd.textContent.length}|${cd.parentElement.clientWidth}`;
    if (key !== cdFitKey) { cdFitKey = key; fitCountdown(cd); }
}
// As large as the space between the % and the layers allows (max 96 px).
let cdFitKey = '';
function fitCountdown(cd) {
    if (cd.classList.contains('soon')) { cd.style.fontSize = ''; return; }
    cd.style.fontSize = '100px';
    const room = cd.clientWidth, need = cd.scrollWidth;
    cd.style.fontSize = room && need ? `${Math.max(18, Math.min(96, Math.floor(100 * room / need) - 1))}px` : '';
}

function render(s) {
    lastStatus = s;
    applyMe(s.me);
    $('name').textContent = s.printer_name || 'Printer';
    const online = s.online === 'on';
    $('dot').className = 'dot ' + (online ? 'on' : 'off');
    const active = ACTIVE.includes(s.print_status);
    let [label, chipCls] = STATUS[s.print_status] || [nice(s.print_status) || 'Unknown', 'idle'];
    if (s.error === 'on') [label, chipCls] = ['Error', 'fail'];
    $('conn').textContent = online ? label : 'Offline';

    $('task').textContent = s.task_name ? nice(s.task_name) : 'No print';
    const job = jobInfo(s);
    $('profile').textContent = job.profile || '';
    $('profile').hidden = !job.profile;
    const chip = $('chip');
    chip.className = 'chip ' + chipCls;
    chip.textContent = s.print_status === 'running' && s.current_stage && s.current_stage !== 'printing'
        ? nice(s.current_stage) : label;

    const p = Math.max(0, Math.min(100, num(s.progress) ?? 0));
    $('pct').textContent = `${p}%`;
    $('bar').style.width = `${p}%`;
    const layer = num(s.layer), total = num(s.total_layers);
    $('layers').textContent = layer !== null && total ? `Layer ${layer} / ${total}` : '';

    const start = toDate(s.start_time);
    // Finished: the raw end_time sensor glitches to the start time, so prefer
    // the history entry's end; use the raw one only when it is clearly later.
    const histEnd = () => {
        const e = start && historyData && (historyData.entries || [])
            .find(x => toDate(x.start) && Math.abs(toDate(x.start) - start) <= 600000);
        return e ? (toDate(e.end) || (e.duration ? new Date(toDate(e.start).getTime() + e.duration * 1000) : null)) : null;
    };
    const rawEnd = toDate(s.end_time_raw);
    const end = toDate(s.end_time) || (s.print_status === 'finish'
        ? (histEnd() || (rawEnd && start && rawEnd - start > 120000 ? rawEnd : null)) : null);
    const hours = num(s.remaining_hours);
    const left = active && hours !== null ? duration(hours * 60) : null;
    // Started (left) · time left (centre) · ends (right).
    const startEl = $('started'), leftEl = $('left'), endsEl = $('ends');
    startEl.replaceChildren(); leftEl.replaceChildren(); endsEl.replaceChildren();
    const shown = active || s.print_status === 'finish' || s.print_status === 'failed';
    const today = d => d && d.toDateString() === new Date().toDateString();
    const when = d => today(d) ? clock(d) : dayClock(d);
    if (start && shown) startEl.append('Started ', el('b', '', when(start)));
    if (left) leftEl.append(el('b', '', left), ' left');
    else if (s.print_status === 'finish' && start && end && end > start) leftEl.append('took ', el('b', '', duration((end - start) / 60000)));
    if (active && end) endsEl.append('Ends ', el('b', '', when(end)));
    else if (s.print_status === 'finish' && end) endsEl.append('Finished ', el('b', '', when(end)));
    setCountdown(s, end, hours);
    renderSteps(s);
    renderPlate(s, active);
    renderWash(s.plate_wash, active);
    // The queue's Print buttons depend on these; redraw it when they change.
    const a = s.autostart || {};
    const qkey = [s.plate_clear, s.print_status, s.online, a.on, a.waiting, (a.countdown || {}).item].join('|');
    if (qkey !== lastQKey) {
        lastQKey = qkey;
        if (lastQueue) lastQueue.autostart = a;
        if (a.countdown) pollQueue(); else renderQueue();
    }

    tempText('tn', s.nozzle, s.nozzle_target);
    tempText('tb', s.bed, s.bed_target);
    tempText('tc', s.chamber);
    const watts = num(s.power), tp = $('tp');
    tp.replaceChildren();
    if (watts === null) tp.textContent = '—';
    else tp.append(String(Math.round(watts)), el('small', '', ' W'));
    // AMS tile: humidity, then the AMS temperature.
    const hum = num(s.ams_humidity), amsT = num(s.ams_temp), ta = $('ta');
    ta.replaceChildren();
    if (hum === null && amsT === null) ta.textContent = '—';
    else {
        if (hum !== null) ta.append(String(Math.round(hum)), el('small', '', '%'));
        if (amsT !== null) ta.append(el('small', 'sep', hum !== null ? ' · ' : ''), el('small', '', `${amsT.toFixed(1)}°C`));
    }

    renderAms(s);
    renderSwaps(s.swaps);

    // Job card
    let elapsed = null;
    if (start) elapsed = duration((((active || !end) ? new Date() : end) - start) / 60000);
    const speed = s.speed || {};
    const mod = num(speed.modifier);
    const w = num(s.weight), l = num(s.length);
    // Per-filament prices from the running cloud task when the history has
    // it for this job; otherwise the flat price per kg.
    const cur = historyData && historyData.current;
    const sameJob = cur && start && toDate(cur.start) && Math.abs(toDate(cur.start) - start) <= 600000;
    // Finished job: the history entry has the real (per-spool) cost.
    const past = !sameJob && start && historyData
        ? (historyData.entries || []).find(x => toDate(x.start) && Math.abs(toDate(x.start) - start) <= 600000) : null;
    const cost = sameJob && num(cur.cost) !== null ? num(cur.cost)
        : past && num(past.cost) !== null ? num(past.cost)
        : w !== null && num(s.price_per_kg) ? w / 1000 * num(s.price_per_kg) : null;
    const nz = num(s.nozzle_size);
    // Short facts next to the preview (the Job card below has the full list).
    const facts = $('facts');
    facts.replaceChildren();
    const fact = (...parts) => { const d = el('div'); d.append(...parts); facts.appendChild(d); };
    const costText = money(cost, (sameJob || past) ? historyData.currency : s.currency);
    if (w !== null) fact(el('b', '', `${Math.round(w)} g`), ...(costText ? [' · ', el('b', '', costText)] : []));
    if (active && elapsed) fact('Running ', el('b', '', elapsed));
    rows($('jobrows'), [
        ['Started', start ? dayClock(start) : null],
        ['Elapsed', elapsed],
        ['Filament', [w !== null ? `${Math.round(w)} g` : null, l !== null ? `${l.toFixed(1)} m` : null].filter(Boolean).join(' · ')],
        ['Cost', money(cost, (sameJob || past) ? historyData.currency : s.currency)],
        ['Speed', speed.state ? `${nice(speed.state)}${mod ? ` (${mod}%)` : ''}` : null],
        ['Plate', s.bed_type ? nice(s.bed_type) : null],
        ['Nozzle', nozzleText(s, nz)],
        ['Skipped objects', s.skipped],
    ]);

    // Printer card
    const wifi = num(s.wifi);
    const hms = s.hms || {};
    const count = num(hms.Count) ?? 0;
    rows($('prows'), [
        ['Part fan', pct(s.fan_part)],
        ['Aux fan', pct(s.fan_aux)],
        ['Chamber fan', pct(s.fan_chamber)],
        ['Heatbreak fan', pct(s.fan_heatbreak)],
        ['Door', s.door === 'on' ? 'Open' : s.door === 'off' ? 'Closed' : null, s.door === 'on' ? 'warn' : ''],
        ['Light', s.light === 'on' ? 'On' : s.light === 'off' ? 'Off' : null],
        ['Timelapse', s.timelapse === 'on' ? 'Recording' : s.timelapse === 'off' ? 'Off' : null],
        ['Wi-Fi', wifi !== null ? `${wifi} dBm` : null, wifi === null ? '' : wifi >= -60 ? 'ok' : wifi >= -72 ? 'warn' : 'bad'],
        ['Errors (HMS)', hms.state === 'on' ? `${count || ''} active`.trim() : hms.state === 'off' ? 'None' : null,
         hms.state === 'on' ? 'bad' : 'ok'],
    ]);

    // Cover image
    if (s.cover_version !== lastCover) {
        lastCover = s.cover_version;
        const thumb = $('thumb');
        thumb.classList.toggle('empty', !lastCover);
        if (lastCover) $('thumbimg').src = `api/cover?v=${encodeURIComponent(lastCover)}`;
    }
    $('updated').textContent = 'Updated ' + new Date().toLocaleTimeString([], {hour12: false})
        + (s.app_version ? ` · v${s.app_version}` : '');
}

// ---------------------------------------------------------------- sparklines

// layers: [{points: [[ms, value], ...], color, dash}]; each layer has its own
// scale (the AMS tile draws humidity and temperature in one tile).
const NS = 'http://www.w3.org/2000/svg';
function spark(id, layers, start, end) {
    const svg = $(id);
    svg.replaceChildren();
    const span = end - start;
    const x = t => Math.max(0, Math.min(108, (t - start) / span * 108));
    layers.forEach((layer, li) => {
        const pts = (layer.points || []).slice();
        if (!pts.length) return;
        pts.push([end, pts[pts.length - 1][1]]);   // hold the last value up to now
        const vs = pts.map(p => p[1]);
        let lo = Math.min(...vs), hi = Math.max(...vs);
        const minSpan = layer.minSpan ?? 4;
        if (hi - lo < minSpan) { const m = (hi + lo) / 2; lo = m - minSpan / 2; hi = m + minSpan / 2; }
        const y = v => 22 - (v - lo) / (hi - lo) * 20;
        // step line: values hold until they change
        let d = `M${x(pts[0][0]).toFixed(1)} ${y(pts[0][1]).toFixed(1)}`;
        for (let i = 1; i < pts.length; i++) {
            d += `L${x(pts[i][0]).toFixed(1)} ${y(pts[i - 1][1]).toFixed(1)}L${x(pts[i][0]).toFixed(1)} ${y(pts[i][1]).toFixed(1)}`;
        }
        if (li === 0) {
            const area = document.createElementNS(NS, 'path');
            area.setAttribute('d', `${d}L108 24L${x(pts[0][0]).toFixed(1)} 24Z`);
            area.setAttribute('fill', layer.color); area.setAttribute('opacity', '.18');
            svg.appendChild(area);
        }
        const line = document.createElementNS(NS, 'path');
        line.setAttribute('d', d);
        line.setAttribute('fill', 'none'); line.setAttribute('stroke', layer.color);
        line.setAttribute('stroke-width', '1.5'); line.setAttribute('vector-effect', 'non-scaling-stroke');
        if (layer.dash) { line.setAttribute('stroke-dasharray', '3 3'); line.setAttribute('opacity', '.85'); }
        svg.appendChild(line);
    });
}

async function pollTemps() {
    try {
        const resp = await fetch('api/graph?hours=1', {cache: 'no-store'});
        if (resp.ok) {
            const g = await resp.json(), t = g.series || {};
            const at = [g.start, g.end];
            spark('sn', [{points: t.nozzle, color: 'var(--n)'}], ...at);
            spark('sb', [{points: t.bed, color: 'var(--b)'}], ...at);
            spark('sc', [{points: t.chamber, color: 'var(--c)'}], ...at);
            spark('sams', [{points: t.ams_humidity, color: 'var(--h)'},
                           {points: t.ams_temp, color: 'var(--a)', dash: true, minSpan: 2}], ...at);
            spark('spw', [{points: t.power, color: 'var(--p)'}], ...at);
        }
    } catch (e) { /* keep the last lines */ }
}

// ---------------------------------------------------------------- history & statistics

let historyData = null;
let period = 'week';

$('seg').addEventListener('click', e => {
    const b = e.target.closest('button');
    if (!b) return;
    period = b.dataset.k;
    for (const x of $('seg').children) x.classList.toggle('on', x === b);
    renderStats();
});

function renderStats() {
    if (!historyData) return;
    const st = historyData.stats[period] || {};
    const set = (id, v) => { $(id).textContent = v === null || v === undefined ? '—' : v; };
    set('st-prints', st.prints ?? null);
    set('st-hours', st.hours !== undefined ? `${st.hours} h` : null);
    set('st-grams', grams(st.grams));
    set('st-cost', money(st.cost, historyData.currency));
    set('st-rate', st.success !== null && st.success !== undefined ? `${st.success}%` : null);
    $('st-ratebar').style.width = (st.success || 0) + '%';
    const top = $('st-top');
    top.replaceChildren();
    if (st.top && st.top.length) {
        top.appendChild(el('div', 'k', 'Most printed'));
        for (const t of st.top) {
            const row = el('div');
            const a = el('span', '', t.title); a.title = t.title;
            row.append(a, el('b', '', `${t.count}×`));
            top.appendChild(row);
        }
    }
    if (st.filaments && st.filaments.length) {
        top.appendChild(el('div', 'k', 'By filament'));
        for (const f of st.filaments) {
            const row = el('div');
            const a = el('span', 'fn');
            a.title = f.name;
            a.append(dot(f.color), filName(f.name));
            row.append(a, el('b', '', [grams(f.grams), money(f.cost, historyData.currency)].filter(Boolean).join(' · ')));
            top.appendChild(row);
        }
        if (st.deleted && st.deleted.runs) {
            top.appendChild(el('div', 'k', `Incl. ${grams(st.deleted.grams)} · ${money(st.deleted.cost, historyData.currency)} from ${st.deleted.runs} deleted run${st.deleted.runs === 1 ? '' : 's'}`));
        }
        if (st.failed_grams) {
            top.appendChild(el('div', 'k', `Incl. ${grams(st.failed_grams)} · ${money(st.failed_cost, historyData.currency)} in failed or cancelled prints`));
        }
    }
}

const filName = n => (n || 'Filament').replace(/^Bambu Lab /, '');
function dot(color) {
    const d = el('i', 'dot');
    if (color) d.style.background = color;
    return d;
}

function fileUrl(path) {
    return 'api/file/' + path.split('/').map(encodeURIComponent).join('/');
}

function downloadLink(path, size) {
    const a = el('a', 'btn ghost hdl', 'Download');
    a.href = fileUrl(path);
    a.setAttribute('download', '');
    a.title = path.split('/').pop() + (size ? ` · ${fmtSize(size)}` : '');
    return a;
}

const RES = {finish: ['✓', ''], failed: ['✕', 'fail'], cancelled: ['✕', 'fail'], unknown: ['?', 'other']};

// Print history: day tabs (newest first, then All) and one line per print.
const localDay = d => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
const dayLabel = key => {
    const d = new Date(key + 'T12:00:00'), now = new Date();
    if (key === localDay(now)) return 'Today';
    const y = new Date(now); y.setDate(now.getDate() - 1);
    if (key === localDay(y)) return 'Yesterday';
    return d.toLocaleDateString([], {weekday: 'short', day: 'numeric', month: 'short'});
};
const shortDur = secs => {
    if (!secs) return null;
    const m = Math.round(secs / 60);
    return m >= 60 ? `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, '0')}m` : `${m}m`;
};
const kwhText = v => v === null || v === undefined ? null : `${v.toFixed(v < 10 ? 2 : 1)}${NBSP}kWh`;
let histDay = null;   // selected tab: 'YYYY-MM-DD' or 'all'
let favOnly = false;  // "★ Favourites" filter: only starred prints (tabs then count those)
let histQuery = '';   // search box: every word must appear in what a row shows (name, profile, comment, project, filaments)
const histOpen = new Set();   // project groups opened in the history

// Projects (2.4): plates that belong together. Names come with the history and the queue.
let projectsMap = {};
const projOf = e => (e && e.project && projectsMap[e.project]) || null;
function setProjects(map) {
    if (!map) return;
    projectsMap = map;
    for (const e of (historyData || {}).entries || []) delete e._hay;    // a renamed project is searched by its new name
    const dl = $('projlist');
    dl.replaceChildren(...Object.values(map).map(p => { const o = el('option'); o.value = p.name; return o; }));
}

function histHay(e) {
    if (!e._hay) {
        e._hay = [e.title, e.design_title, e.profile, e.note, (projOf(e) || {}).name, e.result === 'finish' ? null : e.result,
                  e.nozzle && e.nozzle.id, ...(e.filaments || []).flatMap(f => [f.name, f.spool])]
            .filter(Boolean).join(' ').toLowerCase().replace(/_/g, ' ');
    }
    return e._hay;
}

async function projectOp(body) {
    const resp = await fetch('api/project', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                             body: JSON.stringify(body)});
    if (resp.status === 401) { location.href = '/login'; throw new Error('logged out'); }
    if (!resp.ok) throw new Error((await resp.text()).slice(0, 200));
    const out = await resp.json();
    setProjects(out.projects);
    if (historyData) historyData.projects = out.projects;
    return out;
}

async function renameProject(pid) {
    const p = projectsMap[pid];
    if (!p) return;
    const name = prompt('Project name (everyone who sees this page sees it):', p.name);
    if (name === null || !name.trim() || name.trim() === p.name) return;
    try {
        await projectOp({op: 'rename', id: pid, name: name.trim()});
        renderHistory(); renderQueue();
    } catch (err) { alert(`Could not rename it: ${err.message || err}`); }
}

// One row for a project's prints in the list: star, name, totals; click opens it.
function histGroupRow(pid, list, open) {
    const p = projectsMap[pid];
    const row = el('div', 'h hgrp' + (open ? ' open' : ''));
    const pic = el('div', 'pic');
    pic.appendChild(el('span', 'gico', '📁'));
    const nm = el('div', 'nm');
    const star = el('button', 'fav' + (p.starred ? ' on' : ''), p.starred ? '★' : '☆');
    star.type = 'button';
    star.setAttribute('aria-pressed', p.starred ? 'true' : 'false');
    if (can('history.annotate')) {
        star.title = p.starred ? 'Favourite project (click to remove)' : 'Mark the whole project as favourite';
        star.addEventListener('click', async ev => {
            ev.stopPropagation();
            star.disabled = true;
            try { await projectOp({op: 'star', id: pid, on: !p.starred}); } catch (err) { alert(`Could not save: ${err.message || err}`); }
            renderHistory();
        });
    } else { star.disabled = true; star.title = p.starred ? 'Favourite project' : ''; if (!p.starred) star.style.visibility = 'hidden'; }
    const bad = list.filter(e => ['failed', 'cancelled'].includes(e.result)).length;
    nm.append(star, el('b', '', p.name), el('small', '', `${list.length} print${list.length === 1 ? '' : 's'}${bad ? ` · ${bad} failed` : ''}`));
    nm.title = `Project “${p.name}”: ${list.map(e => (e.title || '').replace(/_/g, ' ')).join(', ')}`;

    const starts = list.map(e => toDate(e.start)).filter(Boolean);
    const cStart = el('div', 'c-start mut');
    if (starts.length) {
        const lo = new Date(Math.min(...starts)), hi = new Date(Math.max(...starts));
        const days = new Set(starts.map(localDay)).size;
        cStart.append(days === 1 ? clock(lo) : `${days} days`);
        cStart.title = `${dayClock(lo)} – ${dayClock(hi)}`;
    }
    const secs = list.reduce((n, e) => n + (e.duration || 0), 0);
    const cDur = el('div', 'c-dur num mut', shortDur(secs) || '—');
    const g = list.reduce((n, e) => n + (num(e.used) || 0), 0);
    const cFil = el('div', 'fl num');
    const colors = [...new Set(list.flatMap(e => (e.filaments || []).map(f => f.color)).filter(Boolean))];
    for (const c of colors.slice(0, 4)) cFil.appendChild(dot(c));
    cFil.appendChild(el('span', '', g ? grams(g) : '—'));
    const costed = list.filter(e => num(e.cost) !== null), kw = list.filter(e => num(e.kwh) !== null);
    const cCost = el('div', 'c-cost num', costed.length ? money(costed.reduce((n, e) => n + e.cost, 0), historyData.currency) : '—');
    const cKwh = el('div', 'c-kwh num mut', kw.length ? kwhText(kw.reduce((n, e) => n + e.kwh, 0)) : '—');
    const acts = el('div', 'acts');
    if (can('history.annotate')) {
        const rn = el('button', 'nb', '✎'); rn.type = 'button'; rn.title = 'Rename the project';
        rn.addEventListener('click', ev => { ev.stopPropagation(); renameProject(pid); });
        acts.appendChild(rn);
    }
    const tg = el('button', 'tg', open ? '▾' : '▸'); tg.type = 'button';
    tg.title = open ? 'Fold the project' : 'Show its prints';
    tg.setAttribute('aria-expanded', open ? 'true' : 'false');
    acts.appendChild(tg);
    row.addEventListener('click', () => {
        if (histOpen.has(pid)) histOpen.delete(pid); else histOpen.add(pid);
        renderHistory();
    });
    row.append(pic, nm, cStart, cDur, cFil, cCost, cKwh, acts);
    return row;
}

function histUsed(e) {
    const used = num(e.used);
    if (e.result === 'finish') return grams(used ?? e.weight);
    if (used !== null && e.weight) return `${Math.round(used)}/${grams(e.weight)}`;
    return e.weight ? `(${grams(e.weight)})` : null;
}

function histRow(e) {
    const r = e.result;
    const [mark, cls] = RES[r] || RES.unknown;
    const row = el('div', 'h' + (cls === 'fail' ? ' fail' : ''));
    const title = (e.title || 'Unknown job').replace(/_/g, ' ');

    // Picture: opens MakerWorld when there is a design, otherwise enlarges.
    const pic = el('div', 'pic');
    let th;
    if (e.makerworld) {
        th = el('a', 'hthumb');
        th.href = e.makerworld; th.target = '_blank'; th.rel = 'noopener noreferrer';
        th.title = 'Open on MakerWorld';
    } else {
        th = el('button', 'hthumb');
        th.type = 'button';
        th.title = 'Enlarge';
        if (e.thumb) th.addEventListener('click', () => openLightbox(`api/thumb/${encodeURIComponent(e.thumb)}`, title, null, e.profile));
        else th.style.cursor = 'default';
    }
    if (e.thumb) {
        const img = el('img'); img.alt = ''; img.loading = 'lazy';
        img.src = `api/thumb/${encodeURIComponent(e.thumb)}`;
        th.appendChild(img);
    }
    pic.appendChild(th);
    if (e.makerworld) pic.appendChild(el('span', 'mwk', '↗'));
    const ic = el('span', 'ic ' + cls, mark);
    ic.title = r === 'finish' ? 'Finished' : nice(r || 'unknown');
    pic.appendChild(ic);

    // Name + MakerWorld profile on one line.
    const nm = el('div', 'nm');
    const star = el('button', 'fav' + (e.fav ? ' on' : ''), e.fav ? '★' : '☆');
    star.type = 'button';
    star.title = e.fav ? 'Favourite (click to remove)' : 'Mark as favourite';
    star.setAttribute('aria-pressed', e.fav ? 'true' : 'false');
    if (can('history.annotate')) star.addEventListener('click', ev => { ev.stopPropagation(); toggleFav(e, star); });
    else { star.disabled = true; star.title = e.fav ? 'Favourite' : ''; if (!e.fav) star.style.visibility = 'hidden'; }
    nm.append(star, el('b', '', title));
    if (e.note) nm.append(el('em', 'note', `💬 ${e.note}`));
    if (e.profile) nm.append(el('small', '', e.profile));
    // Nozzle (2.2): named only when it isn't the printer's stock 0.4 mm.
    const noz = e.nozzle;
    if (noz && noz.size !== 0.4) nm.append(el('small', '', `${noz.size} mm nozzle`));
    nm.title = [title, e.design_title && e.design_title !== title ? e.design_title : null, e.profile,
                noz ? `Nozzle ${noz.id}: ${noz.size} mm${noz.type ? ` ${nice(noz.type).toLowerCase()}` : ''}` : null,
                r === 'finish' ? null : nice(r || 'unknown'), e.note ? `Comment: ${e.note}` : null].filter(Boolean).join('\n');

    // Start (and end) time.
    const st = toDate(e.start), en = toDate(e.end) || (st && e.duration ? new Date(st.getTime() + e.duration * 1000) : null);
    const cStart = el('div', 'c-start mut');
    if (st) {
        cStart.append(clock(st));
        if (en) cStart.append(el('span', 'end', `–${clock(en)}`));
        cStart.title = [dayClock(st), en ? `ended ${dayClock(en)}` : null].filter(Boolean).join(' · ');
    }
    const cDur = el('div', 'c-dur num mut', shortDur(e.duration) || '—');

    // Filament: colour dots + grams (tooltip has each filament).
    const cFil = el('div', 'fl num');
    for (const f of (e.filaments || []).slice(0, 4)) cFil.appendChild(dot(f.color));
    cFil.appendChild(el('span', '', histUsed(e) || '—'));
    cFil.title = (e.filaments || []).map(f => [filName(f.name), grams(f.grams), money(f.cost, historyData.currency),
        f.match !== 'exact' ? 'estimated price' : null].filter(Boolean).join(' · ')).join('\n')
        + (r !== 'finish' && e.weight ? `\n${grams(e.weight)} planned` : '');

    const cCost = el('div', 'c-cost num', money(e.cost, historyData.currency) || '—');
    const cKwh = el('div', 'c-kwh num mut', kwhText(e.kwh) || '—');

    const acts = el('div', 'acts');
    if (can('history.annotate') || can('history.manage')) {
        const nb = el('button', 'nb' + (e.note ? ' has' : ''), '✎');
        nb.type = 'button';
        nb.title = !can('history.manage') ? (e.note ? 'Edit comment' : 'Add a comment')
            : !can('history.annotate') ? 'Delete run' : e.note ? 'Edit comment / delete run' : 'Add a comment / delete run';
        nb.addEventListener('click', () => openNote(row, e));
        acts.appendChild(nb);
    }
    if (can('queue.edit')) acts.appendChild(reprintButton(e));
    if (e.photo) {
        const ph = el('button', 'ph', '📷');
        ph.type = 'button';
        ph.title = 'Photo of the finished plate';
        ph.addEventListener('click', () => openLightbox(`api/thumb/${encodeURIComponent(e.photo)}`, `${title} · result`,
                                                        e.makerworld || null, e.profile));
        acts.appendChild(ph);
    }
    if (e.file) {
        const a = el('a', 'dl', '⬇');
        a.href = fileUrl(e.file);
        a.setAttribute('download', '');
        a.title = `Download ${e.file.split('/').pop()}`;
        acts.appendChild(a);
    }
    row.append(pic, nm, cStart, cDur, cFil, cCost, cKwh, acts);
    return row;
}

// Re-print: the past print goes to the end of "Up next" with its picture,
// filaments, time and cost. ▶ can send it when its .3mf is on HA's share.
function reprintButton(e) {
    const b = el('button', 'rp' + (e.queued ? ' on' : ''), e.queued ? '✓' : '↻');
    b.type = 'button';
    b.title = e.queued ? 'In the queue (Up next). Click to add it once more.'
        : e.on_share ? 'Re-print: add to the queue. Its .3mf is on the share, so ▶ can send it.'
        : 'Re-print: add to the queue. No .3mf for it on the share: start it from Bambu Handy.';
    b.addEventListener('click', async ev => {
        ev.stopPropagation();
        if (e.queued && !confirm(`"${(e.title || 'This print').replace(/_/g, ' ')}" is already in the queue. Add it once more?`)) return;
        b.disabled = true;
        try {
            const resp = await fetch('api/queue', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                                   body: JSON.stringify({op: 'reprint', run: e.id})});
            if (resp.status === 401) { location.href = '/login'; return; }
            if (!resp.ok) throw new Error(await resp.text());
            const v = await resp.json();
            e.queued = true;
            b.classList.add('on'); b.textContent = '✓';
            b.title = 'Added to the queue (Up next).';
            renderQueue(v);
            const row = $('qlist').querySelector(`[data-id="${v.added}"]`);
            if (row) { row.classList.add('flash'); setTimeout(() => row.classList.remove('flash'), 2500); }
        } catch (err) {
            alert('Could not add it to the queue.');
        }
        b.disabled = false;
    });
    return b;
}

async function toggleFav(e, btn) {
    const on = !e.fav;
    e.fav = on || undefined;          // show it at once; revert if saving fails
    btn.classList.toggle('on', on); btn.textContent = on ? '★' : '☆';
    btn.disabled = true;
    try {
        const resp = await fetch('api/fav', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                             body: JSON.stringify({id: e.id, fav: on})});
        if (resp.status === 401) { location.href = '/login'; return; }
        if (!resp.ok) throw new Error(String(resp.status));
    } catch (err) {
        e.fav = !on || undefined;
        btn.classList.toggle('on', !on); btn.textContent = !on ? '★' : '☆';
    }
    btn.disabled = false;
    if (favOnly) renderHistory();
}

function daySummary(list) {
    const done = list.filter(e => ['finish', 'failed', 'cancelled'].includes(e.result));
    const ok = done.filter(e => e.result === 'finish').length;
    const secs = list.reduce((n, e) => n + (e.duration || 0), 0);
    const g = list.reduce((n, e) => n + (num(e.used) || 0), 0);
    const costed = list.filter(e => num(e.cost) !== null);
    const kwh = list.filter(e => num(e.kwh) !== null);
    const parts = [[`${list.length}`, ` print${list.length === 1 ? '' : 's'}`]];
    if (secs) parts.push([duration(secs / 60), ' printing']);
    if (g) parts.push([grams(g), ' used']);
    if (costed.length) parts.push([money(costed.reduce((n, e) => n + e.cost, 0), historyData.currency), '']);
    if (kwh.length) parts.push([kwhText(kwh.reduce((n, e) => n + e.kwh, 0)), '']);
    if (done.length && ok < done.length) parts.push([`${done.length - ok}`, ' failed or cancelled']);
    const box = $('hsum');
    box.replaceChildren();
    for (const [b, rest] of parts) { const sp = el('span'); sp.append(el('b', '', b), rest); box.appendChild(sp); }
}

// Comment editor: a row under the print. While it is open the 60 s refresh
// does not redraw the list (it would throw the typing away).
let editing = null, historyStale = false;

function closeNote(redraw) {
    if (editing) editing.remove();
    editing = null;
    if (redraw || historyStale) { historyStale = false; renderHistory(); }
}

function openNote(row, e) {
    if (editing) closeNote(false);
    const box = el('div', 'h hedit');
    const ta = el('textarea');
    ta.value = e.note || '';
    ta.maxLength = 2000;
    ta.rows = Math.min(8, Math.max(2, Math.ceil((e.note || '').length / 90)));
    ta.placeholder = 'Comment: what happened with this print? (e.g. broke at the hinge, reprint with 4 walls)';
    const msg = el('span', 'hmsg');
    const save = el('button', 'btn', 'Save'); save.type = 'button';
    const cancel = el('button', 'btn ghost', 'Cancel'); cancel.type = 'button';
    const bar = el('div', 'hbar');
    const drop = el('button', 'btn danger', 'Delete run'); drop.type = 'button';
    drop.title = 'Hide this run from the history. What it used and cost still counts (listed under "deleted runs").';
    drop.addEventListener('click', async () => {
        if (!confirm(`Delete "${(e.title || 'this run').replace(/_/g, ' ')}" from the history?\nIts filament and cost stay counted; you can restore it below the list.`)) return;
        msg.textContent = 'Deleting…';
        if (await runOp(e.id, 'delete')) { closeNote(false); pollSlow(); }
        else msg.textContent = 'Could not delete, try again.';
    });
    // Only what this person may do: the comment (annotate) and/or "Delete run" (manage).
    const canNote = can('history.annotate');
    const gr = el('button', 'btn ghost', 'Grams used'); gr.type = 'button';
    gr.title = 'Set the grams this print really used (e.g. it failed or printed into the air). '
        + 'It changes what is counted to its spool' + (e.grams_set ? `. Set by hand now: ${grams(e.grams_set.grams)}.` : '.');
    gr.addEventListener('click', async () => {
        const v = prompt(`Grams "${(e.title || 'this print').replace(/_/g, ' ')}" really used`
            + (e.weight ? ` (planned ${grams(e.weight)})` : '') + '.\nEmpty = back to the automatic count.',
            e.grams_set ? String(e.grams_set.grams) : (num(e.used) !== null ? String(Math.round(num(e.used) * 10) / 10) : ''));
        if (v === null) return;
        const val = v.trim().replace(',', '.');
        if (val && !(Number(val) >= 0)) { msg.textContent = 'Grams must be a number.'; return; }
        msg.textContent = 'Saving…';
        try {
            const resp = await fetch('api/grams', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                                   body: JSON.stringify({id: e.id, grams: val ? Number(val) : null})});
            if (!resp.ok) throw new Error(await resp.text());
            closeNote(false); pollSlow();
        } catch (err) { msg.textContent = `Could not save: ${String(err.message || err).slice(0, 80)}`; }
    });
    bar.append(...(can('history.manage') ? [drop, gr] : []), msg, cancel, ...(canNote ? [save] : []));
    if (!canNote) { ta.readOnly = true; ta.placeholder = 'No comment'; }
    if (e.note && canNote) {
        const del = el('button', 'btn ghost', 'Remove comment'); del.type = 'button';
        del.addEventListener('click', () => { ta.value = ''; submit(); });
        bar.insertBefore(del, cancel);
    }
    // Project (2.4): put this print with others that belong together (a new name makes a new project).
    const oldProj = (projOf(e) || {}).name || '';
    const pj = el('input', 'hproj-in');
    pj.setAttribute('list', 'projlist');
    pj.maxLength = 80;
    pj.value = oldProj;
    pj.placeholder = 'none (type a name, e.g. Gridfinity drawer)';
    pj.title = 'Prints in the same project fold into one row in the history and can be starred together. Everyone who sees the page sees the name.';
    const pjRow = el('label', 'hproj');
    pjRow.append(el('span', '', '📁 Project'), pj);
    pj.addEventListener('keydown', ev => {
        if (ev.key === 'Enter') { ev.preventDefault(); submit(); }
        if (ev.key === 'Escape') { ev.stopPropagation(); closeNote(false); }
    });
    async function submit() {
        save.disabled = true;
        msg.textContent = 'Saving…';
        try {
            const proj = pj.value.trim().replace(/\s+/g, ' ');
            if (proj.toLowerCase() !== oldProj.toLowerCase()) {
                const out = await projectOp({op: 'assign', print: e.id, project: proj});
                e.project = proj ? Object.keys(out.projects).find(k => out.projects[k].name.toLowerCase() === proj.toLowerCase()) : undefined;
                delete e._hay;
            }
            if (ta.value !== (e.note || '')) {
                const resp = await fetch('api/note', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                                      body: JSON.stringify({id: e.id, text: ta.value})});
                if (resp.status === 401) { location.href = '/login'; return; }
                if (!resp.ok) throw new Error(String(resp.status));
                const out = await resp.json();
                e.note = out.note || undefined;   // show it at once; the next refresh confirms
                delete e._hay;
            }
            closeNote(true);
        } catch (err) {
            msg.textContent = 'Could not save, try again.';
            save.disabled = false;
        }
    }
    save.addEventListener('click', submit);
    cancel.addEventListener('click', () => closeNote(false));
    ta.addEventListener('keydown', ev => {
        if (ev.key === 'Enter' && (ev.ctrlKey || ev.metaKey)) { ev.preventDefault(); submit(); }
        if (ev.key === 'Escape') { ev.stopPropagation(); closeNote(false); }
    });
    box.append(ta, ...(canNote ? [pjRow] : []), bar);
    row.after(box);
    editing = box;
    ta.focus();
    ta.setSelectionRange(ta.value.length, ta.value.length);
}

function renderHistory() {
    if (editing) { historyStale = true; return; }
    const box = $('hist'), tabs = $('htabs');
    const fb = $('hfav');
    const anyFav = (historyData.entries || []).some(e => e.fav)
        || Object.values(historyData.projects || {}).some(p => p.starred);
    fb.classList.toggle('on', favOnly);
    fb.setAttribute('aria-pressed', favOnly ? 'true' : 'false');
    fb.title = anyFav || favOnly ? 'Show only favourite prints' : 'Star a print (☆ before its name) to find it here';
    if (!fb.dataset.bound) {
        fb.dataset.bound = '1';
        fb.addEventListener('click', () => {
            favOnly = !favOnly; box.scrollTop = 0;
            if (editing) { editing.remove(); editing = null; }
            renderHistory();
        });
    }
    const sb = $('hsearch');
    if (!sb.dataset.bound) {
        sb.dataset.bound = '1';
        sb.addEventListener('input', () => {
            const was = histQuery;
            histQuery = sb.value.trim();
            if (histQuery && !was) histDay = 'all';     // matches from every day
            box.scrollTop = 0;
            renderHistory();
        });
        sb.addEventListener('keydown', ev => {
            if (ev.key === 'Escape' && sb.value) { ev.stopPropagation(); sb.value = ''; histQuery = ''; renderHistory(); }
        });
    }
    const terms = histQuery.toLowerCase().replace(/_/g, ' ').split(/\s+/).filter(Boolean);
    const all = (historyData.entries || []).filter(e => (!favOnly || e.fav || (projOf(e) || {}).starred)
                                                      && (!terms.length || terms.every(t => histHay(e).includes(t))));
    const days = new Map();
    for (const e of all) {
        const d = toDate(e.start);
        const k = d ? localDay(d) : 'unknown';
        if (!days.has(k)) days.set(k, []);
        days.get(k).push(e);
    }
    const keys = [...days.keys()];
    if (!histDay || (histDay !== 'all' && !days.has(histDay)) || (histDay === 'all' && keys.length === 1)) histDay = keys[0] || 'all';

    tabs.replaceChildren();
    const tab = (key, label, count) => {
        const b = el('button', key === histDay ? 'on' : '', label);
        b.type = 'button';
        b.setAttribute('role', 'tab');
        b.setAttribute('aria-selected', key === histDay ? 'true' : 'false');
        b.appendChild(el('em', '', String(count)));
        b.addEventListener('click', () => {
            histDay = key; box.scrollTop = 0;
            if (editing) { editing.remove(); editing = null; }
            renderHistory();
        });
        tabs.appendChild(b);
    };
    for (const k of keys) tab(k, k === 'unknown' ? 'No date' : dayLabel(k), days.get(k).length);
    if (keys.length > 1) tab('all', 'All', all.length);

    const list = histDay === 'all' ? all : (days.get(histDay) || []);
    daySummary(list);

    box.replaceChildren();
    if (!list.length) {
        box.appendChild(el('div', 'empty', terms.length ? `No prints match “${histQuery}”${favOnly ? ' among the favourites' : ''}.`
            : favOnly ? 'No favourites yet: star a print or a project with ☆.' : 'No prints yet.'));
        box.firstChild.style.padding = '12px';
    } else {
        const head = el('div', 'h hh');
        head.append(el('div'), el('div', '', 'Print'), el('div', 'c-start', 'Time'), el('div', 'c-dur num', 'Took'),
                    el('div', 'num', 'Filament'), el('div', 'c-cost num', 'Cost'), el('div', 'c-kwh num', 'Energy'), el('div'));
        box.appendChild(head);
        // A project's prints fold into one group, where its newest print would be.
        const items = [], groups = new Map();
        for (const e of list) {
            const pid = projOf(e) ? e.project : null;
            if (!pid) { items.push({e}); continue; }
            if (!groups.has(pid)) { const g = {pid, entries: []}; groups.set(pid, g); items.push(g); }
            groups.get(pid).entries.push(e);
        }
        let lastKey = null;
        for (const it of items) {
            if (histDay === 'all') {
                const d = toDate((it.e || it.entries[0]).start), k = d ? localDay(d) : 'unknown';
                if (k !== lastKey) {
                    lastKey = k;
                    const sep = el('div', 'h hday', k === 'unknown' ? 'No date' : dayLabel(k));
                    sep.appendChild(el('span', '', `${days.get(k).length} print${days.get(k).length === 1 ? '' : 's'}`));
                    box.appendChild(sep);
                }
            }
            if (it.e) { box.appendChild(histRow(it.e)); continue; }
            const open = histOpen.has(it.pid) !== terms.length > 0;   // open while searching (a click folds it)
            box.appendChild(histGroupRow(it.pid, it.entries, open));
            if (open) for (const e of it.entries) { const r = histRow(e); r.classList.add('hin'); box.appendChild(r); }
        }
    }
    renderDeleted();
    const c = historyData.cloud || {};
    $('h-note').textContent = c.enabled && c.ok === false ? 'Cloud unavailable, local records only' : '';
}

// Deleted runs: hidden from the list, costs kept; restorable.
let showDeleted = false;
async function runOp(id, op) {
    try {
        const resp = await fetch('api/run', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                             body: JSON.stringify({id, op})});
        if (resp.status === 401) { location.href = '/login'; return false; }
        return resp.ok;
    } catch (err) { return false; }
}

function renderDeleted() {
    const box = $('hdel');
    box.replaceChildren();
    const list = historyData.deleted_entries || [];
    if (!list.length) return;
    const g = list.reduce((n, e) => n + (num(e.used) || 0), 0);
    const cost = list.reduce((n, e) => n + (num(e.cost) || 0), 0);
    const t = el('button', '', `${list.length} deleted run${list.length === 1 ? '' : 's'} · ${grams(g)} · ${money(cost, historyData.currency)} (still counted)`);
    t.type = 'button';
    t.addEventListener('click', () => { showDeleted = !showDeleted; renderDeleted(); });
    box.appendChild(t);
    if (!showDeleted) return;
    const wrap = el('div', 'dl-list');
    for (const e of list) {
        const row = el('div', 'dl-row');
        const name = el('span', '', `${(e.title || 'Unknown job').replace(/_/g, ' ')} · ${dayClock(toDate(e.start)) || ''}`);
        row.append(name, el('b', '', [grams(num(e.used)), money(num(e.cost), historyData.currency)].filter(Boolean).join(' · ') || '—'));
        if (can('history.manage')) {
            const r = el('button', 'btn ghost hdl', 'Restore'); r.type = 'button';
            r.addEventListener('click', async () => { r.disabled = true; if (await runOp(e.id, 'restore')) pollSlow(); else r.disabled = false; });
            row.appendChild(r);
        }
        wrap.appendChild(row);
    }
    box.appendChild(wrap);
}

// ---------------------------------------------------------------- up next (queue) and plate

function renderPlate(s, active) {
    const box = $('plate');
    box.replaceChildren();
    const st = s.plate_clear;
    box.hidden = !st || active;
    if (box.hidden) return;
    box.classList.toggle('dirty', st === 'off');
    if (st === 'on') {
        // Cleared by the bridge's camera check in the last 12 h (and not changed since)?
        const br = (lastQueue && lastQueue.bridge) || {};
        const cam = br.plate_auto_at && Date.now() / 1000 - br.plate_auto_at < 12 * 3600;
        box.append(cam ? '✓ Plate clear (camera)' : '✓ Plate clear');
        box.title = cam ? `The print bridge saw an empty plate on the camera at ${clock(new Date(br.plate_auto_at * 1000))}. ${br.plate_auto_reason || ''}` : '';
        return;
    }
    box.title = '';
    box.append('Plate needs clearing');
    if (!can('print')) return;
    const b = el('button', 'btn', 'Plate cleared'); b.type = 'button';
    b.addEventListener('click', async () => {
        b.disabled = true;
        try {
            const resp = await fetch('api/plate', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                                   body: JSON.stringify({clear: true})});
            if (resp.ok) poll(); else b.disabled = false;
        } catch (err) { b.disabled = false; }
    });
    box.appendChild(b);
}

// Plate washes (2.7): when the plate was last washed and what it went through since (plate.py).
function washWords(w) {
    if (!w || !w.last) return 'No plate wash recorded yet';
    const hours = w.hours >= 10 ? Math.round(w.hours) : w.hours;
    return `Plate washed ${hours} h / ${w.plates} plate${w.plates === 1 ? '' : 's'} ago`;
}

function renderWash(w, active) {
    const box = $('wash');
    box.replaceChildren();
    box.hidden = !w || !Object.keys(w).length;
    if (box.hidden) return;
    box.classList.toggle('due', !!w.due);
    box.append((w.due ? '⚠ ' : '') + washWords(w));
    const last = w.last ? new Date(w.last) : null;
    const facts = [];
    if (last) {
        facts.push(`Last wash: ${dayClock(last)}.`);
        facts.push(`Since then: ${w.plates} plate(s), ${w.hours} print hours, ${w.failed} failed or cancelled`
            + (w.paused ? `, ${w.paused} paused with spaghetti/adhesion errors` : '') + '.');
    }
    if (w.due) facts.push(`Wash it before the next print: ${w.reasons.join(', ')}.`);
    if (w.limits) facts.push(`Reminder after ${w.limits.hours} print hours or ${w.limits.plates} plates, `
        + 'or when a print fails or pauses in its first layers.');
    box.title = facts.join('\n');
    if (!can('print') || active) return;
    const b = el('button', 'btn', 'Plate washed'); b.type = 'button';
    b.title = 'Record that the plate was washed just now';
    b.addEventListener('click', async () => {
        if (!confirm('Record a plate wash now?\n\nThe count of print hours and plates starts again from zero.')) return;
        b.disabled = true;
        try {
            const resp = await fetch('api/plate/wash', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                                        body: '{}'});
            if (resp.status === 401) { location.href = '/login'; return; }
            if (resp.ok) { lastStatus.plate_wash = (await resp.json()).plate_wash; renderWash(lastStatus.plate_wash, false); }
            else { alert(await resp.text()); b.disabled = false; }
        } catch (err) { b.disabled = false; }
    });
    box.appendChild(b);
}

async function queueOp(body) {
    try {
        const resp = await fetch('api/queue', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                               body: JSON.stringify(body)});
        if (resp.status === 401) { location.href = '/login'; return false; }
        if (!resp.ok) return false;
        renderQueue(await resp.json());
        return true;
    } catch (err) { return false; }
}

// "2h 30m", "2:30", "1.5h", "90m", "90" (minutes) -> minutes; null when unreadable.
function parseDur(text) {
    const t = (text || '').trim().toLowerCase().replace(',', '.');
    if (!t) return null;
    let m = t.match(/^(\d+):(\d{1,2})$/);
    if (m) return +m[1] * 60 + +m[2];
    m = t.match(/^(?:(\d+(?:\.\d+)?)\s*h(?:ours?)?)?\s*(?:(\d+)\s*m(?:in)?)?$/);
    if (m && (m[1] || m[2])) return Math.round((+m[1] || 0) * 60 + (+m[2] || 0));
    if (/^\d+(\.\d+)?$/.test(t)) return Math.round(+t);
    return null;
}
const fmtDur = secs => {
    const m = Math.round(secs / 60);
    return m >= 60 ? `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, '0')}m` : `${m}m`;
};

let lastQueue = null, dragging = null, queueTimer = null;
let lastQKey = null;
const IN_FLIGHT = ['requested', 'claimed', 'opening', 'slicing', 'ready', 'sending'];
const PRINT_LABEL = {requested: 'Waiting for a print bridge…', claimed: 'A print bridge picked it up…', opening: 'Opening in Bambu Studio…',
                     slicing: 'Slicing…', ready: 'Checking the send dialog…', sending: 'Sending to the printer…',
                     sent: 'Sent to the printer', started: 'Started', refused: 'Not sent', failed: 'Failed',
                     cancelled: 'Cancelled'};

// Why the Print button is off (empty = can print).
function printBlockers(it, v) {
    const why = [];
    if (!it.file_name) why.push((it.mw || {}).no_file ? `no file: ${it.mw.no_file} (start it from Bambu Handy)`
                                : it.from_run || it.design_id ? 'no .3mf for it on the share (start it from Bambu Handy)'
                                : 'no file attached (Claude sessions add the .3mf)');
    else if (it.file_state === 'legacy') why.push('its file is still on one computer (a print bridge 1.6 there copies it to the share)');
    else if (it.file_state === 'missing') why.push('its file is not on the share any more');
    else if (it.held) why.push('the file was sent from outside and waits for an OK first');
    else if ((it.fileinfo || {}).plates > 1) why.push(`the file has ${it.fileinfo.plates} plates and the bridge prints single-plate files only`);
    if (!(v.bridge || {}).online) why.push((v.bridge || {}).problem || 'no print bridge is online');
    if (lastStatus.online !== 'on') why.push('the printer is offline');
    if (ACTIVE.includes(lastStatus.print_status)) why.push('the printer is busy');
    if (lastStatus.plate_clear !== 'on') why.push("the plate isn't marked clear");
    if ((v.queued || []).some(x => IN_FLIGHT.includes((x.print || {}).state))) why.push('another print is being sent');
    return why;
}

// A file sent from the page (2.13): what doesn't fit this printer as it is now. Only hints;
// empty doesn't mean checked.
function uploadWarnings(it) {
    const up = it.upload, w = [];
    if (!up) return w;
    const nz = ((lastStatus || {}).nozzle_info || {}).installed;
    if (nz && up.nozzle && Math.abs(up.nozzle - nz.size) > .01) w.push(`made for a ${up.nozzle} mm nozzle, the printer has ${nz.size} mm`);
    if (nz && up.flow && nz.flow && up.flow !== nz.flow)
        w.push(`made for a ${up.flow === 'high_flow' ? 'high flow' : 'standard'} nozzle, the printer has a ${nz.flow === 'high_flow' ? 'high flow' : 'standard'} one`);
    const trays = amsTrays();
    if (trays.length) {
        const have = new Set(trays.map(x => (x.t.type || '').toUpperCase()));
        const fils = (it.filaments && it.filaments.length ? it.filaments : (it.fileinfo || {}).filaments) || [];
        const miss = [...new Set(fils.map(f => (f.type || '').toUpperCase()).filter(t => t && !have.has(t)))];
        if (miss.length) w.push(`no ${miss.join(' or ')} in the AMS`);
    }
    if ((up.gcode || []).length) w.push(`changes G-code settings (${up.gcode.join(', ').replace(/_/g, ' ')})`);
    return w;
}

// Studio's top view shows the whole plate, so one small part is a dot: crop it to the
// parts (its background is transparent) with a margin, as a square. Cached per picture.
const cropCache = new Map();
function cropToParts(img) {
    if (img.dataset.cropped) return;
    img.dataset.cropped = '1';
    const key = img.src;
    if (cropCache.has(key)) { if (cropCache.get(key)) img.src = cropCache.get(key); return; }
    try {
        const w = img.naturalWidth, h = img.naturalHeight;
        const c = document.createElement('canvas'); c.width = w; c.height = h;
        const ctx = c.getContext('2d');
        ctx.drawImage(img, 0, 0);
        const px = ctx.getImageData(0, 0, w, h).data;
        let x0 = w, y0 = h, x1 = -1, y1 = -1;
        for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) {
            if (px[(y * w + x) * 4 + 3] > 8) { if (x < x0) x0 = x; if (x > x1) x1 = x; if (y < y0) y0 = y; if (y > y1) y1 = y; }
        }
        if (x1 < 0) { cropCache.set(key, null); return; }
        const side = Math.min(Math.max(w, h), Math.max(x1 - x0, y1 - y0, w / 8) * 1.15);
        const cx = (x0 + x1) / 2, cy = (y0 + y1) / 2;
        const out = document.createElement('canvas'); out.width = out.height = 256;
        out.getContext('2d').drawImage(c, cx - side / 2, cy - side / 2, side, side, 0, 0, 256, 256);
        const url = out.toDataURL('image/png');
        cropCache.set(key, url);
        img.src = url;
    } catch (err) { cropCache.set(key, null); }     // keep the whole plate
}

// Folded project groups in Up next, remembered on this device: {project id: true = folded}.
let qFold = {};
try { qFold = JSON.parse(localStorage.getItem('ps_qfold') || '{}') || {}; } catch (err) { qFold = {}; }

function queueGroupHead(pid, items, lastEta, folded, printingToo) {
    const p = projectsMap[pid];
    const h = el('div', 'qgrp' + (folded ? ' folded' : ''));
    const tg = el('button', 'qg-t'); tg.type = 'button';
    tg.setAttribute('aria-expanded', folded ? 'false' : 'true');
    tg.title = folded ? 'Show its plates' : 'Fold the project';
    tg.append(el('span', 'qg-a', folded ? '▸' : '▾'), el('span', '', '📁 '), el('b', '', p.name));
    const secs = items.reduce((n, it) => n + (it.est_s || 0), 0), unknown = items.filter(it => !it.est_s).length;
    const facts = [`${items.length} plate${items.length === 1 ? '' : 's'}${printingToo ? ' (+1 printing)' : ''}`];
    if (secs) facts.push(`≈ ${fmtDur(secs)}${unknown ? ` + ${unknown} without estimate` : ''}`);
    if (lastEta) facts.push(`all done ~${dayClock(new Date(lastEta))} (realistic)`);
    if (folded && items.length > 1) facts.push(`${items.length - 1} more folded`);
    tg.appendChild(el('small', '', facts.join(' · ')));
    tg.addEventListener('click', () => {
        if (folded) qFold[pid] = false; else delete qFold[pid];    // only "open" is stored (folded is the default)
        try { localStorage.setItem('ps_qfold', JSON.stringify(qFold)); } catch (err) { /* private mode */ }
        renderQueue();
    });
    h.appendChild(tg);
    if (can('history.annotate')) {
        const rn = el('button', 'qg-r', '✎'); rn.type = 'button'; rn.title = 'Rename the project';
        rn.addEventListener('click', () => renameProject(pid));
        h.appendChild(rn);
    }
    return h;
}

// Put a queue item in a project (or take it out): a name, a new one makes a new project.
async function editItemProject(it) {
    const cur = (projectsMap[it.project] || {}).name || '';
    const names = Object.values(projectsMap).map(p => p.name);
    const name = prompt(`Project for “${(it.title || '').replace(/_/g, ' ')}” (empty = none).`
        + (names.length ? `\nExisting: ${names.join(', ')}` : '') + '\nEveryone who sees this page sees the name.', cur);
    if (name === null || name.trim() === cur) return;
    if (!await queueOp({op: 'edit', id: it.id, project: name.trim()})) alert('Could not save the project.');
}

// The tooltip of "all done": what the realistic time assumes (v.estimate, eta.py).
function etaExplain(m) {
    const pad = h => String(h).padStart(2, '0') + ':00';
    const min = s => Math.round(s / 60);
    const pct = Math.round((m.factor - 1) * 100);
    const lines = ['Back to back: every print starts the moment the previous one ends and takes exactly its estimate.',
        '', 'Realistic:'];
    lines.push(m.factor_n >= 3
        ? `• print times ${pct >= 0 ? '+' : '−'}${Math.abs(pct)} % (median of ${m.factor_n} finished queue prints, real time vs estimate)`
        : `• print times as estimated (${m.factor_n} finished queue prints so far, 3 needed to learn a correction)`);
    lines.push(`• after each print ${min(m.cool_s)} min for the plate to cool below ~35 °C (PLA), then ${min(m.handle_s)} min to change it`
        + (m.gap_n >= 3 ? ` (median of ${m.gap_n} plate changes within an hour, last ${m.days} days)` : ' (default, too few plate changes to learn from)'));
    lines.push((m.hour_ranges || []).length
        ? `• prints start only ${m.hour_ranges.map(r => `${pad(r[0])}–${pad(r[1])}`).join(', ')}, the hours prints were started in the last ${m.days} days; a plate ready at another time waits`
        : `• prints start at any hour (${m.starts_n} starts in the last ${m.days} days, too few to see when people are around)`);
    if (m.autostart) lines.push('• auto-start is on: a print that needs no plate change (printer idle, plate marked clear) starts by itself at any hour');
    return lines.join('\n');
}

function renderQueue(v) {
    if (v) { lastQueue = v; setProjects(v.projects); }
    v = lastQueue;
    if (!v || dragging) return;
    const box = $('qlist');
    box.replaceChildren();
    const queued = v.queued || [], printing = v.printing || [];

    // When each item would be done (2.5, server-side eta.py): back to back (every print
    // starts the moment the previous one ends) and realistic (learned from the history).
    const active = ACTIVE.includes(lastStatus.print_status);
    const eta = queued.map(it => it.eta_real || null);
    const est = v.estimate || {};
    const total = v.total_s || 0;
    const head = [];
    if (queued.length) head.push(`${queued.length} waiting`);
    if (total) head.push(`≈ ${fmtDur(total)}${v.unknown ? ` + ${v.unknown} without estimate` : ''}`);
    const qc = $('q-count');
    qc.replaceChildren(head.join(' · '));
    if (queued.length && est.end && est.end_real) {
        const done = el('span', 'qdone-at', `${head.length ? ' · ' : ''}all done: back to back ~${dayClock(new Date(est.end))}`
            + ` · realistic ~${dayClock(new Date(est.end_real))}`);
        done.title = etaExplain(est);
        qc.appendChild(done);
    }
    const br = v.bridge || {};
    const bEl = $('q-bridge');
    // 2.10: any computer running a print bridge can send prints; each one is listed in the tooltip.
    const others = (br.bridges || []).filter(b => b.online && !b.usable);
    bEl.textContent = br.online ? `Print bridge online${br.host ? ` (${br.host})` : ''}${others.length ? ' ⚠' : ''}`
        : (others.length ? 'Print bridge can’t print' : 'Print bridge offline');
    bEl.className = 'qbridge' + (br.online ? ' on' : '');
    bEl.title = [br.online ? 'A computer that sends prints through Bambu Studio is running.'
                           : 'Printing from this page needs a print bridge running on a computer with Bambu Studio.',
                 ...(br.bridges || []).map(b => `${b.host}: ${b.usable ? (b.dry ? 'ready, Dry run (leaves prints to a live bridge)'
                     : b.confirm === false ? "ready, can't read Studio's printer (leaves prints to a bridge that can)" : 'ready') : b.online ? b.why : 'offline'}`
                     + `${b.claude === false ? ' · no Claude CLI (no notifications, no camera check)' : ''}`
                     + `${b.online && b.convert === false ? " · can't convert other printers' profiles" : ''}`
                     + `${b.version ? ` · bridge ${b.version}` : ''}${b.studio ? ` · Studio ${b.studio}` : ''}`)].join('\n');
    renderAuto(v.autostart || {});
    const flight = queued.find(it => IN_FLIGHT.includes((it.print || {}).state));
    clearTimeout(queueTimer);
    if (flight) queueTimer = setTimeout(pollQueue, 3000);   // follow the bridge closely while it works
    else if ((v.autostart || {}).countdown) queueTimer = setTimeout(pollQueue, 2000);

    const row = (it, n, isPrinting) => {
        const r = el('div', 'q' + (isPrinting ? ' printing' : ' queued'));
        r.dataset.id = it.id;
        // Drag handle (mouse + touch); arrow keys move it too.
        const grip = el('button', 'grip', isPrinting ? '▶' : '⋮⋮');
        grip.type = 'button';
        if (isPrinting) { grip.disabled = true; grip.title = 'Printing now'; }
        else if (!can('queue.edit')) { grip.disabled = true; grip.title = `Position ${n + 1}`; }
        else {
            grip.title = 'Drag to reorder (or focus and use ↑ ↓)';
            grip.setAttribute('aria-label', `Position ${n + 1}, drag to reorder`);
            grip.addEventListener('pointerdown', ev => startDrag(ev, r));
            grip.addEventListener('keydown', ev => {
                if (ev.key === 'ArrowUp' || ev.key === 'ArrowDown') {
                    ev.preventDefault();
                    queueOp({op: 'move', id: it.id, dir: ev.key === 'ArrowUp' ? -1 : 1})
                        .then(() => { const g = box.querySelector(`[data-id="${it.id}"] .grip`); if (g) g.focus(); });
                }
            });
        }
        const title = (it.title || '').replace(/_/g, ' ');
        const run = it.run || {}, fi = it.fileinfo || {}, mw = it.mw || {};

        // Preview: the .3mf's top view turned 90° counter-clockwise, as the camera sees the plate
        // (2.4.1); else the past run's picture (re-prints) or plate 1 of the .3mf. Enlarged: the 3D picture.
        const shown = it.thumb_top || it.thumb;
        const pic = el('button', 'qpic' + (shown ? '' : ' none'));
        pic.type = 'button';
        if (shown) {
            const img = el('img', it.thumb_top ? 'top' : ''); img.alt = ''; img.loading = 'lazy';
            const src = new URL(`api/thumb/${encodeURIComponent(shown)}`, location.href).href;
            if (it.thumb_top && cropCache.get(src)) { img.dataset.cropped = '1'; img.src = cropCache.get(src); }
            else {
                if (it.thumb_top) img.addEventListener('load', () => cropToParts(img));
                img.src = src;
            }
            pic.appendChild(img);
            pic.title = it.thumb_top ? 'The plate from above, turned the way the camera sees it. Click for the 3D view.' : 'Enlarge';
            const big = `api/thumb/${encodeURIComponent(it.thumb || shown)}`;
            pic.addEventListener('click', () => openLightbox(big, title, it.link || null, run.profile || mw.profile || null));
        } else {
            pic.append(it.file_name ? '3MF' : '—');
            pic.title = it.file_name ? 'The preview is read from the .3mf on the share within 2 minutes.' : 'No preview';
            pic.disabled = true;
        }

        const tx = el('div', 't');
        const l1 = el('div', 'l1');
        if (isPrinting) l1.appendChild(el('span', 'chip', 'Printing now'));
        else l1.appendChild(el('span', 'no', `${n + 1}.`));
        l1.appendChild(el('b', '', title));
        const pr = it.print || {};
        if (pr.state && !isPrinting) {
            const bad = ['refused', 'failed'].includes(pr.state), busy = IN_FLIGHT.includes(pr.state);
            const chip = el('span', 'chip pst' + (bad ? ' fail' : busy ? ' busy' : pr.state === 'cancelled' ? ' idle' : ''),
                            (busy ? '⟳ ' : '') + (PRINT_LABEL[pr.state] || pr.state));
            chip.title = [pr.message, pr.details && pr.details.warnings && pr.details.warnings.length ? `Studio: ${pr.details.warnings.join(' / ')}` : null,
                          pr.at ? dayClock(toDate(pr.at)) : null].filter(Boolean).join('\n');
            l1.appendChild(chip);
        }
        if (it.held) {
            const chip = el('span', 'chip pause pst', 'Waits for OK');
            chip.title = `Sent by ${it.by}. It prints only after someone who may start prints says OK.`;
            l1.appendChild(chip);
        }
        tx.appendChild(l1);

        // Filament, cost, profile: from the past run, else from the sliced file.
        const fils = (it.filaments && it.filaments.length ? it.filaments : fi.filaments) || [];
        const g = run.result === 'finish' ? (num(run.used) ?? num(run.weight)) : (num(run.weight) ?? num(fi.weight) ?? num(mw.weight));
        const l2 = el('div', 'l2');
        const facts = [];
        if (fils.length || g) {
            // 2.11: the AMS trays picked for the file's filaments show as their colours, "A2" under each.
            const cols = it.colors || {};
            const pickable = !isPrinting && can('queue.edit') && it.file_name && colorFilaments(it).length
                && !IN_FLIGHT.includes((it.print || {}).state);
            const sp = el(pickable ? 'button' : 'span', 'fil' + (pickable ? ' pick' : '') + (it.colors ? ' picked' : ''));
            for (const f of fils.slice(0, 6)) {
                const c = f.id && cols[f.id];
                const d = dot(c ? `#${c.color}` : f.color);
                if (c) { const w = el('span', 'fslot'); w.append(d, el('small', '', c.slot)); sp.appendChild(w); } else sp.appendChild(d);
            }
            if (g) sp.append(grams(g));
            sp.title = fils.map(f => [f.name ? filName(f.name) : f.type, grams(num(f.grams)),
                                      money(num(f.cost), (historyData || {}).currency),
                                      f.id && cols[f.id] ? `→ ${cols[f.id].slot} ${cols[f.id].name}` : null].filter(Boolean).join(' · ')).join('\n')
                + (pickable ? `\n\nClick to pick the AMS tray (colour) for each filament${it.colors ? '' : ' (now: Studio picks)'}.` : '');
            if (pickable) { sp.type = 'button'; sp.addEventListener('click', () => pickColors(it)); }
            facts.push(sp);
        }
        if (num(run.cost) !== null) facts.push(el('span', '', money(run.cost, (historyData || {}).currency)));
        if (run.profile || mw.profile) facts.push(el('span', 'mut', run.profile || mw.profile));
        if (fi.plates > 1) facts.push(el('span', 'warn', `${fi.plates} plates`));
        facts.forEach((f, i) => { if (i) l2.append(' · '); l2.appendChild(f); });
        if (facts.length) tx.appendChild(l2);

        if (it.note) tx.appendChild(el('div', 'l3', it.note));
        const upWarn = isPrinting ? [] : uploadWarnings(it);
        if (upWarn.length) { r.classList.add('upw'); tx.appendChild(el('div', 'l3 upwarn', `⚠ ${upWarn.join(' · ')}`)); }

        // Where it comes from: the past run, the file, the link, who added it.
        const l4 = el('div', 'l4');
        const meta = [];
        if (it.from_run) {
            const [mark] = RES[run.result] || RES.unknown;
            meta.push(el('span', '', `↻ of ${run.start ? dayClock(toDate(run.start)) : 'an earlier print'} ${mark}`));
        }
        if (it.file_name) meta.push(el('span', '', it.file_name));
        else if (it.from_run || it.design_id) {
            const w = el('span', 'warn', mw.no_file ? `no file: ${mw.no_file}; start it from Bambu Handy`
                                                     : 'no .3mf on the share: start it from Bambu Handy');
            if (mw.no_file) w.title = 'Bambu Handy converts MakerWorld profiles for your printer in Bambu’s cloud; the page can only print a profile made for it.';
            meta.push(w);
        }
        if (mw.note) meta.push(el('span', 'mut', mw.note));
        if (it.link) {
            const a = el('a', '', /makerworld\.com/.test(it.link) ? 'MakerWorld ↗' : 'link ↗');
            a.href = it.link; a.target = '_blank'; a.rel = 'noopener noreferrer';
            meta.push(a);
        }
        if (it.by) meta.push(el('span', '', `by ${it.by}${it.added ? ` · ${dayClock(toDate(it.added))}` : ''}`));
        const proj = projectsMap[it.project];
        if (proj || can('queue.edit')) {
            const pb = el(can('queue.edit') ? 'button' : 'span', 'qproj' + (proj ? '' : ' none'), proj ? `📁 ${proj.name}` : '📁');
            if (can('queue.edit')) {
                pb.type = 'button';
                pb.title = proj ? `Project “${proj.name}”. Click to change.` : 'Put it in a project (plates that belong together)';
                pb.addEventListener('click', () => editItemProject(it));
            }
            meta.unshift(pb);
        }
        meta.forEach((m, i) => { if (i) l4.append(' · '); l4.appendChild(m); });
        if (meta.length) tx.appendChild(l4);

        tx.title = [title, it.note, it.file_name ? `File: ${it.file_name}` : null,
                    fi.prediction ? `Sliced: ${fmtDur(fi.prediction)}${fi.weight ? ` · ${grams(fi.weight)}` : ''}` : null,
                    it.link, it.by ? `added by ${it.by}` : null, it.added ? dayClock(toDate(it.added)) : null,
                    pr.message ? `Last print attempt: ${pr.message}` : null].filter(Boolean).join('\n');

        // Estimate: click to set or change it.
        const est = el('button', 'est' + (it.est_s ? (['history', 'file', 'makerworld'].includes(it.est_src) ? ' derived' : '') : ' none'));
        est.type = 'button';
        if (it.est_s) {
            est.append(`≈ ${fmtDur(it.est_s)}`);
            if (!isPrinting && eta[n]) {      // "done" is hidden on phones: the weekday makes it too wide
                const sm = el('small', '', `~${weekClock(new Date(eta[n]))}`);
                sm.prepend(el('span', 'dw', 'done '));
                est.appendChild(sm);
            }
            if (isPrinting && active && toDate(lastStatus.end_time)) est.appendChild(el('small', '', `ends ${clock(toDate(lastStatus.end_time))}`));
        } else est.append(can('queue.edit') ? '+ time' : '');
        est.title = it.est_src === 'history' ? (it.from_run ? 'How long the re-printed run took. Click to set your own.'
                                                            : 'From the last print with this name. Click to set your own.')
            : it.est_src === 'file' ? 'From the sliced .3mf. Click to set your own.'
            : it.est_src === 'makerworld' ? 'From the MakerWorld profile. Click to set your own.'
            : it.est_s ? 'Estimated print time. Click to change.' : 'Add an estimated print time (e.g. 2h 30m)';
        if (can('queue.edit')) est.addEventListener('click', () => editEstimate(est, it));
        else { est.disabled = true; est.title = est.title.replace(/ Click to (set your own|change)\.$/, ''); }
        if (!isPrinting && it.eta_real && it.eta)
            est.title += `\nDone ~${dayClock(new Date(it.eta_real))} realistic (~${dayClock(new Date(it.eta))} back to back).`;

        const ops = el('div', 'ops');
        const btn = (label, title, body) => {
            const b = el('button', '', label); b.type = 'button'; b.title = title;
            b.addEventListener('click', () => queueOp({...body, id: it.id}));
            ops.appendChild(b);
        };
        if (!isPrinting && can('print')) {
            const pr2 = it.print || {};
            if (it.held) {
                const ob = el('button', 'okbtn', 'OK'); ob.type = 'button';
                ob.title = 'Let this file print (▶ and auto-start)';
                ob.addEventListener('click', async () => {
                    const up = it.upload || {};
                    const facts = [`Sent by ${it.by}: ${it.file_name}`, up.bed ? `Plate: ${up.bed}` : null,
                                   ...upWarn.map(x => `⚠ ${x}`)].filter(Boolean).join('\n');
                    const auto = ((lastQueue || {}).autostart || {}).on;
                    if (!confirm(`Let "${it.title}" print?\n\n${facts}\n\nOnly approve files from people you trust. `
                        + (auto ? 'Auto-start is ON: it can start by itself when its turn comes.' : 'It prints when you press ▶.'))) return;
                    ob.disabled = true;
                    if (!await queueOp({op: 'approve', id: it.id})) { ob.disabled = false; pollQueue(); }
                });
                ops.appendChild(ob);
            } else if (['requested', 'claimed'].includes(pr2.state)) {
                btn('■', 'Cancel the print request', {op: 'print_cancel'});
            } else {
                const why = printBlockers(it, v);
                const pb = el('button', 'pbtn', '▶'); pb.type = 'button';
                pb.disabled = why.length > 0;
                pb.title = why.length ? `Can't print: ${why.join(', ')}.` : `Print "${it.title}" now (Bambu Studio on ${(v.bridge || {}).host || 'a print bridge computer'} sends it)`;
                pb.addEventListener('click', async () => {
                    const pw = lastStatus.plate_wash || {};
                    // Never blocks: a due plate wash is only a warning (2.7).
                    const washWarn = pw.due ? `\n\n⚠ The plate is due a wash (${pw.reasons.join(', ')} since the last wash). `
                        + 'Wash it first if you can, then press Plate washed.' : '';
                    if (!confirm(`Print "${it.title}" now?\n\nFile: ${it.file_name}\nA print bridge computer opens it in Bambu Studio, slices it and sends it to the printer.${washWarn}`)) return;
                    pb.disabled = true;
                    try {
                        const resp = await fetch('api/queue', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                                               body: JSON.stringify({op: 'print', id: it.id})});
                        if (resp.ok) renderQueue(await resp.json());
                        else { alert(await resp.text()); pb.disabled = false; }
                    } catch (err) { pb.disabled = false; }
                });
                ops.appendChild(pb);
            }
        }
        if (can('queue.edit')) {
            btn('✓', 'Mark as printed', {op: 'done'});
            btn('✕', 'Remove from the queue', {op: 'remove'});
        }
        r.append(grip, pic, tx, est, ops);
        return r;
    };
    // The plate printing now joins the group of its project's next plates (2.13.2):
    // one printing + one queued plate of a project get a header too.
    const pid0 = queued.length && queued[0].project && projectsMap[queued[0].project] ? queued[0].project : null;
    const lead = pid0 ? printing.find(p => p.project === pid0) : null;
    printing.filter(it => it !== lead).forEach(it => box.appendChild(row(it, 0, true)));
    // Projects (2.4): consecutive items of one project get a header and fold
    // (by default); a folded group still shows its next plate. The order stays exactly as queued.
    for (let n = 0; n < queued.length;) {
        const pid = queued[n].project && projectsMap[queued[n].project] ? queued[n].project : null;
        let end = n + 1;
        while (pid && end < queued.length && queued[end].project === pid) end++;
        const withLead = n === 0 && !!lead;
        if (!pid || end - n + (withLead ? 1 : 0) < 2) { for (; n < end; n++) box.appendChild(row(queued[n], n, false)); continue; }
        const folded = qFold[pid] !== false;
        box.appendChild(queueGroupHead(pid, queued.slice(n, end), eta[end - 1], folded, withLead));
        if (withLead) {
            const r = row(lead, 0, true);
            r.classList.add('qin');
            const tag = r.querySelector('.qproj');
            if (tag) tag.textContent = '📁';
            box.appendChild(r);
        }
        for (const first = n; n < end; n++) {
            const r = row(queued[n], n, false);
            r.classList.add('qin');
            const tag = r.querySelector('.qproj');
            if (tag) tag.textContent = '📁';        // the header names it
            if (folded && n > first) r.hidden = true;
            box.appendChild(r);
        }
    }
    if (!queued.length && !printing.length) box.appendChild(el('div', 'qempty', can('queue.edit')
        ? 'Nothing queued. Paste a MakerWorld link (or type the job’s name) to add what should print next; it is ticked off when that print starts.'
        : 'Nothing queued.'));
    const done = $('qdone');
    done.replaceChildren();
    if ((v.done || []).length) {
        done.appendChild(el('span', '', 'Printed recently:'));
        for (const it of v.done.slice(0, 6)) {
            const sp = el('span');
            sp.append(`${it.result === 'failed' || it.result === 'cancelled' ? '✕' : '✓'} ${it.title}`);
            if (can('queue.edit')) {
                const b = el('button', '', '↺'); b.type = 'button'; b.title = 'Put back in the queue';
                b.addEventListener('click', () => queueOp({op: 'requeue', id: it.id}));
                sp.append(' ', b);
            }
            done.appendChild(sp);
        }
    }
}

// Auto-start: switch in the header; a bar above the list shows the countdown
// (with Cancel) or why it waits. The server runs the countdown; this only shows it.
let autoDeadline = null, autoTicker = null;
function renderAuto(a) {
    const b = $('q-auto'), bar = $('q-autobar');
    b.hidden = false;
    b.textContent = a.on ? '⏵ Auto-start on' : 'Auto-start off';
    b.classList.toggle('on', !!a.on);
    b.title = a.on ? 'The first item starts by itself 30 s after the printer is ready and the plate is clear. Click to switch off.'
                   : 'Switch on to start the first queued item by itself (30 s countdown you can cancel, here or on the phone).';
    b.disabled = !can('print');
    if (!can('print')) b.title = a.on ? 'Auto-start is on: the first queued item starts by itself when the printer is ready.' : 'Auto-start is off.';
    b.onclick = async () => {
        if (!can('print')) return;
        const on = !a.on;
        if (on && !confirm(`Switch auto-start on?

When the printer is idle, the plate is marked clear (by you or the camera) and the bridge is online, the FIRST queued item starts by itself after a ${a.seconds || 30} s countdown. You can cancel it here or on the phone.`)) return;
        b.disabled = true;
        try {
            const resp = await fetch('api/autostart', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                                       body: JSON.stringify({op: 'set', on})});
            if (resp.ok) renderQueue(await resp.json()); else alert(await resp.text());
        } catch (err) { /* next poll shows the real state */ }
        b.disabled = false;
    };
    clearInterval(autoTicker);
    bar.replaceChildren();
    bar.className = 'qautobar';
    const cd = a.countdown;
    if (cd) {
        autoDeadline = Date.now() + cd.left * 1000;
        bar.classList.add('go');
        const sec = el('span', 'sec');
        const txt = el('span', 'grow');
        txt.append('⏵ Starting ', el('b', '', (cd.title || '').replace(/_/g, ' ')), ' in ', sec);
        const cancel = el('button', 'btn danger', 'Cancel'); cancel.type = 'button';
        cancel.addEventListener('click', async () => {
            cancel.disabled = true;
            try {
                const resp = await fetch('api/autostart', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                                           body: JSON.stringify({op: 'cancel'})});
                if (resp.ok) renderQueue(await resp.json());
            } catch (err) { cancel.disabled = false; }
        });
        bar.append(txt, ...(can('print') ? [cancel] : []));
        const tick = () => { sec.textContent = `${Math.max(0, Math.ceil((autoDeadline - Date.now()) / 1000))} s`; };
        tick();
        autoTicker = setInterval(tick, 250);
        bar.hidden = false;
    } else if (a.on && a.waiting) {
        bar.append(el('span', 'grow', `Auto-start is waiting: ${a.waiting}.`));
        bar.hidden = false;
    } else bar.hidden = true;
}

// Colours (2.11): which AMS tray each of the file's filaments prints from.
// Bambu Studio maps one filament per tray by type and colour, so the bridge
// prints a copy of the file recoloured to the picked trays (server.py
// colored_job); every filament needs a tray, each tray once.
function colorFilaments(it) {
    const own = (it.filaments || []).filter(f => f.id);
    return own.length ? own : ((it.fileinfo || {}).filaments || []).filter(f => f.id);
}

function amsTrays() {
    const s = lastStatus || {};
    return ['tray_1', 'tray_2', 'tray_3', 'tray_4'].map((k, i) => ({slot: `A${i + 1}`, t: s[k]}))
        .filter(x => x.t && !x.t.empty);
}

function pickColors(it) {
    const fils = colorFilaments(it), trays = amsTrays(), cur = it.colors || {};
    const dlg = el('dialog', 'cdlg');
    dlg.appendChild(el('h3', '', `Colours: ${(it.title || '').replace(/_/g, ' ')}`));
    dlg.appendChild(el('p', 'mut', 'Pick the AMS tray for each filament. Bambu Studio puts one filament on a tray, so each tray once. '
        + 'The print bridge prints a copy of the file in these colours; if the AMS changes before ▶, the print is refused and you pick again.'));
    if (!trays.length) dlg.appendChild(el('p', 'warn', 'The AMS trays can’t be read right now.'));
    const sels = [];
    const grid = el('div', 'cgrid');
    for (const f of fils) {
        const type = (f.type || f.name || '').split(' ')[0].toUpperCase();
        const row = el('div', 'crow');
        const from = el('span', 'cfrom');
        from.append(dot(f.color), ` ${f.type || f.name || 'Filament'} ${f.id}`, f.grams ? el('small', '', ` ${grams(num(f.grams))}`) : '');
        const sel = el('select');
        sel.appendChild(new Option('— pick a tray —', ''));
        for (const {slot, t} of trays) {
            const same = !type || (t.type || '').toUpperCase() === type;
            const o = new Option(`${slot} · ${t.name || t.type || '?'}${same ? '' : ` (${t.type}, not ${type})`}`, slot);
            o.disabled = !same;
            sel.appendChild(o);
        }
        sel.value = (cur[f.id] || {}).slot || '';
        const to = dot(null);
        const paint = () => { const tr = trays.find(x => x.slot === sel.value); to.style.background = tr ? tr.t.color : ''; to.classList.toggle('none', !tr); };
        sel.addEventListener('change', () => { paint(); check(); });
        paint();
        sels.push([f.id, sel]);
        row.append(from, el('span', 'arrow', '→'), sel, to);
        grid.appendChild(row);
    }
    dlg.appendChild(grid);
    const msg = el('p', 'warn', '');
    dlg.appendChild(msg);
    const bar = el('div', 'cbar');
    const save = el('button', 'pri', 'Save'), clear = el('button', '', 'As in the file'), cancel = el('button', '', 'Cancel');
    [save, clear, cancel].forEach(b => { b.type = 'button'; });
    clear.title = 'Forget the picks: Studio maps the file’s colours to the AMS by itself';
    clear.disabled = !it.colors;
    bar.append(save, clear, cancel);
    dlg.appendChild(bar);
    function check() {
        const vals = sels.map(([, s]) => s.value);
        const dup = vals.filter((v, i) => v && vals.indexOf(v) !== i);
        msg.textContent = dup.length ? `${dup[0]} is picked twice: each tray once.` : vals.some(v => !v) ? 'Pick a tray for every filament.' : '';
        save.disabled = !!msg.textContent;
    }
    check();
    const send = async colors => {
        save.disabled = clear.disabled = true;
        const resp = await fetch('api/queue', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                               body: JSON.stringify({op: 'colors', id: it.id, colors})}).catch(() => null);
        if (resp && resp.ok) { renderQueue(await resp.json()); dlg.close(); }
        else {
            const why = resp ? await resp.text() : 'Could not save.';
            check();
            msg.textContent = why;
            clear.disabled = !it.colors;
        }
    };
    save.addEventListener('click', () => send(Object.fromEntries(sels.map(([id, s]) => [id, s.value]))));
    clear.addEventListener('click', () => send({}));
    cancel.addEventListener('click', () => dlg.close());
    dlg.addEventListener('close', () => dlg.remove());
    document.body.appendChild(dlg);
    dlg.showModal();
}

function editEstimate(btn, it) {
    const inp = el('input', 'est-in');
    inp.placeholder = '2h 30m';
    inp.value = it.minutes ? fmtDur(it.minutes * 60) : '';
    let finished = false;
    const finish = async save => {
        if (finished) return;
        finished = true;
        if (save) {
            const m = parseDur(inp.value);
            if (inp.value.trim() && m === null) { finished = false; inp.classList.add('bad'); inp.focus(); return; }
            await queueOp({op: 'edit', id: it.id, minutes: m || ''});
        } else renderQueue();
    };
    inp.addEventListener('keydown', ev => {
        if (ev.key === 'Enter') { ev.preventDefault(); finish(true); }
        if (ev.key === 'Escape') { ev.stopPropagation(); finish(false); }
    });
    inp.addEventListener('blur', () => finish(true));
    btn.replaceWith(inp);
    inp.focus();
    inp.select();
}

// Drag to reorder: the row follows the pointer, the others slide out of the
// way; on release the new order is saved.
function startDrag(ev, row) {
    if (ev.button !== undefined && ev.button !== 0) return;
    ev.preventDefault();
    // Only visible rows are dragged; a folded project moves as a whole with its visible plate.
    const allRows = [...$('qlist').querySelectorAll('.q.queued')];
    const rows = allRows.filter(r => !r.hidden);
    const idx = rows.indexOf(row);
    if (idx < 0 || rows.length < 2) return;
    const step = row.getBoundingClientRect().height + 4;   // row + grid gap
    // Row middles as they are now: project headers sit between some rows.
    const mids = rows.map(r => { const b = r.getBoundingClientRect(); return b.top + b.height / 2; });
    const grip = ev.currentTarget;
    grip.setPointerCapture(ev.pointerId);
    dragging = {row, rows, idx, target: idx, y0: ev.clientY, step};
    row.classList.add('dragging');
    $('qlist').classList.add('sorting');
    const move = e => {
        const lo = mids[0] - mids[idx], hi = mids[rows.length - 1] - mids[idx];
        const dy = Math.max(lo, Math.min(hi, e.clientY - dragging.y0));
        row.style.transform = `translateY(${dy}px)`;
        const target = mids.filter((m, i) => i !== idx && m < mids[idx] + dy).length;
        dragging.target = target;
        rows.forEach((r, i) => {
            if (r === row) return;
            const shift = idx < target && i > idx && i <= target ? -step : idx > target && i < idx && i >= target ? step : 0;
            r.style.transform = shift ? `translateY(${shift}px)` : '';
        });
    };
    const up = async () => {
        grip.removeEventListener('pointermove', move);
        grip.removeEventListener('pointerup', up);
        grip.removeEventListener('pointercancel', up);
        const {target} = dragging;
        const shown = rows.map(r => r.dataset.id);
        shown.splice(target, 0, shown.splice(idx, 1)[0]);
        // The whole order: a folded group's hidden plates move with its visible plate.
        const block = {};
        let head = null;
        for (const r of allRows) {
            if (!r.hidden || head === null) { head = r.dataset.id; block[head] = []; }
            block[head].push(r.dataset.id);
        }
        const ids = shown.flatMap(id => block[id] || [id]);
        dragging = null;
        $('qlist').classList.remove('sorting');
        if (target !== idx) {
            // Show the new order at once; the server's answer redraws it.
            const byId = Object.fromEntries((lastQueue.queued || []).map(i => [i.id, i]));
            lastQueue = {...lastQueue, queued: ids.map(i => byId[i]).filter(Boolean)};
            renderQueue();
            if (!await queueOp({op: 'order', ids})) pollQueue();
        } else renderQueue();
    };
    grip.addEventListener('pointermove', move);
    grip.addEventListener('pointerup', up);
    grip.addEventListener('pointercancel', up);
}

// Add: a MakerWorld link fills in name, picture, time and filaments (the
// server reads MakerWorld), and lets the queue recognise the print by its
// design. A plain name is recognised only when the job has that name.
const MW_LINK = /makerworld\.com\/(?:[a-z]{2}(?:-[a-z]{2,4})?\/)?models\/\d+/i;
const MAX_UPLOAD = 95e6;        // uploads.MAX_BYTES
function pickFile(f) {
    const b = $('qfilebtn');
    if (!f) $('qfile').value = '';
    b.textContent = f ? `📎 ${f.name}` : '📎 .3mf';
    b.classList.toggle('on', !!f);
}
$('qfilebtn').addEventListener('click', () => {
    if ($('qfile').files.length) pickFile(null); else $('qfile').click();      // a second click takes it out
});
$('qfile').addEventListener('change', () => {
    const f = $('qfile').files[0];
    if (!f) { pickFile(null); return; }
    const bad = !/\.3mf$/i.test(f.name) ? 'Pick a Bambu Studio project (.3mf).'
        : f.size > MAX_UPLOAD ? `The file is larger than ${MAX_UPLOAD / 1e6} MB.` : '';
    if (bad) { pickFile(null); alert(bad); } else pickFile(f);
});

// XMLHttpRequest: fetch can't say how much has been sent.
const sendFile = (f, meta, progress) => new Promise((ok, fail) => {
    const form = new FormData();
    form.append('meta', JSON.stringify({...meta, name: f.name}));
    form.append('file', f, f.name);
    const x = new XMLHttpRequest();
    x.open('POST', 'api/queue/upload');
    x.upload.addEventListener('progress', e => { if (e.lengthComputable) progress(e.loaded / e.total); });
    x.addEventListener('load', () => ok({status: x.status, text: x.responseText}));
    x.addEventListener('error', () => fail(new Error('no connection')));
    x.send(form);
});

async function addFile(f, meta, btn) {
    btn.disabled = true;
    const label = btn.textContent;
    try {
        const r = await sendFile(f, meta, p => { btn.textContent = p < 1 ? `${Math.floor(p * 100)}%` : 'Checking…'; });
        if (r.status === 401) { location.href = '/login'; return; }
        if (r.status !== 200) { alert(r.text.startsWith('<') ? `Could not send it (HTTP ${r.status}).` : r.text.slice(0, 300)); return; }
        renderQueue(JSON.parse(r.text));
        pickFile(null);
        for (const k of ['qtitle', 'qnote', 'qlink', 'qmin']) $(k).value = '';
    } catch (err) {
        alert('Could not send it (no connection).');
    } finally {
        btn.disabled = false;
        btn.textContent = label;
    }
}

$('qadd').addEventListener('submit', async ev => {
    ev.preventDefault();
    const title = $('qtitle').value.trim(), link = $('qlink').value.trim();
    const file = $('qfile').files[0];
    if (!file && !title && !MW_LINK.test(link)) { $('qtitle').classList.add('bad'); $('qtitle').focus(); return; }
    $('qtitle').classList.remove('bad');
    const minText = $('qmin').value.trim();
    const minutes = parseDur(minText);
    if (minText && minutes === null) { $('qmin').classList.add('bad'); $('qmin').focus(); return; }
    $('qmin').classList.remove('bad');
    const btn = $('qadd').querySelector('button[type=submit]');
    if (file) {
        if (link) { alert('Send either a file or a link, not both.'); return; }
        await addFile(file, {title, note: $('qnote').value.trim(), minutes: minutes || '', project: $('qproj').value.trim()}, btn);
        return;
    }
    btn.disabled = true;
    const label = btn.textContent;
    // 2.11: a MakerWorld profile for this printer is downloaded to the share first (a few seconds).
    if (MW_LINK.test(link)) { btn.textContent = 'Getting it…'; btn.title = 'Reading MakerWorld and downloading the profile'; }
    try {
        const resp = await fetch('api/queue', {method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({op: 'add', title, note: $('qnote').value.trim(), link, minutes: minutes || '',
                                  ...($('qproj').value.trim() ? {project: $('qproj').value.trim()} : {})})});
        if (resp.status === 401) { location.href = '/login'; return; }
        if (!resp.ok) { alert(`Could not add it: ${(await resp.text()).slice(0, 200)}`); return; }
        renderQueue(await resp.json());
        for (const k of ['qtitle', 'qnote', 'qlink', 'qmin']) $(k).value = '';
    } catch (err) {
        alert('Could not add it (no connection).');
    } finally {
        btn.disabled = false;
        btn.textContent = label;
        btn.title = '';
    }
});

async function pollQueue() {
    try {
        const resp = await fetch('api/queue', {cache: 'no-store'});
        if (resp.ok) renderQueue(await resp.json());
    } catch (e) { /* keep the last view */ }
}

// ---------------------------------------------------------------- shared files

const fmtSize = b => b >= 1e6 ? `${(b / 1e6).toFixed(1)} MB` : `${Math.max(1, Math.round(b / 1e3))} KB`;

// Projects are collapsed by default; which ones are open is remembered.
const openProjects = new Set((() => { try { return JSON.parse(localStorage.getItem('openProjects') || '[]'); } catch (e) { return []; } })());
const saveOpen = () => { try { localStorage.setItem('openProjects', JSON.stringify([...openProjects])); } catch (e) { /* private mode */ } };

function renderFiles(files) {
    const box = $('files');
    box.replaceChildren();
    if (!files.length) { box.appendChild(el('div', 'empty', 'No shared files yet.')); return; }
    const groups = new Map();
    for (const f of files) {
        const k = f.project || 'Other';
        if (!groups.has(k)) groups.set(k, []);
        groups.get(k).push(f);
    }
    for (const [project, list] of groups) {
        const det = el('details', 'proj');
        det.open = openProjects.has(project);
        det.addEventListener('toggle', () => { det.open ? openProjects.add(project) : openProjects.delete(project); saveOpen(); });
        const sum = el('summary');
        const total = list.reduce((n, f) => n + f.size, 0);
        sum.append(el('span', '', nice(project)), el('em', '', `${list.length} file${list.length === 1 ? '' : 's'} · ${fmtSize(total)}`));
        det.appendChild(sum);
        const grid = el('div', 'flist');
        for (const f of list) {
            const row = el('div', 'f');
            const ext = f.name.split('.').pop();
            const n = el('div', 'n');
            const t = el('div', '', f.name); t.title = f.path;
            n.append(t, el('small', '', `${fmtSize(f.size)} · ${dayClock(new Date(f.modified * 1000))}`));
            row.append(el('div', 'ext', ext), n, downloadLink(f.path, f.size));
            grid.appendChild(row);
        }
        det.appendChild(grid);
        box.appendChild(det);
    }
}

// ---------------------------------------------------------------- polling

let timer = null, slowTimer = null;

async function poll() {
    clearTimeout(timer);
    try {
        const resp = await fetch('api/status', {cache: 'no-store'});
        if (resp.status === 401) { location.href = '/login'; return; }
        if (resp.ok) render(await resp.json());
        else $('updated').textContent = 'Status unavailable, retrying…';
    } catch (e) {
        $('updated').textContent = 'Connection lost, retrying…';
    }
    timer = setTimeout(poll, document.hidden ? 30000 : 5000);
}

async function pollSlow() {
    clearTimeout(slowTimer);
    pollTemps();
    pollQueue();
    try {
        const [h, f] = await Promise.all([fetch('api/history', {cache: 'no-store'}), fetch('api/files', {cache: 'no-store'})]);
        if (h.ok) {
            historyData = await h.json();
            setProjects(historyData.projects);
            renderStats(); renderHistory();
            if (lastStatus.print_status !== undefined) render(lastStatus);   // profile of the job on screen
        }
        if (f.ok) renderFiles((await f.json()).files || []);
    } catch (e) { /* keep the last view */ }
    slowTimer = setTimeout(pollSlow, document.hidden ? 300000 : 60000);
}

document.addEventListener('visibilitychange', () => { if (!document.hidden) { poll(); pollSlow(); } });
poll();
pollSlow();
