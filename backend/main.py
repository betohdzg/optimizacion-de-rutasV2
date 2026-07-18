from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import List, Optional
import requests
import math
import logging
from ortools.constraint_solver import routing_enums_pb2, pywrapcp

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = FastAPI()

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Modelos
class Node(BaseModel):
    id: int
    lat: float
    lon: float
    walkKm2: float = 0.0
    walkMin2: float = 0.0

class OptimizeRequest(BaseModel):
    start_lat: float
    start_lon: float
    nodes: List[Node]
    dwell_min: float = 2.0
    budget_min: float = 390.0

# Funciones auxiliares
def haversine_km(lat1, lon1, lat2, lon2):
    R = 6371.0088
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat/2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon/2)**2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1-a))

def get_osrm_matrix(coords):
    if len(coords) > 200:
        logger.info("Más de 200 puntos, usando Haversine directamente")
        return None
    
    coord_str = ';'.join([f"{lon},{lat}" for lat, lon in coords])
    url = f"http://router.project-osrm.org/table/v1/driving/{coord_str}?annotations=duration,distance"
    try:
        resp = requests.get(url, timeout=15)
        data = resp.json()
        if data.get('code') != 'Ok':
            logger.warning("OSRM table returned code: %s", data.get('code'))
            return None
        durations = data['durations']
        distances = data.get('distances', None)
        durations_min = [[d / 60.0 for d in row] for row in durations]
        return {
            'durations_min': durations_min,
            'distances_km': distances
        }
    except Exception as e:
        logger.error("Error en OSRM table: %s", e)
        return None

def build_haversine_matrix(coords, speed_kmh=40):
    n = len(coords)
    matrix = [[0.0]*n for _ in range(n)]
    for i in range(n):
        for j in range(n):
            if i != j:
                d = haversine_km(coords[i][0], coords[i][1], coords[j][0], coords[j][1])
                matrix[i][j] = (d / speed_kmh) * 60
    return matrix

def create_data_model(time_matrix_min, dwell_min, budget_min, walks_min, num_vehicles):
    n = len(time_matrix_min)
    time_matrix_sec = [[int(round(time_matrix_min[i][j] * 60)) for j in range(n)] for i in range(n)]
    dwell_sec = int(round(dwell_min * 60))
    budget_sec = int(round(budget_min * 60))

    for i in range(1, n):
        walk_sec = int(round(walks_min[i-1] * 60)) if i-1 < len(walks_min) else 0
        for j in range(n):
            if i != j:
                time_matrix_sec[i][j] += dwell_sec + walk_sec

    data = {
        'time_matrix': time_matrix_sec,
        'num_vehicles': num_vehicles,
        'depot': 0,
        'budget_sec': budget_sec,
    }
    return data

def solve_vrp(data):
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

    routing.AddDimension(
        transit_callback_index,
        0,
        budget_sec,
        True,
        'Time'
    )

    search_parameters = pywrapcp.DefaultRoutingSearchParameters()
    search_parameters.first_solution_strategy = routing_enums_pb2.FirstSolutionStrategy.PATH_CHEAPEST_ARC
    search_parameters.local_search_metaheuristic = routing_enums_pb2.LocalSearchMetaheuristic.GUIDED_LOCAL_SEARCH
    
    # Más tiempo para encontrar solución
    if n > 500:
        search_parameters.time_limit.seconds = 90
    elif n > 300:
        search_parameters.time_limit.seconds = 60
    else:
        search_parameters.time_limit.seconds = 30

    solution = routing.SolveWithParameters(search_parameters)
    if not solution:
        logger.error("OR-Tools no encontró solución con %d vehículos", num_vehicles)
        return None

    all_routes = []
    for vehicle_id in range(num_vehicles):
        route_indices = []
        index = routing.Start(vehicle_id)
        while not routing.IsEnd(index):
            node = manager.IndexToNode(index)
            route_indices.append(node)
            index = solution.Value(routing.NextVar(index))
        route_indices.append(manager.IndexToNode(index))
        if len(route_indices) > 2:
            all_routes.append(route_indices)

    return all_routes

