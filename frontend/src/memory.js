import { S, MODES, ADV_MODES, bwPresets } from './state.js';
import { $, store, iconSvg, bwLabel, parseFreq, fmtMHz } from './utils.js';
import { BAND_PLAN, bandsAt } from './bandplan.js';
import { defaultBw } from './gestures.js';

const KEY = {
    bookmarks: 'browSDR.bookmarks',
    recent: 'browSDR.recent',
    usage: 'browSDR.freqUse',
};

const RECENT_MAX = 10;
const TOP_MAX = 5;
const DWELL_MS = 3000;
const FREQ_HINT_DEFAULT = 'Supports Hz/k/M/G, 1e7 (bare < 100k treated as MHz)';

let bookmarks = store.get(KEY.bookmarks, []);
let recent = store.get(KEY.recent, []);
let usage = store.get(KEY.usage, {});
let bmModalCtx = null;

const hooks = {
    toast: null,
    tuneTo: null,
    setFabOpen: null,
    currentState: null,
};

export function registerMemoryHooks(h) {
    Object.assign(hooks, h);
}

export function getBookmarks() {
    return bookmarks.slice();
}

const chanKey = (f) => String(Math.round(f / 1000));

function isBookmarked(entry) {
    if (!entry || !isFinite(entry.freq)) return false;
    return bookmarks.some(b => Math.abs(b.freq - entry.freq) < 1
        && (!b.mode || !entry.mode || b.mode === entry.mode));
}

function bandShort(freq) {
    const b = bandsAt(freq, BAND_PLAN)[0];
    return b ? (b.short || b.name) : '';
}

function defaultLabelFor(freq) {
    const band = bandShort(freq);
    return `${band ? band + ' ' : ''}${fmtMHz(freq)}`.trim();
}

function notify(text, kind) {
    if (hooks.toast) hooks.toast(text, kind);
}

function saveMemory() {
    store.set(KEY.bookmarks, bookmarks);
    store.set(KEY.recent, recent);
    store.set(KEY.usage, usage);
}

function ensureBmModeOptions() {
    const modeSel = $('bm-edit-mode');
    if (!modeSel || (modeSel.childElementCount && modeSel.childElementCount > 0)) return;
    const basic = MODES.filter(m => !ADV_MODES.includes(m));
    for (const m of basic) {
        const opt = document.createElement('option');
        opt.value = m;
        opt.textContent = m;
        modeSel.appendChild(opt);
    }
    const adv = ADV_MODES.filter(m => MODES.includes(m));
    if (adv.length) {
        const grp = document.createElement('optgroup');
        grp.label = 'Advanced';
        for (const m of adv) {
            const opt = document.createElement('option');
            opt.value = m;
            opt.textContent = m;
            grp.appendChild(opt);
        }
        modeSel.appendChild(grp);
    }
}

function populateBmBwOptions(mode, preferBw) {
    const bwSel = $('bm-edit-bw');
    if (!bwSel) return;
    const base = bwPresets[mode] || [9000];
    const pBw = Number(preferBw);
    const hasCustom = Number.isFinite(pBw) && pBw > 0 && !base.includes(Math.round(pBw));
    const list = hasCustom ? [...base, Math.round(pBw)].sort((a, b) => a - b) : base;
    bwSel.innerHTML = '';
    for (const bw of list) {
        const opt = document.createElement('option');
        opt.value = String(bw);
        opt.textContent = bw >= 1000 ? (bw / 1000) + ' kHz' : bw + ' Hz';
        bwSel.appendChild(opt);
    }
    const chosen = (Number.isFinite(pBw) && pBw > 0 && list.includes(Math.round(pBw)))
        ? Math.round(pBw)
        : defaultBw(mode, list);
    bwSel.value = String(chosen);
}

function updateBmFreqHint(showError = false) {
    const freqIn = $('bm-edit-freq');
    const hint = $('bm-edit-freq-hint');
    if (!freqIn) return null;
    const raw = (freqIn.value || '').trim();
    const f = raw ? parseFreq(raw) : null;
    const valid = f !== null && isFinite(f) && f > 0;
    if (freqIn.classList) freqIn.classList.toggle('is-invalid', showError && !valid);
    if (typeof freqIn.setAttribute === 'function') {
        freqIn.setAttribute('aria-invalid', showError && !valid ? 'true' : 'false');
    }
    if (hint) {
        if (valid) {
            const band = bandShort(f);
            hint.textContent = `= ${fmtMHz(f)} (${f.toLocaleString()} Hz)${band ? ' \u00b7 ' + band : ''}`;
            if (hint.classList) hint.classList.remove('is-error');
        } else if (showError) {
            hint.textContent = raw ? `Invalid frequency "${raw}"` : 'Frequency is required';
            if (hint.classList) hint.classList.add('is-error');
        } else {
            hint.textContent = FREQ_HINT_DEFAULT;
            if (hint.classList) hint.classList.remove('is-error');
        }
    }
    return valid ? f : null;
}

