import { blocked } from './lock.js';
import { S, MODE_GROUPS, ADV_DECODERS, ADV_MODES, FAB_MODES, bwPresets } from './state.js';
import { $, formatFreq, formatSpan, bwLabel } from './utils.js';
import { scheduleControl, scheduleSavePrefs } from './api.js';
import { applyStickyStepBand, requestRender, autoScaleFft } from './gestures.js';
import { toggleAudioMse, getBrowserAudioRate } from './audio.js';
import { openDecoderPanel } from './decoder.js';

let fabDigits = '';
let lastDialFreq = NaN;
let lastDialTime = 0;
let lastFabBwVal = NaN;
let fabRepeatDelay = null;
let fabRepeatTimer = null;
let modeGroupMenu = null;

export function setFabOpen(open) {
    S.fabOpen = !!open;
    const fabPanel = $('fab-panel');
    const fabToggle = $('fab-toggle');
    if (fabPanel) fabPanel.hidden = !S.fabOpen;
    if (fabToggle) {
        fabToggle.classList.toggle('open', S.fabOpen);
        fabToggle.setAttribute('aria-expanded', String(S.fabOpen));
    }
    if (S.fabOpen) renderFab(true);
}

export function stepBw(dir) {
    if (blocked()) return;
    const demodModeSelect = $('demod-mode');
    const demodBwSelect = $('demod-bw');
    const mode = demodModeSelect ? demodModeSelect.value : 'AM';
    const all = bwPresets[mode] || [];
    const maxRate = mode === 'RAW' ? getBrowserAudioRate() : null;
    const usable = maxRate ? all.filter(bw => bw <= maxRate) : all;
    const list = usable.length ? usable : (all.length ? [all[0]] : []);
    if (!list.length) return;
    const cur = Math.round(S.demodBw);
    let i = list.indexOf(cur);
    if (i < 0) {
        i = 0;
        for (let k = 1; k < list.length; k++) {
            if (Math.abs(list[k] - cur) < Math.abs(list[i] - cur)) i = k;
        }
    }
    i = (i + dir + list.length) % list.length;
    if (demodBwSelect) {
        demodBwSelect.value = String(list[i]);
        if (demodBwSelect.onchange) demodBwSelect.onchange();
    }
    renderFab(true);
}

function renderAdvList() {
    const advListEl = $('adv-list');
    const advSearchInput = $('adv-search');
    const demodModeSelect = $('demod-mode');
    if (!advListEl) return;
    const q = (advSearchInput ? advSearchInput.value : '').trim().toLowerCase();
    const cur = demodModeSelect ? demodModeSelect.value : '';
    const items = ADV_DECODERS.filter(d => !q
        || d.name.toLowerCase().includes(q)
        || d.desc.toLowerCase().includes(q));
    advListEl.innerHTML = '';
    if (!items.length) {
        const empty = document.createElement('div');
        empty.className = 'adv-empty';
        empty.textContent = 'No matching decoders';
        advListEl.appendChild(empty);
        return;
    }
    for (const d of items) {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = `adv-item${cur === d.mode ? ' active' : ''}`;
        btn.dataset.advMode = d.mode;

        const name = document.createElement('div');
        name.className = 'adv-item-name';
        name.textContent = d.name;

        const desc = document.createElement('div');
        desc.className = 'adv-item-desc';
        desc.textContent = d.desc;

        btn.appendChild(name);
        btn.appendChild(desc);
        btn.onclick = () => selectAdvDecoder(d.mode);
        advListEl.appendChild(btn);
    }
}

export function openAdvModal() {
    const advModal = $('adv-modal');
    const advSearchInput = $('adv-search');
    if (!advModal) return;
    if (advSearchInput) advSearchInput.value = '';
    renderAdvList();
    advModal.hidden = false;
    if (advSearchInput && typeof advSearchInput.focus === 'function') {
        advSearchInput.focus();
    }
}

export function closeAdvModal() {
    const advModal = $('adv-modal');
    if (advModal) advModal.hidden = true;
}

export function selectAdvDecoder(mode) {
    if (blocked()) return;
    const demodModeSelect = $('demod-mode');
    if (!mode || !demodModeSelect) return;
    demodModeSelect.value = mode;
    if (demodModeSelect.onchange) demodModeSelect.onchange();
    renderFab(true);
    closeAdvModal();
    openDecoderPanel();
}

