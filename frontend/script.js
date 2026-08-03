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

/* =========================================================
   3. DOM ELEMENTS
   ========================================================= */
const fileInput          = document.getElementById('fileInput');
const legendEl           = document.getElementById('legend');
const filtersEl          = document.getElementById('filters');
const qEl                = document.getElementById('q');
const qMedEl             = document.getElementById('qMedidor');
const btnMedGo           = document.getElementById('btnMedidorGo');
const btnClear           = document.getElementById('btnClear');
const btnClearMap        = document.getElementById('btnClearMap');
const btnResetView       = document.getElementById('btnResetView');
const btnToggleAll       = document.getElementById('btnToggleAll');
const countEl            = document.getElementById('count');
const dropsEl            = document.getElementById('drops');

const dwellEl            = document.getElementById('dwell');
const walkDefaultEl      = document.getElementById('walkDefault');
const walkSpeedEl        = document.getElementById('walkSpeed');
const cb2opt             = document.getElementById('cb2opt');
const btnBuildTrips      = document.getElementById('btnBuildTrips');
const btnTripsCSV        = document.getElementById('btnExportTripsCSV');
const btnTripsGJ         = document.getElementById('btnExportTripsGJ');
const btnExportPDF       = document.getElementById('btnExportPDF');
const btnStartGPSNavigation = document.getElementById('btnStartGPSNavigation');
const summaryTrips       = document.getElementById('summaryTrips');
const daysPanel          = document.getElementById('daysPanel');

const progressFill       = document.getElementById('progressFill');
const progressText       = document.getElementById('progressText');
const statsEl            = document.getElementById('stats');
const etaCanvas          = document.getElementById('etaCanvas');
const ctx                = etaCanvas ? etaCanvas.getContext('2d') : null;

const concurrencyEl      = document.getElementById('concurrency');
const usePhasesEl        = document.getElementById('usePhases');
const useKEl             = document.getElementById('useK');
const kValueEl           = document.getElementById('kValue');
const useTableEl         = document.getElementById('useTable');
const btnClearCache      = document.getElementById('btnClearCache');
const optIterMaxEl       = document.getElementById('optIterMax');
const optTimeMsEl        = document.getElementById('optTimeMs');
const osrmStatus         = document.getElementById('osrmStatus');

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
let anomalies  = new Set();

const tripLayers = new Map();
let liveLayer = null;   // capa temporal mientras se dibuja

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

function travelMinH(a, b, Vkmh) {
    const d = haversineKm(a, b);
    return { km: d, min: (d / Vkmh) * 60 };
}

function walkMin2(walkKm2) {
    const Vw = Math.max(0.1, parseFloat(walkSpeedEl.value) || 3.5);
    return (walkKm2 / Vw) * 60;
}

function nowMs() {
    return (typeof performance !== 'undefined' && performance.now) ? performance.now() : Date.now();
}

function fmt(ms) {
    if (!isFinite(ms) || ms <= 0) return '…';
    const s = Math.ceil(ms / 1000);
    const m = Math.floor(s / 60), ss = s % 60;
    return `${m}:${(ss < 10 ? '0' : '') + ss}`;
}

