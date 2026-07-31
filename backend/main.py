from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import List
import math
import logging
import time
import numpy as np
from ortools.constraint_solver import routing_enums_pb2, pywrapcp
from sklearn.cluster import KMeans

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

class Node(BaseModel):
    id: int
    lat: float
    lon: float
    walkKm2: float = 0.0

class OptimizeRequest(BaseModel):
    start_lat: float
    start_lon: float
    nodes: List[Node]
    dwell_min: float = 2.0
    budget_min: float = 390.0

def haversine_km(lat1, lon1, lat2, lon2):
    R = 6371.0088
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat/2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon/2)**2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))

def find_central_parking(nodes):
    if not nodes:
        return None
    if len(nodes) <= 8:
        return nodes[0]
    avg_lat = sum(n.lat for n in nodes) / len(nodes)
    avg_lon = sum(n.lon for n in nodes) / len(nodes)
    return min(nodes, key=lambda n: haversine_km(avg_lat, avg_lon, n.lat, n.lon))

def solve_vrp_ortools(data, time_limit=120):
    time_matrix = data['time_matrix']
    n = len(time_matrix)
    manager = pywrapcp.RoutingIndexManager(n, 1, 0)
    routing = pywrapcp.RoutingModel(manager)

    def time_callback(from_index, to_index):
        return time_matrix[manager.IndexToNode(from_index)][manager.IndexToNode(to_index)]

    transit = routing.RegisterTransitCallback(time_callback)
    routing.SetArcCostEvaluatorOfAllVehicles(transit)
    routing.AddDimension(transit, 0, data['budget_sec'], True, 'Time')

    params = pywrapcp.DefaultRoutingSearchParameters()
    params.first_solution_strategy = routing_enums_pb2.FirstSolutionStrategy.PATH_CHEAPEST_ARC
    params.local_search_metaheuristic = routing_enums_pb2.LocalSearchMetaheuristic.GUIDED_LOCAL_SEARCH
    params.time_limit.seconds = time_limit

    solution = routing.SolveWithParameters(params)
    if not solution:
        return None

    route = []
    index = routing.Start(0)
    while not routing.IsEnd(index):
        route.append(manager.IndexToNode(index))
        index = solution.Value(routing.NextVar(index))
    route.append(manager.IndexToNode(index))
    return route

def centroid(nodes):
    return (
        sum(n.lat for n in nodes) / len(nodes),
        sum(n.lon for n in nodes) / len(nodes)
    )

