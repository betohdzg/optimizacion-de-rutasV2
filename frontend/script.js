/* =========================================================
   CFE Valles - Frontend (ML backend + OSRM dibujo)
   - Optimización: POST /optimize (multi-start + medoid parking)
   - Front: dibuja orden, 1 parking, caminata de un sentido
   ========================================================= */

/* =========================================================
   1. MAP INITIALIZATION
   ========================================================= */
const map = L.map('map', { preferCanvas: true });
L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
    maxZoom: 19,
    attribution: '&copy; OpenStreetMap contributors'
}).addTo(map);
map.setView([21.981055, -98.998532], 11);
setTimeout(() => map.invalidateSize(), 60);
window.addEventListener('resize', () => map.invalidateSize());

/* =========================================================
   2. CONSTANTS & COLORS
   ========================================================= */
const routeColors = [
    '#e41a1c', '#377eb8', '#4daf4a', '#984ea3', '#ff7f00',
    '#a65628', '#f781bf', '#999999', '#66c2a5', '#fc8d62',
    '#8da0cb', '#e78ac3', '#a6d854', '#ffd92f', '#e5c494', '#b3b3b3'
];

const OSRM_URL = 'https://router.project-osrm.org';
const API_BASE = '';
const CFE_START = [21.981055, -98.998532];
const MAX_WALK_KM_DEFAULT = 0.12; // 120 m entre RPU = caminata

/* =========================================================
   3. DOM ELEMENTS
   ========================================================= */
const fileInput = document.getElementById('fileInput');
const legendEl = document.getElementById('legend');
const filtersEl = document.getElementById('filters');
const qEl = document.getElementById('q');
const qMedEl = document.getElementById('qMedidor');
const btnMedGo = document.getElementById('btnMedidorGo');
const btnClear = document.getElementById('btnClear');
const btnClearMap = document.getElementById('btnClearMap');
const btnResetView = document.getElementById('btnResetView');
const btnToggleAll = document.getElementById('btnToggleAll');
const countEl = document.getElementById('count');
const dropsEl = document.getElementById('drops');

const dwellEl = document.getElementById('dwell');
const walkDefaultEl = document.getElementById('walkDefault');
const walkSpeedEl = document.getElementById('walkSpeed');
const btnBuildTrips = document.getElementById('btnBuildTrips');
const btnTripsCSV = document.getElementById('btnExportTripsCSV');
const btnTripsGJ = document.getElementById('btnExportTripsGJ');
const btnExportPDF = document.getElementById('btnExportPDF');
const btnStartGPSNavigation = document.getElementById('btnStartGPSNavigation');
const summaryTrips = document.getElementById('summaryTrips');
const daysPanel = document.getElementById('daysPanel');

const progressFill = document.getElementById('progressFill');
const progressText = document.getElementById('progressText');
const statsEl = document.getElementById('stats');
const etaCanvas = document.getElementById('etaCanvas');
const ctx = etaCanvas ? etaCanvas.getContext('2d') : null;

const concurrencyEl = document.getElementById('concurrency');
const btnClearCache = document.getElementById('btnClearCache');
const osrmStatus = document.getElementById('osrmStatus');

/* =========================================================
   4. STATE
   ========================================================= */
const markers = L.markerClusterGroup({
    showCoverageOnHover: false,
    spiderfyOnEveryZoom: false,
    spiderfyDistanceMultiplier: 1.25,
    removeOutsideVisibleBounds: true,
    chunkedLoading: true
});
map.addLayer(markers);

let allMarkers = [];
let anomalies = new Set();

const tripLayers = new Map();
let liveLayer = null;
const walkLayers = new Map();

const osrmCacheMem = new Map();
const stats = {
    edgeCalls: 0, polylineCalls: 0, tableCalls: 0,
    memHits: 0, lsHits: 0, fallbacks: 0
};

const prog = { total: 0, done: 0, t0: 0, etaHist: [] };

let MAX_CONCURRENCY = 8;
let running = 0;
const queue = [];
let isPaused = false;

/* =========================================================
   5. UTILITY FUNCTIONS
   ========================================================= */
function lsGet(k) {
    try { return JSON.parse(localStorage.getItem(k) || 'null'); }
    catch (e) { return null; }
}

function lsSet(k, v) {
    try { localStorage.setItem(k, JSON.stringify(v)); }
    catch (e) { }
}

function edgeKey(a, b) {
    const r6 = x => Number(x).toFixed(6);
    return `${r6(a[1])},${r6(a[0])}|${r6(b[1])},${r6(b[0])}`;
}

function haversineKm(a, b) {
    const R = 6371.0088;
    const toRad = x => x * Math.PI / 180;
    const [lat1, lon1] = a, [lat2, lon2] = b;
    const dphi = toRad(lat2 - lat1), dl = toRad(lon2 - lon1);
    const p1 = toRad(lat1), p2 = toRad(lat2);
    const s = Math.sin(dphi / 2) ** 2 + Math.cos(p1) * Math.cos(p2) * Math.sin(dl / 2) ** 2;
    return R * 2 * Math.atan2(Math.sqrt(s), Math.sqrt(1 - s));
}

function fmt(ms) {
    if (!isFinite(ms) || ms <= 0) return '…';
    const s = Math.ceil(ms / 1000);
    const m = Math.floor(s / 60), ss = s % 60;
    return `${m}:${(ss < 10 ? '0' : '') + ss}`;
}

function getColor(anomRaw) {
    const a = (anomRaw || '').toString().trim().toUpperCase();
    if (!a || a === '-' || a === '—') return '#1f78b4';
    if (a.includes('SERVICIO SIN USO')) return '#e41a1c';
    if (a.includes('NO HAY MEDIDOR')) return '#7f7f7f';
    if (a.includes('CASA CERRADA')) return '#ff7f00';
    if (a.includes('COMUNICACION INTERRUMPIDA')) return '#6a3d9a';
    if (a.includes('ERROR AL INTERROGAR')) return '#e377c2';
    if (a.includes('FUERA DE RUTA')) return '#a6cee3';
    if (a.includes('RUTA INCOMPLETA')) return '#fb9a99';
    if (a.includes('P. INFRARROJO') || a.includes('MED. DANADO') || a.includes('MEDIDOR DANADO')) return '#b15928';
    return '#2ca02c';
}

function makeDot(color) {
    return L.divIcon({
        className: 'dot-icon',
        html: `<span class="dot" style="background:${color}"></span>`,
        iconSize: [12, 12]
    });
}

const normalize = s => (s || '').toString()
    .normalize('NFD')
    .replace(/[\u0300-\u036f]/g, '')
    .replace(/[\s._]/g, '')
    .toUpperCase()
    .trim();

function detectTareaFromFileName(name) {
    if (!name) return null;
    const s = String(name);
    let m = s.match(/DU\d+[A-Z]?[-_](\d{3,5})[-_]/i);
    if (m) return m[1];
    m = s.match(/[-_](\d{4})[-_]/);
    if (m) return m[1];
    m = s.match(/\b(20\d{2}|11\d{2}|13\d{2}|34\d{2}|78\d{2})\b/);
    return m ? m[1] : null;
}

/* =========================================================
   6. PROGRESS & CONCURRENCY
   ========================================================= */
function progressReset() {
    prog.total = 0; prog.done = 0; prog.t0 = Date.now(); prog.etaHist = [];
    if (progressFill) progressFill.style.width = '0%';
    if (progressText) progressText.textContent = '0 / 0 — ETA …';
    drawETA();
}

function progressAdd(n) { prog.total += n; progressRender(); }
function progressDone(n) { prog.done += n; if (prog.done > prog.total) prog.total = prog.done; progressRender(); }

function progressRender() {
    if (!progressFill || !progressText) return;
    const pct = prog.total ? (prog.done / prog.total) * 100 : 0;
    const now = Date.now();
    const elapsed = now - (prog.t0 || now);
    const eta = (prog.done > 0 && prog.total > prog.done)
        ? (elapsed / prog.done) * (prog.total - prog.done)
        : 0;
    progressFill.style.width = Math.max(0, Math.min(100, pct)).toFixed(1) + '%';
    progressText.textContent = `${prog.done} / ${prog.total} — ETA ${fmt(eta)}`;
    if (eta > 0) {
        prog.etaHist.push(eta);
        if (prog.etaHist.length > 240) prog.etaHist.shift();
    }
    drawETA();
}

function drawETA() {
    if (!ctx || !etaCanvas) return;
    const w = etaCanvas.width, h = etaCanvas.height;
    ctx.clearRect(0, 0, w, h);
    if (!prog.etaHist.length) {
        ctx.fillStyle = '#aaa';
        ctx.font = '12px system-ui';
        ctx.fillText('Sin datos', 12, 20);
        return;
    }
    const max = Math.max(...prog.etaHist) * 1.08;
    const min = Math.min(...prog.etaHist) * 0.92;
    const pad = 12;
    const n = prog.etaHist.length;
    ctx.strokeStyle = '#10b981';
    ctx.lineWidth = 3;
    ctx.lineJoin = 'round';
    ctx.beginPath();
    for (let i = 0; i < n; i++) {
        const x = pad + (w - 2 * pad) * (i / (n - 1 || 1));
        const v = prog.etaHist[i];
        const y = h - pad - ((v - min) / (max - min || 1)) * (h - 2 * pad);
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
    }
    ctx.stroke();
    ctx.fillStyle = '#166534';
    ctx.font = 'bold 12px system-ui';
    ctx.fillText('ETA ahora: ' + fmt(prog.etaHist[n - 1]), 12, h - 6);
}

function setConcurrency(n) {
    MAX_CONCURRENCY = Math.max(1, Math.min(16, parseInt(n) || 8));
}