export function closeBmModal() {
    const modal = $('bm-modal');
    if (modal) modal.hidden = true;
    bmModalCtx = null;
}

function openBmModal(opts) {
    const modal = $('bm-modal');
    if (!modal) return;
    if (S.fabOpen && hooks.setFabOpen) hooks.setFabOpen(false);
    ensureBmModeOptions();

    const titleEl = $('bm-modal-title');
    const nameIn = $('bm-edit-name');
    const freqIn = $('bm-edit-freq');
    const modeSel = $('bm-edit-mode');
    const promoteBtn = $('bm-modal-promote');
    const saveBtn = $('bm-modal-save');

    const mode = MODES.includes(opts.mode) ? opts.mode : 'AM';
    const bw = Number(opts.bw);

    if (titleEl) titleEl.textContent = opts.title || 'Save bookmark';
    if (saveBtn) saveBtn.textContent = opts.saveLabel || 'Save';
    if (nameIn) {
        nameIn.value = opts.name != null ? String(opts.name) : '';
        nameIn.placeholder = opts.namePlaceholder || 'Station or label';
    }
    if (freqIn) {
        freqIn.value = opts.freq > 0 ? fmtMHz(opts.freq) : '';
    }
    if (modeSel) modeSel.value = mode;
    populateBmBwOptions(mode, bw);

    if (promoteBtn) promoteBtn.hidden = !opts.onPromote;

    bmModalCtx = opts;
    updateBmFreqHint(false);
    modal.hidden = false;

    const focusTarget = opts.focus === 'freq' ? freqIn : (nameIn || freqIn);
    if (focusTarget && typeof focusTarget.focus === 'function') focusTarget.focus();
    if (focusTarget && typeof focusTarget.select === 'function') focusTarget.select();
}

function readBmModalValues() {
    const freq = updateBmFreqHint(true);
    if (!(freq > 0)) {
        const freqIn = $('bm-edit-freq');
        if (freqIn && typeof freqIn.focus === 'function') freqIn.focus();
        return null;
    }
    const nameIn = $('bm-edit-name');
    const modeSel = $('bm-edit-mode');
    const bwSel = $('bm-edit-bw');
    const rawName = nameIn ? nameIn.value.trim().slice(0, 60) : '';
    const mode = modeSel && MODES.includes(modeSel.value) ? modeSel.value : 'AM';
    const bwVal = bwSel ? parseInt(bwSel.value, 10) : 0;
    const bw = Number.isFinite(bwVal) && bwVal > 0 ? bwVal : undefined;
    return { name: rawName, freq, mode, bw };
}

function initBookmarkModal() {
    const modal = $('bm-modal');
    const form = $('bm-form');
    const closeBtn = $('bm-modal-close');
    const cancelBtn = $('bm-modal-cancel');
    const promoteBtn = $('bm-modal-promote');
    const freqIn = $('bm-edit-freq');
    const modeSel = $('bm-edit-mode');

    if (closeBtn) closeBtn.addEventListener('click', closeBmModal);
    if (cancelBtn) cancelBtn.addEventListener('click', closeBmModal);
    if (modal) {
        modal.addEventListener('click', (e) => {
            if (e.target === modal) closeBmModal();
        });
    }
    if (freqIn) {
        freqIn.addEventListener('input', () => updateBmFreqHint(false));
    }
    if (modeSel) {
        modeSel.addEventListener('change', () => {
            populateBmBwOptions(modeSel.value, undefined);
        });
    }
    if (form) {
        form.addEventListener('submit', (e) => {
            e.preventDefault();
            if (!bmModalCtx) return;
            const vals = readBmModalValues();
            if (!vals) return;
            const onSave = bmModalCtx.onSave;
            closeBmModal();
            if (onSave) onSave(vals);
        });
    }
    if (promoteBtn) {
        promoteBtn.addEventListener('click', () => {
            if (!bmModalCtx || !bmModalCtx.onPromote) return;
            const vals = readBmModalValues();
            if (!vals) return;
            const onPromote = bmModalCtx.onPromote;
            closeBmModal();
            onPromote(vals);
        });
    }
}

