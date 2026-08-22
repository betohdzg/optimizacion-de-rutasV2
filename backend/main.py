# ============================================================
# CFE Valles - Backend /optimize integrado con ML
# - Budget histórico por tarea
# - Dwell dinámico desde seg_mediano_entre_rpu
# - Si historial ≤ ~420 min → forzar 1 día
# - Orden histórico como semilla + 2-opt
# - Tiempos de tramo con Random Forest
# - Anomalías reincidentes (RPU en 2+ ciclos)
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


# ---------- Ordenamiento ----------

def nn_order(indices: List[int], nodes: List[Node]) -> List[int]:
    if not indices:
        return []
    if len(indices) == 1:
        return list(indices)
    remaining = set(indices)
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


def two_opt(order: List[int], nodes: List[Node], max_iter: int = 80) -> List[int]:
    if len(order) < 4:
        return order
    best = list(order)
    n = len(best)
    improved = True
    it = 0
    while improved and it < max_iter:
        improved = False
        it += 1
        for i in range(1, n - 2):
            for j in range(i + 1, n):
                if j - i == 1:
                    continue
                a, b = best[i - 1], best[i]
                c, d = best[j - 1], best[j % n] if j < n else best[0]
                if j >= n:
                    continue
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
    return best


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


def geographic_order(nodes: List[Node]) -> List[int]:
    num = len(nodes)
    if num == 0:
        return []
    if num <= 30:
        order = nn_order(list(range(num)), nodes)
        return two_opt(order, nodes)

    points = np.array([[n.lat, n.lon] for n in nodes])
    n_clusters = max(3, min(12, (num + 199) // 200))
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

    ordered = []
    for _, idxs in cluster_info:
        local = nn_order(idxs, nodes)
        local = two_opt(local, nodes, max_iter=40)
        ordered.extend(local)
    return ordered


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

        # ----- 1. Orden multi-start -----
        # Varios órdenes del historial + geográfico → estimar tiempo con RF → el más rápido
        current_rpus = [
            str(n.rpu).strip() for n in nodes if getattr(n, "rpu", None)
        ] or None

        candidates: List[Tuple[str, List[int]]] = []

        # 1a) órdenes históricos con solape razonable
        if ml is not None and request.tarea:
            try:
                hist_cands = ml.get_order_candidates(
                    str(request.tarea).strip(),
                    current_rpus=current_rpus,
                )
                for hc in hist_cands:
                    ho = order_from_history(nodes, hc["orden_rpu"])
                    if ho and len(ho) >= max(8, int(num_nodes * 0.4)):
                        candidates.append((hc.get("label") or "hist", ho))
            except Exception as e:
                logger.warning("get_order_candidates: %s", e)

        # 1b) siempre un candidato geográfico
        candidates.append(("geographic", geographic_order(nodes)))

        # 1c) si hay pocos candidatos, NN desde extremos (oeste / este)
        if len(candidates) < 3 and num_nodes >= 4:
            idxs = list(range(num_nodes))
            west = min(idxs, key=lambda i: nodes[i].lon)
            east = max(idxs, key=lambda i: nodes[i].lon)
            for label, start in (("nn_west", west), ("nn_east", east)):
                # NN forzado a empezar en start
                remaining = set(idxs)
                remaining.remove(start)
                order = [start]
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
                candidates.append((label, order))

        # Evaluar: 2-opt + tiempo predicho ML
        best_order: List[int] = []
        best_src = "geographic"
        best_min = float("inf")
        scored_log = []

        for label, raw_order in candidates:
            polished = two_opt(list(raw_order), nodes, max_iter=50)
            tmin = segment_time_min(polished, nodes, dwell, ml, hour)
            scored_log.append(f"{label}={tmin:.0f}min")
            if tmin < best_min:
                best_min = tmin
                best_order = polished
                best_src = label

        ordered = best_order if best_order else geographic_order(nodes)
        order_source = f"multistart:{best_src}"
        logger.info(
            "🏁 Multi-start (%d cand) → ganador %s (%.0f min) | %s",
            len(candidates), best_src, best_min, " | ".join(scored_log[:8]),
        )

        # ----- 2. Empaquetar -----
        day_groups = pack_days(
            ordered, nodes, dwell, max_allowed, ml, hour,
            force_single_day=force_one,
        )

        # Si aún así partió y el historial decía 1 día, fusionar
        if force_one and len(day_groups) > 1:
            day_groups = [list(ordered)]
            logger.info("🔒 Fusionado a 1 día (historial span=%.0f ≤ 420)", hist_span or 0)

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
            "forced_single_day": force_one,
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
