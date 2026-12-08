"""
Calles reales (OpenStreetMap) para ordenar la ruta por CUADRA y BANQUETA.

- Cada medidor se pega a la calle real más cercana y se sabe de qué lado (banqueta) está,
  aunque la dirección diga otra calle o el GPS no caiga exacto.
- Las calles se bajan una vez de OpenStreetMap (Overpass) y se guardan en
  ml_rutas/store/osm_calles/; después funciona sin internet.
- Si no hay calles (sin internet y sin copia guardada) se devuelve None y el optimizador
  usa el método anterior (nombre de la calle en la dirección).
"""
from __future__ import annotations

import json
import logging
import math
from pathlib import Path
from typing import List, Optional

import numpy as np

logger = logging.getLogger(__name__)

CACHE_DIR = Path(__file__).resolve().parent / "ml_rutas" / "store" / "osm_calles"
OVERPASS = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
)
TILE_DEG = 0.02          # las calles se guardan por cuadros de ~2 km; una ruta usa los que toca
DOWNLOAD_BUDGET_S = 60   # tiempo máximo bajando calles dentro de una optimización
# zona urbana de Cd. Valles: se baja en segundo plano al arrancar para tenerla siempre
PRECARGA_BBOXES = ((21.950, -99.050, 22.030, -98.960),)
# calles donde hay casas (no autopistas ni veredas)
HW_OK = {"primary", "secondary", "tertiary", "residential", "unclassified", "living_street",
         "service", "pedestrian", "primary_link", "secondary_link", "tertiary_link", "road", "footway", "path"}
END_OVERSHOOT_W = 1.0  # castigo por metro que el punto se pasa del final de un tramo
SNAP_MAX_M = 35.0       # un medidor a más de esto de cualquier calle no se pega a ninguna


def _bbox(nodes, pad=0.0015):
    lat = [float(n.lat) for n in nodes]
    lon = [float(n.lon) for n in nodes]
    return (min(lat) - pad, min(lon) - pad, max(lat) + pad, max(lon) + pad)


def _cache_files():
    try:
        return sorted(CACHE_DIR.glob("*.json"))
    except Exception:
        return []


def _from_cache(bb, pts=None):
    """Copia completa de una ruta (formato anterior, calles_*.json): sirve si contiene al 98 % de los puntos."""
    for f in _cache_files():
        if f.name.startswith("cuadro_"):
            continue
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            s, w, n, e = d["bbox"]
            if pts is not None:
                inside = sum(1 for la, lo in pts if s <= la <= n and w <= lo <= e)
                if inside >= 0.98 * len(pts):
                    return d["ways"]
            elif s <= bb[0] and w <= bb[1] and n >= bb[2] and e >= bb[3]:
                return d["ways"]
        except Exception:
            continue
    return None


_FALLO_TILE = {}          # cuadro -> hora del último fallo (no reintentar en 10 min)


def _parse_overpass(text):
    """Solo acepta JSON válido de Overpass; páginas de error (HTML/XML) o 'runtime error' = fallo."""
    if not text or not text.lstrip().startswith("{"):
        return None
    d = json.loads(text)
    if "elements" not in d:
        return None
    rem = str(d.get("remark", "")).lower()
    if "error" in rem or "timed out" in rem:
        return None
    ways = []
    for e in d["elements"]:
        g = e.get("geometry")
        if e.get("type") != "way" or not g or len(g) < 2:
            continue
        t = e.get("tags", {})
        ways.append({"id": e.get("id"), "name": t.get("name", ""), "hw": t.get("highway", ""),
                     "ll": [[round(p["lat"], 7), round(p["lon"], 7)] for p in g if p]})
    return ways