export function buildDial() {
    const tuneDial = $('tune-dial');
    if (!tuneDial) return;
    tuneDial.innerHTML = '';
    for (let place = 11; place >= 0; place--) {
        const cell = document.createElement('div');
        cell.className = 'tune-digit';
        cell.dataset.place = String(place);

        const up = document.createElement('button');
        up.className = 'half up';
        up.type = 'button';
        up.setAttribute('aria-label', `+${Math.pow(10, place)} Hz`);

        const value = document.createElement('span');
        value.className = 'digit-value';
        value.textContent = '0';

        const dn = document.createElement('button');
        dn.className = 'half dn';
        dn.type = 'button';
        dn.setAttribute('aria-label', `-${Math.pow(10, place)} Hz`);

        cell.appendChild(up);
        cell.appendChild(value);
        cell.appendChild(dn);
        tuneDial.appendChild(cell);

        if (place > 0 && place % 3 === 0) {
            const sep = document.createElement('span');
            sep.className = 'digit-sep';
            sep.textContent = ',';
            tuneDial.appendChild(sep);
        }
    }
}

function stopFabRepeat() {
    if (fabRepeatDelay) { clearTimeout(fabRepeatDelay); fabRepeatDelay = null; }
    if (fabRepeatTimer) { clearInterval(fabRepeatTimer); fabRepeatTimer = null; }
}

export function stepDemod(place, dir) {
    const delta = dir * Math.pow(10, place);
    setDemodFreq(S.demodFreq + delta);
}

export function setDemodFreq(freq) {
    if (blocked()) return;
    if (!isFinite(freq)) return;
    let f = Math.round(freq);
    const lo = S.hwFreqRange ? S.hwFreqRange.minimum : 0;
    const hi = S.hwFreqRange ? S.hwFreqRange.maximum : 999999999999;
    f = Math.min(hi, Math.max(lo, f));
    if (f === Math.round(S.demodFreq)) return;
    const oldFreq = S.demodFreq;
    S.demodFreq = f;
    const demodFreqInput = $('demod-freq-input');
    if (demodFreqInput) demodFreqInput.value = f;

    applyStickyStepBand(oldFreq);
    scheduleControl({ demod_freq: S.demodFreq });
    scheduleSavePrefs();
    requestRender();
}

function cycleModeGroup(groupKey) {
    const demodModeSelect = $('demod-mode');
    const list = MODE_GROUPS[groupKey];
    if (!list) return groupKey;
    const idx = list.indexOf(demodModeSelect ? demodModeSelect.value : '');
    return idx >= 0 ? list[(idx + 1) % list.length] : list[0];
}

function prefersReducedMotion() {
    return typeof window !== 'undefined'
        && typeof window.matchMedia === 'function'
        && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}

function removeMenuNode(menu) {
    if (!menu) return;
    if (menu.parentNode && typeof menu.parentNode.removeChild === 'function') {
        menu.parentNode.removeChild(menu);
    } else if (typeof menu.remove === 'function') {
        menu.remove();
    }
}

function closeModeGroupMenu() {
    if (!modeGroupMenu) return;
    const menu = modeGroupMenu;
    modeGroupMenu = null;
    const canAnimate = typeof window !== 'undefined'
        && typeof window.getComputedStyle === 'function'
        && !prefersReducedMotion();
    if (canAnimate && menu.classList) {
        menu.classList.add('closing');
        setTimeout(() => removeMenuNode(menu), 120);
    } else {
        removeMenuNode(menu);
    }
}

function selectModeValue(mode) {
    const demodModeSelect = $('demod-mode');
    if (demodModeSelect) {
        demodModeSelect.value = mode;
        if (demodModeSelect.onchange) demodModeSelect.onchange();
    }
    renderFab(true);
}

