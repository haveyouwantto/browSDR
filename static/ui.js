/* browSDR UI layer: memory (bookmarks / most used / recent), quick bands,
 * connection indicator, volume, keyboard shortcuts, panel state.
 *
 * Loaded after app.js and built on its globals (setDemodFreq, demodFreq,
 * demodModeSelect, ...).  Nothing here is needed for the radio itself: if this
 * file fails to load the receiver still works.
 */
(function () {
    'use strict';

    const $ = (id) => document.getElementById(id);

    const store = {
        get(key, fallback) {
            try {
                const raw = localStorage.getItem(key);
                return raw === null ? fallback : JSON.parse(raw);
            } catch (e) { return fallback; }
        },
        set(key, value) {
            try { localStorage.setItem(key, JSON.stringify(value)); } catch (e) { /* ignore */ }
        },
    };

    const KEY = {
        sections: 'browSDR.sections',
        sidebar: 'browSDR.sidebarHidden',
        bookmarks: 'browSDR.bookmarks',
        recent: 'browSDR.recent',
        usage: 'browSDR.freqUse',
        volume: 'browSDR.volume',
        muted: 'browSDR.muted',
    };

    const MODES = ['AM', 'SAM', 'SAM-U', 'SAM-L', 'DSB', 'USB', 'LSB', 'CW', 'NFM', 'WFM', 'RAW', 'PSK31', 'RTTY'];
    const RECENT_MAX = 10;
    const TOP_MAX = 5;
    const DWELL_MS = 3000;          // a frequency counts as "used" after this long

    /* ----------------------------------------------------------- helpers */

    function toast(text, kind) {
        const host = $('toast-host');
        if (!host) return;
        const el = document.createElement('div');
        el.className = 'toast ' + (kind || '');
        el.textContent = text;
        host.appendChild(el);
        setTimeout(() => { if (el.parentNode) el.parentNode.removeChild(el); }, 3800);
    }

    /** "7.1" -> 7.1 MHz, "909k" -> 909 kHz, "1.42g" -> 1.42 GHz, "7100000" -> Hz. */
    function parseFreq(text) {
        const m = /^\s*([0-9]*\.?[0-9]+)\s*([kmg]?)(?:hz)?\s*$/i.exec(String(text || ''));
        if (!m) return null;
        let v = parseFloat(m[1]);
        const unit = m[2].toLowerCase();
        if (unit === 'k') v *= 1e3;
        else if (unit === 'm') v *= 1e6;
        else if (unit === 'g') v *= 1e9;
        else if (v < 1e5) v *= 1e6;                    // bare number: MHz
        return Math.round(v);
    }

    /** 909 kHz, 7.100 MHz, 446.00625 MHz, 1.090 GHz: no needless digits. */
    function fmtMHz(hz) {
        const trim = (v, max, min) => {
            let t = v.toFixed(max).replace(/0+$/, '');
            const dot = t.indexOf('.');
            const dec = dot < 0 ? 0 : t.length - dot - 1;
            if (dec < min) t = v.toFixed(min);
            return t.replace(/\.$/, '');
        };
        if (hz >= 1e9) return trim(hz / 1e9, 6, 3) + ' GHz';
        if (hz >= 1e6) return trim(hz / 1e6, 6, 3) + ' MHz';
        if (hz >= 1e3) return trim(hz / 1e3, 3, 0) + ' kHz';
        return Math.round(hz) + ' Hz';
    }

    function bandShort(freq) {
        if (typeof bandsAt !== 'function') return '';
        const b = bandsAt(freq, BAND_PLAN)[0];
        return b ? (b.short || b.name) : '';
    }

    function currentState() {
        return {
            freq: Math.round(demodFreq),
            mode: demodModeSelect.value,
            bw: Math.round(demodBw),
        };
    }

    /** Tune, switching mode and filter first so the channel opens correctly. */
    function tuneTo(p) {
        if (!p || !isFinite(p.freq)) return;
        if (p.mode && MODES.includes(p.mode) && demodModeSelect.value !== p.mode) {
            demodModeSelect.value = p.mode;
            demodModeSelect.onchange();
        }
        const list = (typeof bwPresets !== 'undefined' && bwPresets[demodModeSelect.value]) || [];
        const opt = demodBwSelect.options && [...demodBwSelect.options].find(o => Number(o.value) === p.bw);
        if (p.bw && list.includes(p.bw) && (!opt || !opt.disabled) && Math.round(demodBw) !== p.bw) {
            demodBwSelect.value = String(p.bw);
            demodBwSelect.onchange();
        }
        setDemodFreq(p.freq);
        renderMemory();
    }

    /* ------------------------------------------------------ panel state */

    function initSections() {
        const saved = store.get(KEY.sections, {});
        document.querySelectorAll('details.panel').forEach((d) => {
            const k = d.dataset.key;
            if (k && Object.prototype.hasOwnProperty.call(saved, k)) d.open = !!saved[k];
            d.addEventListener('toggle', () => {
                const cur = store.get(KEY.sections, {});
                cur[k] = d.open;
                store.set(KEY.sections, cur);
            });
        });
    }

    const isPhone = () => !!(window.matchMedia && window.matchMedia('(max-width: 768px)').matches);

    function setSidebarHidden(hidden) {
        document.body.classList.toggle('sidebar-hidden', hidden);
        store.set(KEY.sidebar, hidden);
        if (typeof syncDecoderStream === 'function') syncDecoderStream();
        // the display area changed width: let app.js resize its canvases
        setTimeout(() => window.dispatchEvent(new Event('resize')), 230);
    }

    function showSidebar() {
        if (isPhone()) {
            if (typeof openSidebar === 'function') openSidebar();
        } else if (document.body.classList.contains('sidebar-hidden')) {
            setSidebarHidden(false);
        }
    }

    function toggleSidebar() {
        if (isPhone()) {
            const open = $('sidebar').classList.contains('open');
            if (open) closeSidebar(); else openSidebar();
        } else {
            setSidebarHidden(!document.body.classList.contains('sidebar-hidden'));
        }
    }

    function initSidebar() {
        const btn = $('sidebar-toggle');
        if (btn) btn.onclick = toggleSidebar;
        if (!isPhone() && store.get(KEY.sidebar, false)) {
            document.body.classList.add('sidebar-hidden');
        }
        if (typeof syncDecoderStream === 'function') syncDecoderStream();
    }

    /* --------------------------------------------------------- connection */

    let lastState = null;
    let lastReconnects = 0;

    function setChip(text, cls, title) {
        const chip = $('conn-chip');
        if (!chip) return;
        chip.textContent = text;
        chip.className = 'chip ' + cls;
        chip.title = title || '';
    }

    function checkPresetRange() {
        const key = (typeof hwFreqRange !== 'undefined' && hwFreqRange)
            ? hwFreqRange.minimum + '-' + hwFreqRange.maximum : '0-1e12';
        if (key !== presetRangeKey) renderPresets();
    }

    function onStatus(st) {
        checkPresetRange();
        let state;
        if (!st) {
            state = 'offline';
            setChip('server offline', 'chip-bad', 'cannot reach the server - retrying');
        } else if (st.state === 'lost') {
            state = 'lost';
            setChip('device lost', 'chip-bad', st.error || 'waiting for the device to come back');
        } else if (st.state === 'searching' || st.connected === false) {
            state = 'searching';
            setChip('no device', 'chip-warn', st.error || 'waiting for a device to be plugged in');
        } else if (st.streaming === false) {
            state = 'starting';
            setChip('starting', 'chip-warn', 'device open, waiting for samples');
        } else {
            state = 'live';
            const rate = st.sample_rate ? ` ${(st.sample_rate / 1e6).toFixed(2)} MS/s` : '';
            const bw = st.analog_bandwidth ? `, analog bandwidth ${formatSpan(st.analog_bandwidth)}` : '';
            setChip('live' + rate, 'chip-ok', `connected${bw}`);
        }

        if (lastState !== null && state !== lastState) {
            if (state === 'lost') toast('Device lost - waiting for it to come back', 'warn');
            else if (state === 'offline') toast('Server not reachable', 'bad');
            else if (state === 'live' && lastState !== 'starting') {
                toast('Device connected', 'ok');
                if (st && typeof applyStatus === 'function') applyStatus(st);   // refill the selectors
            }
        }
        if (st && st.reconnects > lastReconnects && state === 'live' && lastState === 'live') {
            toast('Device reconnected', 'ok');
        }
        if (st) lastReconnects = st.reconnects || 0;
        lastState = state;
    }

    /* ------------------------------------------------------------- volume */

    function initVolume() {
        const slider = $('volume');
        const btn = $('volume-btn');
        const waves = $('volume-waves');
        if (!slider || typeof audioPlayer === 'undefined') return;

        let volume = Number(store.get(KEY.volume, 1));
        if (!isFinite(volume)) volume = 1;
        let muted = !!store.get(KEY.muted, false);

        const apply = () => {
            audioPlayer.volume = Math.min(1, Math.max(0, volume));
            audioPlayer.muted = muted;
            if (typeof setOutputVolume === 'function') setOutputVolume(volume, muted);
            slider.value = String(volume);
            if (btn) btn.classList.toggle('muted', muted || volume === 0);
            if (waves) waves.style.display = (muted || volume === 0) ? 'none' : '';
        };
        slider.oninput = () => {
            volume = Number(slider.value);
            if (muted && volume > 0) muted = false;
            store.set(KEY.volume, volume);
            store.set(KEY.muted, muted);
            apply();
        };
        if (btn) btn.onclick = () => toggleMute();
        window.browsdrUi.toggleMute = () => {
            muted = !muted;
            store.set(KEY.muted, muted);
            apply();
            toast(muted ? 'Muted' : 'Unmuted');
        };
        apply();
    }

    function toggleMute() {
        if (window.browsdrUi.toggleMute) window.browsdrUi.toggleMute();
    }

    /* ------------------------------------------------------------- memory */

    let bookmarks = store.get(KEY.bookmarks, []);
    let recent = store.get(KEY.recent, []);
    let usage = store.get(KEY.usage, {});

    const chanKey = (f) => String(Math.round(f / 1000));      // 1 kHz channels

    function saveMemory() {
        store.set(KEY.bookmarks, bookmarks);
        store.set(KEY.recent, recent);
        store.set(KEY.usage, usage);
        if (typeof requestRender === 'function') requestRender();
    }

    function addBookmark() {
        const cur = currentState();
        if (!(cur.freq > 0)) return;
        const band = bandShort(cur.freq);
        const existing = bookmarks.find(b => Math.abs(b.freq - cur.freq) < 1 && b.mode === cur.mode);
        const suggestion = existing ? existing.name : `${band ? band + ' ' : ''}${fmtMHz(cur.freq)}`.trim();
        const name = (typeof prompt === 'function') ? prompt('Name for this frequency:', suggestion) : suggestion;
        if (name === null) return;
        const label = name.trim() || suggestion;
        if (existing) {
            existing.name = label;
            existing.bw = cur.bw;
        } else {
            bookmarks.push({ id: Date.now().toString(36), name: label, ...cur });
        }
        saveMemory();
        renderMemory();
        toast(`Saved "${label}"`, 'ok');
    }

    function removeBookmark(id) {
        bookmarks = bookmarks.filter(b => b.id !== id);
        saveMemory();
        renderMemory();
    }

    function renameBookmark(id) {
        const b = bookmarks.find(x => x.id === id);
        if (!b || typeof prompt !== 'function') return;
        const name = prompt('Rename bookmark:', b.name);
        if (name === null || !name.trim()) return;
        b.name = name.trim();
        saveMemory();
        renderMemory();
    }

    /** A frequency that stayed put for DWELL_MS becomes "recent" and counts as used. */
    function commitUse(cur) {
        const k = chanKey(cur.freq);
        recent = recent.filter(r => chanKey(r.freq) !== k);
        recent.unshift({ ...cur, ts: Date.now() });
        recent.length = Math.min(recent.length, RECENT_MAX);
        const u = usage[k] || { count: 0 };
        usage[k] = { freq: cur.freq, mode: cur.mode, bw: cur.bw, count: u.count + 1, last: Date.now() };
        // keep the table bounded: drop the oldest single-use entries first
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
        if (Math.abs(entry.freq - demodFreq) < 1) li.classList.add('current');
        li.title = 'click to tune';
        li.addEventListener('click', (e) => {
            if (e.target.closest && e.target.closest('.mem-del')) return;
            tuneTo(entry);
        });

        const main = document.createElement('div');
        main.className = 'mem-main';
        const name = document.createElement('span');
        name.className = 'mem-name';
        name.textContent = opts.name || bandShort(entry.freq) || fmtMHz(entry.freq);
        const sub = document.createElement('span');
        sub.className = 'mem-sub';
        sub.textContent = fmtMHz(entry.freq) + (opts.extra ? '  ' + opts.extra : '');
        main.appendChild(name);
        main.appendChild(sub);
        if (opts.onRename) name.addEventListener('dblclick', (e) => { e.stopPropagation(); opts.onRename(); });

        const mode = document.createElement('span');
        mode.className = 'mem-mode';
        mode.textContent = entry.mode || '';

        li.appendChild(main);
        if (entry.mode) li.appendChild(mode);
        if (opts.onDelete) {
            const del = document.createElement('button');
            del.className = 'mem-del';
            del.type = 'button';
            del.title = 'remove';
            del.textContent = '\u00d7';
            del.addEventListener('click', (e) => { e.stopPropagation(); opts.onDelete(); });
            li.appendChild(del);
        }
        return li;
    }

    function fill(listId, items) {
        const ul = $(listId);
        if (!ul) return;
        ul.innerHTML = '';
        items.forEach((li) => ul.appendChild(li));
    }

    function renderMemory() {
        fill('bm-list', bookmarks
            .slice()
            .sort((a, b) => a.freq - b.freq)
            .map(b => memItem(b, {
                name: b.name,
                onDelete: () => removeBookmark(b.id),
                onRename: () => renameBookmark(b.id),
            })));

        const top = Object.keys(usage)
            .map(k => usage[k])
            .filter(u => u.count >= 2)
            .sort((a, b) => (b.count - a.count) || (b.last - a.last))
            .slice(0, TOP_MAX);
        fill('top-list', top.map(u => memItem(u, {
            extra: `\u00d7${u.count}`,
            onDelete: () => { delete usage[chanKey(u.freq)]; saveMemory(); renderMemory(); },
        })));

        fill('recent-list', recent.map(r => memItem(r, {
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
                toast(`Imported ${added} bookmark${added === 1 ? '' : 's'}`, 'ok');
            } catch (e) {
                toast('Not a valid bookmark file', 'bad');
            }
        };
        reader.readAsText(file);
    }

    function initMemory() {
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

        // dwell detection + bookmark highlight driven by tune updates
        let pendingSig = '';
        let committed = '';
        let dwellTimer = null;
        let lastShown = 0;

        function handleTune() {
            const cur = currentState();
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
                    const latest = currentState();
                    const latestSig = latest.freq + '|' + latest.mode;
                    if (latestSig === pendingSig && latestSig !== committed && latest.freq > 0) {
                        committed = latestSig;
                        commitUse(latest);
                    }
                }, DWELL_MS);
            }
        }
        window.browsdrUi.onTune = handleTune;
        handleTune();
    }

    /* -------------------------------------------------------- quick bands */

    const QUICK_BANDS = [
        { label: 'MW 1 MHz', freq: 1000000, mode: 'AM', bw: 9000 },
        { label: '49 m', freq: 6000000, mode: 'AM', bw: 9000 },
        { label: '41 m', freq: 7300000, mode: 'AM', bw: 9000 },
        { label: '31 m', freq: 9650000, mode: 'AM', bw: 9000 },
        { label: '25 m', freq: 11850000, mode: 'AM', bw: 9000 },
        { label: '19 m', freq: 15400000, mode: 'AM', bw: 9000 },
        { label: '80 m', freq: 3700000, mode: 'LSB', bw: 2700 },
        { label: '40 m', freq: 7100000, mode: 'LSB', bw: 2700 },
        { label: '20 m', freq: 14200000, mode: 'USB', bw: 2700 },
        { label: '10 m', freq: 28400000, mode: 'USB', bw: 2700 },
        { label: 'CB', freq: 27185000, mode: 'AM', bw: 9000 },
        { label: 'FM', freq: 100000000, mode: 'WFM', bw: 180000 },
        { label: 'Air 121.5', freq: 121500000, mode: 'AM', bw: 9000 },
        { label: 'WX sat', freq: 137500000, mode: 'NFM', bw: 25000 },
        { label: '2 m', freq: 145500000, mode: 'NFM', bw: 12500 },
        { label: 'Marine 16', freq: 156800000, mode: 'NFM', bw: 12500 },
        { label: 'NOAA WX', freq: 162550000, mode: 'NFM', bw: 12500 },
        { label: '70 cm', freq: 433500000, mode: 'NFM', bw: 12500 },
        { label: 'PMR446', freq: 446006250, mode: 'NFM', bw: 12500 },
    ];

    let presetRangeKey = '';

    function renderPresets() {
        const host = $('preset-list');
        if (!host) return;
        const lo = (typeof hwFreqRange !== 'undefined' && hwFreqRange) ? hwFreqRange.minimum : 0;
        const hi = (typeof hwFreqRange !== 'undefined' && hwFreqRange) ? hwFreqRange.maximum : 1e12;
        presetRangeKey = lo + '-' + hi;
        host.innerHTML = '';
        QUICK_BANDS.forEach((p) => {
            const b = document.createElement('button');
            b.type = 'button';
            b.className = 'chip-btn';
            b.textContent = p.label;
            b.title = `${fmtMHz(p.freq)} ${p.mode}`;
            b.disabled = p.freq < lo || p.freq > hi;
            b.addEventListener('click', () => tuneTo(p));
            host.appendChild(b);
        });
    }

    /* ----------------------------------------------------------- shortcuts */

    const MODE_KEY_CYCLE = {
        1: ['AM', 'SAM', 'SAM-U', 'SAM-L'],
        2: ['USB', 'LSB', 'DSB'],
    };
    const MODE_KEYS = { 3: 'LSB', 4: 'CW', 5: 'NFM', 6: 'WFM', 7: 'RAW' };

    function typing(target) {
        if (!target || !target.tagName) return false;
        const t = target.tagName;
        return t === 'INPUT' || t === 'SELECT' || t === 'TEXTAREA' || target.isContentEditable === true;
    }

    function toggleHelp(force) {
        const m = $('help-modal');
        if (!m) return;
        m.hidden = force === undefined ? !m.hidden : !force;
    }

    function stepTuneStepSize(dir) {
        const opts = [...tuneStepSelect.options].map(o => Number(o.value));
        let i = opts.indexOf(Number(tuneStepSelect.value));
        if (i < 0) i = 0;
        i = Math.min(opts.length - 1, Math.max(0, i + dir));
        if (typeof setTuneStep === 'function') setTuneStep(opts[i], true);
        else tuneStepSelect.value = String(opts[i]);
        toast(`Step ${opts[i] >= 1000 ? opts[i] / 1000 + ' kHz' : opts[i] + ' Hz'}`);
    }

    function askFrequency() {
        if (typeof prompt !== 'function') return;
        const text = prompt('Frequency (MHz, or add k for kHz, g for GHz):', '');
        if (text === null || !text.trim()) return;
        const f = parseFreq(text);
        if (f === null || f <= 0) { toast('Not a frequency: ' + text, 'bad'); return; }
        const hint = bandHintAt(f);
        if (bandAutoMode && hint) tuneTo({ freq: f, mode: hint.mode, bw: hint.bw });
        else setDemodFreq(f);
    }

    function initKeys() {
        document.addEventListener('keydown', (e) => {
            if (e.ctrlKey || e.metaKey) return;
            const helpOpen = $('help-modal') && !$('help-modal').hidden;
            if (e.key === 'Escape') {
                if (helpOpen) toggleHelp(false);
                else if (typeof fabOpen !== 'undefined' && fabOpen && typeof setFabOpen === 'function') setFabOpen(false);
                return;
            }
            if (typing(e.target)) return;
            const onButton = e.target && e.target.tagName === 'BUTTON';
            const k = e.key;
            const mult = e.shiftKey ? 10 : (e.altKey ? 100 : 1);
            let handled = true;

            if (k === 'ArrowLeft') setDemodFreq(demodFreq - mult * tuneStep);
            else if (k === 'ArrowRight') setDemodFreq(demodFreq + mult * tuneStep);
            else if (k === 'ArrowUp') stepTuneStepSize(+1);
            else if (k === 'ArrowDown') stepTuneStepSize(-1);
            else if (k === '[') stepBw(-1);
            else if (k === ']') stepBw(+1);
            else if (k === ' ' && !onButton) toggleAudioMse();
            else if (k === 'm' || k === 'M') toggleMute();
            else if (k === 'a' || k === 'A') autoScaleFft();
            else if (k === 'b' || k === 'B') addBookmark();
            else if (k === 'f' || k === 'F') askFrequency();
            else if (k === 's' || k === 'S') toggleSidebar();
            else if (k === '?' || k === '/') toggleHelp();
            else if (MODE_KEY_CYCLE[k]) {
                const list = MODE_KEY_CYCLE[k];
                const idx = list.indexOf(demodModeSelect.value);
                demodModeSelect.value = idx >= 0 ? list[(idx + 1) % list.length] : list[0];
                demodModeSelect.onchange();
            } else if (MODE_KEYS[k]) {
                demodModeSelect.value = MODE_KEYS[k];
                demodModeSelect.onchange();
            } else handled = false;

            if (handled) e.preventDefault();
        });

        const help = $('help-btn');
        if (help) help.addEventListener('click', () => toggleHelp());
        const close = $('help-close');
        if (close) close.addEventListener('click', () => toggleHelp(false));
        const modal = $('help-modal');
        if (modal) modal.addEventListener('click', (e) => { if (e.target === modal) toggleHelp(false); });
    }

    /* ------------------------------------------- unified panel + layout */

    /**
     * One popup panel (bottom-right).  Wide desktop keeps the tuning dial and
     * modes in the top bar; narrower desktop keeps the dial in the top bar and
     * moves modes into the bottom-right panel; phones keep everything in the
     * bottom-right panel.  Overflow check guarantees the bar stays one line.
     */
    function relayout() {
        const topbar = $('topbar');
        const dial = $('tune-dial-row');
        const modes = $('fab-modes');
        const slotDial = $('slot-dial');
        const slotModes = $('slot-modes');
        const fabDialSlot = $('fab-dial-slot');
        const fabModesSlot = $('fab-modes-slot');
        if (!dial || !modes || !slotDial || !slotModes || !fabDialSlot || !fabModesSlot) return;

        const put = (node, parent) => {
            if (node.parentNode !== parent) parent.appendChild(node);
        };
        const w = window.innerWidth;
        if (w < 769) {
            put(dial, fabDialSlot);
            fabDialSlot.hidden = false;
            slotDial.hidden = true;
            put(modes, fabModesSlot);
            fabModesSlot.hidden = false;
            slotModes.hidden = true;
        } else {
            put(dial, slotDial);
            slotDial.hidden = false;
            fabDialSlot.hidden = true;
            if (w >= 1200) {
                put(modes, slotModes);
                slotModes.hidden = false;
                fabModesSlot.hidden = true;
                if (topbar && topbar.scrollWidth > topbar.clientWidth + 1) {
                    put(modes, fabModesSlot);
                    slotModes.hidden = true;
                    fabModesSlot.hidden = false;
                }
            } else {
                put(modes, fabModesSlot);
                fabModesSlot.hidden = false;
                slotModes.hidden = true;
            }
        }
    }

    function initPanel() {
        const panel = $('fab-panel');
        if (panel) {
            panel.querySelectorAll('.menu-actions button').forEach((b) => {
                b.addEventListener('click', () => {
                    if (typeof setFabOpen === 'function') setFabOpen(false);
                });
            });
        }
        relayout();
        window.addEventListener('resize', relayout);
    }

    /* -------------------------------------------------------------- start */

    window.browsdrUi = {
        onStatus,
        onRangeChange: checkPresetRange,
        onTune: () => {},
        tuneTo, parseFreq, toast, toggleMute: null, relayout, showSidebar,
        getBookmarks: () => bookmarks.slice(),
    };

    function init() {
        initSections();
        initSidebar();
        initPanel();
        initVolume();
        initMemory();
        initKeys();
        renderPresets();

        const auto = $('band-auto-mode');
        if (auto) {
            auto.checked = bandAutoMode;
            auto.addEventListener('change', () => setBandAutoMode(auto.checked));
        }

        checkPresetRange();
    }

    if (typeof setDemodFreq === 'function') init();
    else console.warn('ui.js: app.js did not load, UI layer disabled');
}());