def _download(bb, timeout=20, deadline=None):
    """Baja calles de un recuadro probando varios servidores (Overpass falla seguido con 502/504)."""
    import time as _t
    import requests
    q = ('[out:json][timeout:25];way["highway"](%.6f,%.6f,%.6f,%.6f);out geom tags;' % bb)
    for ronda in range(2):
        for url in OVERPASS:
            if deadline is not None and _t.time() > deadline:
                return None
            try:
                r = requests.post(url, data={"data": q}, timeout=timeout,
                                  headers={"User-Agent": "optimizador-rutas/1.0"})
                if r.status_code != 200:
                    logger.info("Overpass %s: HTTP %s", url, r.status_code)
                    continue
                ways = _parse_overpass(r.text)
                if ways is not None:
                    return ways
                logger.info("Overpass %s: respuesta no válida", url)
            except Exception as ex:
                logger.info("Overpass %s: %s", url, ex)
        if ronda == 0:
            ways = _download_osm_api(bb, timeout=timeout)   # Overpass caído: API principal de OSM
            if ways is not None:
                return ways
            _t.sleep(2)
    return None


OSM_API = "https://api.openstreetmap.org/api/0.6/map.json?bbox=%.6f,%.6f,%.6f,%.6f"


def _download_osm_api(bb, timeout=30):
    """Plan B cuando Overpass no responde: la API principal de OpenStreetMap (cuadros chicos)."""
    import requests
    try:
        r = requests.get(OSM_API % (bb[1], bb[0], bb[3], bb[2]), timeout=timeout,
                         headers={"User-Agent": "optimizador-rutas/1.0"})
        if r.status_code != 200 or not r.text.lstrip().startswith("{"):
            logger.info("OSM API: HTTP %s", r.status_code)
            return None
        els = r.json().get("elements", [])
        nodes = {e["id"]: (e["lat"], e["lon"]) for e in els if e.get("type") == "node" and "lat" in e}
        ways = []
        for e in els:
            if e.get("type") != "way":
                continue
            t = e.get("tags", {})
            if "highway" not in t:
                continue
            ll = [[round(nodes[k][0], 7), round(nodes[k][1], 7)] for k in e.get("nodes", []) if k in nodes]
            if len(ll) >= 2:
                ways.append({"id": e.get("id"), "name": t.get("name", ""), "hw": t.get("highway", ""), "ll": ll})
        return ways
    except Exception as ex:
        logger.info("OSM API: %s", ex)
        return None


def _tiles_for(bb):
    i0, i1 = int(math.floor(bb[0] / TILE_DEG)), int(math.floor(bb[2] / TILE_DEG))
    j0, j1 = int(math.floor(bb[1] / TILE_DEG)), int(math.floor(bb[3] / TILE_DEG))
    return [(i, j) for i in range(i0, i1 + 1) for j in range(j0, j1 + 1)]


def _tiles_for_points(nodes, pad=0.003, min_pts=3):
    """Cuadros que tocan los medidores (no el rectángulo completo: un GPS perdido a 50 km no debe
    obligar a bajar todo lo de en medio). Un cuadro con menos de `min_pts` medidores se omite."""
    cnt = {}
    for nd in nodes:
        la, lo = float(nd.lat), float(nd.lon)
        ts = {(int(math.floor(a / TILE_DEG)), int(math.floor(b / TILE_DEG)))
              for a in (la - pad, la + pad) for b in (lo - pad, lo + pad)}
        for t in ts:
            cnt[t] = cnt.get(t, 0) + 1
    return sorted(t for t, c in cnt.items() if c >= min_pts)


def _tile_path(t):
    return CACHE_DIR / ("cuadro_%d_%d.json" % t)


def _tile_bbox(t):
    i, j = t
    return (i * TILE_DEG, j * TILE_DEG, (i + 1) * TILE_DEG, (j + 1) * TILE_DEG)


def _get_tile(t, deadline=None):
    import time as _t
    f = _tile_path(t)
    if f.exists():
        try:
            return json.loads(f.read_text(encoding="utf-8"))["ways"]
        except Exception:
            pass
    if _t.time() - _FALLO_TILE.get(t, 0.0) < 600:
        return None
    ways = _download(_tile_bbox(t), deadline=deadline)
    if ways is None:
        _FALLO_TILE[t] = _t.time()
        return None
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps({"bbox": list(_tile_bbox(t)), "ways": ways}, ensure_ascii=False),
                       encoding="utf-8")
        tmp.replace(f)
        logger.info("🗺️ Calles guardadas: %s (%d calles)", f.name, len(ways))
    except Exception as ex:
        logger.warning("No se pudo guardar la copia de calles: %s", ex)
    return ways


