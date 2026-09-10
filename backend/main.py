# ============================================================
# CFE Valles - Backend /optimize integrado con ML
# - Budget histórico por tarea
# - Dwell dinámico desde seg_mediano_entre_rpu
# - Si historial ≤ ~420 min → forzar 1 día
# - Orden histórico como semilla + 2-opt
# - Tiempos de tramo con Random Forest
# - Anomalías reincidentes (RPU en 2+ ciclos)
# - Multi-start + repair + improve_beyond_history (orden nuevo si el RF lo justifica)
# ============================================================

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from pathlib import Path
from typing import List, Optional, Dict, Any, Tuple
import math
import logging
import time as time_mod
import numpy as np
from sklearn.cluster import KMeans

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = FastAPI(title="CFE Valles")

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
                if not (base / "models" / "time_rf_model.pkl").exists():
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


class OptimizeRequest(BaseModel):
    start_lat: float
    start_lon: float
    nodes: List[Node]
    # None / 0 / omitido → usar dwell sugerido del historial
    dwell_min: Optional[float] = None
    budget_min: float = 390.0
    tarea: Optional[str] = None
    hour: int = 9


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


# ---------- Ordenamiento (más allá del historial) ----------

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

    for m in missing:
        if not ordered_idx:
            ordered_idx.append(m)
            continue
        best_pos = len(ordered_idx)
        best_d = 1e18
        for pos in range(len(ordered_idx) + 1):
            prev = ordered_idx[pos - 1] if pos > 0 else None
            nxt = ordered_idx[pos] if pos < len(ordered_idx) else None
            d = 0.0
            if prev is not None:
                d += haversine_km(nodes[prev].lat, nodes[prev].lon, nodes[m].lat, nodes[m].lon)
            if nxt is not None:
                d += haversine_km(nodes[m].lat, nodes[m].lon, nodes[nxt].lat, nodes[nxt].lon)
            if prev is not None and nxt is not None:
                d -= haversine_km(nodes[prev].lat, nodes[prev].lon, nodes[nxt].lat, nodes[nxt].lon)
            if d < best_d:
                best_d = d
                best_pos = pos
        ordered_idx.insert(best_pos, m)

    return ordered_idx


