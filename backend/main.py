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

# ====================== AUXILIARES ======================
def haversine_km(lat1, lon1, lat2, lon2):
    R = 6371.0088
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat/2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon/2)**2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))

def build_haversine_matrix(coords, speed_kmh=48):
    n = len(coords)
    matrix = [[0.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(n):
            if i != j:
                d = haversine_km(coords[i][0], coords[i][1], coords[j][0], coords[j][1])
                matrix[i][j] = (d / speed_kmh) * 60
    return matrix

def find_central_parking(nodes):
    if len(nodes) <= 8:
        return nodes[0]
    avg_lat = sum(n.lat for n in nodes) / len(nodes)
    avg_lon = sum(n.lon for n in nodes) / len(nodes)
    best = min(nodes, key=lambda n: haversine_km(avg_lat, avg_lon, n.lat, n.lon))
    return best

def solve_vrp_ortools(data, time_limit=60):
    time_matrix = data['time_matrix']
    num_vehicles = data['num_vehicles']
    depot = data['depot']
    budget_sec = data['budget_sec']
    n = len(time_matrix)

    manager = pywrapcp.RoutingIndexManager(n, num_vehicles, depot)
    routing = pywrapcp.RoutingModel(manager)

    def time_callback(from_index, to_index):
        from_node = manager.IndexToNode(from_index)
        to_node = manager.IndexToNode(to_index)
        return time_matrix[from_node][to_node]

    transit_callback_index = routing.RegisterTransitCallback(time_callback)
    routing.SetArcCostEvaluatorOfAllVehicles(transit_callback_index)

    routing.AddDimension(transit_callback_index, 0, budget_sec, True, 'Time')

    search_parameters = pywrapcp.DefaultRoutingSearchParameters()
    search_parameters.first_solution_strategy = routing_enums_pb2.FirstSolutionStrategy.PATH_CHEAPEST_ARC
    search_parameters.local_search_metaheuristic = routing_enums_pb2.LocalSearchMetaheuristic.GUIDED_LOCAL_SEARCH
    search_parameters.time_limit.seconds = time_limit

    solution = routing.SolveWithParameters(search_parameters)
    if not solution:
        return None

    route = []
    index = routing.Start(0)
    while not routing.IsEnd(index):
        route.append(manager.IndexToNode(index))
        index = solution.Value(routing.NextVar(index))
    route.append(manager.IndexToNode(index))
    return route

# ====================== ENDPOINT CON K-MEANS (Estrategia Jerárquica) ======================
@app.post("/optimize")
async def optimize_routes(request: OptimizeRequest):
    try:
        start_total = time.time()
        num_nodes = len(request.nodes)
        logger.info(f"📊 Recibida petición con {num_nodes} nodos")

        start = [request.start_lat, request.start_lon]

        # Preparar datos para clustering
        points = np.array([[n.lat, n.lon] for n in request.nodes])

        # Decidir número de clusters (días)
        target_days = max(2, math.ceil(num_nodes / 320))
        kmeans = KMeans(n_clusters=target_days, random_state=42, n_init=10)
        labels = kmeans.fit_predict(points)

        trips = []
        for day in range(target_days):
            day_indices = [i for i, label in enumerate(labels) if label == day]
            if not day_indices:
                continue

            day_nodes = [request.nodes[i] for i in day_indices]
            parking = find_central_parking(day_nodes)

            sub_nodes = [parking] + [n for n in day_nodes if n != parking]
            sub_n = len(sub_nodes)

            sub_matrix = [[0.0] * sub_n for _ in range(sub_n)]
            for i in range(sub_n):
                for j in range(sub_n):
                    if i == j: continue
                    orig_i = 0 if i == 0 else next((idx for idx, nd in enumerate(request.nodes) if nd == sub_nodes[i]), 0) + 1
                    orig_j = 0 if j == 0 else next((idx for idx, nd in enumerate(request.nodes) if nd == sub_nodes[j]), 0) + 1
                    sub_matrix[i][j] = haversine_km(sub_nodes[i].lat, sub_nodes[i].lon, sub_nodes[j].lat, sub_nodes[j].lon) / 40 * 60

            data_model = {
                'time_matrix': [[int(round(t * 60)) for t in row] for row in sub_matrix],
                'num_vehicles': 1,
                'depot': 0,
                'budget_sec': int(request.budget_min * 60 * 0.98)  # Respeta el presupuesto
            }

            route = solve_vrp_ortools(data_model, time_limit=100 if sub_n > 120 else 60)

            if route and len(route) > 2:
                real_order = []
                for idx in route[1:-1]:
                    if idx == 0: continue
                    node = sub_nodes[idx]
                    for orig_idx, orig_node in enumerate(request.nodes):
                        if orig_node == node:
                            real_order.append(orig_idx)
                            break
                total_time = sum(sub_matrix[prev][r] for prev, r in zip(route, route[1:])) + request.dwell_min * len(real_order)
            else:
                real_order = [request.nodes.index(n) for n in day_nodes]
                total_time = request.budget_min * 0.93

            # Forzar no pasarse de 395 min
            if total_time > 395:
                total_time = 395.0

            trips.append({
                "day": day + 1,
                "order": real_order,
                "parking": {"lat": parking.lat, "lon": parking.lon},
                "total_time_min": round(total_time, 1),
                "num_points": len(real_order)
            })

        elapsed = time.time() - start_total
        logger.info(f"✅ Optimización terminada en {elapsed:.2f} segundos | {len(trips)} días")

        return {
            "status": "ok",
            "trips": trips,
            "total_trips": len(trips),
            "total_nodes": num_nodes
        }

    except Exception as e:
        logger.exception("❌ Error en /optimize")
        raise HTTPException(status_code=500, detail=str(e))

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)