def _merge(lists):
    out, seen = [], set()
    for ways in lists:
        for w in ways:
            k = w.get("id") or (tuple(w["ll"][0]), tuple(w["ll"][-1]), len(w["ll"]))
            if k in seen:
                continue
            seen.add(k)
            out.append(w)
    return out


def get_ways(nodes) -> Optional[list]:
    import time as _t
    bb = _bbox(nodes, pad=0.0002)
    ways = _from_cache(bb, pts=[(float(n.lat), float(n.lon)) for n in nodes])  # copias de una ruta (formato anterior)
    if ways is not None:
        return ways
    deadline = _t.time() + DOWNLOAD_BUDGET_S
    got = []
    for t in _tiles_for_points(nodes):
        w = _get_tile(t, deadline=deadline)
        if w is None:
            logger.warning("🗺️ Sin calles reales para el cuadro %s (sin internet o servidor caído)", t)
            return None
        got.append(w)
    return _merge(got)


def _tiles_de_todas_las_rutas():
    """Cuadros donde hay medidores de las rutas conocidas (rutas_resumen.json + coords_rpu.json)."""
    store = CACHE_DIR.parent
    try:
        res = json.loads((store / "rutas_resumen.json").read_text(encoding="utf-8"))
        coords = json.loads((store / "coords_rpu.json").read_text(encoding="utf-8"))
    except Exception:
        return []
    ult = {}
    for r in (res.values() if isinstance(res, dict) else res):
        t = r.get("tarea")
        if t and (t not in ult or str(r.get("mes", "")) > str(ult[t].get("mes", ""))):
            ult[t] = r

    class _P:
        __slots__ = ("lat", "lon")

        def __init__(self, la, lo):
            self.lat, self.lon = la, lo
    out = set()
    for r in ult.values():
        pts = [_P(*coords[x][:2]) for x in r.get("orden_rpu", []) if x in coords]
        out.update(_tiles_for_points(pts, min_pts=5))
    return sorted(out)


def precargar(bboxes=PRECARGA_BBOXES):
    """Baja en segundo plano los cuadros de la zona urbana y de todas las rutas que aún no estén guardados."""
    import time as _t
    n_ok = n_fail = 0
    tiles = []
    for bb in bboxes:
        tiles += _tiles_for(bb)
    tiles += _tiles_de_todas_las_rutas()
    seen = set()
    for t in tiles:
        if t in seen or _tile_path(t).exists():
            continue
        seen.add(t)
        if _get_tile(t) is None:
            n_fail += 1
        else:
            n_ok += 1
        _t.sleep(1.0)   # no saturar el servidor de mapas
    if n_ok or n_fail:
        logger.info("🗺️ Precarga de calles: %d cuadros nuevos, %d sin bajar", n_ok, n_fail)


def precargar_en_segundo_plano():
    import threading
    threading.Thread(target=precargar, name="precarga_calles", daemon=True).start()