function openModeGroupMenu(groupKey, anchorBtn) {
    const list = MODE_GROUPS[groupKey];
    if (!list || !list.length || typeof document === 'undefined') return;
    closeModeGroupMenu();

    const demodModeSelect = $('demod-mode');
    const curMode = demodModeSelect ? demodModeSelect.value : 'AM';
    const menu = document.createElement('div');
    menu.className = 'mode-group-menu segmented';
    menu.classList.add('mode-group-menu');
    menu.classList.add('segmented');
    menu.setAttribute('role', 'menu');
    menu.dataset.group = groupKey;

    for (const itemMode of list) {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.dataset.mode = itemMode;
        btn.textContent = itemMode;
        btn.classList.toggle('active', itemMode === curMode);
        btn.classList.toggle('sync', groupKey === 'AM' && itemMode !== 'AM' && itemMode === curMode);
        btn.onclick = () => {
            selectModeValue(itemMode);
            closeModeGroupMenu();
        };
        menu.appendChild(btn);
    }

    const host = document.body || document.documentElement;
    if (host && typeof host.appendChild === 'function') {
        host.appendChild(menu);
    }
    modeGroupMenu = menu;

    if (anchorBtn && typeof anchorBtn.getBoundingClientRect === 'function'
        && typeof menu.getBoundingClientRect === 'function'
        && typeof window !== 'undefined') {
        const r = anchorBtn.getBoundingClientRect();
        const mr = menu.getBoundingClientRect();
        const vw = window.innerWidth || 1024;
        const vh = window.innerHeight || 768;
        const mw = mr.width || 160;
        const mh = mr.height || 32;
        const left = Math.max(8, Math.min(vw - mw - 8, r.left + r.width / 2 - mw / 2));
        const openAbove = r.top - mh - 6 >= 8;
        const top = openAbove ? (r.top - mh - 6) : Math.min(vh - mh - 8, r.bottom + 6);
        menu.style.left = `${Math.round(left)}px`;
        menu.style.top = `${Math.round(top)}px`;
        if (!openAbove && menu.classList) menu.classList.add('below');
    }
}

function fabModeButton(mode) {
    const b = document.createElement('button');
    b.type = 'button';
    b.className = 'wide';
    b.dataset.mode = mode;
    b.textContent = mode;
    if (mode === 'ADV') {
        b.title = 'Advanced digital decoders';
        b.onclick = () => {
            closeModeGroupMenu();
            openAdvModal();
        };
        return b;
    }
    const group = MODE_GROUPS[mode];
    if (group) {
        b.title = `${group.join(' / ')} - click to cycle, right-click or hold for list`;
        let longPressTimer = null;
        let longPressFired = false;
        const cancelLongPress = () => {
            if (longPressTimer) {
                clearTimeout(longPressTimer);
                longPressTimer = null;
            }
        };
        b.addEventListener('pointerdown', (e) => {
            if (e.pointerType === 'mouse') return;
            longPressFired = false;
            cancelLongPress();
            longPressTimer = setTimeout(() => {
                longPressTimer = null;
                longPressFired = true;
                openModeGroupMenu(mode, b);
            }, 420);
        });
        b.addEventListener('pointerup', cancelLongPress);
        b.addEventListener('pointercancel', cancelLongPress);
        b.addEventListener('pointerleave', cancelLongPress);
        b.addEventListener('contextmenu', (e) => {
            if (e && e.preventDefault) e.preventDefault();
            if (e && e.stopPropagation) e.stopPropagation();
            openModeGroupMenu(mode, b);
        });
        b.onclick = (e) => {
            if (longPressFired) {
                longPressFired = false;
                if (e && e.preventDefault) e.preventDefault();
                return;
            }
            closeModeGroupMenu();
            selectModeValue(cycleModeGroup(mode));
        };
        return b;
    }
    b.onclick = () => {
        closeModeGroupMenu();
        selectModeValue(mode);
    };
    return b;
}

function rollDigitCell(cell, span, oldChar, newChar, dir, dur) {
    if (span._rollAnim) {
        try { span._rollAnim.cancel(); } catch (e) { /* ignore */ }
        span._rollAnim = null;
    }
    if (cell._ghostEl) {
        if (cell._ghostAnim) {
            try { cell._ghostAnim.cancel(); } catch (e) { /* ignore */ }
        }
        if (cell._ghostEl.parentNode) cell._ghostEl.parentNode.removeChild(cell._ghostEl);
        cell._ghostEl = null;
        cell._ghostAnim = null;
    }
    span.textContent = newChar;
    if (!dir || prefersReducedMotion() || typeof span.animate !== 'function') return;

    const ghost = document.createElement('span');
    ghost.className = 'digit-ghost';
    if (typeof ghost.setAttribute === 'function') ghost.setAttribute('aria-hidden', 'true');
    ghost.textContent = oldChar;
    cell.appendChild(ghost);
    cell._ghostEl = ghost;

    const exitY = dir > 0 ? '-80%' : '80%';
    const enterY = dir > 0 ? '80%' : '-80%';
    const easing = 'cubic-bezier(0.2, 0, 0, 1)';

    const gAnim = ghost.animate([
        { transform: 'translateY(0)', opacity: 1 },
        { transform: `translateY(${exitY})`, opacity: 0 },
    ], { duration: dur, easing, fill: 'forwards' });
    cell._ghostAnim = gAnim;
    const cleanGhost = () => {
        if (ghost.parentNode) ghost.parentNode.removeChild(ghost);
        if (cell._ghostEl === ghost) {
            cell._ghostEl = null;
            cell._ghostAnim = null;
        }
    };
    gAnim.onfinish = cleanGhost;
    gAnim.oncancel = cleanGhost;

    const sAnim = span.animate([
        { transform: `translateY(${enterY})`, opacity: 0.2 },
        { transform: 'translateY(0)', opacity: 1 },
    ], { duration: dur, easing });
    span._rollAnim = sAnim;
    const cleanSpan = () => { if (span._rollAnim === sAnim) span._rollAnim = null; };
    sAnim.onfinish = cleanSpan;
    sAnim.oncancel = cleanSpan;
}