@app.post("/optimize")
async def optimize_routes(request: OptimizeRequest):
    try:
        start_total = time.time()
        num_nodes = len(request.nodes)
        logger.info(f"📊 Recibida petición con {num_nodes} nodos")

        points = np.array([[n.lat, n.lon] for n in request.nodes])

        n_clusters = max(5, min(12, (num_nodes + 199) // 200))
        kmeans = KMeans(n_clusters=n_clusters, random_state=42, n_init=20)
        labels = kmeans.fit_predict(points)

        clusters = [[] for _ in range(n_clusters)]
        for i, lab in enumerate(labels):
            clusters[lab].append(i)

        cluster_info = []
        for idxs in clusters:
            if not idxs:
                continue
            avg_lon = sum(request.nodes[i].lon for i in idxs) / len(idxs)
            cluster_info.append((avg_lon, idxs))
        cluster_info.sort(key=lambda x: x[0])  # Oeste → Este

        remaining_clusters = [idxs for _, idxs in cluster_info]
        day_groups = []
        MAX_POINTS = 320

        while remaining_clusters:
            day_indices = []
            while remaining_clusters and len(day_indices) < MAX_POINTS:
                next_cluster = remaining_clusters[0]
                if len(day_indices) + len(next_cluster) <= MAX_POINTS:
                    day_indices.extend(next_cluster)
                    remaining_clusters.pop(0)
                else:
                    if day_indices:
                        avg_lat, avg_lon = centroid([request.nodes[i] for i in day_indices])
                    else:
                        avg_lat = request.nodes[next_cluster[0]].lat
                        avg_lon = request.nodes[next_cluster[0]].lon
                    next_sorted = sorted(
                        next_cluster,
                        key=lambda i: haversine_km(avg_lat, avg_lon, request.nodes[i].lat, request.nodes[i].lon)
                    )
                    space = MAX_POINTS - len(day_indices)
                    day_indices.extend(next_sorted[:space])
                    remaining_clusters[0] = next_sorted[space:]
                    if not remaining_clusters[0]:
                        remaining_clusters.pop(0)
                    break
            if day_indices:
                day_groups.append(day_indices)

        # Intercambio de frontera
        for _ in range(5):
            improved = False
            for d in range(len(day_groups) - 1):
                a, b = day_groups[d], day_groups[d + 1]
                if len(a) < 10 or len(b) < 10:
                    continue
                ca = centroid([request.nodes[i] for i in a])
                cb = centroid([request.nodes[i] for i in b])
                best_swap, best_gain = None, 0.0
                for ia, idx_a in enumerate(a):
                    na = request.nodes[idx_a]
                    da_a = haversine_km(ca[0], ca[1], na.lat, na.lon)
                    da_b = haversine_km(cb[0], cb[1], na.lat, na.lon)
                    if da_b + 0.03 >= da_a:
                        continue
                    for ib, idx_b in enumerate(b):
                        nb = request.nodes[idx_b]
                        db_b = haversine_km(cb[0], cb[1], nb.lat, nb.lon)
                        db_a = haversine_km(ca[0], ca[1], nb.lat, nb.lon)
                        gain = (da_a + db_b) - (da_b + db_a)
                        if gain > best_gain:
                            best_gain = gain
                            best_swap = (ia, ib)
                if best_swap and best_gain > 0.02:
                    ia, ib = best_swap
                    a[ia], b[ib] = b[ib], a[ia]
                    improved = True
            if not improved:
                break

        trips = []
        for day, day_indices in enumerate(day_groups, 1):
            # Pares (índice_original, nodo)
            day_pairs = [(i, request.nodes[i]) for i in day_indices]
            day_nodes = [n for _, n in day_pairs]

            parking = find_central_parking(day_nodes)
            if parking is None:
                continue

            # Índice original del parking dentro de request.nodes
            parking_orig_idx = next(i for i, n in day_pairs if n.id == parking.id)

            # sub_nodes[0] = parking, resto = los demás
            sub_pairs = [(parking_orig_idx, parking)]
            for i, n in day_pairs:
                if i != parking_orig_idx:
                    sub_pairs.append((i, n))

            sub_nodes = [n for _, n in sub_pairs]
            sub_to_orig = [i for i, _ in sub_pairs]  # índice en request.nodes
            sub_n = len(sub_nodes)

            sub_matrix = [[0.0] * sub_n for _ in range(sub_n)]
            for i in range(sub_n):
                for j in range(sub_n):
                    if i != j:
                        sub_matrix[i][j] = haversine_km(
                            sub_nodes[i].lat, sub_nodes[i].lon,
                            sub_nodes[j].lat, sub_nodes[j].lon
                        ) / 38 * 60

            data_model = {
                'time_matrix': [[int(round(t * 60)) for t in row] for row in sub_matrix],
                'num_vehicles': 1,
                'depot': 0,
                'budget_sec': int(request.budget_min * 60 * 0.95)
            }

            route = solve_vrp_ortools(data_model, time_limit=180)

            if route and len(route) > 2:
                # Parking (depósito) también es un servicio → va primero
                real_order = [sub_to_orig[0]]
                for idx in route[1:-1]:
                    if idx == 0:
                        continue
                    real_order.append(sub_to_orig[idx])
                total_time = sum(
                    sub_matrix[prev][r] for prev, r in zip(route, route[1:])
                ) + request.dwell_min * len(real_order)
            else:
                real_order = list(day_indices)
                total_time = request.budget_min * 0.90

            if total_time > 395:
                total_time = 395.0

            trips.append({
                "day": day,
                "order": real_order,
                "parking": {"lat": parking.lat, "lon": parking.lon},
                "total_time_min": round(total_time, 1),
                "num_points": len(real_order)
            })

        # Verificación: cuántos ids únicos salieron
        all_ids = []
        for t in trips:
            all_ids.extend(t["order"])
        unique_ids = len(set(all_ids))
        logger.info(f"✅ Optimización terminada en {time.time()-start_total:.2f}s | {len(trips)} días | {len(all_ids)} visitas | {unique_ids} ids únicos")

        return {
            "status": "ok",
            "trips": trips,
            "total_trips": len(trips),
            "total_nodes": num_nodes,
            "total_visits": len(all_ids),
            "unique_ids": unique_ids
        }

    except Exception as e:
        logger.exception("❌ Error en /optimize")
        raise HTTPException(status_code=500, detail=str(e))

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)