class StreetNet:
    """Calles en el mismo plano en metros que _nodes_xy (centro = promedio de los nodos)."""

    def __init__(self, ways, lat0, lon0):
        R = 6371008.8
        c = math.cos(math.radians(lat0))
        A, B, W, C = [], [], [], []
        self.names = []
        # cuadra = tramo de calle entre dos esquinas (vértices compartidos por 2+ calles)
        cnt = {}
        for w in ways:
            if w.get("hw") not in HW_OK:
                continue
            for p in w["ll"]:
                k = (round(p[0], 6), round(p[1], 6))
                cnt[k] = cnt.get(k, 0) + 1
        cid = -1
        for wi, w in enumerate(ways):
            if w.get("hw") not in HW_OK:
                continue
            self.names.append(w.get("name", ""))
            ll = w["ll"]
            xy = [((p[1] - lon0) * math.pi / 180 * c * R, (p[0] - lat0) * math.pi / 180 * R) for p in ll]
            cid += 1
            for k in range(len(xy) - 1):
                if k > 0 and cnt.get((round(ll[k][0], 6), round(ll[k][1], 6)), 0) >= 2:
                    cid += 1          # esquina: empieza otra cuadra
                A.append(xy[k]); B.append(xy[k + 1]); W.append(len(self.names) - 1); C.append(cid)
        self.A = np.array(A, dtype=float).reshape(-1, 2)
        self.B = np.array(B, dtype=float).reshape(-1, 2)
        self.way = np.array(W, dtype=int)
        self.cuadra = np.array(C, dtype=int)

    def snap(self, P):
        """Calle más cercana de cada punto: (segmento, distancia, t a lo largo, lado ±1)."""
        A, B = self.A, self.B
        AB = B - A
        L2 = (AB ** 2).sum(1) + 1e-9
        out_j = np.zeros(len(P), dtype=int)
        out_d = np.zeros(len(P))
        out_s = np.zeros(len(P))
        for a in range(0, len(P), 256):
            Q = P[a:a + 256]
            t_raw = (((Q[:, None, :] - A[None]) * AB[None]).sum(2)) / L2[None]
            t = np.clip(t_raw, 0, 1)
            proj = A[None] + t[..., None] * AB[None]
            d = np.sqrt(((Q[:, None, :] - proj) ** 2).sum(2))
            # un punto que queda MÁS ALLÁ del final de un tramo (p. ej. frente a una calle que llega
            # en T por el otro lado) no es de ese tramo: se castiga lo que se pasa del final
            over = np.abs(t_raw - t) * np.sqrt(L2)[None]
            j = (d + END_OVERSHOOT_W * over).argmin(1)
            out_j[a:a + 256] = j
            out_d[a:a + 256] = d[np.arange(len(Q)), j]
            cr = AB[j, 0] * (Q[:, 1] - A[j, 1]) - AB[j, 1] * (Q[:, 0] - A[j, 0])
            out_s[a:a + 256] = np.sign(cr)
        return out_j, out_d, out_s

    def crossings(self, P1, P2):
        """Cuántas calles corta cada tramo recto P1[i]→P2[i] (cruzar calle o atravesar manzana)."""
        A, B = self.A, self.B
        res = np.zeros(len(P1), dtype=int)

        def orient(p, q, r):
            return (q[..., 0] - p[..., 0]) * (r[..., 1] - p[..., 1]) - (q[..., 1] - p[..., 1]) * (r[..., 0] - p[..., 0])
        for a in range(0, len(P1), 512):
            p, q = P1[a:a + 512, None, :], P2[a:a + 512, None, :]
            o1 = orient(p, q, A[None]); o2 = orient(p, q, B[None])
            o3 = orient(A[None], B[None], p); o4 = orient(A[None], B[None], q)
            hit = (o1 * o2 < 0) & (o3 * o4 < 0)
            # una calle se cuenta una vez aunque el tramo corte 2 segmentos de ella
            for i in range(hit.shape[0]):
                res[a + i] = len(set(self.way[hit[i]].tolist()))
        return res


SIDE_AMBIG_M = 3.5   # un punto a menos de esto del centro de la calle: el GPS no alcanza a decir la banqueta