function schedule(task) {
    return new Promise((resolve, reject) => {
        const job = async () => {
            try {
                running++;
                resolve(await task());
            } catch (e) {
                reject(e);
            } finally {
                running--;
                pump();
            }
        };
        queue.push(job);
        pump();
    });
}

function pump() {
    while (running < MAX_CONCURRENCY && queue.length) {
        queue.shift()();
    }
}

function renderStats() {
    if (!statsEl) return;
    statsEl.innerHTML =
        `<div>Aristas (route):</div><div><b>${stats.edgeCalls}</b></div>` +
        `<div>Polilíneas:</div><div><b>${stats.polylineCalls}</b></div>` +
        `<div>Cache MEM:</div><div><b>${stats.memHits}</b></div>` +
        `<div>Cache LS:</div><div><b>${stats.lsHits}</b></div>` +
        `<div>Fallbacks:</div><div><b>${stats.fallbacks}</b></div>`;
}

/* =========================================================
   7. OSRM HELPERS
   ========================================================= */
async function osrmEdge(a, b) {
    const k = edgeKey(a, b);
    if (osrmCacheMem.has(k)) {
        stats.memHits++;
        renderStats();
        return osrmCacheMem.get(k);
    }
    const lsk = 'osrm_edge_' + k;
    const hit = lsGet(lsk);
    if (hit && typeof hit.km === 'number' && typeof hit.min === 'number') {
        osrmCacheMem.set(k, hit);
        stats.lsHits++;
        renderStats();
        return hit;
    }
    progressAdd(1);
    const coords = `${a[1]},${a[0]};${b[1]},${b[0]}`;
    const url = `${OSRM_URL}/route/v1/driving/${coords}?overview=false&annotations=distance,duration`;
    try {
        const out = await schedule(async () => {
            const res = await fetch(url);
            if (!res.ok) throw new Error('OSRM HTTP ' + res.status);
            const j = await res.json();
            if (j.code !== 'Ok' || !j.routes || !j.routes[0]) throw new Error('OSRM bad response');
            const r = j.routes[0];
            const obj = { km: (r.distance || 0) / 1000, min: (r.duration || 0) / 60 };
            stats.edgeCalls++;
            osrmCacheMem.set(k, obj);
            lsSet(lsk, obj);
            renderStats();
            return obj;
        });
        return out;
    } catch (e) {
        const hv = haversineKm(a, b);
        const obj = { km: hv, min: (hv / 25) * 60 }; // ~25 km/h urbano
        stats.fallbacks++;
        osrmCacheMem.set(k, obj);
        lsSet(lsk, obj);
        renderStats();
        return obj;
    } finally {
        progressDone(1);
    }
}

async function osrmPolyline(coords) {
    if (!coords || coords.length < 2) return coords || [];
    progressAdd(1);
    const q = coords.map(c => `${c[1]},${c[0]}`).join(';');
    const url = `${OSRM_URL}/route/v1/driving/${q}?overview=full&geometries=geojson`;
    try {
        const out = await schedule(async () => {
            const res = await fetch(url);
            if (!res.ok) throw new Error('OSRM HTTP ' + res.status);
            const j = await res.json();
            if (j.code !== 'Ok' || !j.routes || !j.routes[0]) throw new Error('OSRM bad response');
            stats.polylineCalls++;
            renderStats();
            return j.routes[0].geometry.coordinates.map(c => [c[1], c[0]]);
        });
        return out;
    } catch (e) {
        stats.fallbacks++;
        renderStats();
        return coords.map(c => [c[0], c[1]]);
    } finally {
        progressDone(1);
    }
}

/* =========================================================
   8. COLUMN MAPPING & FILE PARSING
   ========================================================= */
const COLMAP = new Map([
    ['RPU', ['RPU', 'CUENTA_RPU', 'RPUCUENTA', 'NO_RPU', 'RPU_']],
    ['CUENTA', ['CUENTA', 'CODCUENTA', 'NUMEROCUENTA']],
    ['NOMBRE', ['NOMBRE', 'NOM', 'CLIENTE', 'RAZONSOCIAL']],
    ['DIRECCION', ['DIRECCION', 'DOMICILIO', 'DIRECCIONCOMPLETA', 'DOM']],
    ['MEDIDOR', ['MEDIDOR', 'NO_MEDIDOR', 'NOMEDIDOR', 'NUMEROMEDIDOR']],
    ['CODIGOMEDIDOR', ['CODIGOMEDIDOR', 'CODMED', 'COD_MEDIDOR', 'CODIGO_MEDIDOR']],
    ['LOTEMEDIDOR', ['LOTEMEDIDOR', 'LOTE_MEDIDOR', 'LOTE']],
    ['ANOMALIA', ['ANOMALIA', 'ANOMALIAS', 'ANOM']],
    ['OBSERVACION', ['OBSERVACION', 'OBSERVACIONES', 'OBS']],
    ['LATITUD', ['LATITUD', 'LAT', 'Y']],
    ['LONGITUD', ['LONGITUD', 'LON', 'LNG', 'X']]
]);

function buildHeaderMap(headers) {
    const nh = headers.map(h => normalize(h));
    const out = {};
    for (const k of COLMAP.keys()) out[k] = null;
    for (let i = 0; i < nh.length; i++) {
        for (const [canon, vars] of COLMAP.entries()) {
            if (vars.includes(nh[i])) {
                out[canon] = headers[i];
                break;
            }
        }
    }
    return out;
}

function parseCSV(file) {
    return new Promise((resolve, reject) => {
        Papa.parse(file, {
            header: true,
            skipEmptyLines: true,
            complete: r => resolve(r.data),
            error: reject
        });
    });
}

function parseXLSX(file) {
    return new Promise((resolve, reject) => {
        const fr = new FileReader();
        fr.onload = e => {
            try {
                const wb = XLSX.read(new Uint8Array(e.target.result), { type: 'array' });
                const ws = wb.Sheets[wb.SheetNames[0]];
                resolve(XLSX.utils.sheet_to_json(ws, { defval: '' }));
            } catch (err) {
                reject(err);
            }
        };
        fr.onerror = reject;
        fr.readAsArrayBuffer(file);
    });
}

/* =========================================================
   9. MARKERS / FILTERS / COUNT
   ========================================================= */
(function renderLegend() {
    if (!legendEl) return;
    const items = [
        ['SERVICIO SIN USO', getColor('SERVICIO SIN USO')],
        ['NO HAY MEDIDOR', getColor('NO HAY MEDIDOR')],
        ['CASA CERRADA', getColor('CASA CERRADA')],
        ['COMUNICACION INTERRUMPIDA', getColor('COMUNICACION INTERRUMPIDA')],
        ['ERROR AL INTERROGAR', getColor('ERROR AL INTERROGAR')],
        ['FUERA DE RUTA', getColor('FUERA DE RUTA')],
        ['RUTA INCOMPLETA', getColor('RUTA INCOMPLETA')],
        ['OTRAS / SIN ANOMALIA', getColor('')]
    ];
    items.forEach(([label, color]) => {
        const sw = document.createElement('span');
        sw.className = 'swatch';
        sw.style.background = color;
        const tx = document.createElement('span');
        tx.textContent = label;
        legendEl.appendChild(sw);
        legendEl.appendChild(tx);
    });
})();

async function handleFile(file) {
    window.lastFileName = file.name;
    window.currentTarea = detectTareaFromFileName(file.name);
    if (window.currentTarea) console.log('📋 Tarea:', window.currentTarea);

    clearTrips();
    markers.clearLayers();
    allMarkers = [];
    anomalies = new Set();
    if (filtersEl) filtersEl.innerHTML = '';
    if (qEl) qEl.value = '';
    if (qMedEl) qMedEl.value = '';
    if (countEl) countEl.textContent = '';
    if (dropsEl) dropsEl.textContent = '';

    stats.edgeCalls = 0; stats.polylineCalls = 0; stats.tableCalls = 0;
    stats.memHits = 0; stats.lsHits = 0; stats.fallbacks = 0;
    renderStats();

    const ext = (file.name.split('.').pop() || '').toLowerCase();
    let rows = [];
    try {
        if (ext === 'csv') rows = await parseCSV(file);
        else if (ext === 'xlsx' || ext === 'xls') rows = await parseXLSX(file);
        else throw new Error('Formato no soportado');
    } catch (e) {
        alert('Error al leer archivo: ' + e.message);
        return;
    }
    if (!rows.length) {
        alert('El archivo está vacío');
        return;
    }

    const headers = Object.keys(rows[0] || {});
    const hmap = buildHeaderMap(headers);
    const required = ['RPU', 'NOMBRE', 'DIRECCION', 'LATITUD', 'LONGITUD'];
    const missing = required.filter(k => !hmap[k]);
    if (missing.length) {
        alert('Faltan columnas: ' + missing.join(', '));
        return;
    }

    let dropped = 0;
    const layer = L.layerGroup();

    rows.forEach((r, idx) => {
        const lat = parseFloat(r[hmap['LATITUD']]);
        const lon = parseFloat(r[hmap['LONGITUD']]);
        if (!isFinite(lat) || !isFinite(lon)) {
            dropped++;
            return;
        }

        const props = {
            Rpu: r[hmap['RPU']] || '',
            Nombre: r[hmap['NOMBRE']] || '',
            Direccion: r[hmap['DIRECCION']] || '',
            Medidor: hmap['MEDIDOR'] ? r[hmap['MEDIDOR']] : '',
            CodigoMedidor: hmap['CODIGOMEDIDOR'] ? r[hmap['CODIGOMEDIDOR']] : '',
            LoteMedidor: hmap['LOTEMEDIDOR'] ? r[hmap['LOTEMEDIDOR']] : '',
            Anomalia: hmap['ANOMALIA'] ? r[hmap['ANOMALIA']] : '',
            Observacion: hmap['OBSERVACION'] ? r[hmap['OBSERVACION']] : ''
        };

        let anomRaw = (props.Anomalia || '').toString().trim();
        if (!anomRaw || anomRaw === '-' || anomRaw === '—' || anomRaw.toUpperCase() === 'N/A') anomRaw = '';
        props.Anomalia = anomRaw;

        const color = getColor(anomRaw);
        const m = L.marker([lat, lon], { icon: makeDot(color) });
        m.__anom = anomRaw.toUpperCase();
        m.__text = `${props.Rpu} ${props.Nombre} ${props.Direccion}`.toLowerCase();
        m.__props = props;
        m.__medcode = (props.CodigoMedidor || '').toString().trim().toLowerCase();
        m.__id = idx;

        anomalies.add(m.__anom);
        allMarkers.push(m);
        layer.addLayer(m);
    });

    markers.addLayer(layer);
    setTimeout(() => {
        try {
            if (allMarkers.length) map.fitBounds(markers.getBounds(), { padding: [50, 50] });
            else map.setView(CFE_START, 14);
        } catch (e) {
            map.setView(CFE_START, 14);
        }
        map.invalidateSize();
    }, 150);

    renderFilters();
    updateCount();
    if (dropped && dropsEl) dropsEl.textContent = `Filas sin coordenadas: ${dropped}`;
}