function upsertBookmark(vals, target = null) {
    const label = vals.name || defaultLabelFor(vals.freq);
    if (target) {
        target.name = label;
        target.freq = vals.freq;
        target.mode = vals.mode;
        target.bw = vals.bw;
        return target;
    }
    const item = {
        id: Date.now().toString(36) + Math.random().toString(36).slice(2, 5),
        name: label,
        freq: vals.freq,
        mode: vals.mode,
        bw: vals.bw,
    };
    bookmarks.push(item);
    return item;
}

export function addBookmark() {
    if (!hooks.currentState) return;
    const cur = hooks.currentState();
    if (!(cur.freq > 0)) return;
    const existing = bookmarks.find(b => Math.abs(b.freq - cur.freq) < 1 && b.mode === cur.mode);
    const suggestion = existing ? existing.name : defaultLabelFor(cur.freq);
    openBmModal({
        title: existing ? 'Update bookmark' : 'Save bookmark',
        name: suggestion,
        namePlaceholder: suggestion,
        freq: cur.freq,
        mode: cur.mode,
        bw: cur.bw,
        onSave: (vals) => {
            const saved = upsertBookmark(vals, existing || null);
            saveMemory();
            renderMemory();
            notify(`Saved "${saved.name}"`, 'ok');
        },
    });
}

function removeBookmark(id) {
    bookmarks = bookmarks.filter(b => b.id !== id);
    saveMemory();
    renderMemory();
}

function editBookmark(id) {
    const b = bookmarks.find(x => x.id === id);
    if (!b) return;
    openBmModal({
        title: 'Edit bookmark',
        name: b.name,
        namePlaceholder: defaultLabelFor(b.freq),
        freq: b.freq,
        mode: b.mode,
        bw: b.bw,
        onSave: (vals) => {
            const saved = upsertBookmark(vals, b);
            saveMemory();
            renderMemory();
            notify(`Updated "${saved.name}"`, 'ok');
        },
    });
}

function applyRecentEdit(entry, vals) {
    entry.freq = vals.freq;
    entry.mode = vals.mode;
    if (vals.bw) entry.bw = vals.bw;
    else delete entry.bw;
    if (vals.name) entry.name = vals.name;
    else delete entry.name;
    const k = chanKey(entry.freq);
    recent = recent.filter(r => r === entry || chanKey(r.freq) !== k);
}

function editRecent(entry) {
    if (!entry) return;
    openBmModal({
        title: 'Edit recent',
        name: entry.name || '',
        namePlaceholder: bandShort(entry.freq) || fmtMHz(entry.freq),
        freq: entry.freq,
        mode: entry.mode,
        bw: entry.bw,
        onSave: (vals) => {
            applyRecentEdit(entry, vals);
            saveMemory();
            renderMemory();
            notify('Updated recent entry', 'ok');
        },
        onPromote: (vals) => {
            applyRecentEdit(entry, vals);
            const existing = bookmarks.find(b => Math.abs(b.freq - vals.freq) < 1 && b.mode === vals.mode);
            const saved = upsertBookmark(vals, existing || null);
            saveMemory();
            renderMemory();
            notify(`Saved "${saved.name}" to bookmarks`, 'ok');
        },
    });
}

function applyTopEdit(entry, oldKey, vals) {
    const newKey = chanKey(vals.freq);
    const existingTarget = newKey !== oldKey ? usage[newKey] : null;
    const updated = {
        freq: vals.freq,
        mode: vals.mode,
        bw: vals.bw,
        count: (entry.count || 0) + (existingTarget ? (existingTarget.count || 0) : 0),
        last: Math.max(entry.last || 0, existingTarget ? (existingTarget.last || 0) : 0),
    };
    if (!updated.bw) delete updated.bw;
    if (vals.name) updated.name = vals.name;
    if (newKey !== oldKey) delete usage[oldKey];
    usage[newKey] = updated;
}