def _fix_ambiguous_sides(side, d, ok, cuadra, xy):
    """Los puntos casi sobre el centro de la calle no dicen de qué banqueta son (ruido del GPS) y
    hacían que el orden brincara de una banqueta a otra. Se les pone la banqueta del punto claro más
    cercano de su misma cuadra; si en la cuadra ninguno es claro, todos van como una sola banqueta."""
    side = side.copy()
    amb = ok & (d < SIDE_AMBIG_M)
    for c in np.unique(cuadra[amb]):
        idx = np.nonzero(ok & (cuadra == c))[0]
        a_ = idx[amb[idx]]
        clear = idx[~amb[idx]]
        if len(clear) == 0:
            side[idx] = 1
            continue
        dd = np.sqrt(((xy[a_][:, None, :] - xy[clear][None, :, :]) ** 2).sum(-1))
        side[a_] = side[clear[dd.argmin(1)]]
    return side


def network_context(nodes, xy, ways, cross_pen=30.0):
    """
    Distancia CAMINANDO por las calles entre todos los medidores (no en línea recta a través de
    las manzanas) + de qué cuadra y banqueta es cada uno.
    Devuelve dict con: dist (n×n, metros), cuadra (n,), lado (n,), snapped (n, bool), net.
    """
    from scipy.sparse import csr_matrix
    from scipy.sparse.csgraph import dijkstra
    lat0 = float(np.mean([float(n.lat) for n in nodes]))
    lon0 = float(np.mean([float(n.lon) for n in nodes]))
    net = StreetNet(ways, lat0, lon0)
    if len(net.A) == 0:
        return None
    n = len(xy)
    j, d, s = net.snap(xy)
    ok = d <= SNAP_MAX_M
    if ok.mean() < 0.7:
        return None
    # grafo de esquinas/vértices
    vid = {}

    def V(p):
        k = (round(float(p[0]), 2), round(float(p[1]), 2))
        if k not in vid:
            vid[k] = len(vid)
        return vid[k]
    ua = np.array([V(p) for p in net.A]); vb = np.array([V(p) for p in net.B])
    L = np.sqrt(((net.B - net.A) ** 2).sum(1))
    nv = len(vid)
    G = csr_matrix((np.concatenate([L, L]), (np.concatenate([ua, vb]), np.concatenate([vb, ua]))), shape=(nv, nv))
    AB = net.B - net.A
    t = np.clip((((xy - net.A[j]) * AB[j]).sum(1)) / ((AB[j] ** 2).sum(1) + 1e-9), 0, 1)
    Lj = L[j]
    U, W = ua[j], vb[j]
    src = np.unique(np.concatenate([U, W]))
    Dv = dijkstra(G, directed=False, indices=src)
    row = {int(v): k for k, v in enumerate(src)}
    rU = np.array([row[int(u)] for u in U]); rW = np.array([row[int(w)] for w in W])
    dU, dW = t * Lj, (1 - t) * Lj
    best = np.full((n, n), np.inf)
    for ri, di in ((rU, dU), (rW, dW)):
        for cj, dj in ((U, dU), (W, dW)):
            m = di[:, None] + Dv[ri][:, cj] + dj[None, :]
            best = np.minimum(best, m)
    same = j[:, None] == j[None, :]
    direct = np.abs(t[:, None] - t[None, :]) * Lj[:, None]
    best = np.where(same, np.minimum(best, direct), best)
    eu = np.sqrt(((xy[:, None, :] - xy[None, :, :]) ** 2).sum(-1))
    best = np.where(np.isfinite(best), best, eu * 1.5)
    best = np.maximum(best, eu)
    # cruzar a la banqueta de enfrente de la misma calle
    wy = net.way[j]
    side = (s > 0).astype(int)
    side = _fix_ambiguous_sides(side, d, ok, net.cuadra[j], xy)
    cruza = (wy[:, None] == wy[None, :]) & (side[:, None] != side[None, :]) & ok[:, None] & ok[None, :]
    best = best + cross_pen * cruza
    bad = ~ok
    if bad.any():
        best[bad, :] = np.maximum(best[bad, :], eu[bad, :] * 1.3)
        best[:, bad] = np.maximum(best[:, bad], eu[:, bad] * 1.3)
    np.fill_diagonal(best, 0.0)
    return {"dist": best, "cuadra": net.cuadra[j], "lado": side, "way": wy, "snapped": ok, "net": net,
            "snap_d": d}