function renderFilters() {
    if (!filtersEl) return;
    filtersEl.innerHTML = '';
    const sorted = Array.from(anomalies).sort();
    if (!sorted.includes('')) sorted.unshift('');
    sorted.forEach(an => {
        const id = 'chk_' + (an ? an.replace(/[^A-Z0-9]+/gi, '_') : 'SIN');
        const label = an || 'OTRAS / SIN ANOMALIA';
        const color = getColor(an);
        const div = document.createElement('label');
        div.innerHTML = `<input type="checkbox" id="${id}" data-anom="${an}" checked> <span class="swatch" style="background:${color}"></span> ${label}`;
        filtersEl.appendChild(div);
        div.querySelector('input').addEventListener('change', applyFilter);
    });
}

function applyFilter() {
    const q = (qEl && qEl.value || '').trim().toLowerCase();
    const qMed = (qMedEl && qMedEl.value || '').trim().toLowerCase();
    const allowed = new Set(
        Array.from(filtersEl.querySelectorAll('input[type="checkbox"]'))
            .filter(cb => cb.checked)
            .map(cb => cb.getAttribute('data-anom') || '')
    );
    markers.clearLayers();
    const filtered = allMarkers.filter(m => {
        const anKey = (m.__anom || '').toUpperCase() || '';
        if (!allowed.has(anKey)) return false;
        if (q && !m.__text.includes(q)) return false;
        if (qMed && !(m.__medcode || '').includes(qMed)) return false;
        return true;
    });
    markers.addLayers(filtered);
    updateCount();
    setTimeout(() => map.invalidateSize(), 10);
}

function updateCount() {
    if (!countEl) return;
    countEl.textContent = `Mostrando ${markers.getLayers().length.toLocaleString()} de ${allMarkers.length.toLocaleString()} puntos`;
}

function getVisibleNodes() {
    const nodes = [];
    // Usar allMarkers filtrados por los que están en el cluster visible
    const visibleSet = new Set(markers.getLayers());
    allMarkers.forEach((m) => {
        if (!visibleSet.has(m) && markers.hasLayer(m) === false) {
            // si el filtro los quitó del cluster, no van
            if (!markers.hasLayer(m)) return;
        }
        // Preferir los actualmente en markers
        if (!markers.hasLayer(m) && !visibleSet.has(m)) return;

        const ll = m.getLatLng();
        const props = m.__props || {};
        nodes.push({
            id: nodes.length,
            lat: ll.lat,
            lon: ll.lng,
            rpu: String(props.Rpu || '').trim() || null,
            props: props
        });
    });
    // Fallback: si markers.getLayers vacío por cluster, usar allMarkers filtrados por checkbox
    if (!nodes.length && allMarkers.length) {
        allMarkers.forEach((m) => {
            const ll = m.getLatLng();
            const props = m.__props || {};
            nodes.push({
                id: nodes.length,
                lat: ll.lat,
                lon: ll.lng,
                rpu: String(props.Rpu || '').trim() || null,
                props: props
            });
        });
    }
    return nodes;
}

/* =========================================================
   10. LIVE LAYER + BUILD TRIP (parking medoid + caminata 1 sentido)
   ========================================================= */
function clearLiveLayer() {
    if (liveLayer) {
        map.removeLayer(liveLayer);
        liveLayer = null;
    }
}

function ensureLiveLayer() {
    if (!liveLayer) liveLayer = L.layerGroup().addTo(map);
    return liveLayer;
}

/**
 * Dibuja el orden del backend.
 * opts.parking / opts.dwellMin / opts.backendTimeMin / opts.maxWalkKm
 */
async function buildTripsFromOrder(orderedNodes, dayIndex = 0, onProgress = null, opts = {}) {
    const MAX_WALK_KM = opts.maxWalkKm != null ? opts.maxWalkKm : MAX_WALK_KM_DEFAULT;
    const Vw = Math.max(0.1, parseFloat(walkSpeedEl && walkSpeedEl.value) || 4.0);

    let DW;
    if (dwellEl && dwellEl.value != null && String(dwellEl.value).trim() !== '') {
        DW = Math.max(0, parseFloat(dwellEl.value) || 0);
    } else if (opts.dwellMin != null && isFinite(opts.dwellMin)) {
        DW = Math.max(0, Number(opts.dwellMin));
    } else {
        DW = 0.20;
    }

    const color = routeColors[dayIndex % routeColors.length];
    const layer = ensureLiveLayer();

    const trip = {
        points: [],
        timeMin: 0,
        distKm: 0,
        line: [],
        walkSegments: [],
        walkKm2Total: 0,
        walkMin2Total: 0,
        parkings: [],
        backendTimeMin: opts.backendTimeMin != null ? Number(opts.backendTimeMin) : null,
        dwellUsed: DW,
        orderSource: opts.orderSource || ''
    };

    if (!orderedNodes.length) return { trips: [trip], unassigned: [] };

    const backendPark = opts.parking && isFinite(opts.parking.lat) && isFinite(opts.parking.lon)
        ? { lat: opts.parking.lat, lon: opts.parking.lon, rpu: opts.parking.rpu || null }
        : null;

    const mainParking = backendPark || {
        lat: orderedNodes[0].lat,
        lon: orderedNodes[0].lon,
        rpu: orderedNodes[0].rpu || null
    };
    trip.parkings.push(mainParking);

    L.marker([mainParking.lat, mainParking.lon], {
        icon: L.divIcon({
            className: '',
            html: `<div style="background:#fff;border:2px solid #e74c3c;border-radius:50%;width:26px;height:26px;display:flex;align-items:center;justify-content:center;font-size:14px;font-weight:bold;color:#e74c3c;box-shadow:0 1px 4px rgba(0,0,0,.35)">P</div>`,
            iconSize: [26, 26],
            iconAnchor: [13, 13]
        })
    }).addTo(layer).bindTooltip('Parking (medoid)', { direction: 'top' });

    // --- Ida CFE → parking (sí cuenta) ---
    L.circleMarker(CFE_START, {
        radius: 8, color: '#003087', fillColor: '#003087', fillOpacity: 1, weight: 2
    }).addTo(layer).bindTooltip('CFE', { permanent: false });

    const vehiclePath = [CFE_START.slice()];
    const driveToPark = await osrmEdge(CFE_START, [mainParking.lat, mainParking.lon]);
    const cfeGoMin = driveToPark.min;
    const cfeGoKm = driveToPark.km;
    vehiclePath.push([mainParking.lat, mainParking.lon]);
    try {
        const polyGo = await osrmPolyline([CFE_START, [mainParking.lat, mainParking.lon]]);
        L.polyline(polyGo, { color, weight: 4, opacity: 0.85 }).addTo(layer);
    } catch (e) {
        L.polyline([CFE_START, [mainParking.lat, mainParking.lon]], {
            color, weight: 4, opacity: 0.7
        }).addTo(layer);
    }

    // Acumulados de campo (solo si no hay backendTimeMin)
    let fieldMin = 0;
    let fieldWalkKm = 0;
    let fieldWalkMin = 0;
    let fieldDriveKm = 0;

    let prevLL = [mainParking.lat, mainParking.lon];
    let doneCount = 0;
    const totalCount = orderedNodes.length;

    for (let i = 0; i < orderedNodes.length; i++) {
        const p = orderedNodes[i];
        const here = [p.lat, p.lon];
        const distKm = haversineKm(prevLL, here);

        if (distKm <= MAX_WALK_KM) {
            const wMin = (distKm / Vw) * 60;
            fieldMin += wMin;
            fieldWalkKm += distKm;
            fieldWalkMin += wMin;
            if (distKm > 0.001) {
                trip.walkSegments.push({ from: prevLL.slice(), to: here.slice() });
                L.polyline([prevLL, here], {
                    color: '#ff7f00', weight: 3, opacity: 0.9, dashArray: '6 4'
                }).addTo(layer);
            }
        } else if (distKm > 0.001) {
            const drive = await osrmEdge(prevLL, here);
            fieldMin += drive.min;
            fieldDriveKm += drive.km;
            vehiclePath.push(here);
            try {
                const poly = await osrmPolyline([prevLL, here]);
                L.polyline(poly, { color, weight: 4, opacity: 0.85 }).addTo(layer);
            } catch (e) {
                L.polyline([prevLL, here], { color, weight: 4, opacity: 0.7 }).addTo(layer);
            }
        }

        fieldMin += DW;

        const seqNum = trip.points.length + 1;
        const pr = p.props || {};
        const anomColor = getColor(pr.Anomalia || '');
        L.marker(here, {
            icon: L.divIcon({
                className: '',
                html: `<div style="background:${anomColor};color:#fff;border-radius:50%;width:24px;height:24px;display:flex;align-items:center;justify-content:center;font-size:11px;font-weight:700;border:2px solid #fff;box-shadow:0 1px 4px rgba(0,0,0,.35)">${seqNum}</div>`,
                iconSize: [24, 24],
                iconAnchor: [12, 12]
            })
        }).addTo(layer).bindTooltip(`${seqNum}. ${pr.Rpu || p.rpu || ''}`, { direction: 'top' });

        trip.points.push({
            ...p,
            props: pr,
            seq: seqNum,
            parking: { lat: mainParking.lat, lon: mainParking.lon },
            walkKmFromPrev: distKm
        });

        prevLL = here;
        doneCount++;
        if (onProgress) onProgress(doneCount, totalCount, dayIndex);
        // Dibujo servicio por servicio
        await new Promise(r => setTimeout(r, 40));
    }

    // Regreso al parking (campo)
    const backKm = haversineKm(prevLL, [mainParking.lat, mainParking.lon]);
    if (backKm > 0.001) {
        if (backKm <= MAX_WALK_KM * 1.5) {
            const wMin = (backKm / Vw) * 60;
            fieldMin += wMin;
            fieldWalkKm += backKm;
            fieldWalkMin += wMin;
            trip.walkSegments.push({
                from: prevLL.slice(),
                to: [mainParking.lat, mainParking.lon]
            });
            L.polyline([prevLL, [mainParking.lat, mainParking.lon]], {
                color: '#ff7f00', weight: 3, opacity: 0.7, dashArray: '6 4'
            }).addTo(layer);
        } else {
            const drive = await osrmEdge(prevLL, [mainParking.lat, mainParking.lon]);
            fieldMin += drive.min;
            fieldDriveKm += drive.km;
            vehiclePath.push([mainParking.lat, mainParking.lon]);
            try {
                const poly = await osrmPolyline([prevLL, [mainParking.lat, mainParking.lon]]);
                L.polyline(poly, { color, weight: 3, opacity: 0.75 }).addTo(layer);
            } catch (e) {
                L.polyline([prevLL, [mainParking.lat, mainParking.lon]], {
                    color, weight: 3, opacity: 0.7
                }).addTo(layer);
            }
        }
    }

    // --- Regreso parking → CFE (sí cuenta) ---
    const driveHome = await osrmEdge([mainParking.lat, mainParking.lon], CFE_START);
    const cfeBackMin = driveHome.min;
    const cfeBackKm = driveHome.km;
    vehiclePath.push(CFE_START.slice());
    try {
        const polyBack = await osrmPolyline([[mainParking.lat, mainParking.lon], CFE_START]);
        L.polyline(polyBack, { color, weight: 4, opacity: 0.85 }).addTo(layer);
    } catch (e) {
        L.polyline([[mainParking.lat, mainParking.lon], CFE_START], {
            color, weight: 4, opacity: 0.7
        }).addTo(layer);
    }

    if (vehiclePath.length >= 2) {
        try { trip.line = await osrmPolyline(vehiclePath); }
        catch (e) { trip.line = vehiclePath; }
    } else {
        trip.line = vehiclePath;
    }

    // Lectura = backend ML (no volver a sumar dwell+walk encima).
    // Total = lectura + ida/vuelta CFE.
    const lecturaMin = (trip.backendTimeMin != null && isFinite(trip.backendTimeMin))
        ? Number(trip.backendTimeMin)
        : fieldMin;
    const trasladoCfeMin = cfeGoMin + cfeBackMin;

    trip.lecturaMin = lecturaMin;
    trip.trasladoCfeMin = trasladoCfeMin;
    trip.timeMin = lecturaMin + trasladoCfeMin;
    trip.walkKm2Total = fieldWalkKm;
    trip.walkMin2Total = fieldWalkMin;
    trip.distKm = cfeGoKm + cfeBackKm + fieldDriveKm;

    console.log(
        `⏱️ Lectura: ${lecturaMin.toFixed(0)} min` +
        (trip.backendTimeMin != null ? ' (backend ML)' : ' (front)') +
        ` | Traslado CFE: ${trasladoCfeMin.toFixed(0)} min` +
        ` | Total: ${trip.timeMin.toFixed(0)} min`
    );

    return { trips: [trip], unassigned: [] };
}