function editTop(entry) {
    if (!entry) return;
    const oldKey = chanKey(entry.freq);
    openBmModal({
        title: 'Edit most used',
        name: entry.name || '',
        namePlaceholder: bandShort(entry.freq) || fmtMHz(entry.freq),
        freq: entry.freq,
        mode: entry.mode,
        bw: entry.bw,
        onSave: (vals) => {
            applyTopEdit(entry, oldKey, vals);
            saveMemory();
            renderMemory();
            notify('Updated most used entry', 'ok');
        },
        onPromote: (vals) => {
            applyTopEdit(entry, oldKey, vals);
            const existing = bookmarks.find(b => Math.abs(b.freq - vals.freq) < 1 && b.mode === vals.mode);
            const saved = upsertBookmark(vals, existing || null);
            saveMemory();
            renderMemory();
            notify(`Saved "${saved.name}" to bookmarks`, 'ok');
        },
    });
}

function commitUse(cur) {
    const k = chanKey(cur.freq);
    if (!isBookmarked(cur)) {
        const prevRecent = recent.find(r => chanKey(r.freq) === k);
        recent = recent.filter(r => chanKey(r.freq) !== k);
        const nextRecent = { ...cur, ts: Date.now() };
        if (prevRecent && prevRecent.name) nextRecent.name = prevRecent.name;
        recent.unshift(nextRecent);
        recent.length = Math.min(recent.length, RECENT_MAX);
    }
    const u = usage[k] || { count: 0 };
    const nextUsage = { freq: cur.freq, mode: cur.mode, bw: cur.bw, count: u.count + 1, last: Date.now() };
    if (u.name) nextUsage.name = u.name;
    usage[k] = nextUsage;
    const keys = Object.keys(usage);
    if (keys.length > 200) {
        keys.sort((a, b) => (usage[a].count - usage[b].count) || (usage[a].last - usage[b].last));
        for (const old of keys.slice(0, keys.length - 150)) delete usage[old];
    }
    saveMemory();
    renderMemory();
}

function memItem(entry, opts) {
    const li = document.createElement('li');
    li.className = 'mem-item';
    if (Math.abs(entry.freq - S.demodFreq) < 1) li.classList.add('current');
    li.title = 'Click to tune';
    li.addEventListener('click', (e) => {
        if (e.target && e.target.closest && e.target.closest('.mem-act, .mem-actions')) return;
        if (hooks.tuneTo) hooks.tuneTo(entry);
    });
    if (opts.onEdit) {
        li.addEventListener('dblclick', (e) => {
            if (e.target && e.target.closest && e.target.closest('.mem-act, .mem-actions')) return;
            e.stopPropagation();
            opts.onEdit();
        });
    }

    const main = document.createElement('div');
    main.className = 'mem-main';
    const name = document.createElement('span');
    name.className = 'mem-name';
    name.textContent = opts.name || bandShort(entry.freq) || fmtMHz(entry.freq);
    const sub = document.createElement('span');
    sub.className = 'mem-sub';
    const parts = [fmtMHz(entry.freq)];
    if (entry.bw) parts.push(bwLabel(entry.bw));
    if (opts.extra) parts.push(opts.extra);
    sub.textContent = parts.join(' \u00b7 ');
    main.appendChild(name);
    main.appendChild(sub);

    const mode = document.createElement('span');
    mode.className = 'mem-mode';
    mode.textContent = entry.mode || '';

    li.appendChild(main);
    if (entry.mode) li.appendChild(mode);
    if (opts.onEdit || opts.onDelete) {
        const actions = document.createElement('div');
        actions.className = 'mem-actions';
        if (opts.onEdit) {
            const edit = document.createElement('button');
            edit.className = 'mem-act mem-edit';
            edit.type = 'button';
            edit.title = 'Edit';
            edit.innerHTML = iconSvg('edit', 16);
            edit.setAttribute('aria-label', 'Edit');
            edit.addEventListener('click', (e) => { e.stopPropagation(); opts.onEdit(); });
            actions.appendChild(edit);
        }
        if (opts.onDelete) {
            const del = document.createElement('button');
            del.className = 'mem-act mem-del';
            del.type = 'button';
            del.title = 'Remove';
            del.innerHTML = iconSvg('close', 18);
            del.setAttribute('aria-label', 'Remove');
            del.addEventListener('click', (e) => { e.stopPropagation(); opts.onDelete(); });
            actions.appendChild(del);
        }
        li.appendChild(actions);
    }
    return li;
}

