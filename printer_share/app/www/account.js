// Account page: everyone's own account (password, devices); for admins also
// people (users, roles, permissions) and the activity log. The server checks
// every change; this page only shows what the person may do.

const $ = id => document.getElementById(id);
const el = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = text;
    return n;
};
const toDate = iso => { if (!iso) return null; const d = new Date(iso); return isNaN(d) ? null : d; };
const clock = d => d.toLocaleTimeString([], {hour: '2-digit', minute: '2-digit', hour12: false});
const dayClock = d => {
    if (!d) return '';
    const today = new Date(), y = new Date(Date.now() - 864e5);
    const same = (a, b) => a.toDateString() === b.toDateString();
    if (same(d, today)) return clock(d);
    if (same(d, y)) return `yesterday ${clock(d)}`;
    return `${d.toLocaleDateString([], {day: 'numeric', month: 'short', ...(d.getFullYear() !== today.getFullYear() ? {year: 'numeric'} : {})})} ${clock(d)}`;
};
const ago = iso => {
    const d = toDate(iso);
    if (!d) return 'never';
    const s = (Date.now() - d) / 1000;
    if (s < 15 * 60) return 'now';
    if (s < 3600) return `${Math.round(s / 60)} min ago`;
    if (s < 86400) return `${Math.round(s / 3600)} h ago`;
    if (s < 30 * 86400) return `${Math.round(s / 86400)} d ago`;
    return dayClock(d);
};

