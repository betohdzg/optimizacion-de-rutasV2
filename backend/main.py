# ============================================================
# CFE Valles - Backend /optimize integrado con ML
# - Budget histórico por tarea
# - Dwell dinámico desde seg_mediano_entre_rpu
# - Si historial ≤ ~420 min → forzar 1 día
# - Orden histórico como semilla + 2-opt
# - Tiempos de tramo con Random Forest
# - Anomalías reincidentes (RPU en 2+ ciclos)
# - Multi-start + repair + improve_beyond_history (orden nuevo si el RF lo justifica)
# - URBANA: orden por CALLES completas (cada calle de una sola pasada) + parking del lecturista
# ============================================================

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from pathlib import Path
from typing import List, Optional, Dict, Any, Tuple
import json
import math
import logging
import re
import sys
import time as time_mod
import numpy as np
from sklearn.cluster import KMeans
import contextvars

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = FastAPI(title="CFE Valles")


@app.on_event("startup")
def _precargar_calles():
    """Baja (una sola vez) las calles reales de la zona urbana para que las rutas no dependan
    de que Overpass responda en el momento de optimizar."""
    try:
        import osm_calles
        osm_calles.precargar_en_segundo_plano()
    except Exception:
        pass

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

BASE_DIR = Path(__file__).resolve().parent
FRONTEND_DIR = (BASE_DIR.parent / "frontend").resolve()
if not FRONTEND_DIR.is_dir():
    FRONTEND_DIR = (BASE_DIR / "frontend").resolve()

# -------------------- ML --------------------
_ml = None
_ml_tried = False


def get_ml():
    global _ml, _ml_tried
    if _ml_tried:
        return _ml
    _ml_tried = True
    try:
        for rel in ("ml_rutas", "ml", "."):
            try:
                import importlib
                if rel == ".":
                    from inference import CFERouteIntelligence
                else:
                    mod = importlib.import_module(f"{rel}.inference")
                    CFERouteIntelligence = mod.CFERouteIntelligence
                base = BASE_DIR / rel if rel != "." else BASE_DIR
                if not any((base / "models" / n).exists() for n in
                           ("time_rf_urbana.pkl", "time_rf_disperso.pkl", "time_rf_model.pkl")):
                    base = BASE_DIR
                _ml = CFERouteIntelligence(base_dir=base)
                logger.info("✅ ML cargado desde %s", base)
                return _ml
            except Exception:
                continue
        from inference import CFERouteIntelligence
        _ml = CFERouteIntelligence(base_dir=BASE_DIR)
        logger.info("✅ ML cargado (local)")
    except Exception as e:
        logger.warning("⚠️ ML no disponible: %s", e)
        _ml = None
    return _ml


class Node(BaseModel):
    id: int
    lat: float
    lon: float
    walkKm2: float = 0.0
    rpu: Optional[str] = None
    direccion: Optional[str] = None   # calle y número: define qué servicios son de la misma calle y de qué lado
    cuenta: Optional[str] = None      # 40DU07B203201520 → zona/agencia, tipo de población (01 / 20 / C4), ruta


class OptimizeRequest(BaseModel):
    start_lat: float
    start_lon: float
    nodes: List[Node]
    # None / 0 / omitido → usar dwell sugerido del historial
    dwell_min: Optional[float] = None
    budget_min: float = 390.0
    tarea: Optional[str] = None
    hour: int = 9
    # Parking elegido por el lecturista (clic en un RPU del mapa)
    # Si viene, se usa ese punto en lugar del medoid automático
    parking_lat: Optional[float] = None
    parking_lon: Optional[float] = None
    parking_rpu: Optional[str] = None
    parking_mode: Optional[str] = "auto"  # "auto" | "user"
    zona_agencia: Optional[str] = None    # DU07A (Cd. Valles) | DU07B (Santos), del selector del front


def haversine_km(lat1, lon1, lat2, lon2) -> float:
    R = 6371.0088
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat1))
        * math.cos(math.radians(lat2))
        * math.sin(dlon / 2) ** 2
    )
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))



def haversine_m(lat1, lon1, lat2, lon2) -> float:
    return haversine_km(lat1, lon1, lat2, lon2) * 1000.0


# ============================================================
# A–D  Métricas espaciales + orden por conjuntos (rural/mensual)
# ============================================================

def _project_xy_m(lat0: float, lon0: float, lat: float, lon: float):
    R = 6371008.8
    x = math.radians(lon - lon0) * math.cos(math.radians(lat0)) * R
    y = math.radians(lat - lat0) * R
    return x, y


def _convex_hull_xy(points):
    pts = sorted(set(points))
    if len(pts) <= 2:
        return pts

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower = []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    upper = []
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def polygon_area_m2(latlons) -> float:
    if len(latlons) < 3:
        return 0.0
    lat0 = sum(p[0] for p in latlons) / len(latlons)
    lon0 = sum(p[1] for p in latlons) / len(latlons)
    xy = [_project_xy_m(lat0, lon0, la, lo) for la, lo in latlons]
    hull = _convex_hull_xy(xy)
    if len(hull) < 3:
        return 0.0
    area = 0.0
    for i in range(len(hull)):
        x1, y1 = hull[i]
        x2, y2 = hull[(i + 1) % len(hull)]
        area += x1 * y2 - x2 * y1
    return abs(area) * 0.5