/* =========================================================
   11. CLEAR / RENDER TRIPS
   ========================================================= */
function clearTrips() {
    tripLayers.forEach(g => map.removeLayer(g));
    tripLayers.clear();
    walkLayers.forEach(g => map.removeLayer(g));
    walkLayers.clear();
    clearLiveLayer();
}

function makeSeqIcon(num, anomColor) {
    return L.divIcon({
        className: '',
        html: `<div style="width:24px;height:24px;border-radius:50%;background:${anomColor || '#1f78b4'};border:2px solid #fff;box-shadow:0 1px 5px rgba(0,0,0,0.45);color:#fff;font-weight:700;font-size:11px;display:flex;align-items:center;justify-content:center;font-family:system-ui,sans-serif;">${num}</div>`,
        iconSize: [24, 24],
        iconAnchor: [12, 12]
    });
}

function makeParkingIcon() {
    return L.divIcon({
        className: '',
        html: `<div style="font-size:20px;filter:drop-shadow(0 1px 3px rgba(0,0,0,0.55));line-height:1;">🅿️</div>`,
        iconSize: [24, 24],
        iconAnchor: [12, 12]
    });
}

function renderTrips(data) {
    clearTrips();
    if (!data || !data.trips || !data.trips.length) return;

    const { trips } = data;
    let bounds = [];
    let totalPts = 0, totalMin = 0, totalKm = 0, totalWalkKm = 0, totalWalkMin = 0;

    trips.forEach((t, di) => {
        const dayNum = di + 1;
        const dayColor = routeColors[di % routeColors.length];
        const g = L.layerGroup();
        const wg = L.layerGroup();

        if (t.line && t.line.length > 1) {
            L.polyline(t.line, { color: dayColor, weight: 4, opacity: 0.9 }).addTo(g);
            t.line.forEach(ll => bounds.push(L.latLng(ll[0], ll[1])));
        }

        if (t.walkSegments && t.walkSegments.length) {
            t.walkSegments.forEach(seg => {
                L.polyline([seg.from, seg.to], {
                    color: '#ff7f00', weight: 3, opacity: 0.85, dashArray: '6, 8'
                }).addTo(wg);
            });
        }

        if (t.points && t.points.length) {
            t.points.forEach((p, i) => {
                const pr = p.props || {};
                const anomColor = getColor(pr.Anomalia || '');
                const num = p.seq || (i + 1);
                const marker = L.marker([p.lat, p.lon], { icon: makeSeqIcon(num, anomColor) });
                const rpuKey = String(pr.Rpu || p.rpu || '').trim();
                const alerts = (window.anomalyAlerts && window.anomalyAlerts[rpuKey]) || [];
                let alertHtml = '';
                if (alerts.length) {
                    alertHtml = '<br><span style="color:#b45309;font-weight:700">⚠️ '
                        + alerts.map(a => a.alerta || a.anomalia).join(' · ')
                        + '</span>';
                    if (alerts[0].ciclos && alerts[0].ciclos.length) {
                        alertHtml += '<br><small>Ciclos: ' + alerts[0].ciclos.join(', ') + '</small>';
                    }
                }
                marker.bindPopup(
                    `<b>#${num}</b><br>RPU: ${pr.Rpu || p.rpu || ''}<br>${pr.Nombre || ''}<br>${pr.Direccion || ''}<br><small>${pr.Anomalia || 'Sin anomalía'}</small>` + alertHtml
                );
                marker.addTo(g);
                bounds.push(L.latLng(p.lat, p.lon));
            });
        }

        if (t.parkings && t.parkings.length) {
            t.parkings.forEach(pk => {
                L.marker([pk.lat, pk.lon], { icon: makeParkingIcon(), zIndexOffset: 500 })
                    .bindTooltip('Parking camioneta', { direction: 'top', offset: [0, -8] })
                    .addTo(g);
            });
        }

        g.addTo(map);
        wg.addTo(map);
        tripLayers.set(dayNum, g);
        walkLayers.set(dayNum, wg);

        totalPts += (t.points || []).length;
        totalMin += (t.timeMin || 0);
        totalKm += (t.distKm || 0);
        totalWalkKm += (t.walkKm2Total || 0);
        totalWalkMin += (t.walkMin2Total || 0);
    });

    try {
        if (bounds.length) map.fitBounds(L.latLngBounds(bounds), { padding: [30, 30] });
    } catch (e) { }

    if (daysPanel) {
        daysPanel.innerHTML = '';
        trips.forEach((t, di) => {
            const dayNum = di + 1;
            const dayColor = routeColors[di % routeColors.length];
            const pts = (t.points || []).length;
            const km = (t.distKm || 0).toFixed(1);
            const walk = (t.walkKm2Total || 0).toFixed(2);
            const mins = (t.timeMin || 0).toFixed(1);
            const src = t.orderSource ? String(t.orderSource) : 'ML + OSRM';

            const row = document.createElement('div');
            row.style.cssText = 'display:flex;align-items:flex-start;gap:10px;padding:8px 0;border-bottom:1px solid #eee;';
            row.innerHTML = `
            <input type="checkbox" data-day="${dayNum}" checked style="margin-top:4px;width:16px;height:16px;cursor:pointer;">
            <div style="flex:1;font-size:0.92rem;line-height:1.35;">
                <div style="font-weight:700;color:#0f172a;">
                    <span style="display:inline-block;width:10px;height:10px;border-radius:50%;background:${dayColor};margin-right:6px;"></span>
                    Día ${dayNum}
                    <span style="font-weight:500;color:#64748b;"> ${pts} pts</span>
                </div>
                <div style="color:#334155;margin-top:2px;">
                    🚗 ${km} km &nbsp;•&nbsp; 🚶 ${walk} km &nbsp;•&nbsp; ⏱️ ${mins} min
                </div>
                <div style="color:#64748b;font-size:0.82rem;margin-top:2px;">
                    📖 Lectura ${(t.lecturaMin != null ? t.lecturaMin : t.timeMin).toFixed(0)} min
                    ${t.trasladoCfeMin != null ? ' · 🏢 CFE ' + t.trasladoCfeMin.toFixed(0) + ' min' : ''}
                </div>
                <div style="color:#64748b;font-size:0.82rem;margin-top:2px;">🧠 ${src}</div>
            </div>`;
            const chk = row.querySelector('input[type="checkbox"]');
            chk.addEventListener('change', (e) => {
                const layer = tripLayers.get(dayNum);
                const wlayer = walkLayers.get(dayNum);
                if (e.target.checked) {
                    if (layer) map.addLayer(layer);
                    if (wlayer) map.addLayer(wlayer);
                } else {
                    if (layer) map.removeLayer(layer);
                    if (wlayer) map.removeLayer(wlayer);
                }
            });
            daysPanel.appendChild(row);
        });
    }

    if (summaryTrips) {
        const lec = trips.reduce((s, t) => s + (t.lecturaMin != null ? t.lecturaMin : t.timeMin || 0), 0);
        const cfe = trips.reduce((s, t) => s + (t.trasladoCfeMin || 0), 0);
        summaryTrips.textContent =
            `Viajes: ${trips.length} | Puntos: ${totalPts} | ` +
            `Vehículo: ${totalKm.toFixed(1)} km | ` +
            `A pie: ${totalWalkKm.toFixed(2)} km (${totalWalkMin.toFixed(1)} min) | ` +
            `Lectura: ${lec.toFixed(0)} min | CFE: ${cfe.toFixed(0)} min | Total: ${totalMin.toFixed(0)} min`;
    }

    if (btnTripsCSV) btnTripsCSV.disabled = false;
    if (btnTripsGJ) btnTripsGJ.disabled = false;
    if (btnExportPDF) btnExportPDF.disabled = false;
    if (btnStartGPSNavigation) btnStartGPSNavigation.disabled = false;
}