function getColor(anomRaw) {
    const a = (anomRaw || '').toString().trim().toUpperCase();
    if (!a) return '#1f78b4';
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

/* =========================================================
   6. PROGRESS & CONCURRENCY
   ========================================================= */
function progressReset() {
    prog.total = 0; prog.done = 0; prog.t0 = Date.now(); prog.etaHist = [];
    if (progressFill) progressFill.style.width = '0%';
    if (progressText) progressText.textContent = '0 / 0 — ETA …';
    drawETA();
}

function progressAdd(n)  { prog.total += n; progressRender(); }
function progressDone(n) { prog.done  += n; if (prog.done > prog.total) prog.total = prog.done; progressRender(); }

function progressRender() {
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
    ctx.shadowColor = '#34d399';
    ctx.shadowBlur = 8;
    ctx.beginPath();

    for (let i = 0; i < n; i++) {
        const x = pad + (w - 2 * pad) * (i / (n - 1 || 1));
        const v = prog.etaHist[i];
        const y = h - pad - ((v - min) / (max - min || 1)) * (h - 2 * pad);
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
    }
    ctx.stroke();

    ctx.shadowBlur = 0;
    ctx.fillStyle = '#166534';
    ctx.font = 'bold 12px system-ui';
    const last = prog.etaHist[n - 1];
    ctx.fillText('ETA ahora: ' + fmt(last), 12, h - 6);
}

function setConcurrency(n) {
    MAX_CONCURRENCY = Math.max(1, Math.min(16, parseInt(n) || 8));
}

function schedule(task) {
    return new Promise((resolve, reject) => {
        const job = async () => {
            try {
                running++;
                const r = await task();
                resolve(r);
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
        const j = queue.shift();
        j();
    }
}

function renderStats() {
    if (!statsEl) return;
    statsEl.innerHTML =
        `<div>Aristas (route):</div><div><b>${stats.edgeCalls}</b></div>` +
        `<div>Polilíneas:</div><div><b>${stats.polylineCalls}</b></div>` +
        `<div>Matriz (table):</div><div><b>${stats.tableCalls}</b></div>` +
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
        const obj = { km: hv, min: (hv / 90) * 60 };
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
    progressAdd(1);
    const q = coords.map(c => `${c[1]},${c[0]}`).join(';');
    const url = `${OSRM_URL}/route/v1/driving/${q}?overview=full&geometries=geojson`;
    try {
        const out = await schedule(async () => {
            const res = await fetch(url);
            if (!res.ok) throw new Error('OSRM HTTP ' + res.status);
            const j = await res.json();
            if (j.code !== 'Ok' || !j.routes || !j.routes[0]) throw new Error('OSRM bad response');
            const geom = j.routes[0].geometry;
            stats.polylineCalls++;
            renderStats();
            return geom.coordinates.map(c => [c[1], c[0]]);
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

async function osrmTable(coords) {
    progressAdd(1);
    const q = coords.map(c => `${c[1]},${c[0]}`).join(';');
    const url = `${OSRM_URL}/table/v1/driving/${q}?annotations=distance,duration`;
    try {
        const out = await schedule(async () => {
            const res = await fetch(url);
            if (!res.ok) throw new Error('OSRM HTTP ' + res.status);
            const j = await res.json();
            if (j.code !== 'Ok' || !j.durations) throw new Error('OSRM table bad response');
            stats.tableCalls++;
            renderStats();
            return { durations: j.durations, distances: j.distances || null };
        });
        return out;
    } catch (e) {
        stats.fallbacks++;
        renderStats();
        return null;
    } finally {
        progressDone(1);
    }
}

/* =========================================================
   8. COLUMN MAPPING & FILE PARSING
   ========================================================= */
const COLMAP = new Map([
    ['RPU',          ['RPU', 'CUENTA_RPU', 'RPUCUENTA', 'NO_RPU', 'RPU_']],
    ['CUENTA',       ['CUENTA', 'CODCUENTA', 'NUMEROCUENTA']],
    ['NOMBRE',       ['NOMBRE', 'NOM', 'CLIENTE', 'RAZONSOCIAL']],
    ['DIRECCION',    ['DIRECCION', 'DOMICILIO', 'DIRECCIONCOMPLETA', 'DOM']],
    ['MEDIDOR',      ['MEDIDOR', 'NO_MEDIDOR', 'NOMEDIDOR', 'NUMEROMEDIDOR']],
    ['CODIGOMEDIDOR',['CODIGOMEDIDOR', 'CODMED', 'COD_MEDIDOR', 'CODIGO_MEDIDOR']],
    ['LOTEMEDIDOR',  ['LOTEMEDIDOR', 'LOTE_MEDIDOR', 'LOTE']],
    ['ANOMALIA',     ['ANOMALIA', 'ANOMALIAS', 'ANOM']],
    ['OBSERVACION',  ['OBSERVACION', 'OBSERVACIONES', 'OBS']],
    ['LATITUD',      ['LATITUD', 'LAT', 'Y']],
    ['LONGITUD',     ['LONGITUD', 'LON', 'LNG', 'X']],
    ['WALK_M',       ['WALK_M', 'WALKM', 'DISTANCIA_PIE_M', 'CAMINATA_M', 'PIE_M']],
    ['WALK_KM',      ['WALK_KM', 'WALKKM', 'DISTANCIA_PIE_KM', 'CAMINATA_KM', 'PIE_KM']]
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
        if (!Object.values(out).includes(headers[i])) {
            const kn = normalize(headers[i]);
            if (COLMAP.has(kn)) out[kn] = headers[i];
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
    clearTrips();
    if (markers) markers.clearLayers();
    allMarkers = [];
    anomalies = new Set();
    filtersEl.innerHTML = '';
    qEl.value = '';
    qMedEl.value = '';
    countEl.textContent = '';
    dropsEl.textContent = '';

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

        let walkKm2 = 0;
        if (hmap['WALK_KM']) {
            const v = parseFloat(r[hmap['WALK_KM']]);
            if (isFinite(v) && v > 0) walkKm2 = 2 * v;
        }

        const color = getColor(props.Anomalia);
        const m = L.marker([lat, lon], { icon: makeDot(color) });

        m.__anom = (props.Anomalia || '').toString().trim().toUpperCase();
        m.__text = `${props.Rpu} ${props.Nombre} ${props.Direccion}`.toLowerCase();
        m.__props = props;
        m.__walkKm2 = walkKm2;
        m.__id = idx;

        allMarkers.push(m);
        layer.addLayer(m);
    });

    markers.addLayer(layer);

    setTimeout(() => {
        if (allMarkers.length > 0) {
            try {
                map.fitBounds(markers.getBounds(), { padding: [50, 50] });
            } catch (e) {
                map.setView([21.98, -98.99], 14);
            }
        } else {
            map.setView([21.98, -98.99], 14);
        }
        map.invalidateSize();
    }, 150);

    renderFilters();
    updateCount();
    if (dropped) dropsEl.textContent = `Filas sin coordenadas: ${dropped}`;
}

function renderFilters() {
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
    const q = (qEl.value || '').trim().toLowerCase();
    const qMed = (qMedEl.value || '').trim().toLowerCase();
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
    const total = allMarkers.length;
    const visible = markers.getLayers().length;
    countEl.textContent = `Mostrando ${visible.toLocaleString()} de ${total.toLocaleString()} puntos`;
}

/* =========================================================
   10. WALKING DETECTION
   ========================================================= */
function autoDetectWalkingForNodes(nodes, maxWalkMeters = 80) {
    const result = nodes.map(n => ({ ...n, walkKm2: n.walkKm2 || 0 }));
    for (let i = 0; i < result.length - 1; i++) {
        const a = result[i];
        const b = result[i + 1];
        const dist = haversineKm([a.lat, a.lon], [b.lat, b.lon]) * 1000;
        if (dist < maxWalkMeters) {
            const walkKm = dist / 1000;
            a.walkKm2 = Math.max(a.walkKm2 || 0, walkKm * 2);
            b.walkKm2 = Math.max(b.walkKm2 || 0, walkKm * 2);
        }
    }
    return result;
}

function autoDetectWalking(nodes, maxWalkMeters = 80) {
    const result = nodes.map(n => ({ ...n, walkKm2: 0 }));
    for (let i = 0; i < result.length - 1; i++) {
        const a = result[i];
        const b = result[i + 1];
        const dist = haversineKm([a.lat, a.lon], [b.lat, b.lon]) * 1000;
        if (dist < maxWalkMeters) {
            const walkKm = dist / 1000;
            a.walkKm2 = Math.max(a.walkKm2 || 0, walkKm * 2);
            b.walkKm2 = Math.max(b.walkKm2 || 0, walkKm * 2);
        }
    }
    return result;
}

function getVisibleNodes() {
    const arr = markers.getLayers().filter(l => typeof l.getLatLng === 'function');
    const defM = Math.max(0, parseFloat(walkDefaultEl.value) || 0);

    let nodes = arr.map((m, i) => ({
        id: m.__id ?? i,
        lat: m.getLatLng().lat,
        lon: m.getLatLng().lng,
        props: m.__props || {},
        walkKm2: (m.__walkKm2 && m.__walkKm2 > 0) ? m.__walkKm2 : (defM > 0 ? 2 * (defM / 1000) : 0)
    }));

    const MAX_WALK_METERS = 80;
    nodes = autoDetectWalkingForNodes(nodes, MAX_WALK_METERS);
    return nodes;
}

/* =========================================================
   11. GREEDY + 2-OPT (legacy / phased)
   ========================================================= */
function greedyHaversine(nodes) {
    const start = [21.981055, -98.998532];
    const V = 90;
    const DW = parseFloat(dwellEl.value) || 0;
    const BUD = 390;
    const DIRECTION_PENALTY = 2.0;

    let processedNodes = autoDetectWalking(nodes, 80);
    const sortedNodes = [...processedNodes].sort((a, b) => {
        const angleA = Math.atan2(a.lat - start[0], a.lon - start[1]);
        const angleB = Math.atan2(b.lat - start[0], b.lon - start[1]);
        if (Math.abs(angleA - angleB) < 0.1) {
            return haversineKm(start, [a.lat, a.lon]) - haversineKm(start, [b.lat, b.lon]);
        }
        return angleA - angleB;
    });

    const remaining = new Set(sortedNodes.map((_, i) => i));
    const trips = [];
    const unassigned = [];

    while (remaining.size) {
        let seq = [];
        let timeMin = 0;
        let cur = start;
        let prevAngle = null;

        while (remaining.size) {
            let bestIdx = null;
            let bestAdd = Infinity;

            remaining.forEach(i => {
                const p = sortedNodes[i];
                const tr = travelMinH(cur, [p.lat, p.lon], V);
                const w = walkMin2(p.walkKm2);
                const back = travelMinH([p.lat, p.lon], start, V).min;
                let add = tr.min + w + DW + back;

                if (prevAngle !== null) {
                    const currentAngle = Math.atan2(p.lat - cur[0], p.lon - cur[1]);
                    const angleDiff = Math.abs(currentAngle - prevAngle);
                    const diff = Math.min(angleDiff, 2 * Math.PI - angleDiff);
                    if (diff > Math.PI / 2) add += DIRECTION_PENALTY;
                }

                if (timeMin + add <= BUD && add < bestAdd) {
                    bestAdd = add;
                    bestIdx = i;
                }
            });

            if (bestIdx === null) break;

            const p = sortedNodes[bestIdx];
            const tr = travelMinH(cur, [p.lat, p.lon], V);
            const w = walkMin2(p.walkKm2);

            prevAngle = Math.atan2(p.lat - cur[0], p.lon - cur[1]);
            timeMin += tr.min + w + DW;
            seq.push(p);
            cur = [p.lat, p.lon];
            remaining.delete(bestIdx);
        }

        if (seq.length) {
            const back = travelMinH(cur, start, V);
            timeMin += back.min;
            trips.push({ seq });
        } else if (remaining.size) {
            const first = remaining.values().next().value;
            unassigned.push(sortedNodes[first]);
            remaining.delete(first);
        }
    }

    return { trips, unassigned };
}

function buildNeighborMap(seq, K) {
    const m = new Map();
    for (let i = 0; i < seq.length; i++) {
        const a = seq[i];
        const dists = [];
        for (let j = 0; j < seq.length; j++) {
            if (i === j) continue;
            const b = seq[j];
            const d = haversineKm([a.lat, a.lon], [b.lat, b.lon]);
            dists.push([j, d]);
        }
        dists.sort((x, y) => x[1] - y[1]);
        const set = new Set(dists.slice(0, Math.min(K, dists.length)).map(x => seq[x[0]].id));
        m.set(a.id, set);
    }
    return m;
}

async function twoOptTable(seq, idxMap, mat, iterMax, timeMs, stopInfo) {
    const n = seq.length;
    if (n < 3) { stopInfo.reason = 'short'; return seq.slice(); }
    let route = seq.slice();
    let improved = true, iter = 0;
    const t0 = nowMs();
    const dur = (A, B) => mat[idxMap(A)][idxMap(B)];

    while (improved && iter < iterMax && (nowMs() - t0) < timeMs) {
        improved = false;
        iter++;
        for (let i = 0; i < n - 1 && (nowMs() - t0) < timeMs; i++) {
            for (let k = i + 1; k < n && (nowMs() - t0) < timeMs; k++) {
                const A = (i === 0) ? 'START' : route[i - 1].id;
                const B = route[i].id;
                const C = route[k].id;
                const D = (k === n - 1) ? 'START' : route[k + 1].id;
                const before = (A === 'START' ? dur('START', B) : dur(A, B)) + (D === 'START' ? dur(C, 'START') : dur(C, D));
                const after  = (A === 'START' ? dur('START', C) : dur(A, C)) + (D === 'START' ? dur(B, 'START') : dur(B, D));
                if (after + 1e-6 < before) {
                    const seg = route.slice(i, k + 1).reverse();
                    route.splice(i, k - i + 1, ...seg);
                    improved = true;
                    break;
                }
            }
            if (improved) break;
        }
    }
    stopInfo.iter = iter;
    stopInfo.ms = Math.round(nowMs() - t0);
    stopInfo.reason = (!improved && iter < iterMax && stopInfo.ms < timeMs) ? 'no_improve'
        : (iter >= iterMax ? 'iter' : (stopInfo.ms >= timeMs ? 'time' : 'done'));
    return route;
}

async function twoOptOSRM(seq, start, useK, neigh, iterMax, timeMs, stopInfo) {
    const n = seq.length;
    if (n < 3) { stopInfo.reason = 'short'; return seq.slice(); }
    let route = seq.slice();
    let improved = true, iter = 0;
    const t0 = nowMs();
    const DIRECTION_PENALTY = 2.0;

    while (improved && iter < iterMax && (nowMs() - t0) < timeMs) {
        improved = false;
        iter++;
        for (let i = 0; i < n - 1 && (nowMs() - t0) < timeMs; i++) {
            for (let k = i + 1; k < n && (nowMs() - t0) < timeMs; k++) {
                const A = (i === 0) ? null : route[i - 1];
                const B = route[i];
                const C = route[k];
                const D = (k === n - 1) ? null : route[k + 1];

                if (useK) {
                    const NB = neigh.get(B.id);
                    const NA = A ? neigh.get(A.id) : null;
                    const ND = D ? neigh.get(D.id) : null;
                    const cond = (NB && NB.has(C.id)) || (NA && NA.has(C.id)) || (ND && ND.has(B.id));
                    if (!cond) continue;
                }

                const before = (A ? (await osrmEdge([A.lat, A.lon], [B.lat, B.lon])).min : 0)
                    + (D ? (await osrmEdge([C.lat, C.lon], [D.lat, D.lon])).min : 0);
                const after = (A ? (await osrmEdge([A.lat, A.lon], [C.lat, C.lon])).min : (await osrmEdge(start, [C.lat, C.lon])).min)
                    + (D ? (await osrmEdge([B.lat, B.lon], [D.lat, D.lon])).min : (await osrmEdge([B.lat, B.lon], start)).min);

                let penaltyBefore = 0, penaltyAfter = 0;
                // (penalty logic left as-is)

                const beforeTotal = before + penaltyBefore;
                const afterTotal  = after  + penaltyAfter;

                if (afterTotal + 1e-6 < beforeTotal) {
                    const seg = route.slice(i, k + 1).reverse();
                    route.splice(i, k - i + 1, ...seg);
                    improved = true;
                    break;
                }
            }
            if (improved) break;
        }
    }
    stopInfo.iter = iter;
    stopInfo.ms = Math.round(nowMs() - t0);
    stopInfo.reason = (!improved && iter < iterMax && stopInfo.ms < timeMs) ? 'no_improve'
        : (iter >= iterMax ? 'iter' : (stopInfo.ms >= timeMs ? 'time' : 'done'));
    return route;
}

async function buildTripsPhased(nodes) {
    const start = [21.981055, -98.998532];
    const DW = Math.max(0, parseFloat(dwellEl.value) || 0);
    const pre = greedyHaversine(nodes);
    const trips = [];
    const unassigned = pre.unassigned;
    osrmStatus.textContent = 'calculando (fase OSRM)…';

    for (const t of pre.trips) {
        let seq = t.seq;
        const useK = !!useKEl.checked;
        const K = Math.max(3, Math.min(50, parseInt(kValueEl.value) || 10));
        const neigh = useK ? buildNeighborMap(seq, K) : null;
        const useTable = !!useTableEl.checked && seq.length > 0;
        const iterMax = Math.max(50, Math.min(2000, parseInt(optIterMaxEl.value) || 300));
        const timeMs  = Math.max(100, Math.min(60000, parseInt(optTimeMsEl.value) || 2500));
        let idxMap = null;
        let matDur = null;
        let matDist = null;
        const stopInfo = { reason: '', iter: 0, ms: 0 };

        if (useTable) {
            const coords = [start, ...seq.map(p => [p.lat, p.lon])];
            const table = await osrmTable(coords);
            if (table && table.durations) {
                matDur = table.durations;
                matDist = table.distances || null;
                idxMap = (id) => (id === 'START' ? 0 : seq.findIndex(x => x.id === id) + 1);
                if (cb2opt.checked && seq.length >= 3) {
                    seq = await twoOptTable(seq, idxMap, matDur, iterMax, timeMs, stopInfo);
                }
            } else if (cb2opt.checked && seq.length >= 3) {
                seq = await twoOptOSRM(seq, start, useK, neigh, iterMax, timeMs, stopInfo);
            }
        } else if (cb2opt.checked && seq.length >= 3) {
            seq = await twoOptOSRM(seq, start, useK, neigh, iterMax, timeMs, stopInfo);
        }

        let trip = {
            points: [], timeMin: 0, distKm: 0, line: [],
            walkKm2Total: 0, walkMin2Total: 0, optStop: stopInfo
        };

        let prev = start;
        const pathCoords = [start];

        for (let idx = 0; idx < seq.length; idx++) {
            const p = seq[idx];
            let e;
            if (matDur) {
                const ia = (prev === start) ? 0 : idxMap(seq[idx - 1].id);
                const ib = idxMap(p.id);
                e = {
                    min: matDur[ia][ib] || 0,
                    km: matDist ? (matDist[ia][ib] || 0) / 1000 : haversineKm(prev, [p.lat, p.lon])
                };
            } else {
                e = await osrmEdge(prev, [p.lat, p.lon]);
            }

            const w2 = p.walkKm2 || 0;
            const wMin = walkMin2(w2);

            trip.timeMin += e.min + wMin + DW;
            trip.distKm  += e.km;
            trip.walkKm2Total += w2;
            trip.walkMin2Total += wMin;
            trip.points.push({ ...p, seq: idx + 1, timeFromPrev: e.min });

            pathCoords.push([p.lat, p.lon]);
            prev = [p.lat, p.lon];
        }

        if (seq.length) {
            let backE;
            if (matDur) {
                const lastIdx = idxMap(seq[seq.length - 1].id);
                backE = {
                    min: matDur[lastIdx][0] || 0,
                    km: matDist ? (matDist[lastIdx][0] || 0) / 1000 : haversineKm(prev, start)
                };
            } else {
                backE = await osrmEdge(prev, start);
            }
            trip.timeMin += backE.min;
            trip.distKm  += backE.km;
            pathCoords.push(start);
        }

        const poly = await osrmPolyline(pathCoords);
        trip.line = poly;
        trips.push(trip);
    }

    return { trips, unassigned };
}

/* =========================================================
   12. TRIPS FROM BACKEND ORDER
   ========================================================= */
function clusterSequenceByProximity(orderedNodes, maxWalkKm = 0.28) {
    if (!orderedNodes || !orderedNodes.length) return [];
    const clusters = [];
    let current = [orderedNodes[0]];
    for (let i = 1; i < orderedNodes.length; i++) {
        const prev = current[current.length - 1];
        const next = orderedNodes[i];
        const d = haversineKm([prev.lat, prev.lon], [next.lat, next.lon]);
        if (d <= maxWalkKm) {
            current.push(next);
        } else {
            clusters.push(current);
            current = [next];
        }
    }
    if (current.length) clusters.push(current);
    return clusters;
}

// Capa temporal para el dibujo en vivo

function clearLiveLayer() {
    if (liveLayer) {
        map.removeLayer(liveLayer);
        liveLayer = null;
    }
}

function drawLivePartial(trip, color) {
    clearLiveLayer();
    liveLayer = L.layerGroup().addTo(map);

    // Línea de vehículo (si hay)
    if (trip.line && trip.line.length > 1) {
        L.polyline(trip.line, { color, weight: 3, opacity: 0.85 }).addTo(liveLayer);
    }

    // Caminatas naranja
    (trip.walkSegments || []).forEach(seg => {
        L.polyline([seg.from, seg.to], {
            color: '#ff7f00', weight: 2.5, opacity: 0.9, dashArray: '6 6'
        }).addTo(liveLayer);
    });

    // Marcadores numerados
    trip.points.forEach((p, i) => {
        const colorAnom = getColor((p.props && p.props.Anomalia) || '');
        const icon = L.divIcon({
            className: '',
            html: `<div style="
                background:${colorAnom};color:#fff;border-radius:50%;
                width:22px;height:22px;display:flex;align-items:center;
                justify-content:center;font-size:10px;font-weight:700;
                border:2px solid #fff;box-shadow:0 1px 4px rgba(0,0,0,.4);
            ">${i + 1}</div>`,
            iconSize: [22, 22],
            iconAnchor: [11, 11]
        });
        L.marker([p.lat, p.lon], { icon }).addTo(liveLayer);
    });

    // Parking
    (trip.parkings || []).forEach(pk => {
        L.marker([pk.lat, pk.lon], {
            icon: L.divIcon({
                className: '',
                html: `<div style="font-size:18px;filter:drop-shadow(0 1px 2px #000)">🅿️</div>`,
                iconSize: [24, 24], iconAnchor: [12, 12]
            })
        }).addTo(liveLayer);
    });
}

function clearLiveLayer() {
    if (liveLayer) {
        map.removeLayer(liveLayer);
        liveLayer = null;
    }
}

function ensureLiveLayer() {
    if (!liveLayer) {
        liveLayer = L.layerGroup().addTo(map);
    }
    return liveLayer;
}

async function buildTripsFromOrder(orderedNodes, dayIndex = 0, onProgress = null) {
    const start = [21.981055, -98.998532];
    const DW = Math.max(0, parseFloat(dwellEl && dwellEl.value) || 0.25);
    const Vw = Math.max(0.1, parseFloat(walkSpeedEl && walkSpeedEl.value) || 3.5);
    const color = routeColors[dayIndex % routeColors.length];

    const clusters = clusterSequenceByProximity(orderedNodes, 0.28);

    const trip = {
        points: [],
        timeMin: 0,
        distKm: 0,
        line: [],
        walkSegments: [],
        walkKm2Total: 0,
        walkMin2Total: 0,
        parkings: [],
        optStop: { reason: 'backend', iter: 0, ms: 0 }
    };

    let prevParking = start;
    const vehiclePath = [start];
    const layer = ensureLiveLayer();

    // Punto de inicio CFE
    L.circleMarker(start, {
        radius: 8, color: '#003087', fillColor: '#003087', fillOpacity: 1, weight: 2
    }).addTo(layer).bindTooltip('CFE', { permanent: false });

    let doneCount = 0;
    const totalCount = orderedNodes.length;

    for (let ci = 0; ci < clusters.length; ci++) {
        const cluster = clusters[ci];
        const parking = cluster[0]; // primer punto del grupo = parking

        // Movimiento en auto al parking
        const drive = await osrmEdge(prevParking, [parking.lat, parking.lon]);
        trip.timeMin += drive.min;
        trip.distKm  += drive.km;
        vehiclePath.push([parking.lat, parking.lon]);
        trip.parkings.push({ lat: parking.lat, lon: parking.lon });

        // Dibujar tramo de auto en vivo
        try {
            const polyCoords = await osrmPolyline([prevParking, [parking.lat, parking.lon]]);
            L.polyline(polyCoords, {
                color: color, weight: 4, opacity: 0.85
            }).addTo(layer);
        } catch (e) {
            L.polyline([prevParking, [parking.lat, parking.lon]], {
                color: color, weight: 4, opacity: 0.7
            }).addTo(layer);
        }

        // Icono de parking
        L.marker([parking.lat, parking.lon], {
            icon: L.divIcon({
                className: '',
                html: `<div style="background:#fff;border:2px solid #e74c3c;border-radius:50%;width:22px;height:22px;display:flex;align-items:center;justify-content:center;font-size:11px;font-weight:bold;color:#e74c3c;box-shadow:0 1px 4px rgba(0,0,0,.3)">P</div>`,
                iconSize: [22, 22],
                iconAnchor: [11, 11]
            })
        }).addTo(layer);

        let walkPrev = parking;

        for (let i = 0; i < cluster.length; i++) {
            const p = cluster[i];
            const distFromPrev = (i === 0)
                ? 0
                : haversineKm([walkPrev.lat, walkPrev.lon], [p.lat, p.lon]);

            if (i > 0) {
                const wMin = (distFromPrev / Vw) * 60;
                trip.timeMin += wMin;
                trip.walkKm2Total += distFromPrev;
                trip.walkMin2Total += wMin;

                if (distFromPrev > 0.001) {
                    trip.walkSegments.push({
                        from: [walkPrev.lat, walkPrev.lon],
                        to:   [p.lat, p.lon]
                    });
                    // Línea naranja de caminata en vivo
                    L.polyline(
                        [[walkPrev.lat, walkPrev.lon], [p.lat, p.lon]],
                        { color: '#ff7f00', weight: 3, opacity: 0.9, dashArray: '6 4' }
                    ).addTo(layer);
                }
            }

            // Marcador numerado del servicio
            const seqNum = trip.points.length + 1;
            const anomColor = getColor((p.props && p.props.Anomalia) || '');
            L.marker([p.lat, p.lon], {
                icon: L.divIcon({
                    className: '',
                    html: `<div style="background:${anomColor};color:#fff;border-radius:50%;width:24px;height:24px;display:flex;align-items:center;justify-content:center;font-size:11px;font-weight:700;border:2px solid #fff;box-shadow:0 1px 4px rgba(0,0,0,.35)">${seqNum}</div>`,
                    iconSize: [24, 24],
                    iconAnchor: [12, 12]
                })
            }).addTo(layer).bindTooltip(`${seqNum}. ${(p.props && p.props.Rpu) || ''}`, { direction: 'top' });

            trip.points.push({
                ...p,
                seq: seqNum,
                parking: { lat: parking.lat, lon: parking.lon },
                walkKmFromPrev: distFromPrev,
                walkKmFromParking: i === 0 ? 0 : haversineKm([parking.lat, parking.lon], [p.lat, p.lon])
            });
            trip.timeMin += DW;
            walkPrev = p;

            doneCount++;
            if (onProgress) onProgress(doneCount, totalCount, dayIndex);

            // Pequeña pausa para que se vea el dibujo (ajusta 15–40 ms)
            await new Promise(r => setTimeout(r, 60));
        }

        // Regreso a pie al parking (si hay más de 1 punto)
        if (cluster.length > 1) {
            const backW = haversineKm([walkPrev.lat, walkPrev.lon], [parking.lat, parking.lon]);
            const backMin = (backW / Vw) * 60;
            trip.timeMin += backMin;
            trip.walkKm2Total += backW;
            trip.walkMin2Total += backMin;
            trip.walkSegments.push({
                from: [walkPrev.lat, walkPrev.lon],
                to:   [parking.lat, parking.lon]
            });
            L.polyline(
                [[walkPrev.lat, walkPrev.lon], [parking.lat, parking.lon]],
                { color: '#ff7f00', weight: 3, opacity: 0.7, dashArray: '6 4' }
            ).addTo(layer);
        }

        prevParking = [parking.lat, parking.lon];
    }

    // Regreso final a CFE
    if (orderedNodes.length) {
        const backE = await osrmEdge(prevParking, start);
        trip.timeMin += backE.min;
        trip.distKm  += backE.km;
        vehiclePath.push(start);

        try {
            const polyBack = await osrmPolyline([prevParking, start]);
            L.polyline(polyBack, { color: color, weight: 4, opacity: 0.85 }).addTo(layer);
        } catch (e) {
            L.polyline([prevParking, start], { color: color, weight: 4, opacity: 0.7 }).addTo(layer);
        }
    }

    trip.line = await osrmPolyline(vehiclePath);
    return { trips: [trip], unassigned: [] };
}
/* =========================================================
   13. CLEAR / DRAW / makeSeqIcon / makeParkingIcon /  RENDER TRIPS
   ========================================================= */
function clearTrips() {
    tripLayers.forEach(g => map.removeLayer(g));
    tripLayers.clear();
    if (typeof walkLayers !== 'undefined' && walkLayers) {
        walkLayers.forEach(g => map.removeLayer(g));
        walkLayers.clear();
    }
}

function drawWalkingDashes(tripPoints, dayIdx) {
    const g = L.layerGroup();
    const walkPoints = tripPoints.filter(p => (p.walkKm2 || 0) > 0);
    if (walkPoints.length === 0) return;

    if (walkPoints.length > 1) {
        const walkCoords = walkPoints.map(p => [p.lat, p.lon]);
        L.polyline(walkCoords, {
            color: '#ff7f00', weight: 5, opacity: 0.9,
            dashArray: '10,6', lineJoin: 'round'
        }).addTo(g);
    }

    const startWalk = walkPoints[0];
    if (startWalk) {
        L.marker([startWalk.lat, startWalk.lon], {
            icon: L.divIcon({
                className: '',
                html: `<div style="font-size:28px; filter: drop-shadow(0 2px 4px rgba(0,0,0,0.4));">🚐</div>`,
                iconSize: [32, 32], iconAnchor: [16, 16]
            })
        }).addTo(g);
    }

    walkPoints.forEach((p, idx) => {
        if (idx === 0) return;
        L.marker([p.lat, p.lon], {
            icon: L.divIcon({
                className: '',
                html: `<div style="font-size:22px; filter: drop-shadow(0 2px 3px rgba(0,0,0,0.3));">🚶‍♂️</div>`,
                iconSize: [28, 28], iconAnchor: [14, 14]
            })
        }).addTo(g);
    });

    if (walkPoints.length === 1) {
        const p = walkPoints[0];
        L.marker([p.lat, p.lon], {
            icon: L.divIcon({
                className: '',
                html: `<div style="font-size:28px; filter: drop-shadow(0 2px 4px rgba(0,0,0,0.4));">🚐</div>`,
                iconSize: [32, 32], iconAnchor: [16, 16]
            })
        }).addTo(g);
        L.marker([p.lat + 0.0001, p.lon + 0.0001], {
            icon: L.divIcon({
                className: '',
                html: `<div style="font-size:22px; filter: drop-shadow(0 2px 3px rgba(0,0,0,0.3));">🚶‍♂️</div>`,
                iconSize: [28, 28], iconAnchor: [14, 14]
            })
        }).addTo(g);
    }

    g.addTo(map);
    walkLayers.set(dayIdx, g);
}

function makeSeqIcon(num, anomColor) {
    return L.divIcon({
        className: '',
        html: `<div style="
            width:24px;height:24px;border-radius:50%;
            background:${anomColor || '#1f78b4'};
            border:2px solid #fff;
            box-shadow:0 1px 5px rgba(0,0,0,0.45);
            color:#fff;font-weight:700;font-size:11px;
            display:flex;align-items:center;justify-content:center;
            font-family:system-ui,sans-serif;
        ">${num}</div>`,
        iconSize: [24, 24],
        iconAnchor: [12, 12]
    });
}

function makeParkingIcon() {
    return L.divIcon({
        className: '',
        html: `<div style="
            font-size:20px;
            filter:drop-shadow(0 1px 3px rgba(0,0,0,0.55));
            line-height:1;
        ">🅿️</div>`,
        iconSize: [24, 24],
        iconAnchor: [12, 12]
    });
}

function renderTrips(data) {
    clearTrips();
    if (!data || !data.trips || !data.trips.length) return;

    const { trips } = data;
    let bounds = [];
    let totalPts = 0;
    let totalMin = 0;
    let totalKm = 0;
    let totalWalkKm = 0;
    let totalWalkMin = 0;

    trips.forEach((t, di) => {
        const dayNum = di + 1;
        const dayColor = routeColors[di % routeColors.length];
        const g = L.layerGroup();
        const wg = L.layerGroup();

        // Ruta del vehículo
        if (t.line && t.line.length > 1) {
            L.polyline(t.line, {
                color: dayColor,
                weight: 4,
                opacity: 0.9
            }).addTo(g);
            t.line.forEach(ll => bounds.push(L.latLng(ll[0], ll[1])));
        }

        // Caminata (naranja punteado)
        if (t.walkSegments && t.walkSegments.length) {
            t.walkSegments.forEach(seg => {
                L.polyline([seg.from, seg.to], {
                    color: '#ff7f00',
                    weight: 3,
                    opacity: 0.85,
                    dashArray: '6, 8'
                }).addTo(wg);
            });
        }

        // Puntos numerados con color de anomalía
        if (t.points && t.points.length) {
            t.points.forEach((p, i) => {
                const pr = p.props || p.__props || {};
                const anomColor = getColor(pr.Anomalia || p.__anom || '');
                const num = p.seq || (i + 1);

                const marker = L.marker([p.lat, p.lon], {
                    icon: makeSeqIcon(num, anomColor)
                });

                marker.bindPopup(
                    `<b>#${num}</b><br>` +
                    `RPU: ${pr.Rpu || ''}<br>` +
                    `${pr.Nombre || ''}<br>` +
                    `${pr.Direccion || ''}<br>` +
                    `<small>${pr.Anomalia || 'Sin anomalía'}</small>`
                );

                marker.addTo(g);
                bounds.push(L.latLng(p.lat, p.lon));
            });
        }

        // Iconos de parking (donde deja el auto)
        if (t.parkings && t.parkings.length) {
            t.parkings.forEach(pk => {
                L.marker([pk.lat, pk.lon], {
                    icon: makeParkingIcon(),
                    zIndexOffset: 500
                }).bindTooltip('Parking / inicio caminata', {
                    direction: 'top',
                    offset: [0, -8]
                }).addTo(g);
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
        if (bounds.length) {
            map.fitBounds(L.latLngBounds(bounds), { padding: [30, 30] });
        }
    } catch (e) {}

    // ===== Panel de días con checkboxes =====
    if (daysPanel) {
        daysPanel.innerHTML = '';

        trips.forEach((t, di) => {
            const dayNum = di + 1;
            const dayColor = routeColors[di % routeColors.length];
            const pts = (t.points || []).length;
            const km = (t.distKm || 0).toFixed(1);
            const walk = (t.walkKm2Total || 0).toFixed(2);
            const mins = (t.timeMin || 0).toFixed(1);

            const row = document.createElement('div');
            row.style.cssText = `
                display:flex; align-items:flex-start; gap:10px;
                padding:10px 12px; margin-bottom:8px;
                border-radius:10px; background:#f8fafc;
                border-left:4px solid ${dayColor};
            `;

            row.innerHTML = `
                <input type="checkbox" data-day="${dayNum}" checked
                    style="margin-top:4px; width:16px; height:16px; cursor:pointer;">
                <div style="flex:1; font-size:0.92rem; line-height:1.35;">
                    <div style="font-weight:700; color:#0f172a;">
                        Día ${dayNum}
                        <span style="font-weight:500; color:#64748b;"> ${pts} pts</span>
                    </div>
                    <div style="color:#334155; margin-top:2px;">
                        🚗 ${km} km &nbsp;•&nbsp; 🚶 ${walk} km &nbsp;•&nbsp; ⏱️ ${mins} min
                    </div>
                    <div style="color:#64748b; font-size:0.82rem; margin-top:2px;">
                        🧠 Optimizado con OR-Tools
                    </div>
                </div>
            `;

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
    

    if (summaryTrips) {
        summaryTrips.textContent =
            `Viajes: ${trips.length} | Puntos: ${totalPts} | ` +
            `Vehículo: ${totalKm.toFixed(1)} km | ` +
            `A pie: ${totalWalkKm.toFixed(2)} km (${totalWalkMin.toFixed(1)} min) | ` +
            `Tiempo total: ${totalMin.toFixed(1)} min (incluye regreso)`;
    }
    }

    if (btnTripsCSV) btnTripsCSV.disabled = false;
    if (btnTripsGJ)  btnTripsGJ.disabled  = false;
    if (btnExportPDF) btnExportPDF.disabled = false;
    if (btnStartGPSNavigation) btnStartGPSNavigation.disabled = false;
}

/* =========================================================
   14. EXPORT CSV / GEOJSON / PDF
   ========================================================= */
function exportTrips(data) {
    if (!data || !data.trips || !data.trips.length) {
        btnTripsCSV.disabled = true;
        btnTripsGJ.disabled  = true;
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

    const MARGIN = 15;
    const COLUMNS = {
        orden:     { x: MARGIN,       width: 15 },
        rpu:       { x: MARGIN + 18,  width: 35 },
        nombre:    { x: MARGIN + 56,  width: 50 },
        direccion: { x: MARGIN + 109, width: 55 },
        caminata:  { x: MARGIN + 168, width: 25 }
    };

    let y = 8;

    try {
        const logoImg = await fetch('logo-cfe.png')
            .then(res => res.blob())
            .then(blob => new Promise(resolve => {
                const reader = new FileReader();
                reader.onload = () => resolve(reader.result);
                reader.readAsDataURL(blob);
            }));
        doc.addImage(logoImg, 'PNG', 10, y, 48, 14);
    } catch (e) {
        console.log("Logo no encontrado");
    }

    const xDer = 190;
    doc.setTextColor(0, 0, 0);
    doc.setFont("helvetica", "bold");
    doc.setFontSize(16);
    doc.text("Comisión Federal de Electricidad", xDer, y + 4, { align: "right" });
    doc.setFontSize(13);
    doc.text("CFE - CIUDAD VALLES", xDer, y + 12, { align: "right" });
    doc.setFont("helvetica", "normal");
    doc.setFontSize(11);
    doc.text("RUTA DE LECTURA DE MEDIDORES", xDer, y + 20, { align: "right" });

    y = 38;
    doc.setFillColor(240, 240, 240);
    doc.rect(15, y - 4, 180, 24, "F");
    doc.setDrawColor(180, 180, 180);
    doc.rect(15, y - 4, 180, 24, "S");

    doc.setFont("helvetica", "bold");
    doc.setFontSize(10);
    doc.setTextColor(0);
    doc.text("Lugar:", 20, y + 2);
    doc.setFont("helvetica", "normal");
    doc.text("Oficina CFE", 45, y + 2);

    const fechaStr = new Date().toLocaleDateString('es-MX', { day: '2-digit', month: '2-digit', year: 'numeric' });
    const horaStr = new Date().toLocaleTimeString('es-MX', { hour: '2-digit', minute: '2-digit' });
    doc.setFont("helvetica", "bold");
    doc.text(`Fecha: ${fechaStr}   Hora: ${horaStr}`, 190, y + 2, { align: "right" });

    y += 8;
    doc.setFont("helvetica", "bold");
    doc.text("Inicio:", 20, y + 2);
    doc.setFont("helvetica", "normal");
    doc.text("Oficina CFE (21.981055, -98.998532)", 45, y + 2);

    y += 28;

    data.trips.forEach((trip, dayIndex) => {
        if (y > 250) {
            doc.addPage();
            y = 35;
        }

        doc.setFillColor(0, 166, 81);
        doc.rect(15, y - 6, 180, 10, "F");
        doc.setTextColor(255);
        doc.setFont("helvetica", "bold");
        doc.setFontSize(12);
        doc.text(`RUTA DÍA ${dayIndex + 1} — ${trip.points.length} VISITAS`, 22, y + 1);
        y += 14;

        doc.setTextColor(0);
        doc.setFontSize(9);
        doc.setFillColor(230, 230, 230);
        doc.rect(15, y - 4, 180, 8, "F");
        doc.setFont("helvetica", "bold");
        doc.text("Orden",     COLUMNS.orden.x,     y + 1);
        doc.text("RPU",       COLUMNS.rpu.x,       y + 1);
        doc.text("Nombre",    COLUMNS.nombre.x,    y + 1);
        doc.text("Dirección", COLUMNS.direccion.x, y + 1);
        doc.text("Caminata",  COLUMNS.caminata.x,  y + 1);
        y += 8;

        trip.points.forEach((p, i) => {
            const pr = p.props || {};
            const orden = String(i + 1).padStart(2, '0');
            const walkM = Math.round((p.walkKmFromPrev || 0) * 1000);

            const nombre    = pr.Nombre || '';
            const direccion = pr.Direccion || '';
            const rpu       = String(pr.Rpu || '');

            const nombreLines    = doc.splitTextToSize(nombre,    COLUMNS.nombre.width);
            const direccionLines = doc.splitTextToSize(direccion, COLUMNS.direccion.width);
            const rpuLines       = doc.splitTextToSize(rpu,       COLUMNS.rpu.width);

            const maxLines = Math.max(nombreLines.length, direccionLines.length, rpuLines.length, 1);
            const rowHeight = maxLines * 4.5 + 2;

            if (y + rowHeight > 275) {
                doc.addPage();
                y = 35;
                doc.setFillColor(230, 230, 230);
                doc.rect(15, y - 4, 180, 8, "F");
                doc.setFont("helvetica", "bold");
                doc.text("Orden",     COLUMNS.orden.x,     y + 1);
                doc.text("RPU",       COLUMNS.rpu.x,       y + 1);
                doc.text("Nombre",    COLUMNS.nombre.x,    y + 1);
                doc.text("Dirección", COLUMNS.direccion.x, y + 1);
                doc.text("Caminata",  COLUMNS.caminata.x,  y + 1);
                y += 8;
            }

            if (i % 2 === 0) doc.setFillColor(248, 248, 248);
            else doc.setFillColor(255, 255, 255);
            doc.rect(15, y - 4, 180, rowHeight, "F");

            doc.setFont("helvetica", "normal");
            doc.setFontSize(8.5);
            doc.setTextColor(0);

            doc.text(orden, COLUMNS.orden.x, y + 1);

            rpuLines.forEach((line, idx) => {
                doc.text(line, COLUMNS.rpu.x, y + 1 + idx * 4.5);
            });
            nombreLines.forEach((line, idx) => {
                doc.text(line, COLUMNS.nombre.x, y + 1 + idx * 4.5);
            });
            direccionLines.forEach((line, idx) => {
                doc.text(line, COLUMNS.direccion.x, y + 1 + idx * 4.5);
            });

            // Columna caminata = distancia real casa → casa
            if (walkM > 5) {
                doc.setTextColor(255, 140, 0);
                doc.setFont("helvetica", "bold");
                doc.text(`${walkM} m`, COLUMNS.caminata.x, y + 1);
                doc.setTextColor(0);
                doc.setFont("helvetica", "normal");
            }

            y += rowHeight;
        });

        y += 6;
        doc.setFont("helvetica", "bold");
        doc.setTextColor(220, 80, 0);
        doc.text("¡ Regresar a la Oficina CFE al finalizar la ruta !", 20, y);
        y += 14;
    });

    doc.setFontSize(8);
    doc.setTextColor(120);
    doc.text("Optimizador de Rutas CFE Valles • Generado automáticamente", 105, 290, { align: "center" });
    doc.save(`RUTA_CFE_${new Date().toISOString().slice(0, 10)}.pdf`);
}
/* =========================================================
   15. GPS NAVIGATION
   ========================================================= */
let currentStep = 0;
let allSteps = [];
let watchId = null;
let navMap = null;
let carMarker = null;
let routePolyline = null;
let isNavigating = false;
let currentDay = 0;
let tripData = null;
let isPaused = false;

async function startGPSNavigation(data) {
    if (!data || !data.trips || !data.trips.length) {
        alert("Primero genera las rutas");
        return;
    }

    tripData = data;
    const navScreen = document.getElementById('navigationScreen');
    if (!navScreen) {
        alert("No se encuentra el contenedor #navigationScreen");
        return;
    }
    navScreen.style.display = 'flex';
    isNavigating = true;

    const daySelect = document.getElementById('navDaySelect');
    if (daySelect) {
        daySelect.innerHTML = '';
        data.trips.forEach((t, idx) => {
            const option = document.createElement('option');
            option.value = idx;
            option.textContent = `Día ${idx + 1} (${t.points.length} visitas)`;
            daySelect.appendChild(option);
        });
        daySelect.addEventListener('change', (e) => {
            currentDay = parseInt(e.target.value);
            startDayNavigation(data.trips[currentDay]);
        });
    }

    currentDay = 0;
    startDayNavigation(data.trips[currentDay]);
}

function startDayNavigation(trip) {
    if (watchId) {
        navigator.geolocation.clearWatch(watchId);
        watchId = null;
    }
    speechSynthesis.cancel();
    if (navMap) navMap.remove();

    allSteps = [];
    currentStep = 0;
    const start = [21.981055, -98.998532];
    const points = trip.points;

    const coordsStr = `${start[1]},${start[0]};${points.map(p => `${p.lon},${p.lat}`).join(';')};${start[1]},${start[0]}`;
    const url = `${OSRM_URL}/route/v1/driving/${coordsStr}?overview=full&geometries=geojson&steps=true&annotations=true`;

    fetch(url)
        .then(res => res.json())
        .then(routeData => {
            if (routeData.code !== 'Ok' || !routeData.routes[0]) {
                throw new Error("No se pudo obtener la ruta");
            }

            const leg = routeData.routes[0].legs[0];
            const steps = leg.steps;

            for (let i = 0; i < steps.length; i++) {
                const step = steps[i];
                const maneuver = step.maneuver;
                const streetName = step.name || 'la calle';
                let text = "";

                const type = maneuver.type;
                const modifier = maneuver.modifier ? ` ${maneuver.modifier}` : "";
                const distance = step.distance ? Math.round(step.distance) : 0;
                const distText = distance > 0 ? `Avanza ${distance} metros.` : '';

                switch (type) {
                    case 'depart':     text = `🚗 Inicia en ${streetName}. ${distText}`; break;
                    case 'turn':       text = `🔄 Gira${modifier} por ${streetName}. ${distText}`; break;
                    case 'new name':   text = `➡️ Continúa por ${streetName}. ${distText}`; break;
                    case 'fork':       text = `🔀 Mantente${modifier} en ${streetName}. ${distText}`; break;
                    case 'merge':      text = `🔀 Incorpórate${modifier} a ${streetName}. ${distText}`; break;
                    case 'roundabout': text = `🔄 Toma la salida ${maneuver.exit || ''} de la glorieta hacia ${streetName}. ${distText}`; break;
                    case 'arrive':     text = `🏁 Llegaste al destino final. Regresa a la Oficina CFE.`; break;
                    default:           text = `➡️ Continúa por ${streetName}. ${distText}`;
                }

                const stepEnd = step.geometry.coordinates[step.geometry.coordinates.length - 1];
                const targetLat = stepEnd[1];
                const targetLon = stepEnd[0];

                let rpuText = '';
                for (let j = 0; j < points.length; j++) {
                    const p = points[j];
                    const dist = haversineKm([p.lat, p.lon], [targetLat, targetLon]) * 1000;
                    if (dist < 50) {
                        const pr = p.props || {};
                        if (pr.Rpu) {
                            rpuText = ` 📍 Llega al RPU ${pr.Rpu} (${pr.Nombre || ''})`;
                            break;
                        }
                    }
                }

                if (type !== 'arrive') text += rpuText;

                allSteps.push({
                    text: text.trim(),
                    targetLat, targetLon,
                    distance, street: streetName, type, rpu: rpuText
                });
            }

            navMap = L.map('mapNav', { zoomControl: false }).setView(start, 15);
            L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
                attribution: '&copy; OpenStreetMap'
            }).addTo(navMap);

            const fullRoute = routeData.routes[0].geometry.coordinates.map(c => [c[1], c[0]]);
            routePolyline = L.polyline(fullRoute, { color: '#e74c3c', weight: 5, opacity: 0.7 }).addTo(navMap);

            if (points.length > 0) {
                const nextPoint = points[0];
                L.circle([nextPoint.lat, nextPoint.lon], {
                    radius: 30, color: '#00ff00', fillColor: '#00ff00',
                    fillOpacity: 0.3, weight: 3, className: 'pulse-circle'
                }).addTo(navMap);
            }

            carMarker = L.marker(start, {
                icon: L.divIcon({
                    className: '',
                    html: `<div style="font-size:42px; filter:drop-shadow(0 4px 8px rgba(0,0,0,0.5)); transform:rotate(-15deg);">🚗</div>`,
                    iconSize: [48, 48], iconAnchor: [24, 24]
                })
            }).addTo(navMap);

            if (navigator.geolocation) {
                if (watchId) navigator.geolocation.clearWatch(watchId);
                watchId = navigator.geolocation.watchPosition(onLocationUpdate, onLocationError, {
                    enableHighAccuracy: true, maximumAge: 3000, timeout: 10000
                });
            } else {
                alert("Tu navegador no soporta GPS.");
            }

            updateNavUI();
            setTimeout(speakCurrentStep, 800);
        })
        .catch(err => {
            console.error("Error obteniendo pasos de OSRM:", err);
            for (const p of points) {
                const pr = p.props || {};
                allSteps.push({
                    text: `📍 Dirígete a ${pr.Direccion || 'el siguiente punto'} (RPU ${pr.Rpu || ''})`,
                    targetLat: p.lat, targetLon: p.lon,
                    distance: 0, street: '', type: 'generic', rpu: ''
                });
            }
            allSteps.push({ text: "🏁 Regresa a la Oficina CFE." });
            // fallback init would go here if needed
        });
}

function onLocationUpdate(position) {
    const { latitude, longitude } = position.coords;

    if (carMarker) carMarker.setLatLng([latitude, longitude]);
    if (navMap) navMap.setView([latitude, longitude], 17);

    const current = allSteps[currentStep];
    if (!current || current.targetLat === undefined) return;

    const dist = haversineKm([latitude, longitude], [current.targetLat, current.targetLon]) * 1000;
    document.getElementById('navDistance').textContent = `${dist.toFixed(0)} m`;

    if (current.distance > 0 && dist > 0) {
        const speed = 5;
        const etaSec = Math.min(dist / speed, 300);
        document.getElementById('navETA').textContent = `ETA: ${Math.round(etaSec)}s`;
    } else {
        document.getElementById('navETA').textContent = 'ETA: --';
    }

    if (dist < 40 && currentStep < allSteps.length - 1) {
        speechSynthesis.cancel();
        const msg = `✅ Llegaste. ${current.text}`;
        const utterance = new SpeechSynthesisUtterance(msg);
        utterance.lang = 'es-MX';
        utterance.rate = 0.9;
        speechSynthesis.speak(utterance);

        if (currentStep + 1 < allSteps.length) {
            const nextStep = allSteps[currentStep + 1];
            if (nextStep) {
                L.circle([nextStep.targetLat, nextStep.targetLon], {
                    radius: 30, color: '#00ff00', fillColor: '#00ff00',
                    fillOpacity: 0.3, weight: 3, className: 'pulse-circle'
                }).addTo(navMap);
            }
        }

        currentStep++;
        updateNavUI();
        setTimeout(speakCurrentStep, 2500);
    }
}

function onLocationError(err) {
    console.error("Error de GPS:", err);
    document.getElementById('navInstruction').innerHTML =
        `<span style="color:red;">❌ Error de GPS: ${err.message}</span>`;
}

function speakCurrentStep() {
    if (!isNavigating) return;
    if (currentStep >= allSteps.length) {
        stopGPSNavigation();
        return;
    }
    const step = allSteps[currentStep];
    const utterance = new SpeechSynthesisUtterance(step.text);
    utterance.lang = 'es-MX';
    utterance.rate = 0.92;
    speechSynthesis.speak(utterance);
}

function updateNavUI() {
    const step = allSteps[currentStep];
    if (step) {
        document.getElementById('navInstruction').innerHTML = `<strong>${step.text}</strong>`;
        document.getElementById('navCurrent').textContent = `Paso ${currentStep + 1} de ${allSteps.length}`;
        document.getElementById('stepCounter').textContent = currentStep + 1;
        document.getElementById('totalSteps').textContent = allSteps.length;
    }
}

window.stopGPSNavigation = function () {
    isNavigating = false;
    if (watchId) {
        navigator.geolocation.clearWatch(watchId);
        watchId = null;
    }
    speechSynthesis.cancel();
    if (navMap) {
        navMap.remove();
        navMap = null;
    }
    carMarker = null;
    const navScreen = document.getElementById('navigationScreen');
    if (navScreen) navScreen.style.display = 'none';
    localStorage.setItem('navProgress', JSON.stringify({
        day: currentDay, step: currentStep, total: allSteps.length
    }));
};

/* =========================================================
   16. EVENT LISTENERS (seguros)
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
            const fg = L.featureGroup(matches);
            try { map.fitBounds(fg.getBounds(), { padding: [20, 20] }); } catch (e) {}
        } else {
            applyFilter();
        }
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
        try {
            map.fitBounds(markers.getBounds(), { padding: [20, 20] });
        } catch (e) {
            map.setView([21.981055, -98.998532], 11);
        }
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
        alert('Cache OSRM en localStorage limpiada (' + keys.length + ' entradas).');
    });
}

if (btnExportPDF) {
    btnExportPDF.addEventListener('click', () => {
        const data = window.lastRouteData;
        if (data) exportRoutePDF(data);
        else alert("Primero genera las rutas");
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
        if (typeof clearLiveLayer === 'function') clearLiveLayer();
        progressReset();

        try {
            const response = await fetch('http://localhost:8000/optimize', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    start_lat: 21.981055,
                    start_lon: -98.998532,
                    nodes: nodes.map(n => ({
                        id: n.id, lat: n.lat, lon: n.lon, walkKm2: n.walkKm2 || 0
                    })),
                    dwell_min: parseFloat(dwellEl && dwellEl.value) || 0.25,
                    budget_min: 390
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

            if (osrmStatus) {
                osrmStatus.textContent =
                    `Backend OK (${result.execution_time_sec || '?'}s). Dibujando ruta...`;
            }

            const allTrips = [];
            let totalPoints = 0;

            for (let di = 0; di < result.trips.length; di++) {
                const tripData = result.trips[di];
                const orderedNodes = tripData.order.map(idx => nodes[idx]);

                const data = await buildTripsFromOrder(
                    orderedNodes,
                    di,
                    (done, total, dayIdx) => {
                        if (osrmStatus) {
                            osrmStatus.textContent =
                                `Dibujando día ${dayIdx + 1}: ${done}/${total} puntos...`;
                        }
                        if (progressText) {
                            progressText.textContent =
                                `Día ${dayIdx + 1} — ${done} / ${total}`;
                        }
                    }
                );
                allTrips.push(data.trips[0]);
                totalPoints += tripData.num_points;
            }

            if (typeof clearLiveLayer === 'function') clearLiveLayer();
            const combinedData = { trips: allTrips, unassigned: [] };
            renderTrips(combinedData);
            exportTrips(combinedData);
            window.lastRouteData = combinedData;

            if (btnTripsCSV) btnTripsCSV.disabled = false;
            if (btnTripsGJ) btnTripsGJ.disabled = false;
            if (btnExportPDF) btnExportPDF.disabled = false;
            if (btnStartGPSNavigation) btnStartGPSNavigation.disabled = false;

            if (osrmStatus) {
                osrmStatus.textContent = `✅ ${result.total_trips} días, ${totalPoints} puntos`;
            }
        } catch (e) {
            alert('Error en la optimización: ' + e.message);
            if (osrmStatus) osrmStatus.textContent = '❌ error';
            if (typeof clearLiveLayer === 'function') clearLiveLayer();
        } finally {
            btnBuildTrips.disabled = false;
        }
    });
}

if (btnStartGPSNavigation) {
    btnStartGPSNavigation.addEventListener('click', async () => {
        const data = window.lastRouteData;
        if (!data) {
            alert("Primero genera las rutas");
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
    speechSynthesis.cancel();
    const navInst = document.getElementById('navInstruction');
    if (navInst) {
        navInst.innerHTML = '⏸️ Navegación pausada. Presiona "Reanudar" para continuar.';
    }
});

document.getElementById('btnResumeNavigation')?.addEventListener('click', function () {
    isPaused = false;
    this.style.display = 'none';
    const btnPause = document.getElementById('btnPauseNavigation');
    if (btnPause) btnPause.style.display = 'block';
    if (navigator.geolocation) {
        watchId = navigator.geolocation.watchPosition(onLocationUpdate, onLocationError, {
            enableHighAccuracy: true, maximumAge: 3000, timeout: 10000
        });
    }
    const step = allSteps[currentStep];
    if (step) {
        const navInst = document.getElementById('navInstruction');
        if (navInst) navInst.innerHTML = `<strong>${step.text}</strong>`;
        speakCurrentStep();
    }
});

console.log('✅ Script CFE Valles cargado');