def cluster_indices_by_distance(nodes, max_m: float = 15.0):
    n = len(nodes)
    if n == 0:
        return []
    parent = list(range(n))
    rank = [0] * n

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra == rb:
            return
        if rank[ra] < rank[rb]:
            parent[ra] = rb
        elif rank[ra] > rank[rb]:
            parent[rb] = ra
        else:
            parent[rb] = ra
            rank[ra] += 1

    cell = max(max_m, 5.0)
    lat0 = sum(nd.lat for nd in nodes) / n
    lon0 = sum(nd.lon for nd in nodes) / n
    xy = [_project_xy_m(lat0, lon0, nd.lat, nd.lon) for nd in nodes]
    grid = {}
    for i, (x, y) in enumerate(xy):
        key = (int(x // cell), int(y // cell))
        grid.setdefault(key, []).append(i)

    for i, (x, y) in enumerate(xy):
        cx, cy = int(x // cell), int(y // cell)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for j in grid.get((cx + dx, cy + dy), []):
                    if j <= i:
                        continue
                    if math.hypot(x - xy[j][0], y - xy[j][1]) <= max_m:
                        union(i, j)

    buckets = {}
    for i in range(n):
        r = find(i)
        buckets.setdefault(r, []).append(i)
    return list(buckets.values())


def cluster_order(nodes, max_m: float = 15.0):
    """Orden por conjuntos: NN entre centroides; dentro de cada grupo NN+2-opt."""
    n = len(nodes)
    if n == 0:
        return []
    if n <= 20:
        return nn_order(list(range(n)), nodes)

    clusters = cluster_indices_by_distance(nodes, max_m=max_m)
    cents = []
    for cl in clusters:
        la = sum(nodes[i].lat for i in cl) / len(cl)
        lo = sum(nodes[i].lon for i in cl) / len(cl)
        cents.append((la, lo))

    remaining = set(range(len(clusters)))
    start_c = min(remaining, key=lambda c: cents[c][1])
    seq_c = [start_c]
    remaining.remove(start_c)
    while remaining:
        last = seq_c[-1]
        nxt = min(
            remaining,
            key=lambda c: haversine_m(
                cents[last][0], cents[last][1], cents[c][0], cents[c][1]
            ),
        )
        seq_c.append(nxt)
        remaining.remove(nxt)

    ordered = []
    for ci in seq_c:
        local = nn_order(clusters[ci], nodes)
        if len(local) > 3:
            local = two_opt(local, nodes, max_iter=25, sample_limit=60)
        if ordered and local:
            last = ordered[-1]
            best_k = min(
                range(len(local)),
                key=lambda k: haversine_m(
                    nodes[last].lat, nodes[last].lon,
                    nodes[local[k]].lat, nodes[local[k]].lon,
                ),
            )
            local = local[best_k:] + local[:best_k]
        ordered.extend(local)
    return ordered


def compute_spatial_metrics(nodes, perfil: str = "urbana"):
    """A+B: área, densidad, clusters, gaps entre conjuntos."""
    n = len(nodes)
    empty = {
        "n_rpu": n,
        "area_km2": 0.0,
        "density_per_km2": 0.0,
        "cluster_threshold_m": 12.0,
        "n_clusters": 0,
        "avg_gap_m": 0.0,
        "avg_gap_sec": 0.0,
        "median_nn_m": 0.0,
        "profile_hint": perfil,
        "cluster_id_by_index": [],
        "inter_cluster_edges": [],
        "n_vehicle_gaps": 0,
    }
    if n == 0:
        return empty

    thr = 12.0 if perfil == "urbana" else 20.0
    latlons = [(float(nd.lat), float(nd.lon)) for nd in nodes]
    area_m2 = polygon_area_m2(latlons)
    area_km2 = area_m2 / 1_000_000.0
    density = (n / area_km2) if area_km2 > 1e-8 else 0.0

    clusters = cluster_indices_by_distance(nodes, max_m=thr)
    cid = [-1] * n
    for k, cl in enumerate(clusters):
        for i in cl:
            cid[i] = k

    # mediana vecino más cercano (muestra si n grande)
    step = max(1, n // 400)
    nn_dists = []
    for i in range(0, n, step):
        best = 1e18
        for j in range(n):
            if i == j:
                continue
            d = haversine_m(nodes[i].lat, nodes[i].lon, nodes[j].lat, nodes[j].lon)
            if d < best:
                best = d
        if best < 1e17:
            nn_dists.append(best)
    nn_dists.sort()
    median_nn = nn_dists[len(nn_dists) // 2] if nn_dists else 0.0

    cents = []
    for cl in clusters:
        la = sum(nodes[i].lat for i in cl) / len(cl)
        lo = sum(nodes[i].lon for i in cl) / len(cl)
        cents.append((la, lo))
    gaps = []
    for i in range(len(cents)):
        best = 1e18
        for j in range(len(cents)):
            if i == j:
                continue
            d = haversine_m(cents[i][0], cents[i][1], cents[j][0], cents[j][1])
            if d < best:
                best = d
        if best < 1e17:
            gaps.append(best)
    avg_gap = sum(gaps) / len(gaps) if gaps else 0.0
    walk_mps = 3.5 * 1000.0 / 3600.0
    avg_gap_sec = avg_gap / walk_mps if walk_mps > 0 else 0.0

    hint = perfil
    if density >= 150:
        hint = "urbana"
    elif density > 0 and density < 40:
        hint = "disperso"

    return {
        "n_rpu": n,
        "area_km2": round(area_km2, 4),
        "density_per_km2": round(density, 1),
        "cluster_threshold_m": thr,
        "n_clusters": len(clusters),
        "avg_gap_m": round(avg_gap, 1),
        "avg_gap_sec": round(avg_gap_sec, 0),
        "median_nn_m": round(median_nn, 1),
        "profile_hint": hint,
        "cluster_id_by_index": cid,
        "inter_cluster_edges": [],
        "n_vehicle_gaps": 0,
    }


def inter_cluster_edges_from_order(order, cluster_id_by_index, nodes, min_gap_m: float = 80.0):
    """D: tramos del orden que saltan de un conjunto a otro y son largos."""
    edges = []
    for k in range(len(order) - 1):
        a, b = order[k], order[k + 1]
        if a < 0 or b < 0 or a >= len(cluster_id_by_index) or b >= len(cluster_id_by_index):
            continue
        ca, cb = cluster_id_by_index[a], cluster_id_by_index[b]
        if ca < 0 or cb < 0 or ca == cb:
            continue
        d = haversine_m(nodes[a].lat, nodes[a].lon, nodes[b].lat, nodes[b].lon)
        if d >= min_gap_m:
            edges.append({
                "from_idx": a,
                "to_idx": b,
                "from_cluster": ca,
                "to_cluster": cb,
                "dist_m": round(d, 1),
                "mode": "vehiculo",
            })
    return edges





def nn_order(indices: List[int], nodes: List[Node], start: Optional[int] = None) -> List[int]:
    """Nearest-neighbor. Si start=None, arranca en el más al oeste."""
    if not indices:
        return []
    if len(indices) == 1:
        return list(indices)
    remaining = set(indices)
    if start is None or start not in remaining:
        start = min(indices, key=lambda i: nodes[i].lon)
    order = [start]
    remaining.remove(start)
    cur = start
    while remaining:
        best, best_d = None, 1e18
        for j in remaining:
            d = haversine_km(
                nodes[cur].lat, nodes[cur].lon,
                nodes[j].lat, nodes[j].lon,
            )
            if d < best_d:
                best_d, best = d, j
        order.append(best)
        remaining.remove(best)
        cur = best
    return order


def two_opt(
    order: List[int],
    nodes: List[Node],
    max_iter: int = 80,
    sample_limit: Optional[int] = None,
) -> List[int]:
    """2-opt por distancia. sample_limit acelera en rutas muy grandes."""
    if len(order) < 4:
        return order
    best = list(order)
    n = len(best)
    improved = True
    it = 0
    # en rutas enormes no probar todos los pares cada pasada
    stride = 1
    if sample_limit and n > sample_limit:
        stride = max(1, n // sample_limit)

    while improved and it < max_iter:
        improved = False
        it += 1
        for i in range(1, n - 2, stride):
            for j in range(i + 2, n, stride):
                a, b = best[i - 1], best[i]
                c, d = best[j - 1], best[j]
                d_before = (
                    haversine_km(nodes[a].lat, nodes[a].lon, nodes[b].lat, nodes[b].lon)
                    + haversine_km(nodes[c].lat, nodes[c].lon, nodes[d].lat, nodes[d].lon)
                )
                d_after = (
                    haversine_km(nodes[a].lat, nodes[a].lon, nodes[c].lat, nodes[c].lon)
                    + haversine_km(nodes[b].lat, nodes[b].lon, nodes[d].lat, nodes[d].lon)
                )
                if d_after + 1e-9 < d_before:
                    best[i:j] = reversed(best[i:j])
                    improved = True
                    break
            if improved:
                break
    return best


def repair_long_jumps(
    order: List[int],
    nodes: List[Node],
    max_jump_m: float = 100.0,
    window: int = 15,
    passes: int = 3,
) -> List[int]:
    """
    Suaviza saltos absurdos: si A→B está muy lejos, busca en una ventana
    local un punto más cercano y reordena (or-opt simple).
    No rediseña toda la ruta; solo corrige cruces/saltos evidentes.
    (Versión suave — la de la primera entrega de repair_long_jumps.)
    """
    if len(order) < 6:
        return order
    best = list(order)
    n = len(best)

    for _ in range(passes):
        changed = False
        for i in range(n - 1):
            a, b = best[i], best[i + 1]
            d_ab = haversine_m(
                nodes[a].lat, nodes[a].lon,
                nodes[b].lat, nodes[b].lon,
            )
            if d_ab <= max_jump_m:
                continue
            j_end = min(n, i + 2 + window)
            best_j = None
            best_d = d_ab
            for j in range(i + 2, j_end):
                d = haversine_m(
                    nodes[a].lat, nodes[a].lon,
                    nodes[best[j]].lat, nodes[best[j]].lon,
                )
                if d + 5.0 < best_d:
                    best_d = d
                    best_j = j
            if best_j is None:
                continue
            node = best.pop(best_j)
            best.insert(i + 1, node)
            changed = True
        if not changed:
            break

    for i in range(1, n - 2):
        a, b = best[i - 1], best[i]
        d_ab = haversine_m(nodes[a].lat, nodes[a].lon, nodes[b].lat, nodes[b].lon)
        if d_ab < max_jump_m * 1.5:
            continue
        for j in range(i + 1, min(n, i + window)):
            c, d = best[j - 1], best[j]
            d_before = d_ab + haversine_m(
                nodes[c].lat, nodes[c].lon, nodes[d].lat, nodes[d].lon,
            )
            d_after = (
                haversine_m(nodes[a].lat, nodes[a].lon, nodes[c].lat, nodes[c].lon)
                + haversine_m(nodes[b].lat, nodes[b].lon, nodes[d].lat, nodes[d].lon)
            )
            if d_after + 8.0 < d_before:
                best[i:j] = reversed(best[i:j])
                break
    return best


def relocate_outliers(
    order: List[int],
    nodes: List[Node],
    detour_thr_m: float = 90.0,
    search_radius_m: float = 120.0,
    max_relocations: int = 80,
) -> List[int]:
    """
    Si un punto está "fuera de lugar" (llegar a él y salir cuesta un desvío grande),
    lo saca y lo reinserta en el mejor hueco cerca de puntos vecinos geográficos.

    Corrige casos tipo: ...938 → 939 (lejos arriba) → vuelve abajo...
    cuando 939 debió visitar cuando el recorrido pasaba por el 5.
    """
    if len(order) < 10:
        return order
    best = list(order)
    n = len(best)
    moved = 0

    def d_idx(i, j):
        a, b = best[i], best[j]
        return haversine_m(nodes[a].lat, nodes[a].lon, nodes[b].lat, nodes[b].lon)

    # varias pasadas porque al mover uno cambian los vecinos
    for _pass in range(3):
        if moved >= max_relocations:
            break
        # índices candidatos: gran desvío
        candidates = []
        for i in range(1, n - 1):
            detour = d_idx(i - 1, i) + d_idx(i, i + 1) - d_idx(i - 1, i + 1)
            if detour >= detour_thr_m:
                candidates.append((detour, i))
        candidates.sort(reverse=True)

        for detour, i in candidates[:40]:
            if moved >= max_relocations:
                break
            if i < 1 or i >= len(best) - 1:
                continue
            # recalcular detour actual
            detour = d_idx(i - 1, i) + d_idx(i, i + 1) - d_idx(i - 1, i + 1)
            if detour < detour_thr_m:
                continue

            node = best[i]
            # quitar temporalmente
            rest = best[:i] + best[i + 1:]
            # buscar el punto de rest más cercano a node
            nearest_k = min(
                range(len(rest)),
                key=lambda k: haversine_m(
                    nodes[node].lat, nodes[node].lon,
                    nodes[rest[k]].lat, nodes[rest[k]].lon,
                ),
            )
            near_dist = haversine_m(
                nodes[node].lat, nodes[node].lon,
                nodes[rest[nearest_k]].lat, nodes[rest[nearest_k]].lon,
            )
            if near_dist > search_radius_m * 2.5:
                continue  # no hay vecindario claro

            # probar insertar junto a nearest_k (antes o después)
            best_pos = None
            best_cost = detour  # hay que mejorar el desvío global local
            for pos in (nearest_k, nearest_k + 1):
                if pos < 0 or pos > len(rest):
                    continue
                cand = rest[:pos] + [node] + rest[pos:]
                # costo local: aristas nuevas vs no tener el punto aquí
                # usar path length delta aproximado en vecindario
                def local_len(seq, center):
                    lo = max(0, center - 2)
                    hi = min(len(seq) - 1, center + 2)
                    s = 0.0
                    for a, b in zip(range(lo, hi), range(lo + 1, hi + 1)):
                        s += haversine_m(
                            nodes[seq[a]].lat, nodes[seq[a]].lon,
                            nodes[seq[b]].lat, nodes[seq[b]].lon,
                        )
                    return s

                # posición en cand
                ci = pos
                # comparar longitud total (barato en n~1300? 1300 sum is OK once)
                # usar solo inserción cost
                if pos == 0:
                    ins_cost = haversine_m(
                        nodes[node].lat, nodes[node].lon,
                        nodes[rest[0]].lat, nodes[rest[0]].lon,
                    )
                elif pos >= len(rest):
                    ins_cost = haversine_m(
                        nodes[rest[-1]].lat, nodes[rest[-1]].lon,
                        nodes[node].lat, nodes[node].lon,
                    )
                else:
                    ins_cost = (
                        haversine_m(
                            nodes[rest[pos - 1]].lat, nodes[rest[pos - 1]].lon,
                            nodes[node].lat, nodes[node].lon,
                        )
                        + haversine_m(
                            nodes[node].lat, nodes[node].lon,
                            nodes[rest[pos]].lat, nodes[rest[pos]].lon,
                        )
                        - haversine_m(
                            nodes[rest[pos - 1]].lat, nodes[rest[pos - 1]].lon,
                            nodes[rest[pos]].lat, nodes[rest[pos]].lon,
                        )
                    )
                if ins_cost + 15.0 < detour:
                    if best_pos is None or ins_cost < best_cost:
                        best_cost = ins_cost
                        best_pos = pos

            if best_pos is None:
                continue
            # también probar un anillo más amplio de vecinos cercanos
            # (ya con nearest suele bastar)
            new_order = rest[:best_pos] + [node] + rest[best_pos:]
            # verificar que el desvío del punto bajó
            ni = best_pos
            if 0 < ni < len(new_order) - 1:
                new_detour = (
                    haversine_m(
                        nodes[new_order[ni - 1]].lat, nodes[new_order[ni - 1]].lon,
                        nodes[node].lat, nodes[node].lon,
                    )
                    + haversine_m(
                        nodes[node].lat, nodes[node].lon,
                        nodes[new_order[ni + 1]].lat, nodes[new_order[ni + 1]].lon,
                    )
                    - haversine_m(
                        nodes[new_order[ni - 1]].lat, nodes[new_order[ni - 1]].lon,
                        nodes[new_order[ni + 1]].lat, nodes[new_order[ni + 1]].lon,
                    )
                )
                if new_detour + 20.0 < detour:
                    best = new_order
                    n = len(best)
                    moved += 1

    if moved:
        logger.info("🔧 relocate_outliers: %d puntos reubicados", moved)
    return best


def prefer_nearest_ahead(
    order: List[int],
    nodes: List[Node],
    max_jump_m: float = 100.0,
    look_ahead: int = 40,
    passes: int = 3,
) -> List[int]:
    """
    Solo corrige SALTOS ABSURDOS (default ≥100 m).
    No reordena tramos cortos: en fraccionamientos el lecturista hace
    un lado de la calle y luego el otro; un "siempre el más cercano"
    a 45–55 m destruye ese patrón y el mapa se ve sin sentido.
    """
    if len(order) < 8:
        return order
    best = list(order)
    n = len(best)
    fixes = 0

    for _ in range(passes):
        changed = False
        i = 0
        while i < n - 1:
            a = best[i]
            b = best[i + 1]
            d_ab = haversine_m(
                nodes[a].lat, nodes[a].lon,
                nodes[b].lat, nodes[b].lon,
            )
            if d_ab <= max_jump_m:
                i += 1
                continue

            j_end = min(n, i + 2 + look_ahead)
            best_j = None
            best_d = d_ab
            for j in range(i + 2, j_end):
                d = haversine_m(
                    nodes[a].lat, nodes[a].lon,
                    nodes[best[j]].lat, nodes[best[j]].lon,
                )
                if d + 15.0 < best_d:
                    best_d = d
                    best_j = j

            if best_j is not None and best_d * 1.8 < d_ab:
                node = best.pop(best_j)
                best.insert(i + 1, node)
                fixes += 1
                changed = True
                n = len(best)
                continue
            i += 1
        if not changed:
            break

    if fixes:
        logger.info(
            "🔧 prefer_nearest_ahead: %d correcciones SOLO saltos largos (umbral %.0f m)",
            fixes, max_jump_m,
        )
    return best






def finish_block_before_leave(
    order: List[int],
    nodes: List[Node],
    leave_m: float = 75.0,
    radius_m: float = 70.0,
    max_pull: int = 18,
    passes: int = 5,
) -> List[int]:
    """
    Si el siguiente salto sale del bloque (A→B > leave_m), jala hacia adelante
    TODOS los medidores que quedan más adelante en la secuencia pero están
    cerca de A (≤ radius_m). Así se termina la manzana/calle antes de irse
    y no se regresa después (como en campo: Tabasco→Durango→Campeche→Tichas).
    """
    if len(order) < 10:
        return order
    best = list(order)
    total_pull = 0
    for _ in range(passes):
        changed = False
        i = 0
        while i < len(best) - 1:
            a = best[i]
            b = best[i + 1]
            d_ab = haversine_m(
                nodes[a].lat, nodes[a].lon,
                nodes[b].lat, nodes[b].lon,
            )
            if d_ab < leave_m:
                i += 1
                continue
            # Buscar más adelante puntos cercanos a A (o al centro del tramo local)
            near_js = []
            j_end = min(len(best), i + 2 + 120)
            for j in range(i + 2, j_end):
                d = haversine_m(
                    nodes[a].lat, nodes[a].lon,
                    nodes[best[j]].lat, nodes[best[j]].lon,
                )
                if d <= radius_m:
                    near_js.append((d, j))
            if not near_js:
                i += 1
                continue
            near_js.sort()  # más cercanos primero
            # Insertar en orden de cercanía justo después de i
            pulled = 0
            # j indices se invalidan al ir sacando; trabajar de atrás hacia adelante
            # pero reinsertar al frente en orden de distancia
            to_move = []
            used = set()
            for d, j in near_js:
                if j in used or pulled >= max_pull:
                    continue
                to_move.append(best[j])
                used.add(j)
                pulled += 1
            if not to_move:
                i += 1
                continue
            # Quitar de atrás hacia adelante para no romper índices
            for j in sorted(used, reverse=True):
                best.pop(j)
            # Insertar después de i
            for k, node in enumerate(to_move):
                best.insert(i + 1 + k, node)
            total_pull += pulled
            changed = True
            i += 1 + pulled
        if not changed:
            break
    if total_pull:
        logger.info(
            "🔧 finish_block_before_leave: %d medidores jalados al bloque (leave>%.0fm radio %.0fm)",
            total_pull, leave_m, radius_m,
        )
    return best


def no_return_to_visited(
    order: List[int],
    nodes: List[Node],
    cell_m: float = 90.0,
    passes: int = 3,
) -> List[int]:
    """
    Si la ruta ya salió de una celda geográfica y más tarde regresa a ella,
    mueve esos puntos de regreso hacia la primera visita a esa celda.
    Evita: recorrer una calle, irse lejos, y volver a la misma calle.
    """
    if len(order) < 12:
        return order
    best = list(order)
    lat0 = sum(nodes[i].lat for i in best) / len(best)
    lon0 = sum(nodes[i].lon for i in best) / len(best)

    def cell_of(idx_node):
        x, y = _project_xy_m(lat0, lon0, nodes[idx_node].lat, nodes[idx_node].lon)
        return (int(x // cell_m), int(y // cell_m))

    moved = 0
    for _ in range(passes):
        first_seen = {}
        for pos, ni in enumerate(best):
            c = cell_of(ni)
            if c not in first_seen:
                first_seen[c] = pos

        # puntos que reaparecen en celdas ya abandonadas
        to_relocate = []  # (pos, node, target_pos)
        last_cell = None
        left_cells = set()
        for pos, ni in enumerate(best):
            c = cell_of(ni)
            if last_cell is not None and c != last_cell:
                left_cells.add(last_cell)
            if c in left_cells and first_seen.get(c, pos) < pos - 3:
                # regreso a celda ya visitada y abandonada
                target = first_seen[c]
                # insertar cerca del final del primer tramo en esa celda
                # buscar última posición consecutiva en esa celda desde first_seen
                t = target
                while t + 1 < pos and cell_of(best[t + 1]) == c:
                    t += 1
                to_relocate.append((pos, ni, t + 1))
            last_cell = c

        if not to_relocate:
            break
        # aplicar de atrás hacia adelante
        for pos, ni, target in sorted(to_relocate, key=lambda x: -x[0]):
            if pos >= len(best) or best[pos] != ni:
                continue
            if target > pos:
                continue
            best.pop(pos)
            if target > pos:
                target -= 0
            # ajustar target si pos < target no aplica
            ins = target if target <= pos else target - 1
            ins = max(0, min(ins, len(best)))
            best.insert(ins, ni)
            moved += 1
            # rebuild first_seen next pass
        # rebuild
        first_seen = {}
        for pos, ni in enumerate(best):
            c = cell_of(ni)
            if c not in first_seen:
                first_seen[c] = pos
    if moved:
        logger.info("🔧 no_return_to_visited: %d puntos reubicados (celda %.0fm)", moved, cell_m)
    return best


def fill_skipped_neighbors(
    order: List[int],
    nodes: List[Node],
    radius_m: float = 55.0,
    look_ahead: int = 40,
    passes: int = 6,
) -> List[int]:
    """
    Corrige: pasar junto a un medidor, seguir de largo y regresar después.
    Si A→B y más adelante hay C con dist(A,C) ≤ radius y claramente más cerca
    que B, C se inserta justo después de A.
    """
    if len(order) < 8:
        return order
    best = list(order)
    fixes = 0
    for _ in range(passes):
        changed = False
        n = len(best)
        i = 0
        while i < n - 1:
            a = best[i]
            b = best[i + 1]
            d_ab = haversine_m(
                nodes[a].lat, nodes[a].lon,
                nodes[b].lat, nodes[b].lon,
            )
            j_end = min(n, i + 2 + look_ahead)
            best_j = None
            best_d = d_ab
            for j in range(i + 2, j_end):
                d = haversine_m(
                    nodes[a].lat, nodes[a].lon,
                    nodes[best[j]].lat, nodes[best[j]].lon,
                )
                if d > radius_m:
                    continue
                if d + 6.0 < best_d:
                    best_d = d
                    best_j = j
            if best_j is not None and best_d + 8.0 < d_ab:
                node = best.pop(best_j)
                best.insert(i + 1, node)
                fixes += 1
                changed = True
                n = len(best)
                continue
            i += 1
        if not changed:
            break
    if fixes:
        logger.info(
            "🔧 fill_skipped_neighbors: %d medidores recuperados (radio %.0f m)",
            fixes, radius_m,
        )
    return best


def fix_orphan_spikes(
    order: List[int],
    nodes: List[Node],
    detour_thr_m: float = 70.0,
    max_fixes: int = 40,
) -> List[int]:
    """
    Si un punto hace un 'pico' (entrar y salir cuesta mucho más que saltarlo),
    lo reubica junto al vecino geográfico más cercano en el resto de la ruta.
    Ataca casos residuales tipo 253→254 o 60 descolgado de 61/63.
    """
    if len(order) < 10:
        return order
    best = list(order)
    moved = 0

    def dist_nodes(i, j):
        return haversine_m(
            nodes[best[i]].lat, nodes[best[i]].lon,
            nodes[best[j]].lat, nodes[best[j]].lon,
        )

    for _ in range(4):
        if moved >= max_fixes:
            break
        n = len(best)
        candidates = []
        for i in range(1, n - 1):
            detour = dist_nodes(i - 1, i) + dist_nodes(i, i + 1) - dist_nodes(i - 1, i + 1)
            if detour >= detour_thr_m:
                candidates.append((detour, i))
        candidates.sort(reverse=True)
        for detour, i in candidates[:25]:
            if moved >= max_fixes:
                break
            if i < 1 or i >= len(best) - 1:
                continue
            detour = dist_nodes(i - 1, i) + dist_nodes(i, i + 1) - dist_nodes(i - 1, i + 1)
            if detour < detour_thr_m:
                continue
            node = best[i]
            rest = best[:i] + best[i + 1:]
            nearest_k = min(
                range(len(rest)),
                key=lambda k: haversine_m(
                    nodes[node].lat, nodes[node].lon,
                    nodes[rest[k]].lat, nodes[rest[k]].lon,
                ),
            )
            near_d = haversine_m(
                nodes[node].lat, nodes[node].lon,
                nodes[rest[nearest_k]].lat, nodes[rest[nearest_k]].lon,
            )
            if near_d > 90.0:
                continue
            best_pos = None
            best_extra = detour
            for pos in (nearest_k, nearest_k + 1):
                if pos < 0 or pos > len(rest):
                    continue
                cand = rest[:pos] + [node] + rest[pos:]
                # costo local en vecindario
                def local_cost(seq, center):
                    lo = max(0, center - 1)
                    hi = min(len(seq) - 1, center + 1)
                    s = 0.0
                    for a in range(lo, hi):
                        s += haversine_m(
                            nodes[seq[a]].lat, nodes[seq[a]].lon,
                            nodes[seq[a + 1]].lat, nodes[seq[a + 1]].lon,
                        )
                    return s
                # comparar: sin el punto en i vs en pos
                # usamos longitud local alrededor de pos
                c_new = local_cost(cand, pos if pos < len(cand) else len(cand) - 1)
                # si queda más cerca del vecino, aceptar
                if near_d + 15.0 < detour * 0.5 or c_new < best_extra:
                    best_extra = c_new
                    best_pos = pos
            if best_pos is None:
                continue
            best = rest[:best_pos] + [node] + rest[best_pos:]
            moved += 1
    if moved:
        logger.info("🔧 fix_orphan_spikes: %d picos reubicados (umbral %.0f m)", moved, detour_thr_m)
    return best




def local_2opt_dense(
    order: List[int],
    nodes: List[Node],
    window: int = 18,
    passes: int = 3,
) -> List[int]:
    """2-opt solo dentro de ventanas cortas (manzana), barato y con sentido de calle."""
    if len(order) < 10:
        return order
    best = list(order)
    n = len(best)
    for _ in range(passes):
        improved = False
        for i in range(n - 3):
            j_max = min(n - 1, i + window)
            for j in range(i + 2, j_max):
                a, b = best[i], best[i + 1]
                c, d = best[j], best[j + 1] if j + 1 < n else None
                d0 = haversine_m(nodes[a].lat, nodes[a].lon, nodes[b].lat, nodes[b].lon)
                if d is not None:
                    d0 += haversine_m(nodes[c].lat, nodes[c].lon, nodes[d].lat, nodes[d].lon)
                    d1 = (
                        haversine_m(nodes[a].lat, nodes[a].lon, nodes[c].lat, nodes[c].lon)
                        + haversine_m(nodes[b].lat, nodes[b].lon, nodes[d].lat, nodes[d].lon)
                    )
                else:
                    continue
                if d1 + 5.0 < d0:
                    best[i + 1 : j + 1] = reversed(best[i + 1 : j + 1])
                    improved = True
        if not improved:
            break
    return best


def force_nearest_on_long_jumps(
    order: List[int],
    nodes: List[Node],
    max_jump_m: float = 120.0,
    passes: int = 4,
) -> List[int]:
    """Si A->B supera max_jump_m, busca en TODO el resto el mas cercano a A."""
    if len(order) < 8:
        return order
    best = list(order)
    fixes = 0
    for _ in range(passes):
        changed = False
        n = len(best)
        i = 0
        while i < n - 1:
            a = best[i]
            b = best[i + 1]
            d_ab = haversine_m(nodes[a].lat, nodes[a].lon, nodes[b].lat, nodes[b].lon)
            if d_ab <= max_jump_m:
                i += 1
                continue
            best_j = None
            best_d = d_ab
            for j in range(i + 2, n):
                d = haversine_m(nodes[a].lat, nodes[a].lon, nodes[best[j]].lat, nodes[best[j]].lon)
                if d + 8.0 < best_d:
                    best_d = d
                    best_j = j
            # Aceptar si mejora al menos 25 m o queda bajo el 70% del salto
            if best_j is not None and (best_d + 25.0 < d_ab or best_d < d_ab * 0.70):
                node = best.pop(best_j)
                best.insert(i + 1, node)
                fixes += 1
                changed = True
                n = len(best)
                continue
            i += 1
        if not changed:
            break
    if fixes:
        logger.info(
            "force_nearest_on_long_jumps: %d correcciones (umbral %.0f m)",
            fixes, max_jump_m,
        )
    return best


def ensure_end_near_parking(
    order: List[int],
    nodes: List[Node],
    parking: Node,
    n_tail: int = 8,
    radius_m: float = 110.0,
) -> List[int]:
    """
    Garantiza que los últimos n_tail puntos estén cerca del parking.
    Toma candidatos cercanos a P que aún no estén en el tramo final
    y los mueve al final (ordenados por distancia a P).
    """
    if len(order) < 20:
        return order
    best = list(order)
    n = len(best)
    # candidatos: dentro de radius_m de P, y no ya en la cola
    tail_start = max(0, n - n_tail)
    already_tail = set(best[tail_start:])
    cands = []
    for pos, idx in enumerate(best):
        if pos >= tail_start:
            continue
        d = haversine_m(parking.lat, parking.lon, nodes[idx].lat, nodes[idx].lon)
        if d <= radius_m:
            cands.append((d, pos, idx))
    if not cands:
        return best
    cands.sort(key=lambda x: x[0])
    pick = [idx for d, pos, idx in cands[:n_tail]]
    pick_set = set(pick)
    body = [i for i in best if i not in pick_set]
    # ordenar cola: del más lejano al más cercano a P (terminar en el más cerca)
    pick_sorted = sorted(
        pick,
        key=lambda i: haversine_m(
            parking.lat, parking.lon, nodes[i].lat, nodes[i].lon,
        ),
        reverse=True,
    )
    new_order = body + pick_sorted
    d_end = haversine_m(
        parking.lat, parking.lon,
        nodes[new_order[-1]].lat, nodes[new_order[-1]].lon,
    )
    logger.info(
        "🅿️ ensure_end_near_parking: cola %d pts | último a %.0f m de P",
        len(pick_sorted), d_end,
    )
    return new_order





def coalesce_local_clusters(
    order: List[int],
    nodes: List[Node],
    radius_m: float = 45.0,
    min_size: int = 3,
    max_size: int = 25,
) -> List[int]:
    """
    Si varios RPU están a ≤ radius_m entre sí pero en el orden están
    intercalados (ej. 378 junto a 447 en el mapa), los junta en un solo
    bloque contiguo ordenado por vecino más cercano.

    Radio chico a propósito: solo vecinos de la misma esquina/tramo corto,
    no toda una avenida (eso destruía el orden).
    """
    if len(order) < 12:
        return order

    n_nodes = len(nodes)
    # Grafo de vecinos cercanos
    adj: List[List[int]] = [[] for _ in range(n_nodes)]
    for i in range(n_nodes):
        for j in range(i + 1, n_nodes):
            d = haversine_m(
                nodes[i].lat, nodes[i].lon,
                nodes[j].lat, nodes[j].lon,
            )
            if d <= radius_m:
                adj[i].append(j)
                adj[j].append(i)

    # Componentes conexas
    seen = [False] * n_nodes
    clusters: List[List[int]] = []
    for i in range(n_nodes):
        if seen[i] or not adj[i]:
            continue
        stack = [i]
        seen[i] = True
        comp = []
        while stack:
            u = stack.pop()
            comp.append(u)
            for v in adj[u]:
                if not seen[v]:
                    seen[v] = True
                    stack.append(v)
        if min_size <= len(comp) <= max_size:
            clusters.append(comp)

    if not clusters:
        return order

    pos = {node: k for k, node in enumerate(order)}
    best = list(order)
    fixes = 0

    # Procesar clusters del más "intercalado" al menos
    scored = []
    for comp in clusters:
        positions = sorted(pos[c] for c in comp if c in pos)
        if len(positions) < min_size:
            continue
        span = positions[-1] - positions[0] + 1
        # intercalado si el span en el orden es mucho mayor que el tamaño
        if span > len(positions) * 2 + 3:
            scored.append((span - len(positions), comp, positions))
    scored.sort(reverse=True)

    for _, comp, positions in scored[:40]:
        # Recalcular posiciones actuales
        pos = {node: k for k, node in enumerate(best)}
        members = [c for c in comp if c in pos]
        if len(members) < min_size:
            continue
        positions = sorted(pos[c] for c in members)
        span = positions[-1] - positions[0] + 1
        if span <= len(members) * 2 + 2:
            continue  # ya están razonablemente juntos

        # Quitar miembros del orden
        member_set = set(members)
        body = [x for x in best if x not in member_set]

        # Ordenar el cluster por NN desde el miembro que estaba más al inicio
        start_member = min(members, key=lambda c: pos[c])
        cluster_order = nn_order(members, nodes, start=start_member)

        # Insertar en la posición mediana original (clamp)
        insert_at = min(positions[0], len(body))
        # Preferir insertar junto al punto de body más cercano al start_member
        if body:
            nearest_body = min(
                range(len(body)),
                key=lambda k: haversine_m(
                    nodes[start_member].lat, nodes[start_member].lon,
                    nodes[body[k]].lat, nodes[body[k]].lon,
                ),
            )
            # insertar después del vecino más cercano en body
            d_near = haversine_m(
                nodes[start_member].lat, nodes[start_member].lon,
                nodes[body[nearest_body]].lat, nodes[body[nearest_body]].lon,
            )
            if d_near <= radius_m * 2.5:
                insert_at = nearest_body + 1
            else:
                insert_at = min(positions[0], len(body))

        best = body[:insert_at] + cluster_order + body[insert_at:]
        fixes += 1

    if fixes:
        logger.info(
            "🔧 coalesce_local_clusters: %d grupos unidos (radio %.0f m)",
            fixes, radius_m,
        )
    return best


def fix_geographic_spikes(
    order: List[int],
    nodes: List[Node],
    detour_thr_m: float = 150.0,
    max_fixes: int = 40,
) -> List[int]:
    """
    Corrige picos tipo 534 (Priscila) → 535 (Consuelo 728, 400m) → 536 (Priscila).
    Si A→B→C tiene desvío grande, saca B y lo reinserta junto a su vecino
    geográfico más cercano en el resto de la ruta.
    """
    if len(order) < 6:
        return order
    best = list(order)
    fixes = 0

    def dist(i, j):
        a, b = best[i], best[j]
        return haversine_m(nodes[a].lat, nodes[a].lon, nodes[b].lat, nodes[b].lon)

    for _ in range(4):
        if fixes >= max_fixes:
            break
        n = len(best)
        spikes = []
        for i in range(1, n - 1):
            detour = dist(i - 1, i) + dist(i, i + 1) - dist(i - 1, i + 1)
            if detour >= detour_thr_m:
                spikes.append((detour, i))
        if not spikes:
            break
        spikes.sort(reverse=True)
        moved_this_pass = False
        for detour, i in spikes[:15]:
            if fixes >= max_fixes:
                break
            if i < 1 or i >= len(best) - 1:
                continue
            detour = dist(i - 1, i) + dist(i, i + 1) - dist(i - 1, i + 1)
            if detour < detour_thr_m:
                continue
            node = best[i]
            rest = best[:i] + best[i + 1:]
            # vecino geográfico más cercano en el resto
            nearest_k = min(
                range(len(rest)),
                key=lambda k: haversine_m(
                    nodes[node].lat, nodes[node].lon,
                    nodes[rest[k]].lat, nodes[rest[k]].lon,
                ),
            )
            # probar insertar antes o después del vecino
            best_pos = None
            best_extra = float("inf")
            for pos in (nearest_k, nearest_k + 1):
                if pos < 0 or pos > len(rest):
                    continue
                if pos == 0:
                    extra = haversine_m(
                        nodes[node].lat, nodes[node].lon,
                        nodes[rest[0]].lat, nodes[rest[0]].lon,
                    )
                elif pos >= len(rest):
                    extra = haversine_m(
                        nodes[rest[-1]].lat, nodes[rest[-1]].lon,
                        nodes[node].lat, nodes[node].lon,
                    )
                else:
                    extra = (
                        haversine_m(
                            nodes[rest[pos - 1]].lat, nodes[rest[pos - 1]].lon,
                            nodes[node].lat, nodes[node].lon,
                        )
                        + haversine_m(
                            nodes[node].lat, nodes[node].lon,
                            nodes[rest[pos]].lat, nodes[rest[pos]].lon,
                        )
                        - haversine_m(
                            nodes[rest[pos - 1]].lat, nodes[rest[pos - 1]].lon,
                            nodes[rest[pos]].lat, nodes[rest[pos]].lon,
                        )
                    )
                if extra < best_extra:
                    best_extra = extra
                    best_pos = pos
            if best_pos is None:
                continue
            # solo aceptar si el desvío local nuevo es mucho menor
            if best_extra + 40.0 >= detour:
                continue
            best = rest[:best_pos] + [node] + rest[best_pos:]
            fixes += 1
            moved_this_pass = True
            break  # recalcular spikes
        if not moved_this_pass:
            break

    if fixes:
        logger.info(
            "🔧 fix_geographic_spikes: %d picos reubicados (umbral desvío %.0f m)",
            fixes, detour_thr_m,
        )
    return best



def smooth_block_jumps(
    order: List[int],
    nodes: List[Node],
    jump_m: float = 55.0,
    look_ahead: int = 40,
    max_fixes: int = 120,
) -> List[int]:
    """
    Arregla brincos absurdo (diagonal por manzana vacía).
    Varias pasadas + or-opt sobre las aristas más largas.
    """
    if len(order) < 8:
        return order

    def _or_opt_pass(best, min_edge_m, window, max_fixes):
        fixes = 0
        n = len(best)
        # repetir mientras haya mejora
        for _ in range(5):
            improved = False
            # listar aristas largas
            edges = []
            for i in range(n - 1):
                d = haversine_m(
                    nodes[best[i]].lat, nodes[best[i]].lon,
                    nodes[best[i + 1]].lat, nodes[best[i + 1]].lon,
                )
                if d >= min_edge_m:
                    edges.append((d, i))
            edges.sort(reverse=True)
            for d_ab, i in edges[:80]:
                if fixes >= max_fixes:
                    break
                if i >= len(best) - 1:
                    continue
                a = best[i]
                d_ab = haversine_m(
                    nodes[a].lat, nodes[a].lon,
                    nodes[best[i + 1]].lat, nodes[best[i + 1]].lon,
                )
                if d_ab < min_edge_m:
                    continue
                j_end = min(len(best), i + 2 + window)
                best_j = None
                best_delta = 0.0
                for j in range(i + 2, j_end):
                    # insertar best[j] entre i e i+1
                    # costo actual: A-B + ... (simplificado: A-B vs A-J + J-B)
                    bj = best[j]
                    d_aj = haversine_m(
                        nodes[a].lat, nodes[a].lon,
                        nodes[bj].lat, nodes[bj].lon,
                    )
                    d_jb = haversine_m(
                        nodes[bj].lat, nodes[bj].lon,
                        nodes[best[i + 1]].lat, nodes[best[i + 1]].lon,
                    )
                    # al sacar j de su sitio, se une j-1 con j+1
                    if j + 1 < len(best):
                        d_old_left = haversine_m(
                            nodes[best[j - 1]].lat, nodes[best[j - 1]].lon,
                            nodes[bj].lat, nodes[bj].lon,
                        )
                        d_old_right = haversine_m(
                            nodes[bj].lat, nodes[bj].lon,
                            nodes[best[j + 1]].lat, nodes[best[j + 1]].lon,
                        )
                        d_new_bridge = haversine_m(
                            nodes[best[j - 1]].lat, nodes[best[j - 1]].lon,
                            nodes[best[j + 1]].lat, nodes[best[j + 1]].lon,
                        )
                    else:
                        d_old_left = haversine_m(
                            nodes[best[j - 1]].lat, nodes[best[j - 1]].lon,
                            nodes[bj].lat, nodes[bj].lon,
                        )
                        d_old_right = 0.0
                        d_new_bridge = 0.0
                    # delta: quitar A-B, poner A-J-B; quitar (j-1)-J-(j+1), poner (j-1)-(j+1)
                    delta = (d_aj + d_jb - d_ab) + (d_new_bridge - d_old_left - d_old_right)
                    if delta < best_delta - 8.0:  # mejora clara en metros
                        best_delta = delta
                        best_j = j
                if best_j is not None:
                    node = best.pop(best_j)
                    # i puede desplazarse si best_j < i? no, best_j > i+1
                    if best_j > i + 1:
                        best.insert(i + 1, node)
                    else:
                        best.insert(i + 1, node)
                    fixes += 1
                    n = len(best)
                    improved = True
                    break
            if not improved:
                break
        return best, fixes

    best = list(order)
    # Pasada fuerte: aristas >= 55 m
    best, f1 = _or_opt_pass(best, min_edge_m=55.0, window=45, max_fixes=80)
    # Pasada media
    best, f2 = _or_opt_pass(best, min_edge_m=70.0, window=30, max_fixes=40)
    # 2-opt local por distancia para quitar cruces
    best = two_opt(best, nodes, max_iter=40 if len(best) < 1000 else 25, sample_limit=100)
    best, f3 = _or_opt_pass(best, min_edge_m=60.0, window=25, max_fixes=30)
    total = f1 + f2 + f3
    if total:
        logger.info(
            "🔧 smooth/or-opt: %d movimientos (fuertes=%d medios=%d repaso=%d)",
            total, f1, f2, f3,
        )
    return best



def serpentine_order(nodes: List[Node], band_m: float = 45.0) -> List[int]:
    """
    Barrido tipo lecturista: franjas Norte→Sur; en cada franja alterna
    Oeste→Este / Este→Oeste (serpentina). Mejor sentido visual en densos.
    """
    import math
    n = len(nodes)
    if n == 0:
        return []
    if n == 1:
        return [0]
    lat0 = sum(nodes[i].lat for i in range(n)) / n
    m_per_deg_lat = 111320.0
    band_deg = band_m / m_per_deg_lat

    indexed = sorted(range(n), key=lambda i: -nodes[i].lat)
    bands: List[List[int]] = []
    cur: List[int] = []
    cur_lat = None
    for i in indexed:
        if cur_lat is None or abs(nodes[i].lat - cur_lat) <= band_deg:
            cur.append(i)
            if cur_lat is None:
                cur_lat = nodes[i].lat
            else:
                cur_lat = (cur_lat * (len(cur) - 1) + nodes[i].lat) / len(cur)
        else:
            bands.append(cur)
            cur = [i]
            cur_lat = nodes[i].lat
    if cur:
        bands.append(cur)

    order: List[int] = []
    for bi, band in enumerate(bands):
        band = sorted(band, key=lambda i: nodes[i].lon)
        if bi % 2 == 1:
            band.reverse()
        order.extend(band)
    return order


def improve_beyond_history(
    order: List[int],
    nodes: List[Node],
    dwell: float,
    ml,
    hour: int,
    max_moves: int = 40,
) -> tuple:
    """
    Busca POR QUÉ el recorrido tarda (tramos largos) y prueba acercar
    el siguiente RPU más cercano en una ventana — sin partir el día.

    Objetivo operativo: bajar de ~402 hacia ≤390 cuando las casas están
    densas y el historial trae saltos caros.
    """
    if len(order) < 8:
        t0 = segment_time_min(order, nodes, dwell, ml, hour)
        return list(order), t0, False

    n = len(order)
    best = list(order)

    def edge_m(i):
        a, b = best[i], best[i + 1]
        return haversine_m(nodes[a].lat, nodes[a].lon, nodes[b].lat, nodes[b].lon)

    # Identificar los peores tramos (los que más “cuestan” en distancia)
    edges = [(edge_m(i), i) for i in range(n - 1)]
    edges.sort(reverse=True)
    # trabajar sobre los 40 peores saltos (o menos)
    worst = [i for _, i in edges[: min(40, max(15, n // 30))]]

    window = 20 if n < 900 else 14
    changed = False

    for i in worst:
        if i >= len(best) - 1:
            continue
        d0 = edge_m(i)
        if d0 < 45.0:  # ya es corto (casas pegadas OK)
            continue
        # buscar en [i+2, i+window] un punto más cerca de best[i]
        j_end = min(len(best), i + 2 + window)
        best_j = None
        best_d = d0
        for j in range(i + 2, j_end):
            d = haversine_m(
                nodes[best[i]].lat, nodes[best[i]].lon,
                nodes[best[j]].lat, nodes[best[j]].lon,
            )
            if d + 8.0 < best_d:
                best_d = d
                best_j = j
        if best_j is None:
            continue
        # traer ese RPU justo después de i
        node = best.pop(best_j)
        best.insert(i + 1, node)
        changed = True

    # 2-opt ligero extra sobre peores zonas
    import random
    rng = random.Random(7)
    for _ in range(30 if n < 900 else 18):
        i = rng.randint(1, n - 3)
        j = rng.randint(i + 2, min(n - 1, i + window))
        a, b = best[i - 1], best[i]
        c, d = best[j - 1], best[j]
        db = (
            haversine_m(nodes[a].lat, nodes[a].lon, nodes[b].lat, nodes[b].lon)
            + haversine_m(nodes[c].lat, nodes[c].lon, nodes[d].lat, nodes[d].lon)
        )
        da = (
            haversine_m(nodes[a].lat, nodes[a].lon, nodes[c].lat, nodes[c].lon)
            + haversine_m(nodes[b].lat, nodes[b].lon, nodes[d].lat, nodes[d].lon)
        )
        if da + 5.0 < db:
            best[i:j] = reversed(best[i:j])
            changed = True

    if not changed:
        t0 = segment_time_min(order, nodes, dwell, ml, hour)
        return list(order), t0, False

    t_start = segment_time_min(order, nodes, dwell, ml, hour)
    t_after = segment_time_min(best, nodes, dwell, ml, hour)
    # aceptar si baja tiempo O si baja mucho distancia con tiempo casi igual
    km0 = path_length_km(order, nodes)
    km1 = path_length_km(best, nodes)
    if t_after + 0.2 < t_start or (km1 + 0.15 < km0 and t_after <= t_start + 1.5):
        return best, min(t_after, t_start) if t_after > t_start else t_after, True
    return list(order), t_start, False


def count_long_jumps(order: List[int], nodes: List[Node], thr_m: float = 80.0) -> int:
    """Cuántos tramos consecutivos superan thr_m (saltos raros)."""
    if len(order) < 2:
        return 0
    c = 0
    for a, b in zip(order, order[1:]):
        d = haversine_m(nodes[a].lat, nodes[a].lon, nodes[b].lat, nodes[b].lon)
        if d > thr_m:
            c += 1
    return c


def path_length_km(order: List[int], nodes: List[Node]) -> float:
    """Distancia total del orden (rápida, sin ML)."""
    if len(order) < 2:
        return 0.0
    s = 0.0
    for a, b in zip(order, order[1:]):
        s += haversine_km(
            nodes[a].lat, nodes[a].lon,
            nodes[b].lat, nodes[b].lon,
        )
    return s


def two_opt_ml(
    order: List[int],
    nodes: List[Node],
    dwell: float,
    ml,
    hour: int,
    max_iter: int = 8,
) -> List[int]:
    """
    2-opt guiado por ML pero BARATO:
    - primero mejora por distancia (2-opt normal)
    - solo prueba un puñado de cruces candidatos con score ML
    En n grandes casi no se usa (ver optimize).
    """
    if len(order) < 4:
        return order
    n = len(order)
    # base: 2-opt distancia ya aplicado afuera
    best = list(order)
    if n > 500:
        return best  # demasiado caro

    best_t = segment_time_min(best, nodes, dwell, ml, hour)
    # muestrear ~40 pares (i,j) en vez de todos
    import random
    rng = random.Random(42)
    tries = 0
    max_tries = min(60, max_iter * 8)
    while tries < max_tries:
        tries += 1
        i = rng.randint(1, n - 3)
        j = rng.randint(i + 2, min(n - 1, i + 40))
        cand = best[:i] + list(reversed(best[i:j])) + best[j:]
        # filtro rápido por distancia
        if path_length_km(cand, nodes) > path_length_km(best, nodes) * 1.02:
            continue
        t = segment_time_min(cand, nodes, dwell, ml, hour)
        if t + 0.2 < best_t:
            best = cand
            best_t = t
    return best


def three_opt_light(
    order: List[int],
    nodes: List[Node],
    max_moves: int = 40,
) -> List[int]:
    """
    3-opt ligero: toma un segmento y lo reinserta en otra posición
    (or-opt estilo) — genera órdenes que no son solo 2-opt del historial.
    """
    if len(order) < 6:
        return order
    best = list(order)
    n = len(best)
    moves = 0
    # probar segmentos cortos
    for seg_len in (2, 3, 4):
        for i in range(0, n - seg_len):
            if moves >= max_moves:
                return best
            seg = best[i:i + seg_len]
            rest = best[:i] + best[i + seg_len:]
            # costo actual del hueco
            def path_len(seq: List[int]) -> float:
                if len(seq) < 2:
                    return 0.0
                s = 0.0
                for a, b in zip(seq, seq[1:]):
                    s += haversine_km(
                        nodes[a].lat, nodes[a].lon,
                        nodes[b].lat, nodes[b].lon,
                    )
                return s

            base = path_len(best)
            for pos in range(0, len(rest) + 1):
                if pos == i:
                    continue
                cand = rest[:pos] + seg + rest[pos:]
                if path_len(cand) + 1e-6 < base:
                    best = cand
                    base = path_len(cand)
                    moves += 1
                    break
    return best


def zone_order(nodes: List[Node], n_zones: Optional[int] = None) -> List[int]:
    """
    Parte el día en zonas (K-Means), ordena cada zona con NN+2opt,
    y conecta zonas de oeste a este. Orden nuevo, no copia de ningún mes.
    """
    num = len(nodes)
    if num == 0:
        return []
    if num <= 40:
        return two_opt(nn_order(list(range(num)), nodes), nodes, max_iter=60)

    if n_zones is None:
        n_zones = max(4, min(16, (num + 99) // 100))
    points = np.array([[n.lat, n.lon] for n in nodes])
    kmeans = KMeans(n_clusters=n_zones, random_state=42, n_init=8)
    labels = kmeans.fit_predict(points)

    buckets: List[List[int]] = [[] for _ in range(n_zones)]
    for i, lab in enumerate(labels):
        buckets[lab].append(i)

    # ordenar zonas por longitud (barrido oeste→este)
    zone_meta = []
    for idxs in buckets:
        if not idxs:
            continue
        avg_lon = sum(nodes[i].lon for i in idxs) / len(idxs)
        avg_lat = sum(nodes[i].lat for i in idxs) / len(idxs)
        zone_meta.append((avg_lon, avg_lat, idxs))
    zone_meta.sort(key=lambda x: (x[0], x[1]))

    ordered: List[int] = []
    for _, _, idxs in zone_meta:
        local = nn_order(idxs, nodes)
        local = two_opt(local, nodes, max_iter=20 if num > 500 else 40, sample_limit=60)
        if ordered and local:
            last = ordered[-1]
            best_k = min(
                range(len(local)),
                key=lambda k: haversine_km(
                    nodes[last].lat, nodes[last].lon,
                    nodes[local[k]].lat, nodes[local[k]].lon,
                ),
            )
            local = local[best_k:] + local[:best_k]
        ordered.extend(local)
    return two_opt(ordered, nodes, max_iter=15 if num > 500 else 30, sample_limit=80)


def geographic_order(nodes: List[Node]) -> List[int]:
    """Barrido por clusters (versión estable que daba ~375 min en Praderas)."""
    num = len(nodes)
    if num == 0:
        return []
    if num <= 30:
        return two_opt(nn_order(list(range(num)), nodes), nodes, max_iter=60)

    points = np.array([[n.lat, n.lon] for n in nodes])
    # clusters moderados (no demasiados: evita saltos entre micro-zonas)
    n_clusters = max(3, min(10, (num + 199) // 200))
    kmeans = KMeans(n_clusters=n_clusters, random_state=42, n_init=8)
    labels = kmeans.fit_predict(points)

    buckets = [[] for _ in range(n_clusters)]
    for i, lab in enumerate(labels):
        buckets[lab].append(i)

    cluster_info = []
    for idxs in buckets:
        if not idxs:
            continue
        avg_lon = sum(nodes[i].lon for i in idxs) / len(idxs)
        cluster_info.append((avg_lon, idxs))
    cluster_info.sort(key=lambda x: x[0])

    ordered: List[int] = []
    for _, idxs in cluster_info:
        local = nn_order(idxs, nodes)
        local = two_opt(local, nodes, max_iter=40, sample_limit=80)
        if ordered and local:
            last = ordered[-1]
            best_k = min(
                range(len(local)),
                key=lambda k: haversine_km(
                    nodes[last].lat, nodes[last].lon,
                    nodes[local[k]].lat, nodes[local[k]].lon,
                ),
            )
            local = local[best_k:] + local[:best_k]
        ordered.extend(local)
    return two_opt(ordered, nodes, max_iter=30, sample_limit=100)


def order_from_history(nodes: List[Node], historial_rpu: List[str]) -> Optional[List[int]]:
    if not historial_rpu:
        return None
    rpu_to_idx: Dict[str, int] = {}
    for i, n in enumerate(nodes):
        key = str(n.rpu).strip() if n.rpu else str(n.id)
        if key not in rpu_to_idx:
            rpu_to_idx[key] = i

    ordered_idx = []
    seen = set()
    for rpu in historial_rpu:
        key = str(rpu).strip()
        if key in rpu_to_idx and rpu_to_idx[key] not in seen:
            ordered_idx.append(rpu_to_idx[key])
            seen.add(rpu_to_idx[key])

    missing = [i for i in range(len(nodes)) if i not in seen]
    if not ordered_idx and missing:
        return None
    if missing:
        # Inserción más barata de los servicios que no estaban en ese ciclo (vectorizada).
        lat0 = math.radians(float(np.mean([float(n.lat) for n in nodes])))
        X = np.array([math.radians(float(n.lon)) * math.cos(lat0) * 6371.0088 for n in nodes])
        Y = np.array([math.radians(float(n.lat)) * 6371.0088 for n in nodes])
        seq = list(ordered_idx)
        for mi in missing:
            o = np.asarray(seq)
            d = np.hypot(X[o] - X[mi], Y[o] - Y[mi])
            if len(o) == 1:
                seq.append(mi)
                continue
            edge = np.hypot(np.diff(X[o]), np.diff(Y[o]))
            cost = np.empty(len(o) + 1)
            cost[0] = d[0]
            cost[-1] = d[-1]
            cost[1:-1] = d[:-1] + d[1:] - edge
            seq.insert(int(np.argmin(cost)), mi)
        ordered_idx = seq

    return ordered_idx


def build_multistart_candidates(
    nodes: List[Node],
    ml,
    tarea: Optional[str],
    current_rpus: Optional[List[str]],
) -> List[Tuple[str, List[int], Optional[float]]]:
    """
    Candidatos: (label, order, span_min_real_o_None).
    span_min = tiempo real del Detallado (FechaHora primero→último) si es hist.
    """
    num = len(nodes)
    candidates: List[Tuple[str, List[int], Optional[float]]] = []
    seen_sig = set()

    def add(label: str, order: List[int], span_min: Optional[float] = None):
        if not order or len(order) < max(4, int(num * 0.35)):
            return
        sig = tuple(order[:15] + order[-10:])
        if sig in seen_sig:
            return
        seen_sig.add(sig)
        candidates.append((label, order, span_min))

    if ml is not None and tarea:
        try:
            hist_cands = ml.get_order_candidates(str(tarea).strip(), current_rpus=current_rpus)
            for hc in (hist_cands or [])[:3]:
                ho = order_from_history(nodes, hc["orden_rpu"])
                if ho:
                    sp = hc.get("span_min")
                    try:
                        sp = float(sp) if sp is not None else None
                    except Exception:
                        sp = None
                    # escalar span si cambió el número de RPU vs historial
                    n_hist = len(hc.get("orden_rpu") or [])
                    if sp is not None and n_hist > 50:
                        sp = sp * (len(ho) / float(n_hist))
                    add(hc.get("label") or "hist", ho, sp)
        except Exception as e:
            logger.warning("get_order_candidates: %s", e)

    add("geographic", geographic_order(nodes), None)

    if num >= 400:
        add("serpentine", serpentine_order(nodes, band_m=40.0 if num >= 900 else 50.0), None)

    if 200 <= num < 900:
        add("zones", zone_order(nodes, n_zones=max(4, min(8, num // 120))), None)

    if not candidates:
        add("geographic", geographic_order(nodes), None)
    return candidates


# ---------- Tiempos ----------

# Perfil activo de la petición en curso (urbana | disperso). Lo fija /optimize.
# Antes el modelo "disperso" nunca se usaba porque no se le pasaba el perfil al predecir.
_ACTIVE_PROFILE: "contextvars.ContextVar[str]" = contextvars.ContextVar("cfe_perfil", default="urbana")
_LEG_TABLES: Dict[Tuple, np.ndarray] = {}
_LEG_TABLE_MAX_M = 2500


def _heuristic_leg_seconds_vec(dist_m) -> np.ndarray:
    """Misma fórmula de respaldo de siempre, vectorizada."""
    d = np.asarray(dist_m, dtype=float)
    return np.where(
        d <= 15, 11.0,
        np.where(
            d <= 40, 14.0 + (d - 15) * 0.35,
            np.where(
                d <= 80, 22.0 + (d - 40) * 0.55,
                np.where(d <= 200, 45.0 + (d - 80) * 0.9, 80.0 + (d - 200) / 1000.0 * 90.0),
            ),
        ),
    )


def _ml_model_and_cols(ml, perfil: str):
    if ml is None:
        return None, None
    try:
        model = ml._model_for(perfil)
        cols = list(getattr(ml, "feature_columns", None) or [])
        if model is None or not cols:
            return None, None
        # Predecir en un solo hilo: con n_jobs=-1 cada llamada abre y cierra hilos (~0.1 s por llamada)
        # y una ruta hace decenas de llamadas pequeñas.
        if getattr(model, "n_jobs", None) not in (None, 1):
            try:
                model.n_jobs = 1
            except Exception:
                pass
        return model, cols
    except Exception:
        return None, None


def _ml_predict_legs(
    ml,
    perfil: str,
    dist_m,
    hour=10,
    density_50m=6,
    density_100m=10,
    has_anomalia=0,
    is_manual=0,
) -> np.ndarray:
    """
    Segundos por tramo para MUCHOS tramos de una sola vez (una sola llamada al Random Forest).
    Antes se llamaba al modelo tramo por tramo (miles de veces por petición = minutos).
    """
    dist = np.asarray(dist_m, dtype=float)
    n = len(dist)
    if n == 0:
        return np.zeros(0)
    model, cols = _ml_model_and_cols(ml, perfil)
    if model is None:
        return _heuristic_leg_seconds_vec(dist)
    try:
        import pandas as pd

        def _b(v, dtype=float):
            return np.broadcast_to(np.asarray(v, dtype=dtype), (n,)).copy()

        hr = np.floor(_b(hour)).astype(int)
        feats = {
            "dist_m": dist,
            "log_dist_m": np.log1p(np.maximum(dist, 0.0)),
            "is_walk": (dist <= 80.0).astype(int),
            "hour": hr,
            "is_morning": (hr < 12).astype(int),
            "has_anomalia": _b(has_anomalia, int),
            "is_manual": _b(is_manual, int),
            "density_50m": _b(density_50m, int),
            "density_100m": _b(density_100m, int),
        }
        X = pd.DataFrame({c: feats.get(c, np.zeros(n)) for c in cols})
        pred = np.asarray(model.predict(X), dtype=float)
        cap = 900.0 if perfil == "disperso" else 600.0
        return np.clip(pred, 4.0, cap)
    except Exception as e:
        logger.warning("predicción por lotes falló, uso fórmula de respaldo: %s", e)
        return _heuristic_leg_seconds_vec(dist)


def _leg_table(ml, perfil, hour, has_anomalia, is_manual, d50, d100) -> np.ndarray:
    """Tabla segundos-por-metro (0..2500 m) precalculada: cada consulta posterior es O(1)."""
    key = (id(ml), perfil, int(hour), int(has_anomalia), int(is_manual), int(d50), int(d100))
    tab = _LEG_TABLES.get(key)
    if tab is None:
        dists = np.arange(0, _LEG_TABLE_MAX_M + 1, 1.0)
        tab = _ml_predict_legs(ml, perfil, dists, hour, d50, d100, has_anomalia, is_manual)
        _LEG_TABLES[key] = tab
    return tab


def predict_leg_seconds(
    dist_m: float,
    ml,
    hour: int = 10,
    has_anomalia: int = 0,
    is_manual: int = 0,
    density_50m: int = 6,
) -> float:
    if ml is None:
        return float(_heuristic_leg_seconds_vec(dist_m))
    try:
        perfil = _ACTIVE_PROFILE.get()
        tab = _leg_table(
            ml, perfil, hour, has_anomalia, is_manual,
            density_50m, max(density_50m, density_50m + 4),
        )
        d = max(0.0, float(dist_m))
        if d >= _LEG_TABLE_MAX_M:
            return float(tab[-1] + (d - _LEG_TABLE_MAX_M) / 1000.0 * 90.0)
        return float(np.interp(d, np.arange(len(tab)), tab))
    except Exception:
        return float(_heuristic_leg_seconds_vec(dist_m))


def segment_time_min(
    seq: List[int],
    nodes: List[Node],
    dwell_min: float,
    ml,
    hour: int,
) -> float:
    """Tiempo total de una secuencia.
    Nota: el dwell ya incluye la lectura; el leg ML es movimiento entre RPUs.
    No sumamos dwell + leg completo dos veces: el modelo históricamente
    ya ve delta entre FechaHora (lectura+movimiento). Usamos dwell solo
    como piso suave cuando dist~0.
    """
    if not seq:
        return 0.0
    n = len(seq)
    # Piso: n * mediana (dwell) — el modelo de tramo ya aporta el resto
    total_sec = 0.0
    for k in range(1, n):
        a, b = seq[k - 1], seq[k]
        dist = haversine_m(nodes[a].lat, nodes[a].lon, nodes[b].lat, nodes[b].lon)
        leg = predict_leg_seconds(dist, ml, hour=hour)
        # si el modelo da muy poco, no bajar del dwell histórico
        total_sec += max(leg, dwell_min * 60.0 * 0.85)
    # primera lectura
    total_sec += max(dwell_min * 60.0, 8.0)
    # regreso ligero al parking (no cuenta como jornada completa de lectura)
    if n >= 2:
        a, b = seq[-1], seq[0]
        dist = haversine_m(nodes[a].lat, nodes[a].lon, nodes[b].lat, nodes[b].lon)
        total_sec += predict_leg_seconds(dist, ml, hour=hour) * 0.55
    return (total_sec / 60.0) * 1.02


def pack_days(
    ordered: List[int],
    nodes: List[Node],
    dwell_min: float,
    max_min: float,
    ml,
    hour: int,
    force_single_day: bool = False,
) -> List[List[int]]:
    """Empaquetado greedy. Si force_single_day=True, devuelve un solo día."""
    if not ordered:
        return []

    if force_single_day:
        return [list(ordered)]

    days: List[List[int]] = []
    current: List[int] = []
    t = 0.0

    for idx in ordered:
        if not current:
            current = [idx]
            t = dwell_min
            continue

        dist = haversine_m(
            nodes[current[-1]].lat, nodes[current[-1]].lon,
            nodes[idx].lat, nodes[idx].lon,
        )
        leg_min = max(
            predict_leg_seconds(dist, ml, hour=hour) / 60.0,
            dwell_min * 0.85,
        )
        extra = leg_min

        back = haversine_m(
            nodes[idx].lat, nodes[idx].lon,
            nodes[current[0]].lat, nodes[current[0]].lon,
        )
        back_min = predict_leg_seconds(back, ml, hour=hour) / 60.0 * 0.55

        if t + extra + back_min <= max_min:
            current.append(idx)
            t += extra
        else:
            days.append(current)
            current = [idx]
            t = dwell_min

    if current:
        days.append(current)
    return days


_POBLACION: contextvars.ContextVar = contextvars.ContextVar("poblacion", default=None)

try:
    from ml_rutas.poblacion import clasificar as _clasificar_poblacion, parse_cuenta as _parse_cuenta
except Exception:  # backend corriendo desde otra carpeta
    import sys as _sys
    _sys.path.insert(0, str(BASE_DIR / "ml_rutas"))
    try:
        from poblacion import clasificar as _clasificar_poblacion, parse_cuenta as _parse_cuenta
    except Exception:
        _clasificar_poblacion = None
        _parse_cuenta = None


def classify_population(request: OptimizeRequest) -> Optional[Dict[str, Any]]:
    """Urbana / media urbana / rural con la Cuenta de cada servicio + medidores por km²."""
    if _clasificar_poblacion is None:
        return None
    seen = set()
    cuentas, lats, lons = [], [], []
    for n in request.nodes:
        k = n.rpu or (round(n.lat, 6), round(n.lon, 6))
        if k in seen:
            continue
        seen.add(k)
        cuentas.append(n.cuenta or "")
        lats.append(n.lat)
        lons.append(n.lon)
    try:
        info = _clasificar_poblacion(cuentas, lats, lons)
    except Exception as e:
        logger.warning("clasificación de población: %s", e)
        return None
    # ruta (Cuenta[:12]) más común
    rids: Dict[str, int] = {}
    for c in cuentas:
        p = _parse_cuenta(c) if _parse_cuenta else None
        if p:
            rids[p["ruta_id"]] = rids.get(p["ruta_id"], 0) + 1
    info["ruta_id"] = max(rids, key=rids.get) if rids else None
    if not info.get("zona_agencia") and request.zona_agencia:
        info["zona_agencia"] = str(request.zona_agencia).upper()
    return info


def resolve_route_profile(
    request: OptimizeRequest,
    ml=None,
) -> Tuple[str, str]:
    """
    Devuelve (tipo_ruta, perfil).
      tipo_ruta: urbana | rural | mensual
      perfil:    urbana | disperso

    Orden de fuentes:
      1) el historial de ESA ruta (Cuenta[:12]) con el tipo que trae su carpeta de Drive;
      2) el tipo de población (Cuenta 01/número/letra + medidores por km²);
      3) heurística por número de tarea (*26–*29 rurales, 69xx–79xx mensuales);
      4) búsqueda legada por tarea en el historial.
    """
    pob = classify_population(request)
    _POBLACION.set(pob)
    tipo = None
    if ml is not None and pob and pob.get("ruta_id"):
        entry = (getattr(ml, "resumen", None) or {}).get(pob["ruta_id"]) or {}
        tr = str(entry.get("tipo_ruta") or "").strip().lower()
        if tr in ("urbana", "rural", "mensual"):
            tipo = tr
    if not tipo and pob and pob.get("perfil_sugerido"):
        tipo = "rural" if pob["perfil_sugerido"] == "disperso" else "urbana"
    if not tipo and request.tarea:
        t = str(request.tarea).strip()
        try:
            n = int(re.sub(r"\D", "", t) or "0")
            if 6900 <= n <= 7999:
                tipo = "mensual"
            elif n % 100 >= 26 and n % 100 <= 29 and n >= 100:
                # 0226, 1226, 3328, 4026… rurales habituales
                tipo = "rural"
        except Exception:
            pass
    if not tipo and ml is not None and request.tarea and hasattr(ml, "resolve_tipo_ruta"):
        try:
            tipo = ml.resolve_tipo_ruta(tarea=str(request.tarea).strip())
        except Exception:
            tipo = None
    if not tipo:
        tipo = "urbana"
    perfil = "disperso" if tipo in ("rural", "mensual") else "urbana"
    if pob:
        logger.info(
            "🏘️ Población: %s (%s) | %s med/km² | tipos Cuenta %s | %s → tipo %s, perfil %s",
            pob.get("poblacion"), pob.get("motivo"), pob.get("medidores_km2"),
            pob.get("tipos_cuenta"), pob.get("zona_agencia"), tipo, perfil,
        )
    return tipo, perfil


def resolve_budget_and_dwell(
    request: OptimizeRequest,
) -> Tuple[float, float, str, Optional[Dict], float, str]:
    """
    Returns:
      budget_min, max_allowed, budget_src, prior,
      dwell_min, dwell_src
    """
    default_budget = float(request.budget_min)
    max_allowed = min(420.0, default_budget + 25.0)
    budget_src = "default"
    prior = None

    # dwell del request (si viene vacío / 0 / None → auto)
    req_dwell = request.dwell_min
    auto_dwell = req_dwell is None or (isinstance(req_dwell, (int, float)) and float(req_dwell) <= 0)
    dwell = 0.20  # fallback ~12 s
    dwell_src = "default"

    ml = get_ml()
    if ml is None or not request.tarea:
        if not auto_dwell:
            dwell = max(0.08, float(req_dwell))
            dwell_src = "usuario"
        return default_budget, max_allowed, budget_src, prior, dwell, dwell_src

    try:
        # RPU del archivo actual → elige ciclo con más solape (feb 2001 vs ago 2001)
        current_rpus = [
            str(n.rpu).strip()
            for n in request.nodes
            if getattr(n, "rpu", None)
        ] or None

        info = ml.suggested_day_budget(
            str(request.tarea).strip(),
            default=default_budget,
            current_rpus=current_rpus,
        )
        prior = info

        # --- dwell desde mediana histórica ---
        seg = info.get("seg_mediano")
        if seg is not None and float(seg) > 0:
            suggested = float(seg) / 60.0
            suggested = max(0.08, min(0.75, suggested))
            if auto_dwell:
                dwell = suggested
                dwell_src = "historial"
            else:
                dwell = max(0.08, float(req_dwell))
                dwell_src = "usuario"
        else:
            if not auto_dwell:
                dwell = max(0.08, float(req_dwell))
                dwell_src = "usuario"

        if info.get("source") != "historial":
            return default_budget, max_allowed, budget_src, prior, dwell, dwell_src

        span = info.get("historical_span_min")
        if span is None:
            return default_budget, max_allowed, budget_src, prior, dwell, dwell_src

        span = float(span)
        if span <= 420:
            budget = span
            max_allowed = min(450.0, max(span * 1.08, 420.0))
            budget_src = "historial"
        elif span < 280:
            budget = default_budget
            max_allowed = min(420.0, default_budget + 20)
            budget_src = "historial_corto"
        else:
            budget = span
            max_allowed = min(480.0, span * 1.05)
            budget_src = "historial_largo"

        logger.info(
            "🧠 Budget ML tarea=%s → %.0f min (max %.0f) | span=%.0f | dwell=%.3f (%s) | "
            "coverage=%.0f%% overlap=%s | orden_hist=%s | file=%s",
            request.tarea, budget, max_allowed, span, dwell, dwell_src,
            100 * (info.get("coverage") or 0), info.get("overlap_rpu"),
            info.get("use_orden_historico"), info.get("source_file"),
        )
        return budget, max_allowed, budget_src, prior, dwell, dwell_src
    except Exception as e:
        logger.warning("ML budget/dwell error: %s", e)
        if not auto_dwell:
            dwell = max(0.08, float(req_dwell))
            dwell_src = "usuario"
        return default_budget, max_allowed, budget_src, prior, dwell, dwell_src


def find_central_parking(nodes_subset: List[Node]) -> Node:
    """Fallback: RPU más cercano al centroide."""
    if not nodes_subset:
        raise ValueError("empty")
    if len(nodes_subset) <= 6:
        return nodes_subset[0]
    avg_lat = sum(n.lat for n in nodes_subset) / len(nodes_subset)
    avg_lon = sum(n.lon for n in nodes_subset) / len(nodes_subset)
    return min(
        nodes_subset,
        key=lambda n: haversine_km(avg_lat, avg_lon, n.lat, n.lon),
    )


def find_medoid_parking(
    nodes_subset: List[Node],
    max_candidates: int = 48,
) -> Node:
    """
    Elige un RPU real como punto de camioneta (medoid aproximado).
    Minimiza la suma de distancias a todos los puntos del día → el regreso
    y el inicio del recorrido quedan más razonables que un centroide puro.
    """
    n = len(nodes_subset)
    if n == 0:
        raise ValueError("empty")
    if n <= 8:
        return nodes_subset[0]
    if n <= max_candidates:
        cand_idx = list(range(n))
    else:
        # muestreo uniforme + el más cercano al centroide
        step = max(1, n // max_candidates)
        cand_idx = list(range(0, n, step))[:max_candidates]
        center = find_central_parking(nodes_subset)
        # asegurar que el centroide-nearest esté en candidatos
        try:
            ci = nodes_subset.index(center)
            if ci not in cand_idx:
                cand_idx.append(ci)
        except ValueError:
            pass

    best_i = cand_idx[0]
    best_cost = float("inf")
    for i in cand_idx:
        pi = nodes_subset[i]
        cost = 0.0
        for j, nj in enumerate(nodes_subset):
            if i == j:
                continue
            cost += haversine_m(pi.lat, pi.lon, nj.lat, nj.lon)
            # early exit ligero
            if cost >= best_cost:
                break
        if cost < best_cost:
            best_cost = cost
            best_i = i
    return nodes_subset[best_i]


def resolve_user_parking(
    nodes: List[Node],
    parking_lat: Optional[float],
    parking_lon: Optional[float],
    parking_rpu: Optional[str] = None,
) -> Optional[Node]:
    """
    Resuelve el parking elegido por el usuario a un Node real.
    Prioridad: RPU exacto → punto más cercano a lat/lon.
    """
    if not nodes:
        return None
    if parking_rpu:
        key = str(parking_rpu).strip()
        for n in nodes:
            if n.rpu and str(n.rpu).strip() == key:
                return n
    if parking_lat is None or parking_lon is None:
        return None
    try:
        la, lo = float(parking_lat), float(parking_lon)
    except Exception:
        return None
    return min(
        nodes,
        key=lambda n: haversine_m(la, lo, n.lat, n.lon),
    )


def rotate_order_near_parking(
    day_order: List[int],
    nodes: List[Node],
    parking: Node,
) -> List[int]:
    """
    Solo rota para que el recorrido EMPIECE en el RPU más cercano a la camioneta.
    Opcional: mueve 4–8 puntos realmente junto a P (≤90 m) al final, sin tocar el resto.
    No reordena manzanas ni calles: eso lo hace el candidato ganador + pulido suave.
    """
    if not day_order or len(day_order) < 6:
        return list(day_order)

    order = list(day_order)
    n = len(order)

    # 1) Rotar: el más cercano a P queda al inicio
    best_k = min(
        range(n),
        key=lambda k: haversine_m(
            parking.lat, parking.lon,
            nodes[order[k]].lat, nodes[order[k]].lon,
        ),
    )
    if best_k:
        order = order[best_k:] + order[:best_k]

    # 2) Cola corta cerca de P (máx 8 pts a ≤90 m), sin vaciar el medio
    max_tail = max(4, min(8, n // 80))
    near_pos = []
    for pos, idx in enumerate(order):
        d = haversine_m(parking.lat, parking.lon, nodes[idx].lat, nodes[idx].lon)
        if d <= 90.0:
            near_pos.append((pos, idx, d))
    if len(near_pos) < 3:
        logger.info(
            "🅿️ rotate parking: inicio a %.0f m del medoid | sin cola extra",
            haversine_m(
                parking.lat, parking.lon,
                nodes[order[0]].lat, nodes[order[0]].lon,
            ),
        )
        return order

    # Los más cercanos a P, pero NO quitar los primeros (ya son el inicio)
    # Solo candidatos que estén en el 40%–95% del recorrido
    lo = max(2, int(n * 0.15))
    hi = max(lo + 1, int(n * 0.95))
    candidates = [(pos, idx, d) for pos, idx, d in near_pos if lo <= pos < hi]
    candidates.sort(key=lambda x: x[2])
    tail_idx = [idx for pos, idx, d in candidates[:max_tail]]
    if len(tail_idx) < 2:
        return order

    tail_set = set(tail_idx)
    body = [i for i in order if i not in tail_set]
    # mantener orden relativo de la cola según el recorrido original
    tail = [i for i in order if i in tail_set]
    new_order = body + tail

    d0 = haversine_m(
        parking.lat, parking.lon,
        nodes[new_order[0]].lat, nodes[new_order[0]].lon,
    )
    logger.info(
        "🅿️ rotate parking: inicio a %.0f m | cola %d pts cerca de P",
        d0, len(tail),
    )
    return new_order


def segment_time_min_with_parking(
    seq: List[int],
    nodes: List[Node],
    dwell_min: float,
    ml,
    hour: int,
    parking: Optional[Node] = None,
) -> float:
    """Como segment_time_min pero el regreso es al parking (no al primer RPU)."""
    if not seq:
        return 0.0
    n = len(seq)
    total_sec = max(dwell_min * 60.0, 8.0)
    for k in range(1, n):
        a, b = seq[k - 1], seq[k]
        dist = haversine_m(nodes[a].lat, nodes[a].lon, nodes[b].lat, nodes[b].lon)
        leg = predict_leg_seconds(dist, ml, hour=hour)
        total_sec += max(leg, dwell_min * 60.0 * 0.85)
    # ida desde parking al primero + regreso del último a parking
    if parking is not None:
        first, last = nodes[seq[0]], nodes[seq[-1]]
        d_go = haversine_m(parking.lat, parking.lon, first.lat, first.lon)
        d_back = haversine_m(last.lat, last.lon, parking.lat, parking.lon)
        total_sec += predict_leg_seconds(d_go, ml, hour=hour) * 0.5
        total_sec += predict_leg_seconds(d_back, ml, hour=hour) * 0.55
    elif n >= 2:
        a, b = seq[-1], seq[0]
        dist = haversine_m(nodes[a].lat, nodes[a].lon, nodes[b].lat, nodes[b].lon)
        total_sec += predict_leg_seconds(dist, ml, hour=hour) * 0.55
    return (total_sec / 60.0) * 1.02


# ============================================================
# ORDEN POR CALLES (rutas urbanas)
# Regla de campo: si el lecturista entra a una calle, toma TODOS los
# servicios de esa calle de una sola pasada y hasta que termina no sale.
# Las calles se infieren de los propios puntos (alineaciones en la
# cuadrícula), y después se resuelve el orden de las calles (TSP sobre
# calles completas, con inicio y fin en el parking).
# ============================================================

import heapq
import random

from sklearn.neighbors import NearestNeighbors, KDTree
from sklearn.cluster import DBSCAN

TOUR_MAX_TRIES = 6              # arranques del ordenamiento de calles (antes: los que cupieran en 1.5 s)
REFINE_PASS_CAP = 6             # pasadas de mejora del orden de los lecturistas (antes: por tiempo)
SAFETY_TIME_S = 60.0            # seguro de tiempo; normalmente terminan por número de pasadas
STREET_BAND_M = 15.0       # semiancho de banda: cubre ambas aceras de una calle
STREET_GAP_M = 25        # hueco máximo (a lo largo) dentro de una misma calle
ONE_SIDE_AT_A_TIME = False  # True = en cada calle primero un lado y luego el otro (camina ~30% más); False = zigzag libre dentro de la calle
STREET_CROSS_PENALTY_M = 30.0  # cruzar la calle (de una banqueta a la de enfrente) cuesta esto de más
STREET_MIN_PTS = 3         # mínimo de servicios para considerar "calle"
STREET_ORPHAN_M = 28.0     # distancia máx. de un servicio suelto a una calle para absorberlo


def _nodes_xy(nodes):
    """Coordenadas planas en metros (equirectangular) de una lista de Node."""
    lat = np.array([float(n.lat) for n in nodes], dtype=float)
    lon = np.array([float(n.lon) for n in nodes], dtype=float)
    lat0, lon0 = lat.mean(), lon.mean()
    R = 6371008.8
    x = np.radians(lon - lon0) * math.cos(math.radians(lat0)) * R
    y = np.radians(lat - lat0) * R
    return np.column_stack([x, y])


def detect_grid_angle(xy):
    """
    Ángulo dominante de las calles (módulo 90°) a partir de los vectores
    entre cada servicio y sus vecinos más cercanos. Devuelve (ángulo_rad, fuerza 0..1).
    """
    n = len(xy)
    if n < 8:
        return 0.0, 0.0
    k = min(5, n - 1)
    nn = NearestNeighbors(n_neighbors=k + 1).fit(xy)
    dist, ind = nn.kneighbors(xy)
    vec = xy[ind[:, 1:]] - xy[:, None, :]
    d = dist[:, 1:]
    mask = (d > 4.0) & (d < 70.0)
    if not mask.any():
        return 0.0, 0.0
    ang = np.arctan2(vec[..., 1], vec[..., 0])
    w = mask.astype(float)
    z = (w * np.exp(4j * ang)).sum()
    return float(np.angle(z) / 4.0), float(abs(z) / w.sum())


def _fit_line(P):
    """Recta por mínimos cuadrados (PCA): centroide y dirección unitaria."""
    m = P.mean(axis=0)
    if len(P) < 2:
        return m, np.array([1.0, 0.0])
    C = np.cov((P - m).T)
    w, v = np.linalg.eigh(C)
    dvec = v[:, int(np.argmax(w))]
    return m, dvec


def _longest_run(idx, t, gap):
    """Del conjunto idx (ordenado por t) devuelve la tirada contigua más numerosa (hueco <= gap)."""
    if len(idx) == 0:
        return idx
    order = np.argsort(t)
    idx = idx[order]
    ts = t[order]
    cuts = np.where(np.diff(ts) > gap)[0] + 1
    runs = np.split(np.arange(len(idx)), cuts)
    best = max(runs, key=lambda r: (len(r), ts[r[-1]] - ts[r[0]]))
    return idx[best]


def extract_street_units(uv, xy, band=STREET_BAND_M, gap=STREET_GAP_M, min_pts=STREET_MIN_PTS):
    """
    Detecta "calles" como alineaciones de servicios.
    Greedy: la alineación con más servicios libres gana; se refina con una recta
    ajustada (tolera calles ligeramente desviadas de la cuadrícula) y se repite.
    Devuelve lista de dicts {pts (índices ordenados a lo largo de la calle), m, d}.
    """
    n = len(uv)
    free = np.ones(n, dtype=bool)
    units = []

    def refine(seed_idx):
        """A partir de una tirada inicial, ajusta recta y recalcula pertenencia."""
        run = seed_idx
        for _ in range(3):
            if len(run) < 2:
                break
            m, dvec = _fit_line(xy[run])
            nvec = np.array([-dvec[1], dvec[0]])
            rel = xy - m
            s = rel @ nvec
            t = rel @ dvec
            cand = np.where(free & (np.abs(s) <= band))[0]
            if len(cand) == 0:
                break
            cand_run = _longest_run(cand, t[cand], gap)
            # que la tirada nueva contenga a la semilla (misma calle)
            if len(np.intersect1d(cand_run, seed_idx)) == 0:
                break
            if len(cand_run) == len(run) and set(cand_run.tolist()) == set(run.tolist()):
                break
            run = cand_run
        return run

    def run_for_band(o, c):
        along = uv[:, o]
        perp = uv[:, 1 - o]
        cand = np.where(free & (np.abs(perp - c) <= band))[0]
        if len(cand) < min_pts:
            return cand[:0]
        return _longest_run(cand, along[cand], gap)

    # candidatos iniciales: bandas cada 4 m en las dos orientaciones
    heap = []
    cnt = 0
    for o in (0, 1):
        perp = uv[:, 1 - o]
        for c in np.arange(perp.min() - 2.0, perp.max() + 2.0, 4.0):
            r = run_for_band(o, float(c))
            if len(r) >= min_pts:
                heapq.heappush(heap, (-len(r), cnt, o, float(c)))
                cnt += 1

    while heap:
        negs, _, o, c = heapq.heappop(heap)
        r = run_for_band(o, c)
        if len(r) < min_pts:
            continue
        if len(r) < -negs:
            # puntaje obsoleto (algunos ya se asignaron): reinsertar con el valor actual
            if heap and len(r) < -heap[0][0]:
                heapq.heappush(heap, (-len(r), cnt, o, c))
                cnt += 1
                continue
        run = refine(r)
        if len(run) < min_pts:
            run = r
        # la banda inicial debe estar libre
        run = run[free[run]]
        if len(run) < min_pts:
            continue
        m, dvec = _fit_line(xy[run])
        units.append({"pts": run.tolist(), "m": m, "d": dvec})
        free[run] = False

    # servicios sueltos -> absorberlos a la calle más cercana (si caen en su tramo)
    if units and free.any():
        for i in np.where(free)[0]:
            best_u, best_s = None, 1e18
            for ui, u in enumerate(units):
                rel = xy[i] - u["m"]
                nvec = np.array([-u["d"][1], u["d"][0]])
                s = abs(float(rel @ nvec))
                if s > STREET_ORPHAN_M or s >= best_s:
                    continue
                tt = xy[u["pts"]] @ u["d"]
                ti = float(xy[i] @ u["d"])
                if tt.min() - gap <= ti <= tt.max() + gap:
                    best_u, best_s = ui, s
            if best_u is not None:
                units[best_u]["pts"].append(int(i))
                free[i] = False

    # lo que quede: grupos pequeños por cercanía (cada grupo = una "mini-calle")
    if free.any():
        rest = np.where(free)[0]
        lab = DBSCAN(eps=35.0, min_samples=1).fit_predict(xy[rest])
        for L in np.unique(lab):
            grp = rest[lab == L]
            m, dvec = _fit_line(xy[grp])
            units.append({"pts": grp.tolist(), "m": m, "d": dvec})
            free[grp] = False

    # ordenar cada calle a lo largo de su eje
    for u in units:
        t = xy[u["pts"]] @ u["d"]
        u["pts"] = [u["pts"][k] for k in np.argsort(t, kind="stable")]
    return units


MERGE_ANGLE_DEG = 14.0     # dos pedazos con dirección parecida pueden ser la misma calle
MERGE_LATERAL_M = 16     # separación lateral máxima (acera de enfrente / calle ligeramente chueca)
MERGE_GAP_M = 120        # hueco máximo a lo largo de la calle entre pedazos
ABSORB_MAX_PTS = 8         # unidades de este tamaño o menos se absorben en una calle vecina
ABSORB_DIST_M = 28       # distancia máxima de un servicio suelto a la calle que lo absorbe


def _unit_refit(unit, xy):
    """Reajusta eje y ordena los servicios de una calle a lo largo de su eje."""
    pts = list(dict.fromkeys(unit["pts"]))
    m, dvec = _fit_line(xy[pts])
    t = (xy[pts] - m) @ dvec
    unit["pts"] = [pts[k] for k in np.argsort(t, kind="stable")]
    unit["m"], unit["d"] = m, dvec
    return unit


def merge_street_fragments(units, xy):
    """
    1) Une pedazos de una misma calle (misma dirección, casi el mismo eje, sin otra calle en medio).
    2) Absorbe servicios sueltos / grupitos (<= ABSORB_MAX_PTS) en la calle más cercana.
    Así cada calle larga se recorre completa y no quedan servicios huérfanos entre calles.
    """
    units = [dict(u) for u in units]

    def collinear(a, b):
        if len(a["pts"]) < 2 or len(b["pts"]) < 2:
            return False
        ang = math.degrees(math.acos(min(1.0, abs(float(a["d"] @ b["d"])))))
        if ang > MERGE_ANGLE_DEG:
            return False
        nv = np.array([-a["d"][1], a["d"][0]])
        # separación lateral medida punto a punto contra el eje del pedazo mayor
        big, small = (a, b) if len(a["pts"]) >= len(b["pts"]) else (b, a)
        nvb = np.array([-big["d"][1], big["d"][0]])
        lat = np.abs((xy[small["pts"]] - big["m"]) @ nvb)
        if float(np.median(lat)) > MERGE_LATERAL_M:
            return False
        ta = (xy[big["pts"]] - big["m"]) @ big["d"]
        tb = (xy[small["pts"]] - big["m"]) @ big["d"]
        gap = max(tb.min() - ta.max(), ta.min() - tb.max())
        return gap <= MERGE_GAP_M

    # 1) fusión colineal, empezando por los pedazos más grandes
    changed = True
    while changed:
        changed = False
        units.sort(key=lambda u: -len(u["pts"]))
        for i in range(len(units)):
            for j in range(i + 1, len(units)):
                if collinear(units[i], units[j]):
                    units[i]["pts"] = units[i]["pts"] + units[j]["pts"]
                    _unit_refit(units[i], xy)
                    del units[j]
                    changed = True
                    break
            if changed:
                break

    # 2) absorber grupitos chicos en la calle más cercana
    units.sort(key=lambda u: -len(u["pts"]))
    big = [u for u in units if len(u["pts"]) > ABSORB_MAX_PTS]
    small = [u for u in units if len(u["pts"]) <= ABSORB_MAX_PTS]
    if big:
        keep_small = []
        for u in small:
            best, best_d = None, 1e18
            for b in big:
                dd = np.sqrt(((xy[u["pts"]][:, None, :] - xy[b["pts"]][None, :, :]) ** 2).sum(axis=2)).min()
                if dd < best_d:
                    best, best_d = b, float(dd)
            if best is not None and best_d <= ABSORB_DIST_M:
                best["pts"] = best["pts"] + u["pts"]
            else:
                keep_small.append(u)
        for b in big:
            _unit_refit(b, xy)
        units = big + keep_small
    for u in units:
        _unit_refit(u, xy)
    return units



def _split_unit_at(unit, xy, pos_idx):
    """Parte una calle en dos tramos justo en el servicio `pos_idx` (donde está el parking)."""
    pts = unit["pts"]
    if pos_idx not in pts:
        return [unit]
    k = pts.index(pos_idx)
    if k == 0 or k == len(pts) - 1:
        return [unit]
    a = {"pts": pts[: k + 1], "m": unit["m"], "d": unit["d"], "one_side": unit.get("one_side", False)}
    b = {"pts": pts[k + 1:], "m": unit["m"], "d": unit["d"], "one_side": unit.get("one_side", False)}
    return [a, b]


def _two_opt_fixed(xy, seq, max_pass=8):
    """2-opt de un camino con extremos fijos (primero y último no se mueven)."""
    n = len(seq)
    seq = list(seq)
    if n < 4:
        return seq
    for _ in range(max_pass):
        improved = False
        for i in range(1, n - 2):
            P = xy[seq]
            a, b = P[i - 1], P[i]
            js = np.arange(i + 1, n - 1)
            c, d = P[js], P[js + 1]
            before = np.hypot(*(a - b)) + np.hypot(*(c - d).T)
            after = np.hypot(*(a - c).T) + np.hypot(*(b - d).T)
            gain = before - after
            k = int(np.argmax(gain))
            if gain[k] > 1e-6:
                j = int(js[k])
                seq[i:j + 1] = seq[i:j + 1][::-1]
                improved = True
        if not improved:
            break
    return seq


def _seq_len(xy, seq):
    if len(seq) < 2:
        return 0.0
    P = xy[seq]
    return float(np.hypot(*(P[1:] - P[:-1]).T).sum())


def _split_lanes(xy, pts, m, d):
    """
    Separa los servicios de una calle en sus dos aceras (2-means sobre el desplazamiento
    perpendicular). Devuelve etiquetas 0/1 o None si la calle es de un solo lado.
    """
    n = len(pts)
    if n < 6:
        return None
    nvec = np.array([-d[1], d[0]])
    s = (xy[pts] - m) @ nvec
    c1, c2 = float(s.min()), float(s.max())
    lab = None
    for _ in range(12):
        lab = np.abs(s - c2) < np.abs(s - c1)
        if lab.all() or (~lab).all():
            return None
        n1, n2 = float(s[~lab].mean()), float(s[lab].mean())
        if abs(n1 - c1) < 1e-3 and abs(n2 - c2) < 1e-3:
            break
        c1, c2 = n1, n2
    if (c2 - c1) < 7.0 or min(int(lab.sum()), n - int(lab.sum())) < max(3, int(0.2 * n)):
        return None
    return lab.astype(int)



def _unit_lab(xy, unit):
    """Acera (0/1) de cada servicio de la calle: por par/non del número si hay dirección; si no, por geometría."""
    pts = list(unit["pts"])
    if unit.get("one_side"):
        return None           # banqueta de una cuadra (calles reales): un solo lado
    lanes = unit.get("lanes")
    if lanes:
        lab = np.array([int(lanes.get(p, 0)) for p in pts])
        if 0 < lab.sum() < len(lab):
            return lab
    return _split_lanes(xy, pts, unit["m"], unit["d"])


# Estados de una calle (en el recorrido):
#   0 F  : de un extremo al otro (zigzag mejorado)        entra A1  sale B1
#   1 R  : lo mismo en sentido contrario                  entra B1  sale A1
#   2 LA1: ida por una acera y regreso por la otra, desde el extremo A     entra A1  sale A2
#   3 LA2: inverso de LA1                                  entra A2  sale A1
#   4 LB1: igual que LA1 pero empezando por el extremo B   entra B1  sale B2
#   5 LB2: inverso de LB1                                  entra B2  sale B1
_IN_SLOT = [0, 2, 0, 1, 2, 3]
_OUT_SLOT = [2, 0, 1, 0, 3, 2]


PROGRESS_WINDOW = 7        # un servicio solo puede moverse unas pocas posiciones respecto al avance de la calle


def _progressive_path(xy, pts, unit, window=PROGRESS_WINDOW, lane_of=None):
    """
    Recorre la calle avanzando de un extremo al otro. Parte del orden a lo largo de la calle y
    solo permite reacomodos locales (ventana corta) para alternar aceras sin retroceder.
    Cruzar a la banqueta de enfrente cuesta STREET_CROSS_PENALTY_M de más: solo se cruza cuando de
    verdad ahorra camino (no en zigzag casa por casa).
    """
    pts = list(pts)
    n = len(pts)
    if n < 4:
        return pts
    t = (xy[pts] - unit["m"]) @ unit["d"]
    seq = [pts[k] for k in np.argsort(t, kind="stable")]
    loc = {p: k for k, p in enumerate(pts)}
    Pm = xy[pts]
    Dm = np.sqrt(((Pm[:, None, :] - Pm[None, :, :]) ** 2).sum(-1))
    if lane_of:
        ln = np.array([lane_of.get(p, -1) for p in pts])
        cross = (ln[:, None] != ln[None, :]) & (ln[:, None] >= 0) & (ln[None, :] >= 0)
        Dm = Dm + STREET_CROSS_PENALTY_M * cross

    def d(a, b):
        return Dm[loc[a], loc[b]]

    for _ in range(10):
        improved = False
        # 2-opt local (reversa de tramos cortos)
        for i in range(1, n - 1):
            for j in range(i + 1, min(n - 1, i + window)):
                before = d(seq[i - 1], seq[i]) + d(seq[j], seq[j + 1])
                after = d(seq[i - 1], seq[j]) + d(seq[i], seq[j + 1])
                if after < before - 1e-6:
                    seq[i:j + 1] = seq[i:j + 1][::-1]
                    improved = True
        # or-opt local (mover 1-2 servicios unas posiciones)
        for L in (1, 2):
            i = 1
            while i + L < n:
                seg = seq[i:i + L]
                rest = seq[:i] + seq[i + L:]
                a, b = seq[i - 1], seq[i + L]
                gain = d(a, seg[0]) + d(seg[-1], b) - d(a, b)
                best_add, best_p, best_rev = 1e18, None, False
                for p in range(max(1, i - window), min(len(rest), i + window)):
                    if p == i:
                        continue
                    q, r = rest[p - 1], rest[p]
                    base = d(q, r)
                    af = d(q, seg[0]) + d(seg[-1], r) - base
                    ar = d(q, seg[-1]) + d(seg[0], r) - base
                    if af < best_add:
                        best_add, best_p, best_rev = af, p, False
                    if ar < best_add:
                        best_add, best_p, best_rev = ar, p, True
                if best_p is not None and best_add < gain - 1e-6:
                    sg = seg[::-1] if best_rev else seg
                    seq = rest[:best_p] + sg + rest[best_p:]
                    improved = True
                i += 1
        if not improved:
            break
    return seq


def _side_switches(seq, lane_of):
    """Cuántas veces se cruza a la banqueta de enfrente dentro de una calle."""
    if not lane_of:
        return 0
    c, prev = 0, None
    for p in seq:
        l = lane_of.get(p, -1)
        if l < 0:
            continue
        if prev is not None and l != prev:
            c += 1
        prev = l
    return c


def build_unit_states(xy, unit):
    """Secuencias, costo (m) y puntos de entrada/salida de cada estado posible de una calle."""
    pts = list(unit["pts"])
    # El castigo por cruzar se aplica con las calles reales (osm_calles: distancia caminando).
    # Las aceras que salen del par/non de la dirección no son confiables (1201: no bajaban los
    # cruces reales y sí alargaban la caminata), así que aquí no se castiga.
    lane_of0 = None
    f_path = _progressive_path(xy, pts, unit, lane_of=lane_of0)
    A1, B1 = pts[0], pts[-1]
    seqs = {0: f_path, 1: f_path[::-1]}
    slots = {0: A1, 1: A1, 2: B1, 3: B1}   # A1, A2, B1, B2 (A2/B2 = A1/B1 si no hay dos aceras)
    lab = _unit_lab(xy, unit)
    if lab is not None:
        lanes = ([p for p, l in zip(pts, lab) if l == 0], [p for p, l in zip(pts, lab) if l == 1])
        lane_of = {p: int(l) for p, l in zip(pts, lab)}
        X, Y = lanes[lane_of[A1]], lanes[1 - lane_of[A1]]
        Z, W = lanes[lane_of[B1]], lanes[1 - lane_of[B1]]
        seqs[2] = X + Y[::-1]
        seqs[3] = seqs[2][::-1]
        seqs[4] = Z[::-1] + W
        seqs[5] = seqs[4][::-1]
        slots[1] = Y[0]     # A2
        slots[3] = W[-1]    # B2
    cost = {s: _seq_len(xy, q) + STREET_CROSS_PENALTY_M * _side_switches(q, lane_of0) for s, q in seqs.items()}
    valid = sorted(seqs)
    if lab is not None and ONE_SIDE_AT_A_TIME:
        valid = [s for s in valid if s >= 2]   # calle con casas en ambos lados: un lado, luego el otro
    return {"seqs": seqs, "cost": cost, "slots": slots, "valid": valid}


def tour_over_units(units, xy, uv, depot_uv, grid_strength, time_budget_s=1.5, seed=7, depot_end_uv=None,
                    seed_rank=None, seed_only=False, shortcut_nodes=None,
                    node_dist=None, depot_idx=None, depot_end_idx=None, max_tries=TOUR_MAX_TRIES):
    """
    Ordena las calles completas minimizando el recorrido total a pie (dentro de las calles
    y entre ellas). Cada calle puede recorrerse de punta a punta o "de ida por una acera y
    regreso por la otra". Tour cerrado desde/hasta el depot (parking).
    Devuelve ([(unit_idx, state)], costo_total_m, info_unidades).
    """
    import time as _t
    m = len(units)
    if m == 0:
        return [], 0.0, []
    info = [build_unit_states(xy, u) for u in units]

    # nodos: 0 = depot; 1 + 4*u + slot (slot: A1, A2, B1, B2)
    P = np.zeros((4 * m + 2, 2))
    P[0] = depot_uv
    P[4 * m + 1] = depot_uv if depot_end_uv is None else depot_end_uv
    E = 4 * m + 1
    for ui, inf in enumerate(info):
        for slot in range(4):
            P[1 + 4 * ui + slot] = uv[inf["slots"][slot]]
    diff = P[:, None, :] - P[None, :, :]
    if grid_strength >= 0.25:
        D = np.abs(diff).sum(axis=2)
    else:
        D = np.sqrt((diff ** 2).sum(axis=2))
    if shortcut_nodes:
        # Atajos de los lecturistas (andador, callejón...): entre esas dos calles se puede cruzar por
        # el punto donde ellos cruzan, en lugar de rodear la cuadra.
        uof = {p: ui for ui, u in enumerate(units) for p in u["pts"]}
        for (i_, j_) in shortcut_nodes:
            ua, ub = uof.get(i_), uof.get(j_)
            if ua is None or ub is None or ua == ub:
                continue
            for (sa, pa), (sb, pb) in (((ua, i_), (ub, j_)), ((ub, j_), (ua, i_))):
                cross = float(np.hypot(*(uv[pa] - uv[pb])))
                for k1 in range(4):
                    a_ = 1 + 4 * sa + k1
                    la = float(np.hypot(*(P[a_] - uv[pa])))
                    for k2 in range(4):
                        b_ = 1 + 4 * sb + k2
                        via = la + cross + float(np.hypot(*(uv[pb] - P[b_])))
                        if via < D[a_, b_]:
                            D[a_, b_] = via
                            D[b_, a_] = via
    if node_dist is not None:
        # distancia CAMINANDO por las calles (no en línea recta atravesando manzanas)
        idx = np.full(4 * m + 2, -1, dtype=int)
        idx[0] = -1 if depot_idx is None else int(depot_idx)
        idx[E] = -1 if depot_end_idx is None else int(depot_end_idx)
        for ui, inf in enumerate(info):
            for slot in range(4):
                idx[1 + 4 * ui + slot] = inf["slots"][slot]
        okk = idx >= 0
        sub = node_dist[np.ix_(idx[okk], idx[okk])]
        Dn = D.copy()
        Dn[np.ix_(okk, okk)] = np.maximum(sub, D[np.ix_(okk, okk)] * 0.0 + sub)
        D = Dn
    D = D.tolist()
    icost = [inf["cost"] for inf in info]
    valid = [inf["valid"] for inf in info]

    def nin(u, s):
        return 1 + 4 * u + _IN_SLOT[s]

    def nout(u, s):
        return 1 + 4 * u + _OUT_SLOT[s]

    def total(seq, st):
        c = D[0][nin(seq[0], st[seq[0]])] + icost[seq[0]][st[seq[0]]]
        for a, b in zip(seq, seq[1:]):
            c += D[nout(a, st[a])][nin(b, st[b])] + icost[b][st[b]]
        return c + D[nout(seq[-1], st[seq[-1]])][E]

    def local_search(seq, st):
        n = len(seq)
        improved, passes = True, 0
        while improved and passes < 60:
            passes += 1
            improved = False
            # a) cambiar el estado de una calle (sentido / ida-y-vuelta)
            for k in range(n):
                u = seq[k]
                s0 = st[u]
                po = 0 if k == 0 else nout(seq[k - 1], st[seq[k - 1]])
                ni = E if k == n - 1 else nin(seq[k + 1], st[seq[k + 1]])
                best_s = s0
                best_c = icost[u][s0] + D[po][nin(u, s0)] + D[nout(u, s0)][ni]
                for s2 in valid[u]:
                    c = icost[u][s2] + D[po][nin(u, s2)] + D[nout(u, s2)][ni]
                    if c < best_c - 1e-6:
                        best_s, best_c = s2, c
                if best_s != s0:
                    st[u] = best_s
                    improved = True
            # b) 2-opt con inversión de calles
            for i in range(n):
                for j in range(i, n):
                    po = 0 if i == 0 else nout(seq[i - 1], st[seq[i - 1]])
                    ni = E if j == n - 1 else nin(seq[j + 1], st[seq[j + 1]])
                    ii = nin(seq[i], st[seq[i]])
                    oj = nout(seq[j], st[seq[j]])
                    if D[po][oj] + D[ii][ni] < D[po][ii] + D[oj][ni] - 1e-6:
                        seg = seq[i:j + 1][::-1]
                        for u in seg:
                            st[u] ^= 1
                        seq[i:j + 1] = seg
                        improved = True
            # c) or-opt: mover bloques de 1..3 calles (con o sin inversión)
            for L in (1, 2, 3):
                i = 0
                while i + L <= n:
                    seg = seq[i:i + L]
                    rest = seq[:i] + seq[i + L:]
                    pred = 0 if i == 0 else nout(seq[i - 1], st[seq[i - 1]])
                    succ = E if i + L == n else nin(seq[i + L], st[seq[i + L]])
                    s_in = nin(seg[0], st[seg[0]])
                    s_out = nout(seg[-1], st[seg[-1]])
                    gain = D[pred][s_in] + D[s_out][succ] - D[pred][succ]
                    best_add, best_p, best_rev = 1e18, None, False
                    for p in range(len(rest) + 1):
                        if p == i:
                            continue
                        q = 0 if p == 0 else nout(rest[p - 1], st[rest[p - 1]])
                        r = E if p == len(rest) else nin(rest[p], st[rest[p]])
                        base = D[q][r]
                        add_f = D[q][s_in] + D[s_out][r] - base
                        add_r = D[q][s_out] + D[s_in][r] - base
                        if add_f < best_add:
                            best_add, best_p, best_rev = add_f, p, False
                        if add_r < best_add:
                            best_add, best_p, best_rev = add_r, p, True
                    if best_p is not None and best_add < gain - 1e-6:
                        if best_rev:
                            seg = seg[::-1]
                            for u in seg:
                                st[u] ^= 1
                        seq[:] = rest[:best_p] + seg + rest[best_p:]
                        improved = True
                    i += 1
        return seq, st

    def greedy(rng, noise):
        remaining = set(range(m))
        seq, st = [], [0] * m
        cur = 0
        while remaining:
            opts = []
            for u in remaining:
                for s in valid[u]:
                    opts.append((D[cur][nin(u, s)] + 0.15 * icost[u][s], u, s))
            opts.sort()
            _, u, s = opts[0] if noise == 0 else opts[min(len(opts) - 1, rng.randint(0, noise))]
            seq.append(u)
            st[u] = s
            remaining.discard(u)
            cur = nout(u, s)
        return seq, st

    def seeded():
        """Arranque desde el orden en que los lecturistas han recorrido las calles (historial)."""
        seq0 = sorted(range(m), key=lambda u: seed_rank[u])
        st0 = [0] * m
        cur = 0
        for u in seq0:
            bs = min(valid[u], key=lambda s_: D[cur][nin(u, s_)] + icost[u][s_])
            st0[u] = bs
            cur = nout(u, bs)
        return seq0, st0

    rng = random.Random(seed)
    t0 = _t.time()
    best = (None, None, 1e18)
    tries = 0
    while True:
        if seed_rank is not None and tries == 0:
            seq, st = seeded()
        elif seed_rank is not None and seed_only:
            break
        else:
            seq, st = greedy(rng, 0 if tries == 0 else 4)
        seq, st = local_search(seq, st)
        c = total(seq, st)
        if c < best[2]:
            best = (list(seq), list(st), c)
        tries += 1
        # tope por número de intentos (no por tiempo): la misma ruta sale igual en cualquier PC.
        # El tiempo solo es un seguro por si algo se atora.
        if tries >= max_tries or _t.time() - t0 > SAFETY_TIME_S:
            break
    seq, st, c = best
    return [(u, st[u]) for u in seq], c, info



# ------------------------------------------------------------------
# Calles a partir de la DIRECCIÓN (nombre de calle + número). Es la fuente confiable:
# el nombre dice qué servicios son de la misma calle y el par/non dice de qué lado está.
# ------------------------------------------------------------------
ADDR_GAP_M = 95.0          # hueco máximo entre servicios vecinos de una misma calle (el nombre manda)
ADDR_MIN_COVERAGE = 0.6    # fracción mínima de servicios con dirección para usar este método
ADDR_FUZZY = 0.84
_NUM_WORDS = {"PRIMERO": "1", "PRIMERA": "1", "1RO": "1", "1ERO": "1", "1ER": "1", "SEGUNDO": "2", "2DO": "2",
              "TERCERO": "3", "3RO": "3", "3ER": "3"}


def _parse_address(txt):
    """'RIO PANUCO 604 CP 79050' -> ('PANUCO', 604). Devuelve (clave_de_calle|None, número|None)."""
    import re
    import unicodedata
    if not txt:
        return None, None
    t = unicodedata.normalize("NFKD", str(txt)).encode("ascii", "ignore").decode().upper()
    t = re.sub(r"[#.,;:/\\()-]", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    t = re.sub(r"^(CALLE|AV|AVENIDA|PRIV|PRIVADA|CDA|CERRADA|C)\s+", "", t)
    m = re.match(r"^(.*?)\s+(\d{1,5})\b", t)
    if m and m.group(1):
        name, num = m.group(1), int(m.group(2))
    else:
        m2 = re.match(r"^(.*?)\s+(?:NO|NUM|S N|SN|COL|FRACC|CP)\b", t)
        name, num = (m2.group(1) if m2 else t), None
    toks = [_NUM_WORDS.get(w, w) for w in name.split() if w not in ("DE", "DEL", "LA", "EL", "LOS", "LAS", "Y")]
    toks = [w for w in toks if w not in ("RIO", "NO", "NUM", "S", "N", "SN")]
    if not toks:
        return None, num
    digits = [w for w in toks if w.isdigit()]
    words = [w for w in toks if not w.isdigit() and len(w) >= 3]
    key = (" ".join(digits) + " " + (max(words, key=len) if words else "")).strip()
    return (key or None), num


def _canonical_keys(keys):
    """Une variantes de escritura (GRIJALBA/GRIJALVA, USUMACINTA/UZUMACINTAS...) en una sola clave."""
    import difflib
    from collections import Counter
    cnt = Counter(k for k in keys if k)
    canon = {}
    for k, _ in cnt.most_common():
        best = None
        for c in set(canon.values()):
            if (k.split()[0].isdigit() != c.split()[0].isdigit()) or (
                    k.split()[0].isdigit() and k.split()[0] != c.split()[0]):
                continue
            if difflib.SequenceMatcher(None, k, c).ratio() >= ADDR_FUZZY:
                best = c
                break
        canon[k] = best or k
    return [canon[k] if k else None for k in keys]


def _parity_lanes(unit, nums, xy):
    """Acera de cada servicio por par/non del número; None si el par/non no separa bien las dos aceras."""
    pts = unit["pts"]
    ev = [p for p in pts if nums[p] is not None and nums[p] % 2 == 0]
    od = [p for p in pts if nums[p] is not None and nums[p] % 2 == 1]
    if len(ev) < 2 or len(od) < 2:
        return None
    m, d = unit["m"], unit["d"]
    nvec = np.array([-d[1], d[0]])
    s_all = {p: float((xy[p] - m) @ nvec) for p in pts}
    mE = np.mean([s_all[p] for p in ev])
    mO = np.mean([s_all[p] for p in od])
    if abs(mE - mO) < 4.0:
        return None
    mid = (mE + mO) / 2.0
    even_high = mE > mO
    ok = sum(((s_all[p] > mid) == even_high) for p in ev) + sum(((s_all[p] > mid) != even_high) for p in od)
    if ok < 0.8 * (len(ev) + len(od)):
        return None
    lanes = {}
    for p in pts:
        if nums[p] is not None:
            lanes[p] = 0 if nums[p] % 2 == 0 else 1
        else:
            lanes[p] = 0 if ((s_all[p] > mid) == even_high) else 1
    return lanes


def units_from_addresses(addresses, xy, uv):
    """
    Calles reales a partir del nombre de la calle. Cada nombre se separa en tramos conectados
    (si una misma calle aparece en dos zonas lejanas son dos calles). Devuelve None si casi
    ningún servicio trae dirección usable.
    """
    n = len(xy)
    parsed = [_parse_address(a) for a in addresses]
    keys = _canonical_keys([p[0] for p in parsed])
    nums = [p[1] for p in parsed]
    if sum(k is not None for k in keys) < ADDR_MIN_COVERAGE * n:
        return None
    from collections import Counter as _C
    if n >= 20 and _C(k for k in keys if k).most_common(1)[0][1] > 0.5 * n:
        return None   # una sola "calle" para más de la mitad: la dirección no es confiable
    groups = {}
    units, loose = [], []
    for i, k in enumerate(keys):
        if k:
            groups.setdefault(k, []).append(i)
        else:
            loose.append(i)
    for k, idx in groups.items():
        if len(idx) < 3:
            loose.extend(idx)
            continue
        idx = np.array(idx)
        lab = DBSCAN(eps=ADDR_GAP_M, min_samples=1).fit_predict(xy[idx])
        for L in np.unique(lab):
            comp = idx[lab == L]
            if len(comp) < 2:
                loose.extend(comp.tolist())
                continue
            m, dvec = _fit_line(xy[comp])
            nvec = np.array([-dvec[1], dvec[0]])
            perp = np.abs((xy[comp] - m) @ nvec)
            if len(comp) >= 12 and float(np.percentile(perp, 90)) > 22.0:
                # el nombre junta calles con otra forma (L, T, diagonal): se separan por geometría
                sub = extract_street_units(uv[comp], xy[comp])
                for su in sub:
                    units.append({"pts": [int(comp[j]) for j in su["pts"]]})
            else:
                units.append({"pts": [int(p) for p in comp]})
    for u in units:
        _unit_refit(u, xy)
    # servicios sueltos (nombre raro o único): a la calle más cercana si está a <= 40 m; si no, mini-calle
    if loose and units:
        far = []
        allp = [(ui, xy[u["pts"]]) for ui, u in enumerate(units)]
        for i in loose:
            bu, bd = None, 1e18
            for ui, P in allp:
                dd = float(np.sqrt(((P - xy[i]) ** 2).sum(axis=1)).min())
                if dd < bd:
                    bu, bd = ui, dd
            if bd <= 40.0:
                units[bu]["pts"].append(int(i))
            else:
                far.append(i)
        loose = far
    if loose:
        arr = np.array(loose)
        lab = DBSCAN(eps=35.0, min_samples=1).fit_predict(xy[arr])
        for L in np.unique(lab):
            units.append({"pts": [int(p) for p in arr[lab == L]]})
    for u in units:
        _unit_refit(u, xy)
        lanes = _parity_lanes(u, nums, xy)
        if lanes is not None:
            u["lanes"] = lanes
    seen = sorted(p for u in units for p in u["pts"])
    if seen != list(range(n)):
        return None
    return units


def units_from_osm(xy, osm):
    """Unidades = banqueta de cada cuadra real (calle de OpenStreetMap entre dos esquinas, un lado)."""
    n = len(xy)
    keys = {}
    loose = []
    for i in range(n):
        if bool(osm["snapped"][i]):
            keys.setdefault((int(osm["cuadra"][i]), int(osm["lado"][i])), []).append(i)
        else:
            loose.append(i)
    units = [{"pts": v, "one_side": True, "osm_key": k} for k, v in keys.items()]
    if loose:
        arr = np.array(loose)
        lab = DBSCAN(eps=35.0, min_samples=1).fit_predict(xy[arr])
        for L_ in np.unique(lab):
            units.append({"pts": [int(p) for p in arr[lab == L_]], "one_side": True, "osm_key": None})
    for u in units:
        _unit_refit(u, xy)
    return units


def plan_by_streets(nodes, parking_idx=None, time_budget_s=1.5, addresses=None, node_rank=None, seed_only=False,
                    shortcut_nodes=None, osm=None):
    """
    Plan completo por calles. Devuelve dict con:
      order: orden final de índices de nodes
      units: calles detectadas (listas de índices en orden de recorrido)
      grid_angle_deg, grid_strength, n_streets
    parking_idx: índice (en nodes) del servicio donde está la camioneta (inicio y fin).
    """
    n = len(nodes)
    xy = _nodes_xy(nodes)
    phi, strength = detect_grid_angle(xy)
    c, s = math.cos(phi), math.sin(phi)
    uv = np.column_stack([xy[:, 0] * c + xy[:, 1] * s, -xy[:, 0] * s + xy[:, 1] * c])

    units = None
    street_source = "geometria"
    node_dist = osm["dist"] if osm is not None else None
    if osm is not None:
        try:
            units = units_from_osm(xy, osm)
            street_source = "calles_reales"
        except Exception as e:
            logger.warning("cuadras de OpenStreetMap: %s", e)
            units, node_dist = None, None
    if units is None and addresses is not None and len(addresses) == n:
        try:
            units = units_from_addresses(addresses, xy, uv)
        except Exception:
            units = None
        if units is not None:
            street_source = "direccion"
    if units is None:
        units = extract_street_units(uv, xy)
        units = merge_street_fragments(units, xy)

    # banqueta de cada servicio: (calle, acera 0/1; -1 si la calle es de un solo lado)
    side_unit = [-1] * n
    side_lane = [-1] * n
    for ui_, u_ in enumerate(units):
        lab_ = _unit_lab(xy, u_)
        for k_, p_ in enumerate(u_["pts"]):
            side_unit[p_] = ui_
            side_lane[p_] = int(lab_[k_]) if lab_ is not None else -1
    if node_dist is not None:
        side_unit = [int(v) for v in osm["way"]]     # misma calle real
        side_lane = [int(v) if bool(osm["snapped"][i]) else -1 for i, v in enumerate(osm["lado"])]

    def to_uv(p):
        return np.array([p[0] * c + p[1] * s, -p[0] * s + p[1] * c])

    def ranks_for(ulist):
        """Posición histórica media de cada calle (0 = primeras en recorrerse). None si no hay historial."""
        if node_rank is None or not ulist:
            return None
        r = []
        for u in ulist:
            v = [node_rank[p] for p in u["pts"] if node_rank[p] is not None]
            r.append(float(np.mean(v)) if v else None)
        known = [i for i, v in enumerate(r) if v is not None]
        if len(known) < max(2, 0.3 * len(ulist)):
            return None
        cen = np.array([xy[u["pts"]].mean(axis=0) for u in ulist])
        for i, v in enumerate(r):
            if v is None:
                j = min(known, key=lambda k: float(np.hypot(*(cen[k] - cen[i]))))
                r[i] = r[j] + 1e-6
        return r

    first_seq, last_seq, split_parking = None, None, False
    if parking_idx is None:
        depot_xy = xy.mean(axis=0)
    else:
        depot_xy = xy[parking_idx]
    depot_uv = to_uv(depot_xy)

    # Calle del parking: un lado se hace al inicio (arrancando en la camioneta) y el otro lado
    # se deja para el final de la ruta. Si la calle no tiene dos aceras, se parte en el parking.
    if parking_idx is not None:
        pu = next((i for i, u in enumerate(units) if parking_idx in u["pts"]), None)
        if pu is not None:
            u = units[pu]
            lab = _unit_lab(xy, u)
            if lab is not None:
                pts = list(u["pts"])
                lane_of = {p: int(l) for p, l in zip(pts, lab)}
                P_l = [p for p in pts if lane_of[p] == lane_of[parking_idx]]
                Q_l = [p for p in pts if lane_of[p] != lane_of[parking_idx]]
                k = P_l.index(parking_idx)
                left, right = P_l[:k][::-1], P_l[k + 1:]
                # Inicio: desde la camioneta hacia UN extremo de su acera. El otro tramo de esa misma
                # acera se deja para el final junto con la acera de enfrente, para que la ruta cierre
                # llegando a la camioneta. (Antes la acera del parking se hacía completa al inicio:
                # llegaba a un extremo y regresaba por la misma banqueta sin leer -> "salto tonto").
                Qs = [Q_l, Q_l[::-1]] if Q_l else [[]]
                combos = []
                for ida, resto_ in ((left, right), (right, left)):
                    sa = [parking_idx] + ida
                    for q in Qs:
                        if resto_:
                            # el tramo pendiente termina pegado a la camioneta (recorrido hacia el parking)
                            hacia_park = resto_[::-1]
                            combos.append((sa, q + hacia_park))
                            combos.append((sa, hacia_park[::-1] + q))
                        else:
                            combos.append((sa, list(q)))
                # opción anterior (acera completa al inicio), por si en algún caso conviene
                for sa in ([parking_idx] + left + right, [parking_idx] + right + left):
                    for q in Qs:
                        combos.append((sa, list(q)))
                seen_c, uniq = set(), []
                for sa, sb in combos:
                    if not sb:
                        continue
                    key_c = (tuple(sa), tuple(sb))
                    if key_c not in seen_c:
                        seen_c.add(key_c)
                        uniq.append((sa, sb))
                rest = units[:pu] + units[pu + 1:]
                best = None
                per_try = max(0.08, time_budget_s / max(4.0, float(len(uniq))))
                for sa, sb in uniq:
                    tr, tc, inf = tour_over_units(
                        rest, xy, uv, uv[sa[-1]], strength,
                        time_budget_s=per_try, depot_end_uv=uv[sb[0]],
                        seed_rank=ranks_for(rest), seed_only=seed_only, shortcut_nodes=shortcut_nodes,
                        node_dist=node_dist, depot_idx=sa[-1], depot_end_idx=sb[0], max_tries=2,
                    )
                    tot = (_seq_len(xy, sa) + tc + _seq_len(xy, sb)
                           + float(np.hypot(*(xy[sb[-1]] - depot_xy))))
                    if best is None or tot < best[0]:
                        best = (tot, sa, sb, tr, inf, rest)
                # la mejor combinación se vuelve a calcular con el tiempo completo (la primera pasada
                # solo sirve para escoger; con poco tiempo el orden de las demás calles sale peor)
                _, sa, sb, _, _, _ = best
                tr, tc, inf = tour_over_units(
                    rest, xy, uv, uv[sa[-1]], strength,
                    time_budget_s=time_budget_s, depot_end_uv=uv[sb[0]],
                    seed_rank=ranks_for(rest), seed_only=seed_only, shortcut_nodes=shortcut_nodes,
                    node_dist=node_dist, depot_idx=sa[-1], depot_end_idx=sb[0],
                )
                tot = (_seq_len(xy, sa) + tc + _seq_len(xy, sb) + float(np.hypot(*(xy[sb[-1]] - depot_xy))))
                if tot < best[0]:
                    best = (tot, sa, sb, tr, inf, rest)
                tour_cost, first_seq, last_seq, tour, info, units = best
                split_parking = True
    if not split_parking:
        if parking_idx is not None:
            new_units = []
            for u in units:
                if parking_idx in u["pts"]:
                    new_units.extend(_split_unit_at(u, xy, parking_idx))
                else:
                    new_units.append(u)
            units = new_units
        tour, tour_cost, info = tour_over_units(
            units, xy, uv, depot_uv, strength, time_budget_s=time_budget_s,
            seed_rank=ranks_for(units), seed_only=seed_only, shortcut_nodes=shortcut_nodes,
            node_dist=node_dist, depot_idx=parking_idx, depot_end_idx=parking_idx,
        )

    order = []
    ordered_units = []
    unit_of = [-1] * n
    n_loops = 0

    def _push(pts_):
        k_ = len(ordered_units)
        order.extend(pts_)
        ordered_units.append(list(pts_))
        for p_ in pts_:
            unit_of[p_] = k_

    if first_seq is not None:
        _push(first_seq)
    for ui, state in tour:
        if state >= 2:
            n_loops += 1
        _push(info[ui]["seqs"][state])
    if last_seq is not None:
        _push(last_seq)
    if sorted(order) != list(range(n)):
        raise RuntimeError("plan_by_streets: el orden no cubre todos los servicios")
    return {
        "order": order,
        "units": ordered_units,
        "unit_of": unit_of,
        "grid_angle_deg": round(math.degrees(phi), 1),
        "grid_strength": round(strength, 3),
        "n_streets": len(units) + (1 if split_parking else 0),
        "tour_cost_m": round(tour_cost, 1),
        "n_loops": n_loops,
        "parking_street_two_sides": split_parking,
        "street_source": street_source,
        "side_unit": side_unit,
        "side_lane": side_lane,
    }


# ------------------------------------------------------------------
# Picos del recorrido a pie (dirección en una calle, GPS en otra; mismo punto visitado dos veces)
# ------------------------------------------------------------------
WALK_SPIKE_MIN_GAIN_M = 25.0   # solo se mueve un servicio/montoncito si sacarlo ahorra al menos esto (pico)
WALK_SPIKE_MIN_NET_M = 15.0    # ... y si en su nuevo lugar se ahorra al menos esto en total
WALK_SPIKE_MAX_SEG = 6         # montoncitos de hasta 6 servicios encimados (mismo poste/vecindad)
WALK_SPIKE_SEG_SPAN_M = 30.0   # los servicios del montoncito deben estar a menos de esto entre sí


def repair_walk_spikes(order0, xy, depot_xy=None, budget_s=60.0, max_passes=8,
                       min_gain=WALK_SPIKE_MIN_GAIN_M, min_net=WALK_SPIKE_MIN_NET_M,
                       max_seg=WALK_SPIKE_MAX_SEG, seg_span=WALK_SPIKE_SEG_SPAN_M,
                       side_unit=None, side_lane=None, node_dist=None, depot_idx=None):
    """
    Quita los "picos" del recorrido a pie: un servicio (o un montoncito de servicios encimados)
    que obliga a salirse de la banqueta, meterse a la manzana o cruzar la calle y regresar.
    Pasa cuando la dirección dice una calle pero el GPS del medidor está en otra, o cuando el
    mismo punto se visita dos veces (al principio y horas después). Cada pico se mueve al lugar
    del recorrido donde queda de paso. Solo acepta cambios que acortan la caminata.
    Con node_dist (distancia caminando por las calles reales) se mide por la banqueta; si no, en
    línea recta + castigo por cruzar a la acera de enfrente.
    El recorrido empieza y termina en el parking (depot); esos extremos no se mueven.
    Devuelve (orden, movimientos).
    """
    import time as _t
    seq = list(order0)
    n = len(seq)
    if n < 6:
        return seq, 0
    N = len(xy)
    if depot_xy is None:
        depot_xy = xy[seq[0]] if depot_idx is None else xy[depot_idx]
    DEP = N
    X = np.vstack([xy, np.asarray(depot_xy, dtype=float)[None, :]])
    M = np.zeros((N + 1, N + 1))
    if node_dist is not None:
        M[:N, :N] = node_dist
        if depot_idx is not None:
            M[N, :N] = node_dist[depot_idx]
            M[:N, N] = node_dist[:, depot_idx]
        else:
            de = np.sqrt(((xy - X[N]) ** 2).sum(1))
            M[N, :N] = de
            M[:N, N] = de
    else:
        M = np.sqrt(((X[:, None, :] - X[None, :, :]) ** 2).sum(-1))
        if side_unit is not None and side_lane is not None:
            SU = np.array(list(side_unit) + [-2], dtype=int)
            SL = np.array(list(side_lane) + [-1], dtype=int)
            cr = ((SU[:, None] == SU[None, :]) & (SU[:, None] >= 0) & (SL[:, None] >= 0)
                  & (SL[None, :] >= 0) & (SL[:, None] != SL[None, :]))
            M = M + STREET_CROSS_PENALTY_M * cr
    ext = [DEP] + seq + [DEP]
    t0 = _t.time()
    moves = 0
    for _ in range(max_passes):
        improved = False
        for L in range(1, max_seg + 1):
            i = 1
            while i + L <= len(ext) - 1:
                if _t.time() - t0 > SAFETY_TIME_S:
                    return [p for p in ext if p != DEP], moves
                seg = ext[i:i + L]
                if L > 1:
                    P = X[seg]
                    span = np.sqrt(((P[:, None, :] - P[None, :, :]) ** 2).sum(-1)).max()
                    if span > seg_span:
                        i += 1
                        continue
                a, b = ext[i - 1], ext[i + L]
                s0, s1 = seg[0], seg[-1]
                gain = M[a, s0] + M[s1, b] - M[a, b]
                if gain < min_gain:
                    i += 1
                    continue
                rest = ext[:i] + ext[i + L:]
                ri = np.array(rest)
                ia, ib = ri[:-1], ri[1:]
                dAB = M[ia, ib]
                c_f = M[ia, s0] + M[s1, ib] - dAB
                c_r = M[ia, s1] + M[s0, ib] - dAB
                cost = np.minimum(c_f, c_r)
                k = int(np.argmin(cost))
                if gain - float(cost[k]) >= min_net:
                    sg = seg if c_f[k] <= c_r[k] else seg[::-1]
                    ext = rest[:k + 1] + sg + rest[k + 1:]
                    moves += 1
                    improved = True
                    continue
                i += 1
        if not improved:
            break
    return [p for p in ext if p != DEP], moves


PICKUP_TOL_M = 12.0       # un medidor está "de paso" si desviarse a leerlo cuesta menos de esto
PICKUP_SLACK_M = 25.0     # se acepta caminar hasta esto de más por leer de paso (no pasar frente a casas sin leer)
PICKUP_MAX_RUN = 12


MERGE_SIDEWALK_SLACK_M = 40.0   # metros extra aceptados por no dejar una banqueta en dos pasadas


def merge_split_sidewalks(order0, node_dist, unit_key, depot_idx=None, slack=MERGE_SIDEWALK_SLACK_M,
                          max_piece=8, max_passes=4):
    """Si una banqueta (cuadra + lado) quedó en dos o más pasadas separadas, intenta pegar el pedazo
    chico junto al pedazo grande (antes o después, en cualquier sentido). Se acepta si cuesta
    menos de `slack` metros de caminata extra: que una calle se recorra una sola vez."""
    D = node_dist
    o = list(order0)
    fixed0 = depot_idx is not None and len(o) > 0 and o[0] == depot_idx
    moves = 0

    def cost_edge(a, b):
        if a is None:
            return 0.0
        if b is None:
            return D[a, depot_idx] if depot_idx is not None else 0.0
        return D[a, b]

    for _ in range(max_passes):
        changed = False
        runs = {}
        prev = None
        for k, i in enumerate(o):
            key = unit_key[i]
            if key is None:
                prev = None
                continue
            if key != prev:
                runs.setdefault(key, []).append([k, k])
            else:
                runs[key][-1][1] = k
            prev = key
        for key, rs in runs.items():
            if len(rs) < 2:
                continue
            rs.sort(key=lambda r: r[1] - r[0], reverse=True)
            big = rs[0]
            for small in rs[1:]:
                a, b = small
                if b - a + 1 > max_piece or (fixed0 and a == 0):
                    continue
                seg = o[a:b + 1]
                prv = o[a - 1] if a > 0 else None
                nx = o[b + 1] if b + 1 < len(o) else None
                rem_gain = cost_edge(prv, seg[0]) + cost_edge(seg[-1], nx) - cost_edge(prv, nx)
                rest = o[:a] + o[b + 1:]
                # posición del pedazo grande en `rest`
                bs, be = (big[0], big[1]) if big[0] < a else (big[0] - len(seg), big[1] - len(seg))
                best = None
                for pos in (bs, be + 1):          # justo antes o justo después del pedazo grande
                    if fixed0 and pos == 0:
                        continue
                    p_ = rest[pos - 1] if pos > 0 else None
                    n_ = rest[pos] if pos < len(rest) else None
                    for sg in (seg, seg[::-1]):
                        add_ = cost_edge(p_, sg[0]) + cost_edge(sg[-1], n_) - cost_edge(p_, n_)
                        inner = sum(D[sg[t], sg[t + 1]] for t in range(len(sg) - 1)) - \
                            sum(D[seg[t], seg[t + 1]] for t in range(len(seg) - 1))
                        delta = add_ + inner - rem_gain
                        if delta <= slack and (best is None or delta < best[0]):
                            best = (delta, pos, list(sg))
                if best is not None:
                    _, pos, sg = best
                    o = rest[:pos] + sg + rest[pos:]
                    moves += 1
                    changed = True
                    break          # los índices cambiaron: recalcular corridas
            if changed:
                break
        if not changed:
            break
    return o, moves


def pickup_on_the_way(order0, node_dist, depot_idx=None, tol=PICKUP_TOL_M, slack=PICKUP_SLACK_M,
                      max_run=PICKUP_MAX_RUN, max_passes=6, min_leg_m=25.0):
    """Si en un tramo el lecturista pasa frente a medidores que va a leer MÁS TARDE (misma banqueta),
    los lee al pasar. Es lo que haría una persona: no caminar una cuadra sin leer y regresar
    después por ella. Se acepta aunque cueste unos metros más (máx. `slack` por cambio)."""
    D = node_dist
    o = list(order0)
    n = len(o)
    if n < 4:
        return o, 0
    fixed0 = depot_idx is not None and o[0] == depot_idx
    total_slack = max(150.0, 0.01 * float(sum(D[o[i], o[i + 1]] for i in range(n - 1))))
    used = 0.0
    moves = 0

    def nxt_cost(a, b):
        return D[a, b] if b is not None else (D[a, depot_idx] if depot_idx is not None else 0.0)

    for _ in range(max_passes):
        changed = False
        i = 1 if fixed0 else 0
        while i < len(o) - 2:
            a, b = o[i], o[i + 1]
            dab = D[a, b]
            if dab < min_leg_m:
                i += 1
                continue
            later = o[i + 2:]
            la = np.array(later)
            onw = (D[a, la] + D[la, b]) <= dab + tol
            if not onw.any():
                i += 1
                continue
            pos = np.nonzero(onw)[0]
            # corridas contiguas (en el orden) de medidores que quedan de paso
            runs, st = [], pos[0]
            for q, r in zip(pos[:-1], pos[1:]):
                if r != q + 1:
                    runs.append((st, q)); st = r
            runs.append((st, pos[-1]))
            best = None
            for (s0, s1) in runs:
                if s1 - s0 + 1 > max_run:
                    continue
                j, k = i + 2 + s0, i + 2 + s1
                seg = o[j:k + 1]
                prv = o[j - 1]
                nx = o[k + 1] if k + 1 < len(o) else None
                rem_old = D[prv, seg[0]] + nxt_cost(seg[-1], nx)
                rem_new = nxt_cost(prv, nx)
                for sg in (seg, seg[::-1]):
                    ins = D[a, sg[0]] + D[sg[-1], b] - dab
                    inner = sum(D[sg[t], sg[t + 1]] for t in range(len(sg) - 1)) - \
                        sum(D[seg[t], seg[t + 1]] for t in range(len(seg) - 1))
                    delta = ins + inner + rem_new - rem_old
                    if delta <= slack and used + max(delta, 0.0) <= total_slack and (best is None or delta < best[0]):
                        best = (delta, j, k, list(sg))
            if best is not None:
                delta, j, k, sg = best
                o = o[:j] + o[k + 1:]
                o = o[:i + 1] + sg + o[i + 1:]
                used += max(delta, 0.0)
                moves += 1
                changed = True
                i += len(sg)          # seguir después de lo insertado
                continue
            i += 1
        if not changed:
            break
    return o, moves


def polish_walk_order(order0, node_dist, depot_idx=None, knn=12, max_passes=30, budget_s=60.0, min_gain=2.0):
    """
    Pulido final con la distancia CAMINANDO por las calles (incluye el castigo por cruzar a la
    banqueta de enfrente): 2-opt (voltear tramos) y mover bloques de 1-3 medidores, solo si se
    camina menos. Quita cruces de calle innecesarios y vueltas en U. El parking queda al inicio y
    al final. Determinista (tope de pasadas; el tiempo es solo un tope de seguridad).
    """
    import time as _t
    seq = list(order0)
    n = len(seq)
    if n < 8 or node_dist is None:
        return seq
    N = node_dist.shape[0]
    M = np.zeros((N + 1, N + 1))
    M[:N, :N] = node_dist
    if depot_idx is not None:
        M[N, :N] = node_dist[depot_idx]
        M[:N, N] = node_dist[:, depot_idx]
    DEP = N
    ext = [DEP] + seq + [DEP]
    nb = np.argsort(node_dist, axis=1)[:, 1:knn + 1]
    t0 = _t.time()
    for _ in range(max_passes):
        if _t.time() - t0 > budget_s:
            break
        improved = False
        pos = {p: k for k, p in enumerate(ext)}
        # 2-opt con vecinos cercanos
        for i in range(0, len(ext) - 2):
            a, b = ext[i], ext[i + 1]
            if a == DEP and i != 0:
                continue
            for c in (nb[a] if a != DEP else nb[depot_idx] if depot_idx is not None else []):
                j = pos.get(int(c))
                if j is None or j <= i + 1 or j >= len(ext) - 1:
                    continue
                c_, d_ = ext[j], ext[j + 1]
                g = M[a, b] + M[c_, d_] - M[a, c_] - M[b, d_]
                if g > min_gain:
                    ext[i + 1:j + 1] = ext[i + 1:j + 1][::-1]
                    pos = {p: k for k, p in enumerate(ext)}
                    b = ext[i + 1]
                    improved = True
        # mover bloques de 1-3 medidores a donde quedan de paso
        for L in (1, 2, 3):
            i = 1
            while i + L <= len(ext) - 1:
                seg = ext[i:i + L]
                a, b = ext[i - 1], ext[i + L]
                gain = M[a, seg[0]] + M[seg[-1], b] - M[a, b]
                if gain <= min_gain:
                    i += 1
                    continue
                rest = ext[:i] + ext[i + L:]
                ri = np.array(rest)
                ia, ib = ri[:-1], ri[1:]
                dAB = M[ia, ib]
                c_f = M[ia, seg[0]] + M[seg[-1], ib] - dAB
                c_r = M[ia, seg[-1]] + M[seg[0], ib] - dAB
                cost = np.minimum(c_f, c_r)
                k = int(np.argmin(cost))
                if gain - float(cost[k]) > min_gain:
                    sg = seg if c_f[k] <= c_r[k] else seg[::-1]
                    ext = rest[:k + 1] + sg + rest[k + 1:]
                    improved = True
                    continue
                i += 1
        if not improved:
            break
    return [p for p in ext if p != DEP]


def relabel_moved_units(order, unit_of, xy, max_run=WALK_SPIKE_MAX_SEG):
    """Tras quitar picos, un servicio (o montoncito) movido queda con la calle que se recorre en
    ese momento; si no, contaría como "regreso a una calle ya hecha"."""
    uo = list(unit_of)
    o = list(order)
    for _ in range(300):
        runs = []                       # [inicio, fin(excl), etiqueta]
        for k, p in enumerate(o):
            if runs and uo[p] == runs[-1][2]:
                runs[-1][1] = k + 1
            else:
                runs.append([k, k + 1, uo[p]])
        from collections import Counter as _Cn
        cnt = _Cn(r[2] for r in runs)
        ch = False
        for r in range(1, len(runs) - 1):
            a0, a1, lab = runs[r]
            if a1 - a0 > max_run or cnt[lab] < 2:
                continue
            pl, nl = runs[r - 1][2], runs[r + 1][2]
            dp = float(np.hypot(*(xy[o[a0 - 1]] - xy[o[a0]])))
            dn = float(np.hypot(*(xy[o[a1]] - xy[o[a1 - 1]])))
            new = pl if dp <= dn else nl
            for k in range(a0, a1):
                uo[o[k]] = new
            ch = True
            break
        if not ch:
            break
    return uo


def count_street_returns(order, unit_of):
    """Cuántas veces el orden REGRESA a una calle de la que ya había salido (0 = ninguna)."""
    seen, cur, ret = set(), None, 0
    for i in order:
        u = unit_of[i]
        if u != cur:
            if u in seen:
                ret += 1
            seen.add(u)
            cur = u
    return ret


# ------------------------------------------------------------------
# Mejora del orden de los lecturistas (Detallados) con tope de pasadas por calle.
# Parte de un orden dado (el de un ciclo anterior), aplica cambios pequeños (2-opt / mover
# bloques de 1-3 servicios) y solo acepta un cambio si baja el costo = caminata +
# PENALIZACIÓN por cambiar de calle, y sin que ninguna calle supere el tope de pasadas.
# ------------------------------------------------------------------
REFINE_STREET_CHANGE_M = 80.0   # cuántos metros "cuesta" cada cambio de calle
REFINE_MAX_PASSES = 2           # máximo de pasadas por calle (1 = entrar y salir una vez)
JUMP_PENALTY_MIN = 2.0          # al elegir la ruta: minutos de castigo por cada brinco de más de 80 m
LONG_JUMP_PENALTY_MIN = 4.0     # castigo extra por cada brinco de más de 150 m
STREET_RETURN_PENALTY_MIN = 3.0 # castigo por cada vez que el orden REGRESA a una calle ya recorrida
WALK_NET_MIN_PER_KM = 12.0      # minutos por km caminado de más por rodear manzanas / cruzar calles
FRAG_PENALTY_MIN = 1.0          # castigo por cada punto % de "zonas partidas" (ver _fragmentacion)
FRAG_RADIO_M = 70.0             # medidores a menos de esto son vecinos (misma cuadra o la de enfrente)
FRAG_DESFASE = 0.30             # vecinos leídos con más de 30 % de la ruta de diferencia = zona partida


def _fragmentacion(order, nodes) -> float:
    """
    % de pares de medidores vecinos (a menos de FRAG_RADIO_M) que se leen muy separados en el tiempo
    (más de FRAG_DESFASE de la ruta de diferencia). Mide si el orden deja una zona a medias y regresa
    horas después, en lugar de barrer la colonia por franjas como hace el lecturista.
    Ej. 1301: orden de los lecturistas ≈ 6 %; orden por calles que salta de zona ≈ 19 %.
    """
    try:
        from scipy.spatial import cKDTree
        o = list(order)
        n = len(o)
        if n < 30:
            return 0.0
        xy = _nodes_xy([nodes[i] for i in o])
        pr = cKDTree(xy).query_pairs(FRAG_RADIO_M, output_type="ndarray")
        if len(pr) == 0:
            return 0.0
        return float(100.0 * np.mean(np.abs(pr[:, 0] - pr[:, 1]) > FRAG_DESFASE * n))
    except Exception:
        return 0.0
                                # (en campo confunde al lecturista: "esta calle ya la hice")


def refine_order_cap(order0, xy, key, lam=REFINE_STREET_CHANGE_M, cap=REFINE_MAX_PASSES,
                     budget_s=4.0, knn=10):
    import time as _t
    from collections import Counter
    n = len(order0)
    seq = list(order0)
    if n < 8:
        return seq
    t0 = _t.time()
    X = [float(v) for v in xy[:, 0]]
    Y = [float(v) for v in xy[:, 1]]
    key = [int(k) for k in key]
    hyp = math.hypot

    def dd(a, b):
        return hyp(X[a] - X[b], Y[a] - Y[b])

    def cc(a, b):
        return hyp(X[a] - X[b], Y[a] - Y[b]) + (lam if key[a] != key[b] else 0.0)

    kk = min(knn + 1, n)
    _, nb = KDTree(xy).query(xy, k=kk)
    nb = [list(map(int, r[1:])) for r in nb]
    pos = [0] * n
    for i, a in enumerate(seq):
        pos[a] = i
    nk = Counter(key)
    same = Counter()
    for a, b in zip(seq, seq[1:]):
        if key[a] == key[b]:
            same[key[a]] += 1

    def cap_ok(rem, add):
        """rem/add: listas de pares (a, b) de adyacencias que se quitan / se ponen."""
        d = {}
        for a, b in rem:
            if key[a] == key[b]:
                d[key[a]] = d.get(key[a], 0) - 1
        for a, b in add:
            if key[a] == key[b]:
                d[key[a]] = d.get(key[a], 0) + 1
        for k, ds in d.items():
            v_cur = nk[k] - same[k]
            v_new = nk[k] - (same[k] + ds)
            if v_new > v_cur and v_new > cap:
                return False, d
        return True, d

    def apply_same(d):
        for k, ds in d.items():
            same[k] += ds

    def repos(lo, hi):
        for i in range(lo, hi + 1):
            pos[seq[i]] = i

    improved = True
    _passes = 0
    while improved and _passes < REFINE_PASS_CAP and _t.time() - t0 < SAFETY_TIME_S:
        _passes += 1
        improved = False
        # ---- 2-opt con listas de vecinos (la posición 0 = parking no se mueve)
        for a in list(seq[1:]):
            if _t.time() - t0 > SAFETY_TIME_S:
                break
            for c in nb[a]:
                i, j = sorted((pos[a], pos[c]))
                if i < 1 and j < 1:
                    continue
                if j - i < 2 or i < 0:
                    continue
                sI, sI1 = seq[i], seq[i + 1]
                sJ = seq[j]
                wrap = (j + 1 >= n)
                sJ1 = seq[0] if wrap else seq[j + 1]
                delta = cc(sI, sJ) + cc(sI1, sJ1) - cc(sI, sI1) - cc(sJ, sJ1)
                if delta < -1e-6:
                    rem = [(sI, sI1)] + ([] if wrap else [(sJ, sJ1)])
                    add = [(sI, sJ)] + ([] if wrap else [(sI1, sJ1)])
                    ok, dsame = cap_ok(rem, add)
                    if ok:
                        seq[i + 1:j + 1] = seq[i + 1:j + 1][::-1]
                        repos(i + 1, j)
                        apply_same(dsame)
                        improved = True
                        break
        # ---- mover bloques de 1..3 servicios junto a un vecino
        for L in (1, 2, 3):
            i = 1
            while i + L <= n - 0 and _t.time() - t0 <= SAFETY_TIME_S:
                if i + L > n:
                    break
                seg = seq[i:i + L]
                pred = seq[i - 1]
                has_succ = (i + L < n)
                succ = seq[i + L] if has_succ else seq[0]
                s0, s1 = seg[0], seg[-1]
                gain = cc(pred, s0) + cc(s1, succ) - cc(pred, succ)
                segset = set(seg)
                best = None
                for s in (s0, s1):
                    for c in nb[s]:
                        if c in segset:
                            continue
                        pc = pos[c]
                        for q_pos in (pc - 1, pc):       # insertar entre q y r
                            if q_pos < 0 or q_pos + 1 >= n + 0:
                                continue
                            q = seq[q_pos]
                            r = seq[q_pos + 1] if q_pos + 1 < n else seq[0]
                            if q in segset or (r in segset):
                                continue
                            if q == pred and r == seg[0]:
                                continue
                            base = cc(q, r)
                            for rev in (False, True):
                                a_, b_ = (s1, s0) if rev else (s0, s1)
                                add_c = cc(q, a_) + cc(b_, r) - base
                                if add_c < gain - 1e-6 and (best is None or add_c - gain < best[0]):
                                    best = (add_c - gain, q_pos, rev, q, r, a_, b_)
                if best is not None:
                    _, q_pos, rev, q, r, a_, b_ = best
                    rem = [(pred, s0), (s1, succ)] if has_succ else [(pred, s0)]
                    add = [(pred, succ)] if has_succ else []
                    # adyacencias internas de la inserción
                    rem2 = rem + [(q, r)] if q_pos + 1 < n else rem
                    add2 = add + [(q, a_), (b_, r)] if q_pos + 1 < n else add + [(q, a_)]
                    ok, dsame = cap_ok(rem2, add2)
                    if ok:
                        rest = seq[:i] + seq[i + L:]
                        # posición de q en rest
                        qi = rest.index(q)
                        newseg = seg[::-1] if rev else seg
                        seq[:] = rest[:qi + 1] + newseg + rest[qi + 1:]
                        repos(0, n - 1)
                        apply_same(dsame)
                        improved = True
                i += 1
    return seq


def _key_blocks(keys_seq):
    """Pasadas por calle: cuántos bloques seguidos tiene cada calle en una secuencia de claves."""
    from collections import Counter
    v = Counter()
    prev = None
    for k in keys_seq:
        if k != prev:
            v[k] += 1
        prev = k
    return v


def refine_runs(order0, xy, key, lam=REFINE_STREET_CHANGE_M, cap=REFINE_MAX_PASSES, budget_s=3.0):
    """
    Reordena TRAMOS de calle completos (bloques seguidos de una misma calle) del orden de partida:
    2-opt entre tramos y mover 1-3 tramos junto a otro, con la misma penalización por cambiar de
    calle y el mismo tope de pasadas. El primer tramo (donde está el parking) no se mueve.
    """
    import time as _t
    t0 = _t.time()
    key = [int(k) for k in key]
    runs, cur = [], []
    for a in order0:
        if cur and key[a] != key[cur[-1]]:
            runs.append(cur)
            cur = []
        cur.append(a)
    if cur:
        runs.append(cur)
    r = len(runs)
    if r < 4:
        return list(order0)
    X = [float(v) for v in xy[:, 0]]
    Y = [float(v) for v in xy[:, 1]]
    hyp = math.hypot
    rkey = [key[ru[0]] for ru in runs]

    def st(e):
        return runs[e[0]][-1] if e[1] else runs[e[0]][0]

    def en(e):
        return runs[e[0]][0] if e[1] else runs[e[0]][-1]

    def cc(a, b):
        return hyp(X[a] - X[b], Y[a] - Y[b]) + (lam if key[a] != key[b] else 0.0)

    def dd(a, b):
        return hyp(X[a] - X[b], Y[a] - Y[b])

    seq = [(i, False) for i in range(r)]

    def joint(i_e, j_e):
        return cc(en(i_e), st(j_e))

    def tail(e, first):
        return dd(en(e), st(first))

    def total_cost(sq):
        c = 0.0
        for a, b in zip(sq, sq[1:]):
            c += joint(a, b)
        return c + tail(sq[-1], sq[0])

    def cap_ok(newseq):
        vn = _key_blocks([rkey[e[0]] for e in newseq])
        vc = _key_blocks([rkey[e[0]] for e in seq])
        for k, v in vn.items():
            if v > vc.get(k, 0) and v > cap:
                return False
        return True

    improved = True
    _passes = 0
    while improved and _passes < REFINE_PASS_CAP and _t.time() - t0 < SAFETY_TIME_S:
        _passes += 1
        improved = False
        n = len(seq)
        # ---- 2-opt entre tramos
        for i in range(1, n - 1):
            if _t.time() - t0 > SAFETY_TIME_S:
                break
            for j in range(i + 1, n):
                a = seq[i - 1]
                b = seq[i]
                c_ = seq[j]
                d_ = seq[j + 1] if j + 1 < n else None
                rb = (c_[0], not c_[1])        # tramo j invertido, queda pegado a a
                ra = (b[0], not b[1])
                new = joint(a, rb)
                old = joint(a, b)
                if d_ is not None:
                    new += joint(ra, d_)
                    old += joint(c_, d_)
                else:
                    new += tail(ra, seq[0])
                    old += tail(c_, seq[0])
                if new < old - 1e-6:
                    cand = seq[:i] + [(e[0], not e[1]) for e in reversed(seq[i:j + 1])] + seq[j + 1:]
                    if cap_ok(cand):
                        seq = cand
                        improved = True
                        break
        # ---- mover bloques de 1..3 tramos
        for L in (1, 2, 3):
            i = 1
            while i + L <= len(seq) and _t.time() - t0 <= SAFETY_TIME_S:
                n = len(seq)
                blk = seq[i:i + L]
                pred = seq[i - 1]
                succ = seq[i + L] if i + L < n else None
                rest = seq[:i] + seq[i + L:]
                if succ is not None:
                    gain = joint(pred, blk[0]) + joint(blk[-1], succ) - joint(pred, succ)
                else:
                    gain = joint(pred, blk[0]) + 0.0 - tail(pred, seq[0]) + 0.0
                    gain = joint(pred, blk[0]) - 0.0
                best = None
                for p in range(1, len(rest) + 1):
                    q = rest[p - 1]
                    rr = rest[p] if p < len(rest) else None
                    for flip in (False, True):
                        bl = [(e[0], not e[1]) for e in reversed(blk)] if flip else blk
                        if rr is not None:
                            add = joint(q, bl[0]) + joint(bl[-1], rr) - joint(q, rr)
                        else:
                            add = joint(q, bl[0]) + tail(bl[-1], rest[0]) - tail(q, rest[0])
                        if succ is None:
                            rem = joint(pred, blk[0]) + tail(blk[-1], seq[0]) - tail(pred, seq[0])
                        else:
                            rem = gain
                        if add < rem - 1e-6 and (best is None or add - rem < best[0]):
                            best = (add - rem, p, flip)
                if best is not None:
                    _, p, flip = best
                    bl = [(e[0], not e[1]) for e in reversed(blk)] if flip else blk
                    cand = rest[:p] + bl + rest[p:]
                    if cap_ok(cand) and not (cand == seq):
                        seq = cand
                        improved = True
                i += 1
    out = []
    for e in seq:
        out.extend(reversed(runs[e[0]]) if e[1] else runs[e[0]])
    return out


# Interruptor: True = rutas urbanas se ordenan por CALLES completas (recomendado).
# False = vuelve al método anterior (multi-start + muchos pulidos).
USE_STREET_PLANNER = True


def _node_densities(nodes):
    """Vecinos a <=50 m y <=100 m de cada servicio (mismas features con las que se entrenó el RF)."""
    xy = _nodes_xy(nodes)
    tree = KDTree(xy)
    d50 = tree.query_radius(xy, r=50.0, count_only=True) - 1
    d100 = tree.query_radius(xy, r=100.0, count_only=True) - 1
    return d50.astype(int), d100.astype(int)


def estimate_route_minutes(
    order: List[int],
    nodes: List[Node],
    ml,
    perfil: str,
    hour: int,
    dwell_min: float,
    parking: Optional[Node] = None,
    dens: Optional[Tuple[np.ndarray, np.ndarray]] = None,
) -> float:
    """
    Minutos de lectura de un orden, con el Random Forest en UNA sola llamada por pasada
    y usando la densidad real de cada servicio. La hora de cada tramo avanza con el reloj.
    Misma lógica de piso/ida/regreso que segment_time_min_with_parking.
    """
    if not order:
        return 0.0
    xy = _nodes_xy(nodes)
    d50, d100 = dens if dens is not None else _node_densities(nodes)
    o = np.asarray(order, dtype=int)
    first_sec = max(dwell_min * 60.0, 8.0)
    if len(o) < 2:
        return first_sec / 60.0
    step = xy[o[1:]] - xy[o[:-1]]
    dist = np.hypot(step[:, 0], step[:, 1])
    floor = dwell_min * 60.0 * 0.85
    hours = np.full(len(dist), float(hour))
    leg = np.zeros(len(dist))
    for _ in range(2):  # 2 pasadas: la segunda ya usa la hora a la que realmente se llega
        leg = np.maximum(
            _ml_predict_legs(ml, perfil, dist, hours, d50[o[1:]], d100[o[1:]]),
            floor,
        )
        hours = np.minimum(hour + (first_sec + np.cumsum(leg)) / 3600.0, 23.0)
    total_sec = first_sec + float(leg.sum())
    if parking is not None:
        lat0 = float(np.mean([float(nd.lat) for nd in nodes]))
        lon0 = float(np.mean([float(nd.lon) for nd in nodes]))
        R = 6371008.8
        pxy = np.array([
            math.radians(float(parking.lon) - lon0) * math.cos(math.radians(lat0)) * R,
            math.radians(float(parking.lat) - lat0) * R,
        ])
        d_go = float(np.hypot(*(xy[o[0]] - pxy)))
        d_back = float(np.hypot(*(xy[o[-1]] - pxy)))
        go = _ml_predict_legs(ml, perfil, [d_go], hour, d50[o[0]], d100[o[0]])[0]
        back = _ml_predict_legs(ml, perfil, [d_back], hour, d50[o[-1]], d100[o[-1]])[0]
        total_sec += go * 0.5 + back * 0.55
    return (total_sec / 60.0) * 1.02


_PAUSE_FRAC_CACHE: Dict[Tuple, float] = {}


def _pause_free_fraction(ml, perfil: str) -> float:
    """
    Qué parte del tiempo promedio por tramo es trabajo real y qué parte son pausas
    (descansos, interrupciones, esperas largas). Se mide en los propios Detallados:
        sum(tramo sin pausa) / sum(tramo)
    Un tramo mayor al tope se considera "tramo + pausa": se cuenta solo con el tiempo típico
    (mediana) de un tramo, y el resto es pausa. Tope 120 s (urbana) o 300 s (rural/mensual).
    El Random Forest se entrenó con esos tramos (pausas incluidas, hasta 8 min), por eso su
    promedio incluye descansos.
    """
    key = (id(ml), perfil)
    if key in _PAUSE_FRAC_CACHE:
        return _PAUSE_FRAC_CACHE[key]
    frac = 0.85 if perfil == "urbana" else 0.90
    try:
        import pandas as pd
        pj = Path(getattr(ml, "store", "")) / "fraccion_sin_pausas.json"
        path = Path(getattr(ml, "store", "")) / "tramos_features.csv"
        fj = json.loads(pj.read_text(encoding="utf-8")) if pj.exists() else {}
        if fj.get("urbana" if perfil == "urbana" else "disperso"):
            frac = float(fj["urbana" if perfil == "urbana" else "disperso"])
        elif path.exists():
            df = pd.read_csv(path, usecols=["tipo_ruta", "delta_seg"])
            sub = df[df["tipo_ruta"] == "urbana"] if perfil == "urbana" else df[df["tipo_ruta"] != "urbana"]
            s = sub["delta_seg"].astype(float)
            s = s[(s > 0) & s.notna()]
            if len(s) > 500:
                cap = 120.0 if perfil == "urbana" else 300.0
                med = float(s.median())
                frac = float(np.where(s <= cap, s, med).sum() / s.sum())
                frac = min(0.98, max(0.70, frac))
    except Exception as e:
        logger.warning("fracción sin pausas: %s", e)
    _PAUSE_FRAC_CACHE[key] = frac
    return frac



def _anomaly_alerts_for_nodes(ml, nodes) -> Dict[str, Any]:
    out = {}
    try:
        if ml is not None and hasattr(ml, "anomaly_alerts_for_rpus"):
            rpu_list = [str(n.rpu).strip() for n in nodes if getattr(n, "rpu", None)]
            out = ml.anomaly_alerts_for_rpus(rpu_list)
            if out:
                logger.info("⚠️ %d RPU con anomalía reincidente", len(out))
    except Exception as e:
        logger.warning("anomalias reincidentes: %s", e)
    return out


def _isolated_services(nodes, perfil: str = "urbana", order=None, park_idx=None) -> List[Dict[str, Any]]:
    """
    Servicios AISLADOS: grupos de 1 a 3 medidores muy separados del resto de la ruta.
    Ir a pie por ellos cuesta ida y vuelta; conviene leerlos con la camioneta (al llegar o al
    salir) o dejarlos para refoleo / la ruta vecina.
    """
    n = len(nodes)
    if n < 15:
        return []
    xy = _nodes_xy(nodes)
    eps = 120.0 if perfil == "urbana" else 400.0
    thr = 250.0 if perfil == "urbana" else 1000.0
    max_grp = 3 if n >= 60 else 1
    lab = DBSCAN(eps=eps, min_samples=1).fit_predict(xy)
    pos = {p: k for k, p in enumerate(order)} if order else {}
    sizes = {int(L): int((lab == L).sum()) for L in np.unique(lab)}
    main_body = np.array([i for i in range(n) if sizes[int(lab[i])] > max_grp])
    if len(main_body) == 0:
        return []
    out = []
    for L in np.unique(lab):
        grp = np.where(lab == L)[0]
        if len(grp) > max_grp:
            continue
        rest = main_body      # distancia al cuerpo principal de la ruta (no a otro aislado)
        if len(rest) == 0:
            continue
        dmat = np.sqrt(((xy[grp][:, None, :] - xy[rest][None, :, :]) ** 2).sum(axis=2))
        dist = float(dmat.min())
        if dist < thr:
            continue
        gi, ri = np.unravel_index(int(np.argmin(dmat)), dmat.shape)
        near = int(rest[ri])
        d_park = float(np.hypot(*(xy[grp].mean(axis=0) - xy[park_idx]))) if park_idx is not None else None
        ida_vuelta_min = 2.0 * dist / 1.1 / 60.0       # caminando ~1.1 m/s
        out.append({
            "servicios": [{
                "idx": int(i),
                "rpu": getattr(nodes[i], "rpu", None),
                "direccion": getattr(nodes[i], "direccion", None),
                "lat": float(nodes[i].lat), "lon": float(nodes[i].lon),
                "posicion_en_ruta": (pos.get(int(i)) + 1) if pos.get(int(i)) is not None else None,
            } for i in grp],
            "distancia_m": round(dist, 0),
            "servicio_mas_cercano": {"rpu": getattr(nodes[near], "rpu", None),
                                     "direccion": getattr(nodes[near], "direccion", None)},
            "distancia_parking_m": round(d_park, 0) if d_park is not None else None,
            "ida_vuelta_min": round(ida_vuelta_min, 1),
            "sugerencia": (
                f"Está a {dist:.0f} m del resto de la ruta (~{ida_vuelta_min:.0f} min de ida y vuelta a pie). "
                "Con camioneta: léelo al llegar o al salir de la ruta. Sin camioneta: déjalo para "
                "refoleo o pásalo a la ruta vecina."
            ),
        })
    out.sort(key=lambda a: -a["distancia_m"])
    return out


def _optimize_urban_streets(
    request: "OptimizeRequest",
    nodes: List[Node],
    ml,
    tipo_ruta: str,
    perfil: str,
    hour: int,
    budget: float,
    max_allowed: float,
    budget_src: str,
    dwell: float,
    dwell_src: str,
    hist_span: Optional[float],
    spatial: Dict[str, Any],
    t0: float,
) -> Dict[str, Any]:
    """
    Ruta urbana por CALLES completas:
      1) se detectan las calles (alineaciones de servicios),
      2) cada calle se recorre entera de una sola pasada (sin dejar pendientes),
      3) se ordenan las calles minimizando el recorrido, empezando y terminando en el parking.
    El parking puede ser el que eligió el lecturista (clic en el mapa) o el medoide automático.
    """
    num_nodes = len(nodes)

    # ---- parking (usuario o automático) ----
    mode = (getattr(request, "parking_mode", None) or "auto").strip().lower()
    user_park = None
    if mode == "user" and (request.parking_lat is not None or request.parking_rpu):
        user_park = resolve_user_parking(
            nodes, request.parking_lat, request.parking_lon, request.parking_rpu,
        )
    if user_park is not None:
        parking = user_park
        park_method = "usuario_anclado"
    else:
        parking = find_medoid_parking(nodes)
        park_method = "medoid_anclado"
    park_rpu = getattr(parking, "rpu", None)
    park_idx = next((i for i, nd in enumerate(nodes) if nd is parking), None)

    # ---- plan por calles ----
    t_plan = time_mod.time()
    addr_list = [getattr(n, "direccion", None) for n in nodes]
    dens_early = _node_densities(nodes)
    plan_cands = []
    base_hist = None

    xy_walk = _nodes_xy(nodes)
    depot_walk = xy_walk[park_idx] if park_idx is not None else None
    # calles reales (OpenStreetMap): cuadra y banqueta de cada medidor + distancia caminando
    osm_ctx = None
    try:
        import osm_calles
        ways_ = osm_calles.get_ways(nodes)
        if ways_:
            osm_ctx = osm_calles.network_context(nodes, xy_walk, ways_, cross_pen=STREET_CROSS_PENALTY_M)
        logger.info("🗺️ Calles reales: %s", "sí (%d medidores pegados a su calle)" % int(osm_ctx["snapped"].sum())
                    if osm_ctx else "no disponibles; se usa la dirección")
    except Exception as e:
        logger.warning("calles reales (OpenStreetMap): %s", e)
        osm_ctx = None
    walk_dist = osm_ctx["dist"] if osm_ctx is not None else None

    def _add_plan_candidate(cid, label, p):
        o_ = p["order"]
        # quitar los picos (meterse a la manzana o cruzar la calle por un servicio y regresar)
        try:
            o_fix, n_mov = repair_walk_spikes(o_, xy_walk, depot_xy=depot_walk,
                                              node_dist=walk_dist, depot_idx=park_idx)
            if n_mov and sorted(o_fix) == sorted(o_) and len(o_fix) == len(o_):
                p = dict(p)
                p["order"] = o_fix
                p["walk_spikes_fixed"] = int(n_mov)
                if p.get("unit_of"):
                    p["unit_of"] = relabel_moved_units(o_fix, p["unit_of"], xy_walk)
                logger.info("   · %s: %d picos de caminata corregidos (%.2f → %.2f km)", cid, n_mov,
                            path_length_km(o_, nodes), path_length_km(o_fix, nodes))
                o_ = o_fix
        except Exception as e:
            logger.warning("picos de caminata (%s): %s", cid, e)
        if walk_dist is not None:
            try:
                o_pol = polish_walk_order(o_, walk_dist, depot_idx=park_idx)
                if sorted(o_pol) == sorted(o_) and len(o_pol) == len(o_) and (park_idx is None or o_pol[0] == o_[0]):
                    p = dict(p)
                    p["order"] = o_pol
                    if p.get("unit_of"):
                        p["unit_of"] = relabel_moved_units(o_pol, p["unit_of"], xy_walk)
                    o_ = o_pol
            except Exception as e:
                logger.warning("pulido por calles (%s): %s", cid, e)
            try:
                o_pk, n_pk = pickup_on_the_way(o_, walk_dist, depot_idx=park_idx)
                if n_pk and sorted(o_pk) == sorted(o_) and len(o_pk) == len(o_) and (park_idx is None or o_pk[0] == o_[0]):
                    p = dict(p)
                    p["order"] = o_pk
                    p["pickups"] = int(n_pk)
                    if p.get("unit_of"):
                        p["unit_of"] = relabel_moved_units(o_pk, p["unit_of"], xy_walk)
                    o_ = o_pk
            except Exception as e:
                logger.warning("leer de paso (%s): %s", cid, e)
            try:
                if osm_ctx is not None:
                    _ok = osm_ctx["snapped"]
                    ukey = [(int(osm_ctx["cuadra"][i]), int(osm_ctx["lado"][i])) if _ok[i] else None
                            for i in range(len(nodes))]
                    o_mg, n_mg = merge_split_sidewalks(o_, walk_dist, ukey, depot_idx=park_idx)
                    if n_mg and sorted(o_mg) == sorted(o_) and (park_idx is None or o_mg[0] == o_[0]):
                        p = dict(p)
                        p["order"] = o_mg
                        if p.get("unit_of"):
                            p["unit_of"] = relabel_moved_units(o_mg, p["unit_of"], xy_walk)
                        o_ = o_mg
            except Exception as e:
                logger.warning("banquetas en dos pasadas (%s): %s", cid, e)
        net_km = None
        if walk_dist is not None:
            oo = np.array(o_)
            net_km = float(walk_dist[oo[:-1], oo[1:]].sum()) / 1000.0
        plan_cands.append({
            "id": cid, "label": label, "plan": p, "order": o_,
            "model_min": estimate_route_minutes(o_, nodes, ml, perfil, hour, dwell, parking, dens_early),
            "km": path_length_km(o_, nodes),
            "jumps": count_long_jumps(o_, nodes, thr_m=80.0),
            "jumps150": count_long_jumps(o_, nodes, thr_m=150.0),
            "returns": count_street_returns(o_, p["unit_of"]) if p.get("unit_of") else 0,
            "frag": _fragmentacion(o_, nodes),
            "net_km": net_km,
        })

    # a) orden propio: calles completas, mínimo recorrido
    _add_plan_candidate(
        "street_blocks", "Por calles completas (cada calle de una sola pasada)",
        plan_by_streets(nodes, parking_idx=park_idx, addresses=addr_list, osm=osm_ctx),
    )
    # a1) parking elegido por el lecturista (o en una orilla): armar el recorrido como si el parking
    #     estuviera en el centro y luego "girarlo" para que empiece y termine en el parking elegido.
    #     El recorrido es un circuito, así que girarlo no lo alarga; anclado en la orilla el armado
    #     sale peor (1401 con parking en Yucatán: 11.0 km anclado vs 10.4 km girado).
    if park_idx is not None:
        try:
            med_ = find_medoid_parking(nodes)
            med_idx = next((i for i, nd in enumerate(nodes) if nd is med_), None)
            if med_idx is not None and med_idx != park_idx:
                p_med = plan_by_streets(nodes, parking_idx=med_idx, addresses=addr_list, osm=osm_ctx)
                om_ = list(p_med["order"])
                if sorted(om_) == list(range(len(nodes))):
                    k_ = om_.index(park_idx)
                    r1 = om_[k_:] + om_[:k_]
                    r2 = [r1[0]] + r1[1:][::-1]
                    def _closed(o):
                        if walk_dist is not None:
                            oo = np.array(o + [o[0]])
                            return float(walk_dist[oo[:-1], oo[1:]].sum())
                        return path_length_km(o + [o[0]], nodes)
                    p_rot = dict(p_med)
                    p_rot["order"] = min((r1, r2), key=_closed)
                    _add_plan_candidate(
                        "street_blocks_girado", "Por calles completas, girado para empezar en tu parking", p_rot)
        except Exception as e:
            logger.warning("recorrido girado al parking: %s", e)
    # a2) igual, pero sabiendo por dónde cortan camino los lecturistas (aprender_atajos.py)
    atajos_hoy = []
    try:
        _rpus_hoy = [str(n.rpu).strip() if getattr(n, "rpu", None) else None for n in nodes]
        if ml is not None and hasattr(ml, "atajos_para"):
            _idx_rpu = {r: i for i, r in enumerate(_rpus_hoy) if r}
            for a_ in ml.atajos_para([r for r in _rpus_hoy if r]):
                i_, j_ = _idx_rpu.get(a_["rpu_a"]), _idx_rpu.get(a_["rpu_b"])
                if i_ is not None and j_ is not None:
                    atajos_hoy.append({**a_, "i": i_, "j": j_})
        if atajos_hoy:
            _add_plan_candidate(
                "street_blocks_atajos", "Por calles completas, usando los atajos de los lecturistas",
                plan_by_streets(nodes, parking_idx=park_idx, addresses=addr_list, osm=osm_ctx,
                                shortcut_nodes=[(a_["i"], a_["j"]) for a_ in atajos_hoy]),
            )
    except Exception as e:
        logger.warning("atajos de los lecturistas: %s", e)
    # mejor marca guardada de esta ruta (mejores_recorridos.py)
    mejor_mem = None
    try:
        if ml is not None and hasattr(ml, "mejor_recorrido"):
            mejor_mem = ml.mejor_recorrido(
                current_rpus=[str(n.rpu).strip() for n in nodes if getattr(n, "rpu", None)] or None)
    except Exception as e:
        logger.warning("mejor recorrido guardado: %s", e)
    # b) orden de los lecturistas (Detallados) MEJORADO: cambios pequeños que solo se aceptan si bajan
    #    caminata + penalización por cambiar de calle, con tope de pasadas por calle
    try:
        cur_rpus = [str(n.rpu).strip() for n in nodes if getattr(n, "rpu", None)] or None
        hc_list = ml.get_order_candidates(str(request.tarea or "").strip(), current_rpus=cur_rpus) if ml is not None else []
        base_plan = plan_cands[0]["plan"]
        key_ = base_plan["unit_of"]
        xy_ = _nodes_xy(nodes)
        # Base = el mes cuyo ORDEN sale más rápido con el modelo sobre los servicios de hoy
        # (no el mes más rápido en campo: ese tiempo también depende del lecturista, el clima y las pausas).
        bases_ = []
        hc_try = list((hc_list or [])[:6])
        if mejor_mem and mejor_mem.get("mejor", {}).get("orden_rpu") and not any(
                h.get("source") == mejor_mem["mejor"].get("source") for h in hc_try):
            mm0 = mejor_mem["mejor"]
            hc_try.append({**mm0, "span_min": mm0.get("real_total_min"),
                           "tiempo_sin_pausas_min": mm0.get("real_sin_pausas_min"),
                           "label": "hist:" + str(mm0.get("source") or "mejor")})
        if park_idx is not None:
            for hc in hc_try:
                ho_ = order_from_history(nodes, hc["orden_rpu"])
                if not ho_ or len(ho_) != len(nodes) or len(set(ho_)) != len(nodes):
                    continue
                r0 = ho_.index(park_idx)
                st_ = list(ho_[r0:]) + list(ho_[:r0])     # el parking queda primero (y el recorrido cierra ahí)
                try:
                    mm_ = estimate_route_minutes(st_, nodes, ml, perfil, hour, dwell, parking, dens_early)
                except Exception:
                    continue
                bases_.append((mm_, hc, st_))
        bases_.sort(key=lambda t_: t_[0])
        for _mm, hc, start_ in bases_[:1]:
            base_hist = {"hc": hc, "order": start_}
            got = None
            t_ref = time_mod.time()
            cur_ = list(start_)
            # Penalización creciente; cada intento CONTINÚA desde el anterior (no empieza de cero),
            # hasta que ninguna calle pase del tope de pasadas.
            for lam_ in (REFINE_STREET_CHANGE_M, 120.0, 170.0, 250.0, 400.0):
                o1_ = refine_runs(cur_, xy_, key_, lam=lam_, cap=REFINE_MAX_PASSES)
                o2_ = refine_order_cap(o1_, xy_, key_, lam=lam_, cap=REFINE_MAX_PASSES)
                if sorted(o2_) != list(range(len(nodes))):
                    break
                cur_ = o2_
                if max(_key_blocks([key_[i] for i in o2_]).values()) <= REFINE_MAX_PASSES:
                    got = (lam_, o2_)
                    break
            if got is not None:
                pc = dict(base_plan)
                pc["order"] = got[1]
                _add_plan_candidate(
                    "hist_refined:" + str(hc.get("label") or "hist"),
                    "Orden de los lecturistas mejorado (máx. %d pasadas por calle)" % REFINE_MAX_PASSES,
                    pc,
                )
    except Exception as e:
        logger.warning("mejora del orden histórico: %s", e)
    for pc_ in plan_cands:
        logger.info("   · candidato %s: %.2f km por calles", pc_["id"], pc_.get("net_km") or -1)
        logger.info("   · candidato %s: %.0f min (modelo) | %.2f km | saltos>80m=%d (>150m=%d) | regresos=%d | zonas partidas=%.1f%%",
                    pc_["id"], pc_["model_min"], pc_["km"], pc_["jumps"], pc_.get("jumps150", 0), pc_.get("returns", 0),
                    pc_.get("frag", 0.0))
    # Puntaje = minutos del modelo + castigo por regresos/brincos largos. El modelo casi no castiga
    # caminar 200 m de regreso por la misma calle, pero en campo es lo que más molesta al lecturista.
    for c_ in plan_cands:
        c_["score"] = (c_["model_min"] + JUMP_PENALTY_MIN * c_["jumps"]
                       + LONG_JUMP_PENALTY_MIN * c_.get("jumps150", 0)
                       + STREET_RETURN_PENALTY_MIN * c_.get("returns", 0)
                       + FRAG_PENALTY_MIN * c_.get("frag", 0.0)
                       # lo que el modelo no ve: rodear manzanas y cruzar calles (caminando por las calles reales)
                       + (WALK_NET_MIN_PER_KM * max(0.0, c_["net_km"] - c_["km"]) if c_.get("net_km") else 0.0))
    chosen = min(plan_cands, key=lambda c_: (c_["score"], c_["jumps"]))
    plan = chosen["plan"]
    order = plan["order"]
    chosen_label = chosen["label"]
    logger.info(
        "🛣️ Plan por calles: %d calles | ángulo cuadrícula %.1f° (fuerza %.2f) | %.2fs | parking=%s (%s)",
        plan["n_streets"], plan["grid_angle_deg"], plan["grid_strength"],
        time_mod.time() - t_plan, park_rpu, park_method,
    )

    # ---- tiempo estimado (RF por lotes) ----
    # est_model = promedio del modelo (incluye las pausas que traen los Detallados históricos).
    dens = _node_densities(nodes)
    est_model = estimate_route_minutes(order, nodes, ml, perfil, hour, dwell, parking, dens)
    pause_frac = _pause_free_fraction(ml, perfil)

    # ---- historial de la RUTA (todos los meses; se encuentra por los RPU, no por la tarea) ----
    current_rpus = [str(n.rpu).strip() for n in nodes if getattr(n, "rpu", None)] or None
    refs = []
    calib = 1.0

    def _fnum(v):
        try:
            return float(v) if v is not None else None
        except Exception:
            return None
    try:
        if ml is not None and current_rpus:
            hist_all = ml.route_history(str(request.tarea or ""), current_rpus=current_rpus)
            for hc in hist_all[:12]:
                ho = order_from_history(nodes, hc["orden_rpu"])
                if not ho:
                    continue
                n_hist = len(hc.get("orden_rpu") or [])
                scale = (len(ho) / float(n_hist)) if n_hist > 50 else 1.0
                sp = _fnum(hc.get("span_min"))
                wk = _fnum(hc.get("tiempo_sin_pausas_min"))
                refs.append({
                    "label": hc.get("label") or "hist",
                    "source": hc.get("source"),
                    "mes": hc.get("mes"),
                    "tarea": hc.get("tarea"),
                    "ruta_id": hc.get("ruta_id"),
                    "lecturista": hc.get("lecturista"),
                    "order": ho,
                    "span": sp * scale if sp is not None else None,
                    "work": wk * scale if wk is not None else None,
                    "pausas_n": hc.get("pausas_n"),
                    "pausas_min": hc.get("pausas_min"),
                    "n_anomalias": hc.get("n_anomalias"),
                    "km": path_length_km(ho, nodes),
                    "jumps": count_long_jumps(ho, nodes, thr_m=80.0),
                    "street_returns": count_street_returns(ho, plan["unit_of"]),
                    "is_base": bool(base_hist and hc.get("source") == base_hist["hc"].get("source")),
                })
    except Exception as e:
        logger.warning("historial de la ruta: %s", e)

    # Calibración suave (solo para el tiempo "con pausas"): tiempo real (con descansos) / modelo,
    # mediana de todos los meses de la ruta.
    for r in refs:
        try:
            r["model_min"] = estimate_route_minutes(r["order"], nodes, ml, perfil, hour, dwell, parking, dens)
        except Exception:
            r["model_min"] = None
    ratios = [r["span"] / r["model_min"] for r in refs if r.get("span") and r.get("model_min") and r["model_min"] > 30]
    if ratios:
        calib = float(min(1.25, max(0.75, float(np.median(ratios)))))
    est_con_pausas = est_model * calib          # jornada típica, con descansos / interrupciones
    est_final = est_model * pause_frac          # tiempo de lectura SIN descansos (ritmo de trabajo)

    jumps_final = count_long_jumps(order, nodes, thr_m=80.0)
    km_final = path_length_km(order, nodes)
    returns_final = count_street_returns(order, plan["unit_of"])
    logger.info(
        "🏁 Orden por calles: %.0f min sin descansos | %.0f min con pausas típicas (modelo %.0f, sin-pausas ×%.2f, calib ×%.2f) | %.2f km | saltos>80m=%d | regresos a calles=%d",
        est_final, est_con_pausas, est_model, pause_frac, calib, km_final, jumps_final, returns_final,
    )
    for r in refs:
        logger.info(
            "   · referencia %s: %.1f km | saltos>80m=%d | regresos a calles=%d | tiempo real ~%s min",
            r["label"], r["km"], r["jumps"], r["street_returns"],
            f"{r['span']:.0f}" if r["span"] else "?",
        )

    # ---- panel "¿Cómo se eligió esta ruta?" ----
    candidates_info = []
    for pc_ in plan_cands:
        candidates_info.append({
            "id": pc_["id"],
            "label": pc_["label"],
            "minutes": round(float(pc_["model_min"] * pause_frac), 1),
            "jumps_over_80m": int(pc_["jumps"]),
            "km": round(pc_["km"], 2),
            "street_returns": int(count_street_returns(pc_["order"], pc_["plan"]["unit_of"])),
            "zonas_partidas_pct": round(float(pc_.get("frag", 0.0)), 1),
            "is_winner": pc_ is chosen,
            "is_historical": False,
        })
    for r in refs:
        ref_min = r["model_min"] * pause_frac if r.get("model_min") else None
        candidates_info.append({
            "id": r["label"],
            "label": f"Orden real de {r.get('mes') or 'un ciclo anterior'}" + (f" (tarea {r['tarea']})" if r.get("tarea") else ""),
            "minutes": round(float(ref_min), 1) if ref_min else None,
            "real_span_min": round(float(r["span"]), 1) if r["span"] else None,
            "jumps_over_80m": int(r["jumps"]),
            "km": round(r["km"], 2),
            "street_returns": int(r["street_returns"]),
            "is_winner": False,
            "is_historical": True,
        })
    # ---- historial de la ruta y de dónde sale el ahorro ----
    route_history_info = []
    best_work = min([r["work"] for r in refs if r.get("work")] or [None]) if refs else None
    for r in refs:
        route_history_info.append({
            "mes": r.get("mes"),
            "tarea": r.get("tarea"),
            "ruta_id": r.get("ruta_id"),
            "lecturista": r.get("lecturista"),
            "real_total_min": round(r["span"], 1) if r.get("span") else None,
            "pausas_n": r.get("pausas_n"),
            "pausas_min": r.get("pausas_min"),
            "real_sin_pausas_min": round(r["work"], 1) if r.get("work") else None,
            "vs_mejor_min": round(r["work"] - best_work, 1) if (r.get("work") and best_work) else None,
            "orden_con_modelo_min": round(r["model_min"] * pause_frac, 1) if r.get("model_min") else None,
            "km": round(r["km"], 2),
            "anomalias": r.get("n_anomalias"),
            "es_base": r.get("is_base", False),
        })
    # ---- memoria del mejor recorrido de la ruta ----
    mejor_info = None
    try:
        if mejor_mem and mejor_mem.get("mejor"):
            mm = mejor_mem["mejor"]
            ref_m = next((r for r in refs if r.get("source") and r.get("source") == mm.get("source")), None)
            m_min = (ref_m["model_min"] * pause_frac) if (ref_m and ref_m.get("model_min")) else None
            m_km = ref_m["km"] if ref_m else None
            if m_min is None and mm.get("orden_rpu"):
                ho_m = order_from_history(nodes, mm["orden_rpu"])
                if ho_m:
                    m_min = estimate_route_minutes(ho_m, nodes, ml, perfil, hour, dwell, parking, dens) * pause_frac
                    m_km = path_length_km(ho_m, nodes)
            mejor_info = {
                "ruta_id": mejor_mem.get("ruta_id"),
                "mes": mm.get("mes"), "tarea": mm.get("tarea"), "lecturista": mm.get("lecturista"),
                "n_rpu": mm.get("n_rpu"),
                "real_total_min": mm.get("real_total_min"),
                "real_sin_pausas_min": mm.get("real_sin_pausas_min"),
                "pausas_min": mm.get("pausas_min"),
                "seg_por_servicio": mm.get("seg_por_servicio"),
                "km_real": mm.get("km"),
                "n_meses_comparados": mejor_mem.get("n_meses"),
                "orden_con_modelo_min": round(m_min, 1) if m_min else None,
                "orden_km": round(m_km, 2) if m_km else None,
                "propuesta_min": round(float(est_final), 1),
                "propuesta_km": round(km_final, 2),
                "diferencia_min": round(float(est_final) - m_min, 1) if m_min else None,
                "ranking": (mejor_mem.get("ranking") or [])[:6],
            }
    except Exception as e:
        logger.warning("mejor recorrido: %s", e)
    # ---- atajos de los lecturistas ----
    atajos_info = None
    if atajos_hoy:
        vistos, lst_ = set(), []
        for a_ in atajos_hoy:
            k_ = tuple(sorted((a_["calle_a"], a_["calle_b"])))
            if k_ in vistos:
                continue
            vistos.add(k_)
            lst_.append({"calle_a": a_["calle_a"], "calle_b": a_["calle_b"], "veces": a_.get("veces"),
                         "meses": a_.get("meses"), "ahorro_m": round((a_.get("rodeo_m") or 0) - (a_.get("d_m") or 0)),
                         "rpu_a": a_["rpu_a"], "rpu_b": a_["rpu_b"]})
        _ca = next((c_ for c_ in plan_cands if c_["id"] == "street_blocks_atajos"), None)
        _sb = next((c_ for c_ in plan_cands if c_["id"] == "street_blocks"), None)
        atajos_info = {
            "lista": lst_,
            "usados_en_la_propuesta": bool(_ca and list(_ca["order"]) == list(order)),
            # en zonas sin cuadrícula el planeador ya mide la caminata en línea recta: el atajo no cambia nada
            "sin_efecto_hoy": bool(_ca and _sb and list(_ca["order"]) == list(_sb["order"])),
        }
    # ---- servicios aislados ----
    try:
        aislados_info = _isolated_services(nodes, perfil, order=order, park_idx=park_idx)
    except Exception as e:
        logger.warning("servicios aislados: %s", e)
        aislados_info = []

    savings = []
    if mejor_info and mejor_info.get("orden_con_modelo_min"):
        savings.append(
            f"Mejor marca de esta ruta: {mejor_info['mes']}"
            + (f" ({mejor_info['lecturista'].title()})" if mejor_info.get("lecturista") else "")
            + f", {mejor_info['real_sin_pausas_min']:.0f} min sin pausas"
            + (f" ({mejor_info['seg_por_servicio']:.1f} s por servicio)" if mejor_info.get("seg_por_servicio") else "")
            + f". Ese mismo orden con los servicios de hoy: {math.floor(mejor_info['orden_con_modelo_min'] + 0.5):.0f} min; "
            + f"la propuesta: {math.floor(est_final + 0.5):.0f} min"
            + (" (prácticamente igual)." if abs(mejor_info['diferencia_min']) < 0.5
               else f" ({mejor_info['diferencia_min']:+.0f} min).")
        )
    _rapido = min(plan_cands, key=lambda c_: c_["model_min"])
    if _rapido is not chosen and _rapido.get("frag", 0) - chosen.get("frag", 0) >= 5:
        savings.append(
            f"Se prefirió este orden aunque «{_rapido['label']}» daba "
            f"{(chosen['model_min'] - _rapido['model_min']) * pause_frac:.0f} min menos: ese otro deja zonas a medias "
            f"y regresa después ({_rapido['frag']:.0f} % de vecinos leídos muy separados contra {chosen['frag']:.0f} %). "
            "Este barre la colonia por franjas, como el lecturista."
        )
    if atajos_info:
        savings.append(
            f"Atajos aprendidos de los lecturistas en esta ruta: {len(atajos_info['lista'])} ("
            + ", ".join(f"{a['calle_a'].title()} ↔ {a['calle_b'].title()}" for a in atajos_info["lista"][:3])
            + "). " + ("Aquí las calles no forman cuadrícula y la caminata ya se mide en línea recta, "
                       "así que no cambian el orden de hoy." if atajos_info["sin_efecto_hoy"]
                       else "La propuesta los usa." if atajos_info["usados_en_la_propuesta"]
                       else "Se probaron, pero otra opción salió mejor.")
        )
    if aislados_info:
        n_srv = sum(len(a["servicios"]) for a in aislados_info)
        savings.append(
            f"Servicios aislados: {n_srv} (a más de {aislados_info[-1]['distancia_m']:.0f} m del resto). "
            "Conviene leerlos con la camioneta o dejarlos para refoleo; ver el aviso."
        )
    base_ref = next((r for r in refs if r.get("is_base")), None)
    if base_ref is None and refs:
        base_ref = min((r for r in refs if r.get("model_min")), key=lambda r: r.get("work") or 1e9, default=None)
    if base_ref is not None and base_ref.get("model_min"):
        b_min = base_ref["model_min"] * pause_frac
        d_min = est_final - b_min
        d_km = km_final - base_ref["km"]
        uo = plan["unit_of"]
        b_over = sum(1 for v in _key_blocks([uo[i] for i in base_ref["order"]]).values() if v > REFINE_MAX_PASSES)
        p_over = sum(1 for v in _key_blocks([uo[i] for i in order]).values() if v > REFINE_MAX_PASSES)
        savings.append(
            f"Se compara contra el orden real de {base_ref.get('mes') or 'un ciclo anterior'}"
            + (f" (tarea {base_ref['tarea']})" if base_ref.get("tarea") else "")
            + ", el mes cuyo orden sale más rápido con el modelo"
            + ". Ambos medidos con el mismo modelo, para que el lecturista, el clima y las pausas no cuenten."
        )
        savings.append(f"Tiempo estimado: {est_final:.0f} min contra {b_min:.0f} min ({d_min:+.0f} min).")
        savings.append(f"Caminata: {km_final:.2f} km contra {base_ref['km']:.2f} km ({d_km:+.2f} km).")
        savings.append(f"Saltos de más de 80 m: {jumps_final} contra {base_ref['jumps']}.")
        savings.append(
            f"Calles recorridas en más de {REFINE_MAX_PASSES} pasadas: {p_over} contra {b_over}; "
            f"regresos a calles ya recorridas: {returns_final} contra {base_ref['street_returns']}."
        )

    decision_info = {
        "winner": chosen["id"],
        "winner_label": chosen_label,
        "ruta_id": (refs[0].get("ruta_id") if refs else None),
        "route_history": route_history_info,
        "savings": savings,
        "mejor_recorrido": mejor_info,
        "atajos": atajos_info,
        "aislados": aislados_info,
        "estimated_lectura_min": round(float(est_final), 1),
        "jumps_over_80m": int(jumps_final),
        "n_candidates": len(candidates_info),
        "reason": (
            (
                f"Se tomó el orden real del mes de esta ruta cuyo recorrido sale más rápido con el modelo"
                f"{' (' + str(base_hist['hc'].get('mes')) + ')' if base_hist and base_hist['hc'].get('mes') else ''} "
                f"y se mejoró con cambios pequeños: cada cambio solo se aceptó si bajaba el recorrido sin pasar "
                f"de {REFINE_MAX_PASSES} pasadas por calle. Inicia y termina en el parking. "
                f"Tiempo estimado de lectura ~{est_final:.0f} min sin descansos "
                f"(~{est_con_pausas:.0f} min en una jornada típica con pausas)."
            ) if str(chosen["id"]).startswith("hist_refined") else (
            f"Las {num_nodes} lecturas se agruparon en {plan['n_streets']} calles. Cada calle se recorre "
            f"completa, de una sola pasada, antes de pasar a la siguiente (regresos a una calle ya "
            f"recorrida: {returns_final}). El orden de las calles busca el menor recorrido a pie, "
            f"iniciando y terminando en el parking"
            f"{' que eligió el lecturista' if user_park is not None else ' sugerido'}. "
            f"Tiempo estimado de lectura ~{est_final:.0f} min sin descansos "
            f"(~{est_con_pausas:.0f} min en una jornada típica con pausas)."
            )
        ),
        "candidates": candidates_info,
        "warnings": list(_GPS_WARNING.get() or []),
        "gps_fixed_coords": dict(_GPS_FIXED.get() or {}),
        "criteria": [
            "Cada calle se toma completa antes de salir de ella",
            "Menor recorrido a pie entre calles, con inicio y fin en el parking",
            "En la calle del parking: un tramo al salir y el resto al regresar (sin volver por la misma banqueta)",
            f"Se elige la opción con menos minutos, sumando {JUMP_PENALTY_MIN:.0f} min por cada brinco de más de 80 m, {LONG_JUMP_PENALTY_MIN:.0f} min más si pasa de 150 m y {STREET_RETURN_PENALTY_MIN:.0f} min por cada regreso a una calle ya recorrida",
            "Tiempo = modelo de tiempos entrenado con los Detallados; 'sin descansos' descuenta las pausas largas que traen esos históricos",
        ],
    }

    # ---- respuesta ----
    trips = [{
        "day": 1,
        "order": order,
        "parking": {
            "lat": parking.lat,
            "lon": parking.lon,
            "rpu": park_rpu,
            "method": park_method,
            "requerido": True,
        },
        "total_time_min": round(float(est_final), 1),
        "num_points": len(order),
    }]
    # banqueta de cada servicio y cruces a la banqueta de enfrente (para el modo "Ver sentido")
    try:
        if osm_ctx is not None:
            _ok, _ld, _wy = osm_ctx["snapped"], osm_ctx["lado"], osm_ctx["way"]
            _rp = [str(getattr(nd, "rpu", "") or "").strip() for nd in nodes]
            trips[0]["banqueta"] = {_rp[i]: int(_ld[i]) for i in range(len(nodes)) if _ok[i] and _rp[i]}
            trips[0]["cruces"] = [[_rp[a], _rp[b]] for a, b in zip(order[:-1], order[1:])
                                  if _ok[a] and _ok[b] and _wy[a] == _wy[b] and _ld[a] != _ld[b]]
    except Exception as e:
        logger.warning("banquetas para el mapa: %s", e)
    elapsed = time_mod.time() - t0
    logger.info("✅ %.2fs | 1 día | %d visitas | order=%s", elapsed, len(order), chosen["id"])

    anomaly_alerts = _anomaly_alerts_for_nodes(ml, nodes)

    try:
        edges = inter_cluster_edges_from_order(
            order, spatial.get("cluster_id_by_index") or [], nodes, min_gap_m=120.0,
        )
        spatial["inter_cluster_edges"] = edges
        spatial["n_vehicle_gaps"] = len(edges)
    except Exception as e:
        logger.warning("inter_cluster_edges: %s", e)
        spatial["inter_cluster_edges"] = []
        spatial["n_vehicle_gaps"] = 0
    spatial_out = dict(spatial)
    spatial_out["cluster_id_by_index"] = spatial.get("cluster_id_by_index") or []

    return {
        "status": "ok",
        "trips": trips,
        "total_trips": 1,
        "total_nodes": num_nodes,
        "total_visits": len(order),
        "unique_ids": len(set(order)),
        "execution_time_sec": round(elapsed, 2),
        "budget_source": budget_src,
        "budget_min_used": round(budget, 1),
        "max_min_allowed": round(max_allowed, 1),
        "dwell_source": dwell_src,
        "suggested_dwell_min": round(dwell, 3),
        "ml_used": ml is not None,
        "order_source": chosen_label,
        "historical_span_min": hist_span,
        "forced_single_day": True,
        "estimated_lectura_min": round(float(est_final), 1),
        "estimated_con_pausas_min": round(float(est_con_pausas), 1),
        "tipo_ruta": tipo_ruta,
        "perfil": perfil,
        "poblacion": _POBLACION.get(),
        "zona_agencia": (_POBLACION.get() or {}).get("zona_agencia") or request.zona_agencia,
        "productividad_limite_min": 390.0,
        "productividad_ok": bool(est_con_pausas <= 390.0 + 5.0),
        "parking_requerido": True,
        "anomaly_alerts": anomaly_alerts,
        "anomaly_alerts_count": len(anomaly_alerts),
        "decision": decision_info,
        "spatial": spatial_out,
        "street_plan": {
            "n_streets": plan["n_streets"],
            "grid_angle_deg": plan["grid_angle_deg"],
            "grid_strength": plan["grid_strength"],
            "street_returns": int(returns_final),
            "walk_km": round(km_final, 2),
            "model_calibration": round(calib, 3),
            "pause_free_fraction": round(pause_frac, 3),
            "n_loops": plan.get("n_loops", 0),
            "street_source": ("calles_reales" if osm_ctx is not None else plan.get("street_source", "geometria")),
        },
    }



# ---------- Endpoint ----------

_GPS_WARNING: "contextvars.ContextVar[list]" = contextvars.ContextVar("cfe_gps_warning", default=[])
# RPU -> [lat, lon] históricos usados en lugar de los del archivo (para que el frontend dibuje bien)
_GPS_FIXED: "contextvars.ContextVar[dict]" = contextvars.ContextVar("cfe_gps_fixed", default={})
GPS_INPUT_DUDOSO_M = 40.0


def _check_input_gps(nodes: List[Node], ml) -> Optional[str]:
    """
    Compara las coordenadas que llegan del frontend contra las de meses anteriores (mismo RPU).
    Si la mayoría cae lejos (GPS del archivo dañado), usa las coordenadas históricas para armar
    la ruta y devuelve un aviso. No toca nada si el archivo está bien o no hay historial.
    """
    if ml is None or not nodes or not hasattr(ml, "reference_coords"):
        return None
    ref = ml.reference_coords() or {}
    if not ref:
        return None
    devs = []
    for n in nodes:
        r = ref.get(str(n.rpu).strip()) if getattr(n, "rpu", None) else None
        if r is None:
            continue
        dy = (float(n.lat) - r[0]) * 110540.0
        dx = (float(n.lon) - r[1]) * 111320.0 * math.cos(math.radians(r[0]))
        devs.append((n, math.hypot(dx, dy), r))
    if len(devs) < max(30, 0.5 * len(nodes)):
        return None
    med = float(np.median([d for _, d, _ in devs]))
    if med <= GPS_INPUT_DUDOSO_M:
        return None
    fixed = 0
    fixed_map = {}
    for n, d, r in devs:
        if d > 25.0:
            n.lat, n.lon = r[0], r[1]
            fixed += 1
            fixed_map[str(n.rpu).strip()] = [round(r[0], 7), round(r[1], 7)]
    _GPS_FIXED.set(fixed_map)
    msg = (
        f"⚠️ Las coordenadas del archivo cargado no coinciden con las de meses anteriores "
        f"(desvío mediano {med:.0f} m; lo normal es ~12 m). Parece un problema de GPS en ese Detallado. "
        f"Para armar la ruta se usaron las coordenadas históricas de {fixed} de {len(nodes)} servicios; "
        f"en el mapa pueden verse saltos porque los marcadores siguen en la posición del archivo."
    )
    logger.warning(msg)
    return msg


OUTLIER_GAP_M = 500.0        # un grupito a más de esto (en línea recta) del grupo principal = fuera de ruta
OUTLIER_MAX_FRAC = 0.01      # ... y que sea chico (máx. 1 % de los servicios, mínimo 3)


def detect_out_of_route(nodes, keep_idx=None, gap_m=OUTLIER_GAP_M):
    """Servicios con GPS lejos del grupo de la ruta (p. ej. uno en la carretera a 3 km).
    Se agrupan los servicios que están a menos de L metros entre sí (L se ajusta a la densidad
    de la ruta, mínimo 150 m); los grupitos chicos a más de `gap_m` del grupo principal son
    'fuera de ruta'. Devuelve [(índice, distancia al grupo principal en m)]."""
    from scipy.sparse import csr_matrix
    from scipy.sparse.csgraph import connected_components
    n = len(nodes)
    if n < 30:
        return []
    xy = _nodes_xy(nodes)
    D = np.sqrt(((xy[:, None, :] - xy[None, :, :]) ** 2).sum(-1))
    np.fill_diagonal(D, np.inf)
    L = max(150.0, 6.0 * float(np.percentile(D.min(1), 90)))
    k, lab = connected_components(csr_matrix(D <= L), directed=False)
    if k <= 1:
        return []
    sizes = np.bincount(lab)
    main = int(sizes.argmax())
    main_idx = np.nonzero(lab == main)[0]
    lim = max(3, int(OUTLIER_MAX_FRAC * n))
    out = []
    for c in range(k):
        if c == main or sizes[c] > lim:
            continue
        idx = np.nonzero(lab == c)[0]
        if keep_idx is not None and keep_idx in idx:
            continue
        g = float(D[np.ix_(idx, main_idx)].min())
        if g >= gap_m:
            out += [(int(i), g) for i in idx]
    return out


def _optimize_urban_with_outliers(request, nodes, *args):
    """Arma la ruta SIN los servicios fuera de ruta y los deja al final, para que un GPS mal
    puesto no deforme el orden de todo lo demás."""
    keep = None
    try:
        if (getattr(request, "parking_mode", None) or "auto").strip().lower() == "user":
            up = resolve_user_parking(nodes, request.parking_lat, request.parking_lon, request.parking_rpu)
            keep = next((i for i, nd in enumerate(nodes) if nd is up), None)
    except Exception:
        keep = None
    try:
        outs = detect_out_of_route(nodes, keep_idx=keep)
    except Exception as e:
        logger.warning("fuera de ruta: %s", e)
        outs = []
    if not outs:
        return _optimize_urban_streets(request, nodes, *args)
    out_set = {i for i, _ in outs}
    keep_map = [i for i in range(len(nodes)) if i not in out_set]
    res = _optimize_urban_streets(request, [nodes[i] for i in keep_map], *args)
    xy = _nodes_xy(nodes)
    trips = res.get("trips") or []
    for tr in trips:
        tr["order"] = [keep_map[i] for i in tr.get("order", [])]
    if trips:
        last = trips[-1]
        cur = last["order"][-1] if last["order"] else None
        rest = sorted(out_set)
        extra_min = 0.0
        dwell = float(args[7]) if len(args) > 7 else 0.5
        while rest:
            if cur is None:
                nxt = rest[0]
            else:
                nxt = min(rest, key=lambda j: float(np.hypot(*(xy[j] - xy[cur]))))
            d_m = float(np.hypot(*(xy[nxt] - xy[cur]))) if cur is not None else 0.0
            extra_min += (d_m / 70.0 if d_m < 400 else d_m / 300.0) + dwell   # lejos: se va en vehículo
            last["order"].append(nxt)
            rest.remove(nxt)
            cur = nxt
        last["num_points"] = len(last["order"])
        if last.get("total_time_min") is not None:
            last["total_time_min"] = round(float(last["total_time_min"]) + extra_min, 1)
    fr = [{"rpu": str(getattr(nodes[i], "rpu", "") or ""), "direccion": getattr(nodes[i], "direccion", None),
           "lat": float(nodes[i].lat), "lon": float(nodes[i].lon), "distancia_m": round(g)} for i, g in outs]
    res["fuera_de_ruta"] = fr
    res["total_nodes"] = len(nodes)
    res["total_visits"] = sum(len(t.get("order", [])) for t in trips)
    res["unique_ids"] = len({i for t in trips for i in t.get("order", [])})
    lista = "; ".join(f"{x['rpu']} ({x['direccion'] or 'sin dirección'}, a {x['distancia_m'] / 1000:.1f} km)" for x in fr[:8])
    msg = (f"📍 {len(fr)} servicio(s) fuera de ruta: su GPS cae lejos del resto de la ruta. "
           f"Se dejaron al FINAL del recorrido para que no deformen el orden: {lista}"
           f"{' …' if len(fr) > 8 else ''}. Revisa si su ubicación está mal o si son de otra ruta.")
    dec = res.setdefault("decision", {})
    dec.setdefault("warnings", []).append(msg)
    logger.info(msg)
    return res


@app.post("/optimize")
async def optimize_routes(request: OptimizeRequest):
    try:
        t0 = time_mod.time()
        nodes = request.nodes
        num_nodes = len(nodes)
        hour = int(request.hour) if request.hour is not None else 9

        budget, max_allowed, budget_src, prior, dwell, dwell_src = resolve_budget_and_dwell(request)
        ml = get_ml()
        tipo_ruta, perfil = resolve_route_profile(request, ml)
        _ACTIVE_PROFILE.set(perfil)
        try:
            gw_ = _check_input_gps(nodes, ml)
        except Exception as e:
            logger.warning("revisión de GPS: %s", e)
            gw_ = None
        _GPS_WARNING.set([gw_] if gw_ else [])
        if not gw_:
            _GPS_FIXED.set({})

        # ¿Forzar 1 día?
        # En Cd. Valles las rutas urbanas se operan siempre en UN día (como los Detallados).
        force_one = False
        hist_span = None
        if prior and prior.get("historical_span_min") is not None:
            hist_span = float(prior["historical_span_min"])
            if hist_span <= 420:
                force_one = True
        # Urbana: siempre 1 día (aunque no haya historial de esa tarea)
        if perfil == "urbana":
            force_one = True
        # Rural/mensual con historial razonable → 1 día
        if perfil == "disperso" and hist_span is not None and hist_span <= 600:
            force_one = True

        # A+B: métricas espaciales (informativo en todas; no cambia orden urbana)
        spatial = compute_spatial_metrics(nodes, perfil=perfil)
        logger.info(
            "📐 Área=%.3f km² | densidad=%.1f med/km² | clusters=%d (≤%.0fm) | gap≈%.0fm (%.0fs a pie)",
            spatial.get("area_km2", 0), spatial.get("density_per_km2", 0),
            spatial.get("n_clusters", 0), spatial.get("cluster_threshold_m", 0),
            spatial.get("avg_gap_m", 0), spatial.get("avg_gap_sec", 0),
        )

        logger.info(
            "📊 %d nodos | tipo=%s perfil=%s | dwell=%.3f min (%s) | budget=%.0f (max %.0f, %s) | "
            "force_1day=%s | ml=%s | tarea=%s",
            num_nodes, tipo_ruta, perfil, dwell, dwell_src, budget, max_allowed, budget_src,
            force_one, ml is not None, request.tarea,
        )

        if num_nodes == 0:
            return {
                "status": "ok",
                "trips": [],
                "total_trips": 0,
                "total_nodes": 0,
                "total_visits": 0,
                "unique_ids": 0,
                "execution_time_sec": 0.0,
                "budget_source": budget_src,
                "dwell_source": dwell_src,
                "suggested_dwell_min": round(dwell, 3),
                "ml_used": ml is not None,
                "order_source": "none",
            }

        # ----- Urbana: orden por CALLES completas -----
        if perfil == "urbana" and USE_STREET_PLANNER:
            try:
                return _optimize_urban_with_outliers(
                    request, nodes, ml, tipo_ruta, perfil, hour,
                    budget, max_allowed, budget_src, dwell, dwell_src,
                    hist_span, spatial, t0,
                )
            except Exception as e:
                logger.exception("Plan por calles falló; se usa el método anterior: %s", e)

        # ----- 1. Orden multi-start (más allá del historial) -----
        current_rpus = [
            str(n.rpu).strip() for n in nodes if getattr(n, "rpu", None)
        ] or None

        decision_info = {
            "winner": "pending",
            "winner_label": "Pendiente",
            "reason": "",
            "candidates": [],
            "warnings": list(_GPS_WARNING.get() or []),
        "gps_fixed_coords": dict(_GPS_FIXED.get() or {}),
        "criteria": [],
        }
        candidates = build_multistart_candidates(
            nodes, ml, request.tarea, current_rpus,
        )

        # C: orden por conjuntos SOLO en rural/mensual (no compite en urbana)
        if perfil == "disperso":
            try:
                thr_c = float(spatial.get("cluster_threshold_m") or 20.0)
                co = cluster_order(nodes, max_m=thr_c)
                if co and len(co) == num_nodes:
                    candidates.append(("clusters", co, None))
                    logger.info("🧩 Candidato clusters añadido (perfil disperso, umbral %.0f m)", thr_c)
            except Exception as e:
                logger.warning("cluster_order: %s", e)

        # Rankear por TIEMPO ML; empate → menos saltos largos (sentido de calle).
        scored: List[Tuple[str, List[int], float, int]] = []  # label, order, min, jumps
        scored_log = []

        for item in candidates:
            if len(item) == 3:
                label, raw_order, span_real = item
            else:
                label, raw_order = item[0], item[1]
                span_real = None
            is_hist = str(label).startswith("hist")
            if is_hist:
                # Historial: conservar sentido del lecturista, pero recuperar "pasados de largo"
                polished = repair_long_jumps(
                    list(raw_order), nodes,
                    max_jump_m=110.0,
                    window=25,
                    passes=3,
                )
                polished = fill_skipped_neighbors(
                    polished, nodes,
                    radius_m=50.0,
                    look_ahead=28,
                    passes=4,
                )
                polished = prefer_nearest_ahead(
                    polished, nodes,
                    max_jump_m=105.0,
                    look_ahead=35,
                    passes=2,
                )
            else:
                polished = two_opt(
                    list(raw_order), nodes,
                    max_iter=30 if num_nodes < 800 else 18,
                    sample_limit=80,
                )
                polished = repair_long_jumps(
                    polished, nodes,
                    max_jump_m=90.0,
                    window=25,
                    passes=3,
                )
                polished = prefer_nearest_ahead(
                    polished, nodes,
                    max_jump_m=100.0,
                    look_ahead=40,
                    passes=2,
                )
            # Tiempo: si es hist y tenemos span real del Detallado, usarlo
            # (el RF suele sobrestimar en fraccionamientos densos)
            t_model = segment_time_min(polished, nodes, dwell, ml, hour)
            if is_hist and span_real is not None and span_real > 30:
                tmin = float(span_real)
                logger.info(
                    "   · %s → %.0f min (span real Detallado; modelo diría %.0f) | saltos>80m: %d",
                    label, tmin, t_model, count_long_jumps(polished, nodes, thr_m=80.0),
                )
            else:
                # calibrar modelo hacia el span de la tarea si existe
                if hist_span is not None and hist_span > 30 and t_model > hist_span * 1.15:
                    tmin = hist_span * 0.55 + t_model * 0.45  # mezcla suave
                else:
                    tmin = t_model
                logger.info(
                    "   · %s → %.0f min | saltos>80m: %d",
                    label, tmin, count_long_jumps(polished, nodes, thr_m=80.0),
                )
            jumps = count_long_jumps(polished, nodes, thr_m=80.0)
            scored.append((label, polished, tmin, jumps))
            scored_log.append(f"{label}={tmin:.0f}min/j{jumps}")

        if not scored:
            ordered = geographic_order(nodes)
            best_src = "geographic"
            best_min = segment_time_min(ordered, nodes, dwell, ml, hour)
        else:
            # Prioridad operativa CFE:
            # 1) Pocos saltos largos (sentido de calle / lecturista)
            # 2) Preferir historial si tiene pocos saltos
            # 3) Tiempo estimado (el geographic a veces "gana" en papel con más zigzags)
            best_t = min(s[2] for s in scored)
            min_jumps = min(s[3] for s in scored)

            def in_pool(s):
                label, _ord, tmin, jumps = s
                is_hist = str(label).startswith("hist")
                # Rechazar si el tiempo se va mucho (salvo hist razonable)
                if tmin > best_t + 50.0 and not is_hist:
                    return False
                if tmin <= best_t + 40.0:
                    return True
                if is_hist and jumps <= min_jumps + 3 and tmin <= best_t + 90.0:
                    return True
                return False

            pool = [s for s in scored if in_pool(s)]
            if not pool:
                pool = [min(scored, key=lambda x: (x[2], x[3]))]

            def rank(s):
                label, ord_, tmin, jumps = s
                is_hist = 0 if str(label).startswith("hist") else 1
                # Saltos medios (pasar de largo y regresar) también penalizan
                jumps55 = count_long_jumps(ord_, nodes, thr_m=55.0)
                penalty = tmin + jumps * 10.0 + max(0, jumps55 - jumps) * 2.5
                if is_hist == 0 and jumps <= min_jumps + 1:
                    penalty -= 6.0
                return (penalty, jumps55, jumps, is_hist)

            pool.sort(key=rank)
            best_src, best_order, best_min, best_jumps = pool[0]
            logger.info(
                "📌 Elegido %s (%.0f min, %d saltos>80m) entre %d cand (prioriza sentido/hist)",
                best_src, best_min, best_jumps, len(pool),
            )
            ordered = best_order
        # Pulido con sentido de calle: recuperar medidores "pasados de largo"
        ordered = fill_skipped_neighbors(
            ordered, nodes,
            radius_m=52.0 if tipo_ruta == "urbana" else 70.0,
            look_ahead=30,
            passes=5,
        )
        ordered = local_2opt_dense(
            ordered, nodes,
            window=16 if num_nodes < 900 else 12,
            passes=3,
        )
        ordered = repair_long_jumps(
            ordered, nodes,
            max_jump_m=100.0,
            window=22,
            passes=3,
        )
        ordered = prefer_nearest_ahead(
            ordered, nodes,
            max_jump_m=100.0,
            look_ahead=40,
            passes=3,
        )
        ordered = fill_skipped_neighbors(
            ordered, nodes,
            radius_m=48.0 if tipo_ruta == "urbana" else 65.0,
            look_ahead=25,
            passes=4,
        )
        ordered = force_nearest_on_long_jumps(
            ordered, nodes,
            max_jump_m=95.0,
            passes=3,
        )
        ordered = fix_geographic_spikes(
            ordered, nodes,
            detour_thr_m=130.0,
            max_fixes=35,
        )
        ordered = coalesce_local_clusters(
            ordered, nodes,
            radius_m=45.0,
            min_size=3,
            max_size=20,
        )
        ordered = force_nearest_on_long_jumps(
            ordered, nodes,
            max_jump_m=90.0,
            passes=3,
        )
        ordered = fill_skipped_neighbors(
            ordered, nodes,
            radius_m=55.0,
            look_ahead=40,
            passes=6,
        )
        ordered = fix_orphan_spikes(
            ordered, nodes,
            detour_thr_m=65.0,
            max_fixes=40,
        )
        ordered = fill_skipped_neighbors(
            ordered, nodes,
            radius_m=48.0,
            look_ahead=30,
            passes=4,
        )
        ordered = smooth_block_jumps(
            ordered, nodes,
            jump_m=70.0,
            look_ahead=14,
            max_fixes=30 if num_nodes >= 800 else 20,
        )

        jumps_final = count_long_jumps(ordered, nodes, thr_m=80.0)
        jumps_mid = count_long_jumps(ordered, nodes, thr_m=75.0)
        logger.info(
            "🔧 Pulido final: saltos>80m=%d | saltos>75m=%d (n=%d)",
            jumps_final, jumps_mid, num_nodes,
        )

        order_source = f"multistart:{best_src}"
        logger.info(
            "🏁 Multi-start (%d cand) → ganador %s (%.0f min) | %s",
            len(candidates), best_src, best_min, " | ".join(scored_log[:8]),
        )

        # Explicación legible para el front (supervisores / división, no solo consola)
        def _friendly_cand_label(lab: str) -> str:
            s = str(lab)
            if s.startswith("hist:"):
                fn = s[5:]
                # Detallado_DU07A-0903-202607.xls.xlsx → ciclo 202607 / ruta en nombre
                return f"Orden de un ciclo anterior ({fn})"
            if s == "geographic":
                return "Orden geográfico (por ubicación en el mapa)"
            if s == "serpentine":
                return "Orden en zigzag por franjas"
            if s == "zones":
                return "Orden por zonas / manzanas"
            if s == "clusters":
                return "Orden por conjuntos (grupos de medidores cercanos)"
            if s.startswith("nn_"):
                return f"Vecino más cercano ({s[3:]})"
            return s

        def _friendly_reason(src: str, tmin: float, jumps: int, n_cand: int) -> str:
            base = _friendly_cand_label(src)
            if str(src).startswith("hist"):
                return (
                    f"Se eligió el orden basado en un ciclo histórico de esta ruta "
                    f"({base.split('(')[-1].rstrip(')') if '(' in base else src}). "
                    f"Tiempo estimado de lectura ~{tmin:.0f} min, con {jumps} tramos largos (>80 m). "
                    f"Se priorizó el sentido de recorrido del lecturista y pocos saltos, "
                    f"no solo el menor tiempo en papel entre {n_cand} opciones."
                )
            return (
                f"Se eligió: {base}. Tiempo estimado de lectura ~{tmin:.0f} min, "
                f"con {jumps} tramos largos (>80 m). "
                f"Comparado entre {n_cand} formas de ordenar la ruta."
            )

        _bj = 0
        try:
            _bj = int(best_jumps)  # type: ignore[name-defined]
        except Exception:
            try:
                for lab, _o, tm, jp in scored:
                    if lab == best_src:
                        _bj = int(jp)
                        break
            except Exception:
                _bj = 0

        try:
            _bo = next((list(_o) for lab, _o, tm, jp in scored if lab == best_src), None)
            _ais = _isolated_services(nodes, perfil, order=_bo)
        except Exception:
            _ais = []
        decision_info = {
            "aislados": _ais,
            "winner": best_src,
            "winner_label": _friendly_cand_label(best_src),
            "estimated_lectura_min": round(float(best_min), 1) if best_min < 1e17 else None,
            "jumps_over_80m": _bj,
            "n_candidates": len(scored) if scored else 1,
            "reason": _friendly_reason(
                best_src,
                float(best_min) if best_min < 1e17 else 0.0,
                _bj,
                len(scored) if scored else 1,
            ),
            "candidates": [
                {
                    "id": lab,
                    "label": _friendly_cand_label(lab),
                    "minutes": round(float(tm), 1),
                    "jumps_over_80m": int(jp),
                    "is_winner": lab == best_src,
                    "is_historical": str(lab).startswith("hist"),
                }
                for lab, _o, tm, jp in (scored or [])
            ],
            "warnings": list(_GPS_WARNING.get() or []),
        "gps_fixed_coords": dict(_GPS_FIXED.get() or {}),
        "criteria": [
                "Pocos saltos largos (recorrido con sentido en calle)",
                "Preferencia por órdenes que ya usó un lecturista (historial)",
                "Tiempo estimado de lectura (modelo + distancia)",
            ],
        }


        # ----- 2. Empaquetar -----
        # En Cd. Valles las rutas de lectura se hacen en 1 día (como los Detallados).
        estim_final = float(best_min) if best_min < 1e17 else segment_time_min(
            ordered, nodes, dwell, ml, hour
        )
        # Si el ganador es historial y hay span real, ese es el tiempo de lectura a reportar
        if str(best_src).startswith("hist"):
            # usar el tiempo del candidato ganador (ya trae span real si aplica)
            if best_min < 1e17 and best_min > 30:
                estim_final = float(best_min)
                logger.info(
                    "⏱️ Lectura reportada = span del ciclo ganador (%.0f min)",
                    estim_final,
                )
            elif hist_span is not None and hist_span > 30:
                estim_final = float(hist_span)
                best_min = estim_final
                logger.info(
                    "⏱️ Lectura reportada = span historial tarea (%.0f min)",
                    estim_final,
                )
        if force_one or (hist_span is not None and hist_span <= 420):
            force_one = True

        day_groups = pack_days(
            ordered, nodes, dwell, max_allowed, ml, hour,
            force_single_day=force_one,
        )

        # Siempre un día si el historial / operación local / urbana Valles
        if force_one and len(day_groups) > 1:
            day_groups = [list(ordered)]
            logger.info(
                "🔒 1 día (Valles): estimado lectura %.0f min | historial span=%.0f | perfil=%s",
                estim_final, hist_span or 0, perfil,
            )
        # Cinturón de seguridad: urbana nunca en 2 días
        if perfil == "urbana" and len(day_groups) > 1:
            day_groups = [list(ordered)]
            force_one = True
            logger.info("🔒 1 día forzado (perfil urbana, %d pts)", num_nodes)
        # 390 min = productividad urbana; en rural/mensual no aplica
        if perfil == "urbana" and estim_final > 390:
            logger.warning(
                "⚠️ Estimado %.0f min > 390 (productividad urbana). Se mantiene 1 día; "
                "revisar orden / tramos largos.",
                estim_final,
            )
        elif perfil == "disperso":
            logger.info(
                "ℹ️ Perfil disperso (%s): sin límite de productividad 390 min | estimado %.0f min",
                tipo_ruta, estim_final,
            )

        log_parts = []
        for d, g in enumerate(day_groups):
            est = segment_time_min(g, nodes, dwell, ml, hour)
            log_parts.append(f"D{d+1}:{len(g)}pts~{est:.0f}min")
        logger.info("📅 Días: %s", " | ".join(log_parts))

        # ----- 3. Respuesta (parking: obligatorio en urbana, opcional en disperso) -----
        trips = []
        for day_num, day_indices in enumerate(day_groups, 1):
            if len(day_indices) <= 150:
                day_order = two_opt(list(day_indices), nodes, max_iter=40)
            else:
                day_order = list(day_indices)

            day_nodes = [nodes[i] for i in day_order]

            # Parking: usuario (clic en mapa) o medoid automático del sistema
            user_park = None
            mode = (getattr(request, "parking_mode", None) or "auto").strip().lower()
            if mode == "user" and (
                request.parking_lat is not None or request.parking_rpu
            ):
                user_park = resolve_user_parking(
                    day_nodes if day_nodes else nodes,
                    request.parking_lat,
                    request.parking_lon,
                    request.parking_rpu,
                )
                # si el RPU no está en el día, buscar en todos los nodos
                if user_park is None:
                    user_park = resolve_user_parking(
                        nodes,
                        request.parking_lat,
                        request.parking_lon,
                        request.parking_rpu,
                    )

            if user_park is not None:
                parking = user_park
                park_rpu = getattr(parking, "rpu", None)
                park_method_base = "usuario"
                logger.info(
                    "🅿️ Parking USUARIO lat=%.5f lon=%.5f rpu=%s",
                    parking.lat, parking.lon, park_rpu,
                )
            else:
                parking = find_medoid_parking(day_nodes)
                park_rpu = getattr(parking, "rpu", None)
                park_method_base = "medoid"

            if perfil == "urbana" or user_park is not None:
                # Urbana (o parking elegido): anclar inicio/fin cerca de la camioneta
                day_order = rotate_order_near_parking(day_order, nodes, parking)
                # 1) Terminar manzana antes de salir (como en campo)
                day_order = finish_block_before_leave(
                    day_order, nodes,
                    leave_m=70.0, radius_m=65.0, max_pull=20, passes=6,
                )
                day_order = fill_skipped_neighbors(
                    day_order, nodes, radius_m=55.0, look_ahead=45, passes=6,
                )
                day_order = coalesce_local_clusters(
                    day_order, nodes, radius_m=55.0, min_size=3, max_size=25,
                )
                day_order = prefer_nearest_ahead(
                    day_order, nodes, max_jump_m=95.0, look_ahead=35, passes=3,
                )
                day_order = force_nearest_on_long_jumps(
                    day_order, nodes, max_jump_m=95.0, passes=3,
                )
                day_order = finish_block_before_leave(
                    day_order, nodes,
                    leave_m=65.0, radius_m=60.0, max_pull=18, passes=4,
                )
                # 2) No regresar a calles ya recorridas
                day_order = no_return_to_visited(
                    day_order, nodes, cell_m=85.0, passes=4,
                )
                day_order = fill_skipped_neighbors(
                    day_order, nodes, radius_m=50.0, look_ahead=35, passes=4,
                )
                day_order = local_2opt_dense(day_order, nodes, window=16, passes=3)
                day_order = fix_orphan_spikes(
                    day_order, nodes, detour_thr_m=55.0, max_fixes=50,
                )
                day_order = finish_block_before_leave(
                    day_order, nodes,
                    leave_m=60.0, radius_m=55.0, max_pull=15, passes=3,
                )
                # 3) Cola cerca del parking
                day_order = ensure_end_near_parking(
                    day_order, nodes, parking, n_tail=8, radius_m=110.0,
                )
                day_order = force_nearest_on_long_jumps(
                    day_order, nodes, max_jump_m=90.0, passes=2,
                )
                day_order = fix_geographic_spikes(
                    day_order, nodes, detour_thr_m=110.0, max_fixes=30,
                )

                total_time = segment_time_min_with_parking(
                    day_order, nodes, dwell, ml, hour, parking=parking,
                )
                if str(best_src).startswith("hist") and best_min < 1e17 and best_min > 30:
                    total_time = float(best_min)
                elif str(best_src).startswith("hist") and hist_span is not None and hist_span > 30:
                    total_time = float(hist_span)
                park_method = "usuario_anclado" if park_method_base == "usuario" else "medoid_anclado"
                logger.info(
                    "🅿️ Día %d parking %s lat=%.5f lon=%.5f rpu=%s | orden anclado | t=%.0f min",
                    day_num, park_method, parking.lat, parking.lon, park_rpu, total_time,
                )
            else:
                # Rural/mensual: el vehículo se mueve; NO forzar regreso al mismo punto
                # (salvo que el usuario haya elegido parking explícito).
                if park_method_base == "usuario":
                    day_order = rotate_order_near_parking(day_order, nodes, parking)
                    day_order = ensure_end_near_parking(
                        day_order, nodes, parking, n_tail=6, radius_m=150.0,
                    )
                    total_time = segment_time_min_with_parking(
                        day_order, nodes, dwell, ml, hour, parking=parking,
                    )
                    park_method = "usuario_inicio"
                    logger.info(
                        "🅿️ Día %d disperso + parking USUARIO lat=%.5f lon=%.5f rpu=%s | t=%.0f min",
                        day_num, parking.lat, parking.lon, park_rpu, total_time,
                    )
                else:
                    day_order = fix_geographic_spikes(
                        day_order, nodes, detour_thr_m=250.0, max_fixes=25,
                    )
                    day_order = smooth_block_jumps(
                        day_order, nodes, jump_m=120.0, look_ahead=15, max_fixes=25,
                    )
                    total_time = segment_time_min(
                        day_order, nodes, dwell, ml, hour,
                    )
                    first = nodes[day_order[0]]
                    parking = first
                    park_rpu = getattr(first, "rpu", None)
                    park_method = "inicio_sugerido_sin_retorno"
                    logger.info(
                        "🚗 Día %d perfil disperso (%s): sin anclar parking | inicio lat=%.5f lon=%.5f rpu=%s | t=%.0f min",
                        day_num, tipo_ruta, first.lat, first.lon, park_rpu, total_time,
                    )

            trips.append({
                "day": day_num,
                "order": day_order,
                "parking": {
                    "lat": parking.lat,
                    "lon": parking.lon,
                    "rpu": park_rpu,
                    "method": park_method,
                    "requerido": perfil == "urbana",
                },
                "total_time_min": round(total_time, 1),
                "num_points": len(day_order),
            })

        all_ids = []
        for t in trips:
            all_ids.extend(t["order"])
        unique_ids = len(set(all_ids))
        elapsed = time_mod.time() - t0

        logger.info(
            "✅ %.2fs | %d días | %d visitas | order=%s | budget=%s | dwell=%.3f(%s)",
            elapsed, len(trips), len(all_ids), order_source, budget_src, dwell, dwell_src,
        )

        # Anomalías reincidentes (RPU + misma anomalía en 2+ ciclos)
        anomaly_alerts = {}
        try:
            if ml is not None:
                rpu_list = [
                    str(n.rpu).strip()
                    for n in nodes
                    if getattr(n, "rpu", None)
                ]
                if hasattr(ml, "anomaly_alerts_for_rpus"):
                    anomaly_alerts = ml.anomaly_alerts_for_rpus(rpu_list)
                if anomaly_alerts:
                    logger.info("⚠️ %d RPU con anomalía reincidente", len(anomaly_alerts))
        except Exception as e:
            logger.warning("anomalias reincidentes: %s", e)

        # D: tramos largos entre conjuntos en el orden final
        try:
            flat_order = []
            for dg in day_groups:
                flat_order.extend(dg)
            edges = inter_cluster_edges_from_order(
                flat_order,
                spatial.get("cluster_id_by_index") or [],
                nodes,
                min_gap_m=80.0 if perfil == "disperso" else 120.0,
            )
            spatial["inter_cluster_edges"] = edges
            spatial["n_vehicle_gaps"] = len(edges)
            if edges:
                logger.info(
                    "🚗 Tramos entre conjuntos: %d | gap medio %.0f m",
                    len(edges),
                    sum(e["dist_m"] for e in edges) / len(edges),
                )
        except Exception as e:
            logger.warning("inter_cluster_edges: %s", e)
            spatial["inter_cluster_edges"] = []
            spatial["n_vehicle_gaps"] = 0

        spatial_out = dict(spatial)
        # lista de cluster ids puede ser grande; el front la usa para dibujar gaps
        spatial_out["cluster_id_by_index"] = spatial.get("cluster_id_by_index") or []

        return {
            "status": "ok",
            "trips": trips,
            "total_trips": len(trips),
            "total_nodes": num_nodes,
            "total_visits": len(all_ids),
            "unique_ids": unique_ids,
            "execution_time_sec": round(elapsed, 2),
            "budget_source": budget_src,
            "budget_min_used": round(budget, 1),
            "max_min_allowed": round(max_allowed, 1),
            "dwell_source": dwell_src,
            "suggested_dwell_min": round(dwell, 3),
            "ml_used": ml is not None,
            "order_source": order_source,
            "historical_span_min": hist_span,
            "forced_single_day": force_one and len(trips) == 1,
            "estimated_lectura_min": round(estim_final, 1),
            "tipo_ruta": tipo_ruta,
            "perfil": perfil,
            "poblacion": _POBLACION.get(),
            "zona_agencia": (_POBLACION.get() or {}).get("zona_agencia") or request.zona_agencia,
            "productividad_limite_min": 390.0 if perfil == "urbana" else None,
            "productividad_ok": (
                (estim_final <= 390.0 + 5.0) if perfil == "urbana" else True
            ),
            "parking_requerido": perfil == "urbana",
            "anomaly_alerts": anomaly_alerts,
            "anomaly_alerts_count": len(anomaly_alerts),
            "decision": decision_info,
            "spatial": spatial_out,
        }

    except Exception as e:
        logger.exception("❌ Error en /optimize")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/health")
def health():
    ml = get_ml()
    routes = []
    if ml is not None:
        try:
            routes = ml.list_routes()
        except Exception:
            pass
    return {
        "status": "ok",
        "ml_loaded": ml is not None,
        "routes_in_memory": len(routes),
        "frontend_exists": FRONTEND_DIR.is_dir(),
        "frontend_path": str(FRONTEND_DIR),
    }


@app.post("/ml/reload")
def ml_reload(request: Request):
    """Recarga modelos y resúmenes después de un reentrenamiento (solo desde esta misma PC)."""
    host = (request.client.host if request.client else "") or ""
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(status_code=403, detail="Solo se permite desde el equipo del servidor")
    ml = get_ml()
    if ml is None:
        return {"ok": False, "detail": "Modelo no cargado"}
    ml.reload()
    try:
        n = len(ml.list_routes())
    except Exception:
        n = None
    return {"ok": True, "routes_in_memory": n}


_DET_INDEX: Dict[str, Any] = {"t": 0.0, "files": {}}


@app.get("/ml/detallado")
def ml_detallado(archivo: str):
    """
    Regresa un Detallado por su nombre de archivo (el "source" de productividad.json) para que el
    tablero pueda abrir esa ruta en el optimizador. Solo sirve archivos que estén dentro de la
    carpeta de Detallados (Google Drive o historial); nunca rutas arbitrarias.
    """
    from fastapi.responses import FileResponse
    nombre = Path(str(archivo)).name
    if not nombre or nombre != archivo or not nombre.lower().endswith((".xlsx", ".xls")):
        raise HTTPException(status_code=400, detail="Nombre de archivo no válido")
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent / "ml_rutas"))
        from paths_config import collect_detallado_files
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"No se pudo leer la configuración: {e}")
    if time_mod.time() - _DET_INDEX["t"] > 600 or nombre not in _DET_INDEX["files"]:
        try:
            _DET_INDEX["files"] = {p.name: p for p in collect_detallado_files()}
        except Exception:
            _DET_INDEX["files"] = {}
        _DET_INDEX["t"] = time_mod.time()
    p = _DET_INDEX["files"].get(nombre)
    if p is None or not p.exists():
        raise HTTPException(status_code=404, detail="Este equipo no tiene ese Detallado (¿Google Drive abierto?)")
    return FileResponse(str(p), filename=nombre)


@app.get("/ml/routes")
def ml_routes():
    ml = get_ml()
    if ml is None:
        return {"routes": []}
    return {"routes": ml.list_routes()}


@app.get("/anomalies/repeated")
def anomalies_repeated(tarea: Optional[str] = None):
    """Lista de RPU con la misma anomalía en 2+ ciclos del historial."""
    ml = get_ml()
    if ml is None:
        return {"n": 0, "reincidentes": []}
    items = []
    try:
        if hasattr(ml, "repeated_anomalies"):
            items = ml.repeated_anomalies()
        else:
            items = list((getattr(ml, "anomalias", {}) or {}).get("repetidas") or [])
    except Exception as e:
        logger.warning("repeated_anomalies: %s", e)
        items = []
    if tarea:
        t = str(tarea).strip()
        filtered = []
        for x in items:
            tareas = x.get("tareas") or []
            if t in [str(y) for y in tareas] or t in str(x):
                filtered.append(x)
        items = filtered
    return {"n": len(items), "reincidentes": items[:500]}


@app.get("/ml/suggest_dwell")
def suggest_dwell(tarea: str):
    """Endpoint auxiliar: el front puede preguntar el dwell sugerido al cargar archivo."""
    ml = get_ml()
    if ml is None:
        return {"tarea": tarea, "suggested_dwell_min": 0.20, "source": "default"}
    info = ml.suggested_day_budget(str(tarea).strip(), default=390.0)
    seg = info.get("seg_mediano")
    if seg is not None and float(seg) > 0:
        d = max(0.08, min(0.75, float(seg) / 60.0))
        return {
            "tarea": tarea,
            "suggested_dwell_min": round(d, 3),
            "seg_mediano_seg": float(seg),
            "source": "historial",
            "historical_span_min": info.get("historical_span_min"),
        }
    return {"tarea": tarea, "suggested_dwell_min": 0.20, "source": "default"}


if FRONTEND_DIR.is_dir():
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="static")
    logger.info("📁 Frontend: %s", FRONTEND_DIR)
else:
    logger.warning("❌ No hay frontend en %s", FRONTEND_DIR)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