/* =========================================================
   12. EXPORT CSV / GEOJSON / PDF
   ========================================================= */
function exportTrips(data) {
    if (!data || !data.trips || !data.trips.length) {
        btnTripsCSV.disabled = true;
        btnTripsGJ.disabled = true;
        return;
    }

    const start = [21.981055, -98.998532];
    const DW = Math.max(0, parseFloat(dwellEl.value) || 0);
    const Vw = Math.max(0.1, parseFloat(walkSpeedEl.value) || 3.5);

    let csv = 'Dia,Secuencia,RPU,Nombre,Direccion,LAT,LON,Dist_veh_km_desde_anterior,Tiempo_veh_min_desde_anterior,Dwell_min,Walk_km_2way,Walk_min_2way(vel_' + Vw.toFixed(1) + 'kmh),Acumulado_dia_min\n';
    const gj = { type: 'FeatureCollection', features: [] };

    data.trips.forEach((t, di) => {
        let prev = start;
        let cum = 0;

        t.points.forEach((p, idx) => {
            const pr = p.props || {};
            const k = edgeKey(prev, [p.lat, p.lon]);
            const hv = haversineKm(prev, [p.lat, p.lon]);
            const e = (osrmCacheMem.get(k) || lsGet('osrm_edge_' + k) || { km: hv, min: (hv / 90) * 60 });

            const w2 = p.walkKm2 || 0;
            const wMin = (w2 / Vw) * 60;
            cum += e.min + wMin + DW;

            const nom = (pr.Nombre || '').toString().replaceAll('"', '');
            const dir = (pr.Direccion || '').toString().replaceAll('"', '');

            csv += `${di + 1},${idx + 1},"${pr.Rpu ?? ''}","${nom}","${dir}",${p.lat},${p.lon},${e.km.toFixed(3)},${e.min.toFixed(2)},${DW.toFixed(2)},${w2.toFixed(3)},${wMin.toFixed(2)},${cum.toFixed(2)}\n`;

            prev = [p.lat, p.lon];

            gj.features.push({
                type: 'Feature',
                geometry: { type: 'Point', coordinates: [p.lon, p.lat] },
                properties: {
                    Dia: di + 1, Secuencia: idx + 1,
                    RPU: pr.Rpu ?? '', Nombre: pr.Nombre ?? '', Direccion: pr.Direccion ?? '',
                    Walk_km_2way: w2, Walk_min_2way: wMin
                }
            });
        });

        const backE = osrmCacheMem.get(edgeKey(prev, start)) || { km: haversineKm(prev, start), min: (haversineKm(prev, start) / 90) * 60 };
        cum += backE.min;

        const ls = [[start[1], start[0]], ...t.points.map(p => [p.lon, p.lat]), [start[1], start[0]]];
        gj.features.push({
            type: 'Feature',
            geometry: { type: 'LineString', coordinates: ls },
            properties: { Dia: di + 1 }
        });
    });

    const mk = (data, mime, name, btn) => {
        const blob = new Blob([data], { type: mime });
        const url = URL.createObjectURL(blob);
        btn.onclick = () => {
            const a = document.createElement('a');
            a.href = url;
            a.download = name;
            a.click();
            setTimeout(() => URL.revokeObjectURL(url), 5000);
        };
        btn.disabled = false;
    };

    mk(csv, 'text/csv;charset=utf-8', 'RPUS_Viajes_OSRM_SpeedKTable_itinerario.csv', btnTripsCSV);
    mk(JSON.stringify(gj), 'application/json', 'RPUS_Viajes_OSRM_SpeedKTable.geojson', btnTripsGJ);
}

async function exportRoutePDF(data) {
    if (!data || !data.trips || !data.trips.length) {
        alert("Primero genera las rutas");
        return;
    }

    const { jsPDF } = window.jspdf;
    const doc = new jsPDF("portrait", "mm", "a4");

    // Columnas fijas (mm) — no se empalman
    const COL = {
        orden: 15,
        rpu: 28,
        nombre: 58,
        direccion: 110,
        caminata: 178
    };
    const W = {
        orden: 12,
        rpu: 28,
        nombre: 50,
        direccion: 62,   // ancho máximo de dirección
        caminata: 22
    };

    let y = 8;

    // Logo
    try {
        const logoImg = await fetch('logo-cfe.png')
            .then(r => r.blob())
            .then(blob => new Promise(resolve => {
                const reader = new FileReader();
                reader.onload = () => resolve(reader.result);
                reader.readAsDataURL(blob);
            }));
        doc.addImage(logoImg, 'PNG', 10, y, 48, 14);
    } catch (e) { }

    const xDer = 195;
    doc.setTextColor(0);
    doc.setFont("helvetica", "bold");
    doc.setFontSize(15);
    doc.text("Comisión Federal de Electricidad", xDer, y + 5, { align: "right" });
    doc.setFontSize(12);
    doc.text("CFE - CIUDAD VALLES", xDer, y + 12, { align: "right" });
    doc.setFont("helvetica", "normal");
    doc.setFontSize(10);
    doc.text("RUTA DE LECTURA DE MEDIDORES", xDer, y + 18, { align: "right" });

    y = 36;
    doc.setFillColor(245, 245, 245);
    doc.rect(15, y - 4, 180, 16, "F");
    doc.setFontSize(10);
    doc.setTextColor(40);
    doc.text(`Fecha: ${new Date().toLocaleDateString('es-MX')}   |   Hora: ${new Date().toLocaleTimeString('es-MX')}`, 18, y + 2);
    doc.text("Inicio: Oficina CFE (21.981055, -98.998532)", 18, y + 8);
    y += 20;

    data.trips.forEach((trip, di) => {
        if (y > 250) {
            doc.addPage();
            y = 20;
        }

        // Título del día
        doc.setFillColor(0, 166, 81);
        doc.rect(15, y - 5, 180, 10, "F");
        doc.setTextColor(255);
        doc.setFont("helvetica", "bold");
        doc.setFontSize(11);
        doc.text(`RUTA DÍA ${di + 1}  —  ${trip.points.length} VISITAS`, 20, y + 2);
        y += 14;

        // Encabezado de tabla
        doc.setFillColor(230, 230, 230);
        doc.rect(15, y - 5, 180, 8, "F");
        doc.setTextColor(0);
        doc.setFont("helvetica", "bold");
        doc.setFontSize(9);
        doc.text("Orden", COL.orden, y);
        doc.text("RPU", COL.rpu, y);
        doc.text("Nombre", COL.nombre, y);
        doc.text("Dirección", COL.direccion, y);
        doc.text("Caminata", COL.caminata, y);
        y += 8;

        trip.points.forEach((p, i) => {
            const pr = p.props || {};
            const orden = String(i + 1).padStart(2, "0");
            const rpu = String(pr.Rpu || "");
            const nombre = String(pr.Nombre || "");
            const direccion = String(pr.Direccion || "");
            // Distancia real entre este punto y el anterior (solo ida en el cluster)
            const walkM = Math.round((p.walkKmFromPrev || 0) * 1000);

            doc.setFont("helvetica", "normal");
            doc.setFontSize(8);

            // ---- Dirección con ajuste de texto (como Excel) ----
            const dirLines = doc.splitTextToSize(direccion, W.direccion);
            const nomLines = doc.splitTextToSize(nombre, W.nombre);
            const linesUsed = Math.max(dirLines.length, nomLines.length, 1);
            const rowH = Math.max(7, linesUsed * 4.2 + 2);

            // Salto de página si no cabe la fila
            if (y + rowH > 280) {
                doc.addPage();
                y = 20;
                // repetir encabezado
                doc.setFillColor(230, 230, 230);
                doc.rect(15, y - 5, 180, 8, "F");
                doc.setFont("helvetica", "bold");
                doc.setFontSize(9);
                doc.setTextColor(0);
                doc.text("Orden", COL.orden, y);
                doc.text("RPU", COL.rpu, y);
                doc.text("Nombre", COL.nombre, y);
                doc.text("Dirección", COL.direccion, y);
                doc.text("Caminata", COL.caminata, y);
                y += 8;
                doc.setFont("helvetica", "normal");
                doc.setFontSize(8);
            }

            // Fondo alternado
            if (i % 2 === 0) doc.setFillColor(248, 248, 248);
            else doc.setFillColor(255, 255, 255);
            doc.rect(15, y - 4, 180, rowH, "F");

            const textY = y + 1;

            doc.setTextColor(0);
            doc.text(orden, COL.orden, textY);
            doc.text(rpu, COL.rpu, textY);

            // Nombre (puede ser 1–2 líneas)
            doc.text(nomLines, COL.nombre, textY);

            // Dirección multilínea
            doc.text(dirLines, COL.direccion, textY);

            // Caminata: solo si hay tramo a pie y sin salirse de columna
            if (walkM > 5) {
                doc.setTextColor(255, 140, 0);
                doc.setFont("helvetica", "bold");
                doc.text(`${walkM} m`, COL.caminata, textY);
                doc.setFont("helvetica", "normal");
                doc.setTextColor(0);
            }

            y += rowH;
        });

        y += 8;
        doc.setFont("helvetica", "bold");
        doc.setFontSize(10);
        doc.setTextColor(220, 80, 0);
        doc.text("→ Regresar a la Oficina CFE al finalizar la ruta", 20, y);
        y += 16;
    });

    doc.setFontSize(8);
    doc.setTextColor(120);
    doc.setFont("helvetica", "normal");
    doc.text("Optimizador de Rutas CFE Valles · Generado automáticamente", 105, 290, { align: "center" });

    doc.save(`RUTA_CFE_${new Date().toISOString().slice(0, 10)}.pdf`);
}