function fill(listId, items) {
    const ul = $(listId);
    if (!ul) return;
    ul.innerHTML = '';
    items.forEach((li) => ul.appendChild(li));
}

export function renderMemory() {
    fill('bm-list', bookmarks
        .slice()
        .sort((a, b) => a.freq - b.freq)
        .map(b => memItem(b, {
            name: b.name,
            onEdit: () => editBookmark(b.id),
            onDelete: () => removeBookmark(b.id),
        })));

    const top = Object.keys(usage)
        .map(k => usage[k])
        .filter(u => u.count >= 2 && !isBookmarked(u))
        .sort((a, b) => (b.count - a.count) || (b.last - a.last))
        .slice(0, TOP_MAX);
    fill('top-list', top.map(u => memItem(u, {
        name: u.name,
        extra: `\u00d7${u.count}`,
        onEdit: () => editTop(u),
        onDelete: () => { delete usage[chanKey(u.freq)]; saveMemory(); renderMemory(); },
    })));

    fill('recent-list', recent
        .filter(r => !isBookmarked(r))
        .map(r => memItem(r, {
            name: r.name,
            onEdit: () => editRecent(r),
            onDelete: () => {
                recent = recent.filter(x => x !== r);
                saveMemory();
                renderMemory();
            },
        })));

    const n = $('bm-count');
    if (n) n.textContent = bookmarks.length ? String(bookmarks.length) : '';
}

function exportMemory() {
    const blob = new Blob([JSON.stringify({ version: 1, bookmarks }, null, 2)],
        { type: 'application/json' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = 'browsdr-bookmarks.json';
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 2000);
}

function importMemory(file) {
    const reader = new FileReader();
    reader.onload = () => {
        try {
            const data = JSON.parse(String(reader.result));
            const list = Array.isArray(data) ? data : data.bookmarks;
            let added = 0;
            for (const b of list || []) {
                const freq = Number(b.freq);
                if (!isFinite(freq) || freq <= 0) continue;
                const mode = MODES.includes(b.mode) ? b.mode : 'AM';
                if (bookmarks.some(x => Math.abs(x.freq - freq) < 1 && x.mode === mode)) continue;
                bookmarks.push({
                    id: Date.now().toString(36) + added,
                    name: String(b.name || fmtMHz(freq)).slice(0, 60),
                    freq: Math.round(freq), mode, bw: Number(b.bw) || undefined,
                });
                added++;
            }
            saveMemory();
            renderMemory();
            notify(`Imported ${added} bookmark${added === 1 ? '' : 's'}`, 'ok');
        } catch (e) {
            notify('Not a valid bookmark file', 'bad');
        }
    };
    reader.readAsText(file);
}

export function initMemory() {
    initBookmarkModal();
    const bind = (id, fn) => { const el = $(id); if (el) el.addEventListener('click', fn); };
    bind('bm-add', addBookmark);
    bind('bm-add-side', addBookmark);
    bind('recent-clear', () => { recent = []; saveMemory(); renderMemory(); });
    bind('bm-export', exportMemory);
    bind('bm-import', () => { const f = $('bm-file'); if (f) f.click(); });
    const file = $('bm-file');
    if (file) file.addEventListener('change', () => {
        if (file.files && file.files[0]) importMemory(file.files[0]);
        file.value = '';
    });
    renderMemory();

    let pendingSig = '';
    let committed = '';
    let dwellTimer = null;
    let lastShown = 0;

    function handleTune() {
        if (!hooks.currentState) return;
        const cur = hooks.currentState();
        const rounded = Math.round(cur.freq);
        if (rounded !== lastShown) {
            lastShown = rounded;
            renderMemory();
        }
        const sig = cur.freq + '|' + cur.mode;
        if (sig === pendingSig) return;
        pendingSig = sig;
        if (dwellTimer) {
            clearTimeout(dwellTimer);
            dwellTimer = null;
        }
        if (cur.freq > 0 && sig !== committed) {
            dwellTimer = setTimeout(() => {
                dwellTimer = null;
                const latest = hooks.currentState();
                const latestSig = latest.freq + '|' + latest.mode;
                if (latestSig === pendingSig && latestSig !== committed && latest.freq > 0) {
                    committed = latestSig;
                    commitUse(latest);
                }
            }, DWELL_MS);
        }
    }
    if (typeof window !== 'undefined' && window.browsdrUi) {
        window.browsdrUi.onTune = handleTune;
    }
    handleTune();
}