export function renderFab(force) {
    const tuneDial = $('tune-dial');
    const fabInfo = $('fab-info');
    const fabModesEl = $('fab-modes');
    const fabBwValue = $('fab-bw-value');
    const demodModeSelect = $('demod-mode');

    const freqRounded = Math.max(0, Math.round(S.demodFreq));
    const digits = String(freqRounded).padStart(12, '0').slice(-12);
    if ((digits !== fabDigits || force) && tuneDial) {
        const prevDigits = fabDigits;
        const now = (typeof performance !== 'undefined' && performance.now) ? performance.now() : Date.now();
        const dt = now - lastDialTime;
        const dir = (!prevDigits || !Number.isFinite(lastDialFreq) || freqRounded === lastDialFreq)
            ? 0 : (freqRounded > lastDialFreq ? 1 : -1);
        const dur = dt < 65 ? 75 : 150;
        fabDigits = digits;
        lastDialFreq = freqRounded;
        if (dir) lastDialTime = now;

        const firstSignificant = digits.search(/[1-9]/);
        const cells = tuneDial.querySelectorAll('.tune-digit');
        for (let i = 0; i < cells.length; i++) {
            const cell = cells[i];
            const place = Number(cell.dataset.place);
            const idx = 11 - place;
            const span = cell.querySelector('.digit-value');
            const nextChar = digits[idx];
            if (span) {
                const oldChar = prevDigits ? prevDigits[idx] : nextChar;
                if (dir && oldChar !== nextChar) {
                    rollDigitCell(cell, span, oldChar, nextChar, dir, dur);
                } else {
                    span.textContent = nextChar;
                }
            }
            const dim = firstSignificant < 0 ? place > 0 : idx < firstSignificant;
            cell.classList.toggle('dim', dim);
        }
    }

    if ((S.fabOpen || force) && fabInfo) {
        fabInfo.textContent = `${formatFreq(S.hwCenterFreq)} · ${formatSpan(S.actualSpan)}`;
    }

    if (fabModesEl) {
        if (force || !fabModesEl.childElementCount) {
            fabModesEl.innerHTML = '';
            FAB_MODES.forEach((m) => fabModesEl.appendChild(fabModeButton(m)));
        }
        const curMode = demodModeSelect ? demodModeSelect.value : 'AM';
        const isAdv = ADV_MODES.includes(curMode);
        for (const b of fabModesEl.children) {
            const m = b.dataset.mode;
            if (m === 'ADV') {
                b.textContent = isAdv ? curMode : 'ADV';
                b.classList.toggle('active', isAdv);
                b.classList.remove('sync');
                continue;
            }
            const group = MODE_GROUPS[m];
            if (group) {
                const inGroup = group.includes(curMode);
                b.textContent = inGroup ? curMode : m;
                b.classList.toggle('active', inGroup);
                b.classList.toggle('sync', m === 'AM' && inGroup && curMode !== 'AM');
            } else {
                b.classList.toggle('active', m === curMode);
                b.classList.remove('sync');
            }
        }
    }

    if (fabBwValue) {
        const nextBw = Math.round(S.demodBw);
        const nextTxt = bwLabel(S.demodBw);
        const bwDir = (Number.isFinite(lastFabBwVal) && nextBw !== lastFabBwVal)
            ? (nextBw > lastFabBwVal ? 1 : -1) : 0;
        lastFabBwVal = nextBw;
        fabBwValue.textContent = nextTxt;
        if (bwDir && !prefersReducedMotion() && typeof fabBwValue.animate === 'function') {
            if (fabBwValue._bwAnim) {
                try { fabBwValue._bwAnim.cancel(); } catch (e) { /* ignore */ }
            }
            fabBwValue._bwAnim = fabBwValue.animate([
                { transform: `translateY(${bwDir > 0 ? '60%' : '-60%'})`, opacity: 0.2 },
                { transform: 'translateY(0)', opacity: 1 },
            ], { duration: 150, easing: 'cubic-bezier(0.2, 0, 0, 1)' });
            fabBwValue._bwAnim.onfinish = () => { fabBwValue._bwAnim = null; };
            fabBwValue._bwAnim.oncancel = () => { fabBwValue._bwAnim = null; };
        }
    }
}