/* =========================================================
   13. GPS NAVIGATION (calles + indicaciones + tarjeta colapsable)
   ========================================================= */
let currentStep = 0;
let allSteps = [];
let watchId = null;
let navMap = null;
let carMarker = null;
let targetMarker = null;
let routePolyline = null;
let segmentPolyline = null;
let isNavigating = false;
let currentDay = 0;
let tripData = null;
let sheetCollapsed = false;


/* ---- Traducir maniobras OSRM a español ---- */
function osrmManeuverToEs(maneuver, streetName) {
    const type = (maneuver && maneuver.type) || '';
    const mod = (maneuver && maneuver.modifier) || '';
    const street = streetName ? ` en ${streetName}` : '';

    const mods = {
        left: 'a la izquierda',
        right: 'a la derecha',
        'slight left': 'ligeramente a la izquierda',
        'slight right': 'ligeramente a la derecha',
        'sharp left': 'cerrada a la izquierda',
        'sharp right': 'cerrada a la derecha',
        straight: 'de frente',
        uturn: 'en U'
    };
    const dir = mods[mod] || '';

    switch (type) {
        case 'depart':
            return streetName ? `Sal hacia ${streetName}` : 'Inicia el recorrido';
        case 'arrive':
            return 'Has llegado al destino';
        case 'turn':
            return `Gira ${dir}${street}`;
        case 'new name':
            return streetName ? `Continúa por ${streetName}` : 'Continúa de frente';
        case 'continue':
            return streetName ? `Sigue por ${streetName}` : 'Continúa de frente';
        case 'merge':
            return `Incorpórate ${dir}${street}`;
        case 'on ramp':
            return `Toma la rampa ${dir}${street}`;
        case 'off ramp':
            return `Sal de la rampa ${dir}${street}`;
        case 'fork':
            return `Toma el camino ${dir}${street}`;
        case 'end of road':
            return `Al final de la calle, gira ${dir}${street}`;
        case 'roundabout':
        case 'rotary':
            return `En la glorieta, toma la salida ${dir}${street}`;
        case 'notification':
            return streetName ? `Continúa por ${streetName}` : 'Continúa';
        default:
            if (streetName) return `Continúa por ${streetName}`;
            return 'Continúa por la ruta';
    }
}

/* ---- Pedir a OSRM la ruta por calles + pasos ---- */
async function fetchOsrmSteps(fromLatLon, toLatLon) {
    // from/to = [lat, lon]
    const coords = `${fromLatLon[1]},${fromLatLon[0]};${toLatLon[1]},${toLatLon[0]}`;
    const url =
        `${OSRM_URL}/route/v1/driving/${coords}` +
        `?overview=full&geometries=geojson&steps=true&annotations=false`;

    try {
        const res = await fetch(url);
        if (!res.ok) throw new Error('OSRM HTTP ' + res.status);
        const j = await res.json();
        if (j.code !== 'Ok' || !j.routes || !j.routes[0]) throw new Error('OSRM bad');

        const route = j.routes[0];
        const leg = route.legs && route.legs[0];
        const steps = [];

        if (leg && leg.steps) {
            for (const s of leg.steps) {
                const name = (s.name || '').trim();
                const text = osrmManeuverToEs(s.maneuver, name);
                const distM = Math.round(s.distance || 0);
                steps.push({
                    text,
                    distanceM: distM,
                    name,
                    location: s.maneuver && s.maneuver.location
                        ? [s.maneuver.location[1], s.maneuver.location[0]]
                        : null
                });
            }
        }

        const line = (route.geometry && route.geometry.coordinates)
            ? route.geometry.coordinates.map(c => [c[1], c[0]])
            : [fromLatLon, toLatLon];

        return {
            line,
            distanceM: Math.round(route.distance || 0),
            durationMin: Math.round((route.duration || 0) / 60),
            steps
        };
    } catch (e) {
        console.warn('OSRM steps fallback', e);
        const d = haversineKm(fromLatLon, toLatLon) * 1000;
        return {
            line: [fromLatLon, toLatLon],
            distanceM: Math.round(d),
            durationMin: Math.round((d / 1000 / 30) * 60),
            steps: [{ text: 'Dirígete al siguiente punto', distanceM: Math.round(d), name: '', location: null }]
        };
    }
}

/* ---- Construir pasos de navegación (1 por servicio) ---- */
function buildStepsFromTrip(trip) {
    const steps = [];
    const points = trip.points || [];

    for (let i = 0; i < points.length; i++) {
        const p = points[i];
        const pr = p.props || {};
        const walkM = Math.round((p.walkKmFromPrev || 0) * 1000);
        const isWalk = walkM > 5 && walkM < 350;

        steps.push({
            // texto base (se reemplaza al cargar OSRM)
            text: isWalk
                ? `Camina aprox. ${walkM} m al medidor`
                : `Ve al servicio: ${pr.Direccion || 'punto de lectura'}`,
            mode: isWalk ? 'walk' : 'drive',
            targetLat: p.lat,
            targetLon: p.lon,
            rpu: String(pr.Rpu || ''),
            nombre: String(pr.Nombre || ''),
            direccion: String(pr.Direccion || ''),
            walkM,
            // se llenan al pedir OSRM
            osrmSteps: [],
            osrmLine: null,
            osrmDistM: null
        });
    }

    steps.push({
        text: 'Ruta del día terminada. Regresa a la Oficina CFE.',
        mode: 'drive',
        targetLat: CFE_START[0],
        targetLon: CFE_START[1],
        rpu: 'CFE',
        nombre: 'Oficina CFE',
        direccion: 'Oficina CFE Ciudad Valles',
        walkM: 0,
        isReturn: true,
        osrmSteps: [],
        osrmLine: null,
        osrmDistM: null
    });

    return steps;
}

function toggleNavSheet() {
    const sheet = document.querySelector('.gmaps-sheet');
    if (!sheet) return;
    sheetCollapsed = !sheetCollapsed;
    sheet.classList.toggle('is-collapsed', sheetCollapsed);
    // al mostrar de nuevo, invalidar mapa
    if (!sheetCollapsed && navMap) {
        setTimeout(() => navMap.invalidateSize(true), 300);
    }
}

async function startGPSNavigation(data) {
    if (!data || !data.trips || !data.trips.length) {
        alert('Primero genera las rutas');
        return;
    }

    tripData = data;
    const navScreen = document.getElementById('navigationScreen');
    if (!navScreen) {
        alert('No se encuentra #navigationScreen');
        return;
    }

    navScreen.classList.add('is-open');
    navScreen.style.display = 'block';
    isNavigating = true;
    sheetCollapsed = false;
    const sheet = document.querySelector('.gmaps-sheet');
    if (sheet) sheet.classList.remove('is-collapsed');

    // Handle para colapsar
    const handle = document.querySelector('.gmaps-handle');
    if (handle) {
        handle.onclick = toggleNavSheet;
        handle.title = 'Mostrar / ocultar panel';
    }

    const daySelect = document.getElementById('navDaySelect');
    if (daySelect) {
        daySelect.innerHTML = '';
        data.trips.forEach((t, idx) => {
            const opt = document.createElement('option');
            opt.value = idx;
            opt.textContent = `Día ${idx + 1} (${t.points.length} visitas)`;
            daySelect.appendChild(opt);
        });
        daySelect.onchange = () => {
            currentDay = parseInt(daySelect.value, 10) || 0;
            startDayNavigation(data.trips[currentDay]);
        };
    }

    const btnNext = document.getElementById('btnNextStep');
    const btnPrev = document.getElementById('btnPrevStep');
    if (btnNext) {
        btnNext.onclick = async () => {
            if (currentStep < allSteps.length - 1) {
                currentStep++;
                await updateNavUI(true);
            } else {
                stopGPSNavigation();
            }
        };
    }
    if (btnPrev) {
        btnPrev.onclick = async () => {
            if (currentStep > 0) {
                currentStep--;
                await updateNavUI(true);
            }
        };
    }

    currentDay = 0;
    requestAnimationFrame(() => {
        requestAnimationFrame(() => startDayNavigation(data.trips[0]));
    });
}