def build_multistart_candidates(
    nodes: List[Node],
    ml,
    tarea: Optional[str],
    current_rpus: Optional[List[str]],
) -> List[Tuple[str, List[int]]]:
    """
    Candidatos estables:
      - historial (hasta 3)
      - geographic (clusters moderados, versión que funcionaba)
    Sin NN en rutas grandes (peor tiempo y más cruces).
    """
    num = len(nodes)
    candidates: List[Tuple[str, List[int]]] = []
    seen_sig = set()

    def add(label: str, order: List[int]):
        if not order or len(order) < max(4, int(num * 0.35)):
            return
        sig = tuple(order[:15] + order[-10:])
        if sig in seen_sig:
            return
        seen_sig.add(sig)
        candidates.append((label, order))

    if ml is not None and tarea:
        try:
            hist_cands = ml.get_order_candidates(str(tarea).strip(), current_rpus=current_rpus)
            for hc in (hist_cands or [])[:3]:
                ho = order_from_history(nodes, hc["orden_rpu"])
                if ho:
                    add(hc.get("label") or "hist", ho)
        except Exception as e:
            logger.warning("get_order_candidates: %s", e)

    add("geographic", geographic_order(nodes))

    # Serpentina: barrido calle a calle (útil en fraccionamientos densos)
    if num >= 400:
        add("serpentine", serpentine_order(nodes, band_m=40.0 if num >= 900 else 50.0))

    # zones solo en rutas medianas como alternativa extra
    if 200 <= num < 900:
        add("zones", zone_order(nodes, n_zones=max(4, min(8, num // 120))))

    if not candidates:
        add("geographic", geographic_order(nodes))
    return candidates


# ---------- Tiempos ----------

def predict_leg_seconds(
    dist_m: float,
    ml,
    hour: int = 10,
    has_anomalia: int = 0,
    is_manual: int = 0,
    density_50m: int = 6,
) -> float:
    if ml is not None:
        try:
            return float(
                ml.predict_segment_seconds(
                    dist_m=dist_m,
                    hour=hour,
                    has_anomalia=has_anomalia,
                    is_manual=is_manual,
                    density_50m=density_50m,
                    density_100m=max(density_50m, density_50m + 4),
                )
            )
        except Exception:
            pass
    if dist_m <= 15:
        return 11.0
    if dist_m <= 40:
        return 14.0 + (dist_m - 15) * 0.35
    if dist_m <= 80:
        return 22.0 + (dist_m - 40) * 0.55
    if dist_m <= 200:
        return 45.0 + (dist_m - 80) * 0.9
    return 80.0 + (dist_m - 200) / 1000.0 * 90.0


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


def rotate_order_near_parking(
    day_order: List[int],
    nodes: List[Node],
    parking: Node,
) -> List[int]:
    """
    Rota la secuencia del día para que el primer (y último por cercanía)
    punto esté lo más cerca posible de la camioneta.
    Así el trabajador sale de P, recorre, y termina cerca de P.
    """
    if not day_order:
        return day_order
    # índice en day_order del RPU más cercano al parking
    best_k = 0
    best_d = float("inf")
    for k, idx in enumerate(day_order):
        d = haversine_m(parking.lat, parking.lon, nodes[idx].lat, nodes[idx].lon)
        if d < best_d:
            best_d = d
            best_k = k
    if best_k == 0:
        return list(day_order)
    return list(day_order[best_k:] + day_order[:best_k])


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


# ---------- Endpoint ----------

@app.post("/optimize")
async def optimize_routes(request: OptimizeRequest):
    try:
        t0 = time_mod.time()
        nodes = request.nodes
        num_nodes = len(nodes)
        hour = int(request.hour) if request.hour is not None else 9

        budget, max_allowed, budget_src, prior, dwell, dwell_src = resolve_budget_and_dwell(request)
        ml = get_ml()

        # ¿Forzar 1 día? Si el historial dice que cabe en ≤ 420 min
        force_one = False
        hist_span = None
        if prior and prior.get("historical_span_min") is not None:
            hist_span = float(prior["historical_span_min"])
            if hist_span <= 420:
                force_one = True

        logger.info(
            "📊 %d nodos | dwell=%.3f min (%s) | budget=%.0f (max %.0f, %s) | force_1day=%s | ml=%s | tarea=%s",
            num_nodes, dwell, dwell_src, budget, max_allowed, budget_src,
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

        # ----- 1. Orden multi-start (más allá del historial) -----
        current_rpus = [
            str(n.rpu).strip() for n in nodes if getattr(n, "rpu", None)
        ] or None

        candidates = build_multistart_candidates(
            nodes, ml, request.tarea, current_rpus,
        )

        # Rankear por TIEMPO ML; empate → menos saltos largos (sentido de calle).
        scored: List[Tuple[str, List[int], float, int]] = []  # label, order, min, jumps
        scored_log = []

        for label, raw_order in candidates:
            is_hist = str(label).startswith("hist")
            if is_hist:
                # Historial del lecturista: solo tocar saltos MUY largos
                polished = repair_long_jumps(
                    list(raw_order), nodes,
                    max_jump_m=110.0,
                    window=25,
                    passes=3,
                )
                polished = prefer_nearest_ahead(
                    polished, nodes,
                    max_jump_m=110.0,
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
            tmin = segment_time_min(polished, nodes, dwell, ml, hour)
            jumps = count_long_jumps(polished, nodes, thr_m=80.0)
            scored.append((label, polished, tmin, jumps))
            scored_log.append(f"{label}={tmin:.0f}min/j{jumps}")
            logger.info("   · %s → %.0f min | saltos>80m: %d", label, tmin, jumps)

        if not scored:
            ordered = geographic_order(nodes)
            best_src = "geographic"
            best_min = segment_time_min(ordered, nodes, dwell, ml, hour)
        else:
            # 1) Menos saltos largos  2) Preferir historial si está cerca
            # 3) Tiempo
            best_t = min(s[2] for s in scored)
            pool = [s for s in scored if s[2] <= best_t + 12.0]
            def rank(s):
                label, _ord, tmin, jumps = s
                is_hist = 0 if str(label).startswith("hist") else 1
                return (jumps, is_hist, tmin)
            pool.sort(key=rank)
            best_src, best_order, best_min, best_jumps = pool[0]
            logger.info(
                "📌 Elegido %s (%.0f min, %d saltos>80m) entre %d cand (hist+pocos saltos)",
                best_src, best_min, best_jumps, len(pool),
            )
            ordered = best_order
        # Pulido final: suavizar saltos + eliminar PICOS (534→535 lejos→536)
        ordered = repair_long_jumps(
            ordered, nodes,
            max_jump_m=110.0,
            window=25,
            passes=3,
        )
        ordered = prefer_nearest_ahead(
            ordered, nodes,
            max_jump_m=110.0,
            look_ahead=35,
            passes=2,
        )
        ordered = fix_geographic_spikes(
            ordered, nodes,
            detour_thr_m=150.0,
            max_fixes=50,
        )
        ordered = relocate_outliers(
            ordered, nodes,
            detour_thr_m=100.0,
            search_radius_m=120.0,
            max_relocations=40,
        )
        ordered = fix_geographic_spikes(
            ordered, nodes,
            detour_thr_m=120.0,
            max_fixes=20,
        )
        # Saltos de cuadra (70–100 m) sin reordenar toda la ruta
        ordered = smooth_block_jumps(
            ordered, nodes,
            jump_m=75.0,
            look_ahead=12,
            max_fixes=40 if num_nodes >= 800 else 25,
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


        # ----- 2. Empaquetar -----
        # En Cd. Valles las rutas de lectura se hacen en 1 día (como los Detallados).
        estim_final = float(best_min) if best_min < 1e17 else segment_time_min(
            ordered, nodes, dwell, ml, hour
        )
        if force_one or (hist_span is not None and hist_span <= 420):
            force_one = True

        day_groups = pack_days(
            ordered, nodes, dwell, max_allowed, ml, hour,
            force_single_day=force_one,
        )

        # Siempre un día si el historial / operación local es de un día
        if force_one and len(day_groups) > 1:
            day_groups = [list(ordered)]
            logger.info(
                "🔒 1 día (Valles): estimado lectura %.0f min | historial span=%.0f",
                estim_final, hist_span or 0,
            )
        if estim_final > 390:
            logger.warning(
                "⚠️ Estimado %.0f min > 390 (productividad). Se mantiene 1 día; "
                "revisar orden / tramos largos.",
                estim_final,
            )

        log_parts = []
        for d, g in enumerate(day_groups):
            est = segment_time_min(g, nodes, dwell, ml, hour)
            log_parts.append(f"D{d+1}:{len(g)}pts~{est:.0f}min")
        logger.info("📅 Días: %s", " | ".join(log_parts))

        # ----- 3. Respuesta (parking medoid + orden anclado a P) -----
        trips = []
        for day_num, day_indices in enumerate(day_groups, 1):
            if len(day_indices) <= 150:
                day_order = two_opt(list(day_indices), nodes, max_iter=40)
            else:
                day_order = list(day_indices)

            day_nodes = [nodes[i] for i in day_order]
            # B: medoid — punto real de camioneta que minimiza distancias del día
            parking = find_medoid_parking(day_nodes)
            # Empezar (y cerrar cerca) en el RPU más cercano a la camioneta
            day_order = rotate_order_near_parking(day_order, nodes, parking)
            # Por si el anclaje al P reintroduce un pico raro
            day_order = fix_geographic_spikes(
                day_order, nodes, detour_thr_m=150.0, max_fixes=25,
            )
            day_order = smooth_block_jumps(
                day_order, nodes, jump_m=75.0, look_ahead=12, max_fixes=20,
            )
            total_time = segment_time_min_with_parking(
                day_order, nodes, dwell, ml, hour, parking=parking,
            )

            # RPU id del parking si existe
            park_rpu = getattr(parking, "rpu", None)
            logger.info(
                "🅿️ Día %d parking medoid lat=%.5f lon=%.5f rpu=%s | orden anclado | t=%.0f min",
                day_num, parking.lat, parking.lon, park_rpu, total_time,
            )

            trips.append({
                "day": day_num,
                "order": day_order,
                "parking": {
                    "lat": parking.lat,
                    "lon": parking.lon,
                    "rpu": park_rpu,
                    "method": "medoid",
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
            "productividad_limite_min": 390.0,
            "productividad_ok": estim_final <= 390.0 + 5.0,  # informativo; ruta sigue en 1 día
            "anomaly_alerts": anomaly_alerts,
            "anomaly_alerts_count": len(anomaly_alerts),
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