@app.post("/optimize")
async def optimize_routes(request: OptimizeRequest):
    try:
        num_nodes = len(request.nodes)
        logger.info("📊 Recibida petición con %d nodos", num_nodes)
        
        if num_nodes == 0:
            raise HTTPException(status_code=400, detail="No hay nodos para optimizar")
        
        start = [request.start_lat, request.start_lon]
        coords = [start] + [[n.lat, n.lon] for n in request.nodes]
        n_nodes = len(coords)

        # Caminata
        WALK_SPEED = 3.5
        walks_min = [(n.walkKm2 / WALK_SPEED) * 60 if n.walkKm2 > 0 else 0 for n in request.nodes]

        # Matriz
        matrix_data = get_osrm_matrix(coords)
        if matrix_data:
            time_matrix_min = matrix_data['durations_min']
            logger.info("✅ Matriz OSRM obtenida")
        else:
            speed = 40 if num_nodes > 200 else 50
            logger.info(f"⚠️ Usando Haversine ({speed} km/h) para {num_nodes} puntos")
            time_matrix_min = build_haversine_matrix(coords, speed_kmh=speed)

        # Validar matriz
        for i in range(n_nodes):
            for j in range(n_nodes):
                if time_matrix_min[i][j] is None or time_matrix_min[i][j] < 0:
                    time_matrix_min[i][j] = 0.0

        # --- CALCULAR DÍAS (CON MÁRGEN) ---
        total_travel = 0
        for i in range(1, n_nodes):
            total_travel += min(time_matrix_min[0][i], 20)
        total_travel += min(time_matrix_min[n_nodes-1][0], 20)

        avg_dwell_walk = request.dwell_min + (sum(walks_min) / max(1, len(walks_min)))
        estimated_total_min = total_travel + (avg_dwell_walk * num_nodes)

        # Días (con margen: 85% de ocupación)
        min_days = max(1, math.ceil(estimated_total_min / (request.budget_min * 0.85)))
        
        # Asegurar más días para muchos puntos
        if num_nodes > 500:
            min_days = max(min_days, 7)  # mínimo 7 días
        elif num_nodes > 300:
            min_days = max(min_days, 5)
        
        # Máximo de días
        max_days = min(12, math.ceil(num_nodes / 25))
        
        logger.info(f"⏱️ Tiempo estimado: {estimated_total_min:.1f} min → Mínimo {min_days} días, máximo {max_days}")

        # --- PROBAR CON MÁS DÍAS ---
        best_routes = None
        best_days = None
        
        # Empezar con más días para asegurar solución
        start_days = min_days + 1
        
        for days in range(start_days, max_days + 1):
            logger.info(f"🔄 Intentando con {days} día(s)...")
            
            data_model = create_data_model(
                time_matrix_min,
                request.dwell_min,
                request.budget_min,
                walks_min,
                num_vehicles=days
            )
            
            routes = solve_vrp(data_model)
            if routes:
                total_points = sum(len(r) - 2 for r in routes)
                if total_points == num_nodes:
                    best_routes = routes
                    best_days = days
                    logger.info(f"✅ ¡Solución encontrada con {days} días! ({total_points} puntos)")
                    break

        # Si falló, probar con más días (hasta 15)
        if not best_routes:
            for days in range(max_days + 1, 16):
                logger.info(f"🔄 Intentando con {days} día(s)...")
                data_model = create_data_model(
                    time_matrix_min,
                    request.dwell_min,
                    request.budget_min,
                    walks_min,
                    num_vehicles=days
                )
                routes = solve_vrp(data_model)
                if routes:
                    total_points = sum(len(r) - 2 for r in routes)
                    if total_points == num_nodes:
                        best_routes = routes
                        best_days = days
                        logger.info(f"✅ Solución encontrada con {days} días")
                        break

        # Si aún falla, usar aproximación por grupos
        if not best_routes:
            logger.warning("⚠️ OR-Tools falló, usando aproximación por grupos")
            
            points_per_day = 70
            num_days = math.ceil(num_nodes / points_per_day)
            
            best_routes = []
            for day in range(num_days):
                start_idx = day * points_per_day
                end_idx = min(start_idx + points_per_day, num_nodes)
                route = [0] + list(range(start_idx + 1, end_idx + 1)) + [0]
                best_routes.append(route)
            
            best_days = num_days
            logger.info(f"✅ Aproximación: {num_days} días con ~{points_per_day} puntos/día")

        if not best_routes:
            raise HTTPException(
                status_code=500,
                detail=f"No se pudo encontrar una ruta factible para {num_nodes} puntos"
            )

        # --- PROCESAR RESULTADOS ---
        trips = []
        total_nodes = 0
        
        route_data = []
        for day_idx, route_indices in enumerate(best_routes):
            order = [i-1 for i in route_indices[1:-1]]
            total_nodes += len(order)
            
            total_time_min = 0.0
            for i in range(len(route_indices)-1):
                total_time_min += time_matrix_min[route_indices[i]][route_indices[i+1]]
            
            route_data.append({
                "day_idx": day_idx + 1,
                "order": order,
                "total_time_min": round(total_time_min, 2),
                "num_points": len(order)
            })
        
        # Ordenar por tiempo descendente
        route_data.sort(key=lambda x: x["total_time_min"], reverse=True)
        
        for rd in route_data:
            trips.append({
                "order": rd["order"],
                "total_time_min": rd["total_time_min"],
                "num_points": rd["num_points"]
            })
            logger.info("  📅 Día %d: %d puntos, %.2f min", rd["day_idx"], rd["num_points"], rd["total_time_min"])

        logger.info("✅ Total: %d días, %d puntos", len(trips), total_nodes)

        return {
            "status": "ok",
            "trips": trips,
            "total_trips": len(trips),
            "total_nodes": total_nodes
        }

    except Exception as e:
        logger.exception("❌ Error en /optimize")
        raise HTTPException(status_code=500, detail=str(e)) 