function startDayNavigation(trip) {
    if (watchId) {
        navigator.geolocation.clearWatch(watchId);
        watchId = null;
    }
    if (window.speechSynthesis) speechSynthesis.cancel();

    if (navMap) {
        navMap.remove();
        navMap = null;
    }
    carMarker = null;
    targetMarker = null;
    routePolyline = null;
    segmentPolyline = null;

    allSteps = buildStepsFromTrip(trip);
    currentStep = 0;

    const mapEl = document.getElementById('mapNav');
    if (!mapEl) {
        alert('No existe #mapNav en el HTML');
        return;
    }

    navMap = L.map(mapEl, { zoomControl: false });
    L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
        maxZoom: 19,
        attribution: '&copy; OpenStreetMap'
    }).addTo(navMap);

    carMarker = L.marker(CFE_START, {
        icon: L.divIcon({
            className: '',
            html: '<div style="font-size:36px;filter:drop-shadow(0 2px 4px rgba(0,0,0,.5))">🚗</div>',
            iconSize: [40, 40],
            iconAnchor: [20, 20]
        })
    }).addTo(navMap);

    const refreshMap = () => {
        if (!navMap) return;
        navMap.invalidateSize(true);
    };
    setTimeout(refreshMap, 50);
    setTimeout(refreshMap, 250);
    setTimeout(refreshMap, 500);

    if (navigator.geolocation) {
        watchId = navigator.geolocation.watchPosition(
            onLocationUpdate,
            onLocationError,
            { enableHighAccuracy: true, maximumAge: 4000, timeout: 12000 }
        );
    }

    updateNavUI(true);
}

async function loadSegmentRoute(stepIndex) {
    if (!allSteps.length || stepIndex < 0 || stepIndex >= allSteps.length) return;

    const step = allSteps[stepIndex];
    let from;
    if (stepIndex === 0) {
        from = CFE_START;
    } else {
        const prev = allSteps[stepIndex - 1];
        from = [prev.targetLat, prev.targetLon];
    }
    const to = [step.targetLat, step.targetLon];

    // Caminata corta: línea recta (no tiene sentido pedir calles)
    if (step.mode === 'walk') {
        step.osrmLine = [from, to];
        step.osrmDistM = step.walkM || Math.round(haversineKm(from, to) * 1000);
        step.osrmSteps = [{
            text: `Camina aproximadamente ${step.osrmDistM} m hasta el medidor`,
            distanceM: step.osrmDistM
        }];
        return;
    }

    const result = await fetchOsrmSteps(from, to);
    step.osrmLine = result.line;
    step.osrmDistM = result.distanceM;
    step.osrmSteps = result.steps;

    // Texto principal = primera instrucción útil + distancia
    if (result.steps.length) {
        const first = result.steps.find(s => s.text && !s.text.includes('Has llegado')) || result.steps[0];
        const km = result.distanceM >= 1000
            ? `${(result.distanceM / 1000).toFixed(1)} km`
            : `${result.distanceM} m`;
        step.text = `${first.text} (${km})`;
    }
}

function drawSegmentLine(step) {
    if (!navMap) return;

    if (segmentPolyline) {
        navMap.removeLayer(segmentPolyline);
        segmentPolyline = null;
    }

    const line = step.osrmLine && step.osrmLine.length >= 2
        ? step.osrmLine
        : [[carMarker ? carMarker.getLatLng().lat : CFE_START[0],
        carMarker ? carMarker.getLatLng().lng : CFE_START[1]],
        [step.targetLat, step.targetLon]];

    segmentPolyline = L.polyline(line, {
        color: step.mode === 'walk' ? '#ff7f00' : '#00a651',
        weight: 5,
        opacity: 0.9
    }).addTo(navMap);

    try {
        navMap.fitBounds(segmentPolyline.getBounds(), { padding: [60, 60], maxZoom: 17 });
    } catch (e) { }
}

async function updateNavUI(speak) {
    const step = allSteps[currentStep];
    if (!step) return;

    // Cargar ruta OSRM del tramo actual (calles + indicaciones)
    if (!step.osrmLine) {
        const inst = document.getElementById('navInstruction');
        if (inst) inst.textContent = 'Calculando ruta por calles…';
        await loadSegmentRoute(currentStep);
    }

    drawSegmentLine(step);

    const inst = document.getElementById('navInstruction');
    const rpu = document.getElementById('navRpu');
    const addr = document.getElementById('navAddress');
    const modeIcon = document.getElementById('navModeIcon');
    const distEl = document.getElementById('navDistance');
    const distTop = document.getElementById('navDistanceTop');
    const stepCounter = document.getElementById('stepCounter');
    const totalSteps = document.getElementById('totalSteps');
    const navCurrent = document.getElementById('navCurrent');
    const navETA = document.getElementById('navETA');

    // Indicación principal (ya con calles si OSRM respondió)
    if (inst) {
        if (step.osrmSteps && step.osrmSteps.length > 1) {
            // Mostrar 1ª + 2ª instrucción
            const s0 = step.osrmSteps[0];
            const s1 = step.osrmSteps[1];
            let html = s0.text;
            if (s1 && !s1.text.includes('Has llegado')) {
                html += ` → ${s1.text}`;
            }
            inst.textContent = html;
        } else {
            inst.textContent = step.text;
        }
    }

    if (rpu) rpu.textContent = step.rpu || '—';
    if (addr) {
        addr.textContent = step.nombre
            ? `${step.nombre} · ${step.direccion || ''}`
            : (step.direccion || '—');
    }

    if (modeIcon) {
        modeIcon.textContent = step.mode === 'walk' ? '🚶' : '⬆';
        modeIcon.classList.toggle('is-walk', step.mode === 'walk');
    }

    if (stepCounter) stepCounter.textContent = String(currentStep + 1);
    if (totalSteps) totalSteps.textContent = String(allSteps.length);
    if (navCurrent) navCurrent.textContent = `Día ${currentDay + 1}`;

    const distM = step.osrmDistM != null ? step.osrmDistM : step.walkM;
    const distTxt = distM >= 1000 ? `${(distM / 1000).toFixed(1)} km` : `${distM || '—'} m`;
    if (distEl && !distEl.dataset.live) distEl.textContent = distTxt;
    if (distTop && !distTop.dataset.live) distTop.textContent = distTxt;
    if (navETA) navETA.textContent = step.mode === 'walk' ? 'A pie' : 'En ruta';

    if (navMap && step.targetLat != null) {
        if (targetMarker) navMap.removeLayer(targetMarker);
        targetMarker = L.circleMarker([step.targetLat, step.targetLon], {
            radius: 11,
            color: '#fff',
            weight: 3,
            fillColor: step.mode === 'walk' ? '#ff7f00' : '#00a651',
            fillOpacity: 1
        }).addTo(navMap);
    }

    if (speak && window.speechSynthesis) {
        speechSynthesis.cancel();
        const say = (step.osrmSteps && step.osrmSteps[0]) ? step.osrmSteps[0].text : step.text;
        const u = new SpeechSynthesisUtterance(say);
        u.lang = 'es-MX';
        u.rate = 0.95;
        speechSynthesis.speak(u);
    }
}

function onLocationUpdate(position) {
    if (!isNavigating) return;
    const { latitude, longitude } = position.coords;

    if (carMarker) carMarker.setLatLng([latitude, longitude]);

    const step = allSteps[currentStep];
    if (!step || step.targetLat == null) return;

    const distM = haversineKm([latitude, longitude], [step.targetLat, step.targetLon]) * 1000;
    const distEl = document.getElementById('navDistance');
    const distTop = document.getElementById('navDistanceTop');
    const txt = distM >= 1000 ? `${(distM / 1000).toFixed(1)} km` : `${Math.round(distM)} m`;
    if (distEl) { distEl.textContent = txt; distEl.dataset.live = '1'; }
    if (distTop) { distTop.textContent = txt; distTop.dataset.live = '1'; }

    if (navMap) {
        navMap.setView([latitude, longitude], Math.max(navMap.getZoom(), 16), { animate: true });
    }

    if (distM < 35 && currentStep < allSteps.length - 1) {
        currentStep++;
        updateNavUI(true);
    }
}

function onLocationError(err) {
    console.warn('GPS:', err);
}

window.stopGPSNavigation = function () {
    isNavigating = false;
    if (watchId) {
        navigator.geolocation.clearWatch(watchId);
        watchId = null;
    }
    if (window.speechSynthesis) speechSynthesis.cancel();
    if (navMap) {
        navMap.remove();
        navMap = null;
    }
    carMarker = null;
    targetMarker = null;
    routePolyline = null;
    segmentPolyline = null;

    const navScreen = document.getElementById('navigationScreen');
    if (navScreen) {
        navScreen.classList.remove('is-open');
        navScreen.style.display = 'none';
    }
};


/* =========================================================
   14. EVENT LISTENERS
   ========================================================= */