export function initFabBindings() {
    const fabToggle = $('fab-toggle');
    const fabBwDown = $('fab-bw-down');
    const fabBwUp = $('fab-bw-up');
    const fabAutoBtn = $('fab-auto');
    const fabAudioBtn = $('fab-audio');
    const fabWrap = $('fab-wrap');
    const advModal = $('adv-modal');
    const advCloseBtn = $('adv-close');
    const advSearchInput = $('adv-search');
    const tuneDial = $('tune-dial');

    if (fabToggle) {
        fabToggle.addEventListener('click', (e) => {
            e.stopPropagation();
            setFabOpen(!S.fabOpen);
        });
    }
    if (fabBwDown) fabBwDown.addEventListener('click', () => stepBw(-1));
    if (fabBwUp) fabBwUp.addEventListener('click', () => stepBw(+1));
    if (fabAutoBtn) fabAutoBtn.addEventListener('click', () => autoScaleFft());
    if (fabAudioBtn) fabAudioBtn.addEventListener('click', () => toggleAudioMse());

    if (advCloseBtn) advCloseBtn.addEventListener('click', closeAdvModal);
    if (advSearchInput) advSearchInput.addEventListener('input', renderAdvList);
    if (advModal) {
        advModal.addEventListener('click', (e) => {
            if (e.target === advModal) closeAdvModal();
        });
    }

    if (typeof document !== 'undefined' && document.addEventListener) {
        document.addEventListener('pointerdown', (e) => {
            if (modeGroupMenu && !modeGroupMenu.contains(e.target)) {
                closeModeGroupMenu();
            }
            if (!S.fabOpen) return;
            if (modeGroupMenu && modeGroupMenu.contains(e.target)) return;
            if (fabWrap && fabWrap.contains(e.target)) return;
            setFabOpen(false);
        });
        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape') {
                if (modeGroupMenu) { closeModeGroupMenu(); return; }
                if (advModal && !advModal.hidden) { closeAdvModal(); return; }
                if (S.fabOpen) setFabOpen(false);
            }
        });
        const blockPageGesture = (e) => { if (e && e.preventDefault) e.preventDefault(); };
        document.addEventListener('gesturestart', blockPageGesture, { passive: false });
        document.addEventListener('gesturechange', blockPageGesture, { passive: false });
    }

    if (tuneDial) {
        tuneDial.addEventListener('pointerdown', (e) => {
            const half = e.target.closest ? e.target.closest('.half') : null;
            if (!half) return;
            const cell = half.closest('.tune-digit');
            if (!cell) return;
            e.preventDefault();
            const place = Number(cell.dataset.place);
            const dir = half.classList.contains('up') ? 1 : -1;
            stopFabRepeat();
            stepDemod(place, dir);
            fabRepeatDelay = setTimeout(() => {
                fabRepeatTimer = setInterval(() => stepDemod(place, dir), 90);
            }, 420);
        });
        tuneDial.addEventListener('pointerup', stopFabRepeat);
        tuneDial.addEventListener('pointercancel', stopFabRepeat);
        tuneDial.addEventListener('pointerleave', stopFabRepeat);
        tuneDial.addEventListener('pointerout', (e) => {
            const from = e.target.closest ? e.target.closest('.half') : null;
            const to = e.relatedTarget && e.relatedTarget.closest
                ? e.relatedTarget.closest('.half') : null;
            if (from && !to) stopFabRepeat();
        });
        tuneDial.addEventListener('wheel', (e) => {
            const cell = e.target.closest ? e.target.closest('.tune-digit') : null;
            e.preventDefault();
            if (cell) {
                stepDemod(Number(cell.dataset.place), e.deltaY < 0 ? 1 : -1);
            } else {
                setDemodFreq(S.demodFreq + (e.deltaY < 0 ? 1 : -1) * S.tuneStep);
            }
        }, { passive: false });
    }
}