// "Chrome on Android", "Home-screen app on iPhone", …
function device(ua) {
    ua = ua || '';
    const os = /iPhone/.test(ua) ? 'iPhone' : /iPad/.test(ua) ? 'iPad' : /Android/.test(ua) ? 'Android'
        : /Windows/.test(ua) ? 'Windows' : /Mac OS X|Macintosh/.test(ua) ? 'Mac' : /Linux/.test(ua) ? 'Linux' : 'a device';
    if (/iPhone|iPad/.test(ua) && !/Safari\//.test(ua)) return `Home-screen app on ${os}`;
    const br = /Edg\//.test(ua) ? 'Edge' : /OPR\//.test(ua) ? 'Opera' : /Firefox\/|FxiOS/.test(ua) ? 'Firefox'
        : /CriOS|Chrome\//.test(ua) ? 'Chrome' : /Safari\//.test(ua) ? 'Safari' : '';
    return br ? `${br} on ${os}` : os[0].toUpperCase() + os.slice(1);
}

// Easy to read out or type on a phone: no 0/o, 1/l/i.
function newPassword() {
    const abc = 'abcdefghjkmnpqrstuvwxyz23456789';
    const r = crypto.getRandomValues(new Uint32Array(12));
    const s = [...r].map(x => abc[x % abc.length]).join('');
    return `${s.slice(0, 4)}-${s.slice(4, 8)}-${s.slice(8)}`;
}

async function copy(text, btn) {
    try { await navigator.clipboard.writeText(text); btn.textContent = 'Copied'; }
    catch (e) { btn.textContent = 'Select it and copy'; }
    setTimeout(() => { btn.textContent = 'Copy'; }, 2000);
}

async function api(path, body) {
    const resp = await fetch(path, body === undefined ? {cache: 'no-store'}
        : {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
    if (resp.status === 401) { location.href = '/login'; throw new Error('login required'); }
    if (!resp.ok) throw new Error((await resp.text()).slice(0, 300) || `HTTP ${resp.status}`);
    return resp.json();
}

let ACC = null, USERS = null, openUser = null;
const can = p => !!(ACC && ACC.me && ACC.me.perms.includes(p));
const PERM_SHORT = {'history.annotate': 'Comments & favourites', 'queue.edit': 'Queue', 'queue.upload': 'Send files', 'print': 'Start prints',
                    'history.manage': 'Delete runs', 'spools.manage': 'Spools', 'control': 'Printer control',
                    'users.manage': 'Manage people'};

// ---------------------------------------------------------------- me + devices

function renderMe() {
    const me = ACC.me;
    $('me-av').textContent = (me.name || '?').trim()[0].toUpperCase();
    $('me-name').textContent = me.name;
    $('me-sub').textContent = `${me.builtin ? 'built-in admin' : '@' + me.username} · ${me.role_label}`;
    const ul = $('me-can');
    ul.replaceChildren(el('li', '', 'Watch the printer'),
                       ...Object.keys(PERM_SHORT).filter(p => me.perms.includes(p)).map(p => el('li', '', PERM_SHORT[p])));
    $('me-builtin').hidden = !me.builtin;
    $('pw-card').hidden = me.builtin;
    $('pw-user').value = me.username || '';
}

function renderDevices() {
    const box = $('dev-list');
    box.replaceChildren();
    const list = ACC.sessions || [];
    for (const s of list) {
        const it = el('div', 'item');
        const b = el('b', '', device(s.agent));
        if (s.current) b.appendChild(el('span', 'chip green', 'this device'));
        it.appendChild(b);
        it.appendChild(el('small', '', `last used ${ago(s.last_seen)} · logged in ${dayClock(toDate(s.created))}${s.ip ? ` · ${s.ip}` : ''}`));
        const side = el('div', 'side');
        if (s.current) {
            const a = el('a', 'btn ghost small', 'Log out'); a.href = '/logout';
            side.appendChild(a);
        } else {
            const x = el('button', 'btn ghost small', 'Log out'); x.type = 'button';
            x.addEventListener('click', async () => {
                x.disabled = true;
                try { ACC = await api('api/account', {op: 'logout_device', id: s.id}); renderDevices(); }
                catch (e) { alert(e.message); x.disabled = false; }
            });
            side.appendChild(x);
        }
        it.appendChild(side);
        box.appendChild(it);
    }
    $('dev-others').hidden = list.filter(s => !s.current).length === 0;
}

$('dev-others').addEventListener('click', async () => {
    if (!confirm('Log out all your other devices? They will need your password again.')) return;
    try { ACC = await api('api/account', {op: 'logout_others'}); renderDevices(); } catch (e) { alert(e.message); }
});

$('pw-form').addEventListener('submit', async ev => {
    ev.preventDefault();
    const msg = $('pw-msg');
    const nw = $('pw-new').value;
    msg.className = 'msg bad';
    if (nw.length < (ACC.min_password || 8)) { msg.textContent = `At least ${ACC.min_password || 8} characters.`; return; }
    if (nw !== $('pw-new2').value) { msg.textContent = "The new passwords don't match."; return; }
    msg.className = 'msg'; msg.textContent = 'Saving…';
    try {
        ACC = await api('api/account', {op: 'password', current: $('pw-cur').value, new: nw});
        for (const k of ['pw-cur', 'pw-new', 'pw-new2']) $(k).value = '';
        msg.className = 'msg ok'; msg.textContent = 'Password changed.';
        renderDevices();
    } catch (e) { msg.className = 'msg bad'; msg.textContent = e.message; }
});

// ---------------------------------------------------------------- people (admins)

const roleOf = key => (USERS.roles || []).find(r => r.key === key) || {perms: [], label: key};

// Permission ticks: the role's defaults, changed per person if wanted.
function permBoxes(role, ticked) {
    const box = el('div', 'perms');
    const draw = (r, t) => {
        box.replaceChildren();
        const base = new Set(roleOf(r).perms);
        for (const p of USERS.perms) {
            const lab = el('label');
            const cb = el('input'); cb.type = 'checkbox'; cb.value = p.key;
            cb.checked = r === 'admin' || t.has(p.key);
            cb.disabled = r === 'admin';
            const txt = el('span', '', p.label);
            const note = () => {
                const ex = txt.querySelector('.extra');
                if (ex) ex.remove();
                if (r !== 'admin' && cb.checked !== base.has(p.key)) txt.append(' ', el('span', 'extra', cb.checked ? '(added)' : '(taken away)'));
            };
            cb.addEventListener('change', note);
            note();
            lab.append(cb, txt);
            box.appendChild(lab);
        }
    };
    draw(role, new Set(ticked));
    box.setRole = r => draw(r, new Set(roleOf(r).perms));
    box.value = () => [...box.querySelectorAll('input:checked')].map(c => c.value);
    return box;
}

function roleSelect(value, onChange) {
    const sel = el('select');
    for (const r of USERS.roles) {
        const o = el('option', '', r.label); o.value = r.key; o.selected = r.key === value;
        sel.appendChild(o);
    }
    const about = el('div', 'about', roleOf(value).about);
    sel.addEventListener('change', () => { about.textContent = roleOf(sel.value).about; onChange(sel.value); });
    return [sel, about];
}

function showNewPassword(name, username, password, what) {
    const box = $('u-new');
    box.replaceChildren();
    box.appendChild(el('p', '', `${what} Send these to ${name}; the password isn't shown again:`));
    const code = el('code', '', `${location.origin}\nUsername: ${username}\nPassword: ${password}`);
    code.style.whiteSpace = 'pre-wrap';
    const row = el('div', 'row');
    const cp = el('button', 'btn small', 'Copy'); cp.type = 'button';
    cp.addEventListener('click', () => copy(code.textContent, cp));
    const ok = el('button', 'btn ghost small', 'Done'); ok.type = 'button';
    ok.addEventListener('click', () => { box.hidden = true; box.replaceChildren(); });
    row.append(el('span', 'grow'), cp, ok);
    box.append(code, row);
    box.hidden = false;
    box.scrollIntoView({behavior: 'smooth', block: 'nearest'});
}

function addForm() {
    const box = $('u-add');
    box.replaceChildren();
    const name = el('input'); name.placeholder = 'e.g. Mum'; name.maxLength = 60;
    const user = el('input'); user.placeholder = 'e.g. mum'; user.maxLength = 40;
    user.autocapitalize = 'none'; user.spellcheck = false;
    let userTouched = false;
    user.addEventListener('input', () => { userTouched = true; });
    name.addEventListener('input', () => {
        if (!userTouched) user.value = name.value.toLowerCase().normalize('NFD').replace(/[̀-ͯ]/g, '')
            .replace(/[^a-z0-9._-]+/g, '.').replace(/^[._-]+|[._-]+$/g, '').slice(0, 40);
    });
    const pw = el('input', 'mono'); pw.value = newPassword(); pw.autocomplete = 'off'; pw.spellcheck = false;
    const regen = el('button', 'btn ghost small', '↻'); regen.type = 'button'; regen.title = 'Another password';
    regen.addEventListener('click', () => { pw.value = newPassword(); });
    let perms;
    const [sel, about] = roleSelect('queue', r => perms.setRole(r));
    perms = permBoxes('queue', roleOf('queue').perms);
    const lab = (t, ...kids) => { const l = el('label', '', t); l.append(...kids); return l; };
    const pwRow = el('div', 'row'); pw.classList.add('grow'); pwRow.append(pw, regen);
    const two = el('div', 'two'); two.append(lab('Name (shown on the page)', name), lab('Username (to log in)', user));
    const msg = el('span', 'msg');
    const save = el('button', 'btn', 'Add'); save.type = 'button';
    const cancel = el('button', 'btn ghost', 'Cancel'); cancel.type = 'button';
    cancel.addEventListener('click', () => { box.hidden = true; });
    save.addEventListener('click', async () => {
        msg.className = 'msg'; msg.textContent = 'Saving…'; save.disabled = true;
        try {
            await api('api/users', {op: 'create', name: name.value, username: user.value, role: sel.value,
                                    password: pw.value, perms: perms.value()});
            box.hidden = true;
            showNewPassword(name.value.trim(), user.value.trim().toLowerCase(), pw.value, `${name.value.trim()} can log in now.`);
            await loadUsers();
        } catch (e) { msg.className = 'msg bad'; msg.textContent = e.message; }
        save.disabled = false;
    });
    const row = el('div', 'row'); row.append(msg, cancel, save);
    box.append(two, lab('Password', pwRow), lab('Role', sel), about, perms, row);
    box.hidden = false;
    name.focus();
}
$('u-add-btn').addEventListener('click', () => { if ($('u-add').hidden) addForm(); else $('u-add').hidden = true; });

function userEditor(u) {
    const box = el('div', 'editor');
    const name = el('input'); name.value = u.name || ''; name.maxLength = 60;
    let perms;
    const [sel, about] = roleSelect(u.role, r => perms.setRole(r));
    perms = permBoxes(u.role, u.perms);
    const en = el('label', 'switch'); const cb = el('input'); cb.type = 'checkbox'; cb.checked = u.enabled;
    en.append(cb, 'Can log in (untick to block without deleting)');
    const self = u.id === ACC.me.id;
    if (self) { cb.disabled = true; sel.disabled = true; }
    const lab = (t, ...kids) => { const l = el('label', '', t); l.append(...kids); return l; };
    const msg = el('span', 'msg');
    const act = async (body, confirmText, after) => {
        if (confirmText && !confirm(confirmText)) return;
        msg.className = 'msg'; msg.textContent = 'Saving…';
        try { await api('api/users', {...body, id: u.id}); if (after) after(); await loadUsers(); }
        catch (e) { msg.className = 'msg bad'; msg.textContent = e.message; }
    };
    const save = el('button', 'btn', 'Save'); save.type = 'button';
    save.addEventListener('click', () => act({op: 'update', name: name.value, role: sel.value, perms: perms.value(), enabled: cb.checked}));
    const reset = el('button', 'btn ghost', 'New password'); reset.type = 'button';
    reset.addEventListener('click', () => {
        const pw = newPassword();
        act({op: 'password', password: pw}, `Give ${u.name} a new password? Their devices are logged out and need the new one.`,
            () => showNewPassword(u.name, u.username, pw, `New password for ${u.name}.`));
    });
    const out = el('button', 'btn ghost', `Log out devices (${u.devices})`); out.type = 'button';
    out.disabled = !u.devices;
    out.addEventListener('click', () => act({op: 'logout'}, `Log ${u.name} out on all ${u.devices} device(s)?`));
    const del = el('button', 'btn danger', 'Delete'); del.type = 'button';
    del.hidden = self;
    del.addEventListener('click', () => act({op: 'delete'}, `Delete ${u.name} (${u.username})? Their comments and queue items stay; the login is gone for good.`,
                                            () => { openUser = null; }));
    const r1 = el('div', 'row'); r1.append(msg, save);
    const r2 = el('div', 'row'); r2.append(reset, out, el('span', 'grow'), del);
    const meta = el('div', 'about', [`@${u.username}`, u.created ? `added ${dayClock(toDate(u.created))}${u.created_by ? ` by ${u.created_by}` : ''}` : null,
                                     u.pw_changed ? `password set ${dayClock(toDate(u.pw_changed))}` : null].filter(Boolean).join(' · '));
    box.append(meta, lab('Name', name), lab('Role', sel), about, perms, en, r1, r2);
    return box;
}

function renderUsers() {
    const box = $('u-list');
    box.replaceChildren();
    const ad = USERS.admin;
    const a = el('div', 'item');
    const ab = el('b', '', ad.name);
    ab.appendChild(el('span', 'chip blue', 'built-in admin'));
    if (ad.shadowed) ab.appendChild(el('span', 'chip warn', 'login taken by a person'));
    a.append(ab, el('small', '', ad.shadowed
        ? `A person below has the username "${ad.username}", so that login opens their account. Put your own admin username and password in the app's Configuration tab.`
        : `@${ad.username} · login from the app's Configuration tab · ${ad.devices} device${ad.devices === 1 ? '' : 's'}`));
    box.appendChild(a);
    for (const u of USERS.users) {
        const it = el('div', 'item click' + (u.enabled ? '' : ' off'));
        const b = el('b', '', u.name);
        b.appendChild(el('span', 'chip' + (u.role === 'admin' ? ' blue' : u.role === 'operator' ? ' green' : ''), roleOf(u.role).label));
        if (u.add.length || u.remove.length) b.appendChild(el('span', 'chip warn', 'custom'));
        if (!u.enabled) b.appendChild(el('span', 'chip bad', 'blocked'));
        if (u.id === ACC.me.id) b.appendChild(el('span', 'chip', 'you'));
        it.append(b, el('small', '', `@${u.username} · last seen ${ago(u.last_seen)} · ${u.devices} device${u.devices === 1 ? '' : 's'}`));
        const side = el('div', 'side', openUser === u.id ? '▴' : '▾');
        side.style.color = 'var(--dim)';
        it.appendChild(side);
        it.addEventListener('click', () => { openUser = openUser === u.id ? null : u.id; renderUsers(); });
        box.appendChild(it);
        if (openUser === u.id) box.appendChild(userEditor(u));
    }
    if (!USERS.users.length) box.appendChild(el('div', 'hint', 'Nobody else yet: add family and friends with "+ Add person".'));
    const rbox = $('u-roles');
    rbox.replaceChildren(...USERS.roles.map(r => { const p = el('p'); p.append(el('b', '', r.label), ` — ${r.about}`); return p; }));
}

function renderAudit() {
    const box = $('audit');
    box.replaceChildren();
    for (const r of USERS.audit) {
        const row = el('div', 'a' + (r.action === 'login failed' ? ' fail' : ''));
        const d = el('div', 'd');
        d.append(el('b', '', r.action));
        if (r.detail) d.append(` ${r.detail}`);
        row.title = r.ip ? `from ${r.ip}` : '';
        row.append(el('div', 't', dayClock(toDate(r.at))), el('div', 'w', r.who || '—'), d);
        box.appendChild(row);
    }
    if (!USERS.audit.length) box.appendChild(el('div', 'hint', 'Nothing yet.'));
    $('audit-note').textContent = USERS.audit.length ? `last ${USERS.audit.length}` : '';
}

async function loadUsers() {
    USERS = await api('api/users');
    renderUsers();
    renderAudit();
}

async function load() {
    try {
        ACC = await api('api/account');
        renderMe();
        renderDevices();
        const admin = can('users.manage');
        $('users-card').hidden = !admin;
        $('audit-card').hidden = !admin;
        if (admin) await loadUsers();
        $('foot').textContent = '';
    } catch (e) {
        $('foot').textContent = `Couldn't load: ${e.message}`;
    }
}

load();