if (btnToggleAll) {
    btnToggleAll.addEventListener('click', () => {
        if (!filtersEl) return;
        const cbs = Array.from(filtersEl.querySelectorAll('input[type="checkbox"]'));
        if (!cbs.length) return;
        const allChecked = cbs.every(cb => cb.checked);
        cbs.forEach(cb => cb.checked = !allChecked);
        applyFilter();
    });
}

if (btnMedGo) {
    btnMedGo.addEventListener('click', () => {
        const needle = (qMedEl && qMedEl.value || '').trim().toLowerCase();
        if (!needle) { applyFilter(); return; }
        const matches = allMarkers.filter(m => (m.__medcode || '') === needle);
        if (matches.length === 1) {
            const m = matches[0];
            map.setView(m.getLatLng(), Math.max(map.getZoom(), 16));
            m.openPopup();
        } else if (matches.length > 1) {
            try { map.fitBounds(L.featureGroup(matches).getBounds(), { padding: [20, 20] }); } catch (e) { }
        } else applyFilter();
    });
}

if (fileInput) {
    fileInput.addEventListener('change', () => {
        const f = fileInput.files && fileInput.files[0];
        if (f) handleFile(f);
    });
}

if (btnClear) {
    btnClear.addEventListener('click', () => {
        if (qEl) qEl.value = '';
        applyFilter();
    });
}

if (qEl) qEl.addEventListener('input', () => applyFilter());
if (qMedEl) qMedEl.addEventListener('input', () => applyFilter());

if (btnClearMap) {
    btnClearMap.addEventListener('click', () => {
        clearTrips();
        markers.clearLayers();
        allMarkers = [];
        anomalies = new Set();
        if (filtersEl) filtersEl.innerHTML = '';
        if (qEl) qEl.value = '';
        if (qMedEl) qMedEl.value = '';
        if (countEl) countEl.textContent = '';
        if (dropsEl) dropsEl.textContent = '';
        setTimeout(() => map.invalidateSize(), 10);
    });
}

if (btnResetView) {
    btnResetView.addEventListener('click', () => {
        try { map.fitBounds(markers.getBounds(), { padding: [20, 20] }); }
        catch (e) { map.setView(CFE_START, 11); }
        setTimeout(() => map.invalidateSize(), 10);
    });
}

if (btnClearCache) {
    btnClearCache.addEventListener('click', () => {
        const keys = [];
        for (let i = 0; i < localStorage.length; i++) {
            const k = localStorage.key(i);
            if (k && k.startsWith('osrm_edge_')) keys.push(k);
        }
        keys.forEach(k => localStorage.removeItem(k));
        osrmCacheMem.clear();
        alert('Cache OSRM limpiada (' + keys.length + ' entradas).');
    });
}

if (btnExportPDF) {
    btnExportPDF.addEventListener('click', () => {
        const data = window.lastRouteData;
        if (data) exportRoutePDF(data);
        else alert('Primero genera las rutas');
    });
}

if (btnBuildTrips) {
    btnBuildTrips.addEventListener('click', async () => {
        const nodes = getVisibleNodes();
        if (!nodes.length) {
            alert('No hay puntos visibles');
            return;
        }

        if (osrmStatus) osrmStatus.textContent = 'conectando al backend...';
        btnBuildTrips.disabled = true;
        clearLiveLayer();
        progressReset();

        try {
            const fileName = (fileInput && fileInput.files && fileInput.files[0])
                ? fileInput.files[0].name
                : (window.lastFileName || '');
            const tarea = window.currentTarea || detectTareaFromFileName(fileName) || null;

            const dwellRaw = dwellEl && dwellEl.value !== undefined ? String(dwellEl.value).trim() : '';
            const dwellVal = dwellRaw === '' ? null : parseFloat(dwellRaw);

            const response = await fetch(`${API_BASE}/optimize`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    start_lat: CFE_START[0],
                    start_lon: CFE_START[1],
                    nodes: nodes.map(n => ({
                        id: n.id,
                        lat: n.lat,
                        lon: n.lon,
                        rpu: n.rpu || null
                    })),
                    dwell_min: dwellVal,
                    budget_min: 390,
                    tarea: tarea,
                    hour: 9
                })
            });

            if (!response.ok) {
                const err = await response.json().catch(() => ({}));
                throw new Error(err.detail || 'Error en el backend');
            }

            const result = await response.json();
            if (result.status !== 'ok' || !result.trips) {
                throw new Error('Respuesta inválida del backend');
            }

            window.anomalyAlerts = result.anomaly_alerts || {};
            if (result.anomaly_alerts_count) {
                console.log('⚠️ RPU reincidentes:', result.anomaly_alerts_count, window.anomalyAlerts);
            }

            console.log('ML:', {
                order_source: result.order_source,
                budget_source: result.budget_source,
                suggested_dwell_min: result.suggested_dwell_min,
                total_trips: result.total_trips
            });

            // Rellenar dwell sugerido si estaba vacío
            const suggestedDwell = result.suggested_dwell_min != null
                ? Number(result.suggested_dwell_min)
                : null;
            if (dwellEl && dwellRaw === '' && suggestedDwell != null) {
                dwellEl.placeholder = `sugerido ${suggestedDwell}`;
            }

            if (osrmStatus) {
                osrmStatus.textContent =
                    `✅ ${result.total_trips} días | orden: ${result.order_source || '?'} | budget: ${result.budget_source || '?'}`;
            }

            const allTrips = [];
            let totalPoints = 0;

            for (let di = 0; di < result.trips.length; di++) {
                const tripData = result.trips[di];
                const orderedNodes = tripData.order.map(idx => {
                    const n = nodes[idx];
                    return n ? { ...n, props: n.props || {} } : null;
                }).filter(Boolean);

                const data = await buildTripsFromOrder(
                    orderedNodes,
                    di,
                    (done, total, dayIdx) => {
                        if (osrmStatus) {
                            osrmStatus.textContent =
                                `Dibujando día ${dayIdx + 1}: ${done}/${total} puntos...`;
                        }
                        if (progressText) {
                            progressText.textContent = `Día ${dayIdx + 1} — ${done} / ${total}`;
                        }
                    },
                    {
                        parking: tripData.parking || null,
                        dwellMin: suggestedDwell,
                        backendTimeMin: tripData.total_time_min != null
                            ? Number(tripData.total_time_min)
                            : null,
                        maxWalkKm: MAX_WALK_KM_DEFAULT,
                        orderSource: result.order_source || 'ML'
                    }
                );
                allTrips.push(data.trips[0]);
                totalPoints += tripData.num_points || orderedNodes.length;
            }

            clearLiveLayer();
            const combinedData = { trips: allTrips, unassigned: [] };
            renderTrips(combinedData);
            exportTrips(combinedData);
            window.lastRouteData = combinedData;

            if (osrmStatus) {
                const nAl = Object.keys(window.anomalyAlerts || {}).length;
                osrmStatus.textContent = `✅ ${result.total_trips} días, ${totalPoints} puntos`
                    + (nAl ? ` | ⚠️ ${nAl} RPU reincidentes` : '');
            }
        } catch (e) {
            alert('Error en la optimización: ' + e.message);
            if (osrmStatus) osrmStatus.textContent = '❌ error';
            clearLiveLayer();
        } finally {
            btnBuildTrips.disabled = false;
        }
    });
}

if (btnStartGPSNavigation) {
    btnStartGPSNavigation.addEventListener('click', async () => {
        const data = window.lastRouteData;
        if (!data) {
            alert('Primero genera las rutas');
            return;
        }
        startGPSNavigation(data);
    });
}

document.getElementById('btnPauseNavigation')?.addEventListener('click', function () {
    isPaused = true;
    this.style.display = 'none';
    const btnResume = document.getElementById('btnResumeNavigation');
    if (btnResume) btnResume.style.display = 'block';
    if (watchId) {
        navigator.geolocation.clearWatch(watchId);
        watchId = null;
    }
    if (window.speechSynthesis) speechSynthesis.cancel();
    const navInst = document.getElementById('navInstruction');
    if (navInst) navInst.innerHTML = '⏸️ Navegación pausada.';
});

document.getElementById('btnResumeNavigation')?.addEventListener('click', function () {
    isPaused = false;
    this.style.display = 'none';
    const btnPause = document.getElementById('btnPauseNavigation');
    if (btnPause) btnPause.style.display = 'block';
    if (navigator.geolocation) {
        watchId = navigator.geolocation.watchPosition(onLocationUpdate, () => {}, {
            enableHighAccuracy: true, maximumAge: 3000, timeout: 10000
        });
    }
    updateNavUI(true);
});

if (concurrencyEl) {
    concurrencyEl.addEventListener('change', () => setConcurrency(concurrencyEl.value));
}


/* =========================================================
   17. PANEL COLAPSE MOVIL
   ========================================================= */

// Panel colapsable en móvil
(function () {
    const panel = document.getElementById('panel');
    const btn = document.getElementById('btnTogglePanel');
    if (!panel || !btn) return;

    // En móvil arranca colapsado para ver más mapa
    const mq = window.matchMedia('(max-width: 768px)');
    function applyMobileDefault() {
        if (mq.matches) panel.classList.add('is-collapsed');
        else panel.classList.remove('is-collapsed');
        setTimeout(() => map.invalidateSize(), 200);
    }
    applyMobileDefault();
    mq.addEventListener?.('change', applyMobileDefault);

    btn.addEventListener('click', () => {
        panel.classList.toggle('is-collapsed');
        btn.textContent = panel.classList.contains('is-collapsed') ? '☰ Panel' : '✕ Cerrar';
        setTimeout(() => map.invalidateSize(), 280);
    });
})();

console.log('✅ Script CFE Valles (ML) cargado');
