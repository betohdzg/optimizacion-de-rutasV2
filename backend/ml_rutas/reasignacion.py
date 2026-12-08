#!/usr/bin/env python3
r"""
CFE — Sugerencias de reasignación de servicios entre rutas ("refoliar").

Idea: en zonas rurales hay grupos de medidores (rancherías, localidades) que quedan lejos del resto
de SU ruta pero cerca de OTRA. Si se pasan a la otra ruta, la primera deja de hacer ese viaje largo
y la segunda solo hace un desvío corto: las dos quedan más compactas y menos rutas necesitan 2 días.

Cómo se calcula (por zona/agencia, con el Detallado más reciente de cada tarea):
  1. Se ordenan los medidores de cada tarea en el orden REAL en que se leyeron (FechaHora).
  2. Se agrupan los medidores cercanos de la misma tarea (DBSCAN, radio GRUPO_RADIO_M).
  3. Un grupo es candidato si queda a más de MIN_AISLADO_KM del resto de su ruta y hay otra tarea
     con medidores MÁS cerca.
  4. Ahorro en la ruta de origen = tiempo de traslado del recorrido real − el mismo recorrido sin el grupo.
     Costo en la ruta destino = el mejor punto de su recorrido real para meter el grupo completo.
     Traslados: a pie hasta UMBRAL_VEHICULO_KM; más lejos en vehículo, con la distancia en línea
     recta × SINUOSIDAD (los caminos no son rectos) a VEL_VEHICULO_KMH.
  5. Se sugiere si el ahorro neto es al menos MIN_AHORRO_MIN (50 min) y la ruta destino sigue cabiendo
     en una jornada: JORNADA_MAX_MIN (390) si es urbana, JORNADA_MAX_RURAL_MIN (420 = 7 h) si es rural
     o media urbana — en lo rural no aplica el tope de 390, pero tampoco debe quedar de 8–10 h ni en 2 días. Cada grupo se sugiere una sola vez y se va sumando la carga de
     la ruta destino (no se le cargan grupos de más).

Regla comercial: solo se mueven servicios entre rutas con la MISMA periodicidad.
  ciclos 65–80 = mensuales  ·  ciclos 01–36 = bimestrales  (el ciclo son los 2 primeros dígitos de la tarea)
  Un servicio mensual no puede pasar a una ruta bimestral ni al revés.

Son estimaciones geográficas para que el ingeniero decida: el cambio de ruta/ciclo es un proceso
comercial aparte.

Uso (en backend\ml_rutas):
    python reasignacion.py                       → todas las zonas, Detallados de Drive
    python reasignacion.py --zona DU07B
    python reasignacion.py --input "carpeta" --hasta 202609
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shutil
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from generar_productividad import (
    STORE_DIR, FRONTEND_CANDIDATES, PAUSA_MAX_DISPERSO_MIN, PAUSA_MAX_URBANA_MIN,
    collect_files, gps_dudoso, leer_detallado, solo_cve1, tiempos_efectivos,
)
import cache_archivos as _reg  # registro de Detallados ya procesados
from poblacion import AGENCIAS, clasificar as clasificar_poblacion, parse_cuenta

# ------------------------- parámetros -------------------------
GRUPO_RADIO_M = 300.0        # medidores a menos de esto (encadenados) forman un grupo / ranchería
MIN_AISLADO_KM = 1.5         # el grupo debe estar al menos así de lejos del resto de su ruta
MAX_FRACCION_GRUPO = 0.4     # no mover más del 40 % de una ruta de un jalón
UMBRAL_VEHICULO_KM = 0.35    # tramos más largos se hacen en vehículo
VEL_PIE_KMH = 4.5
VEL_VEHICULO_KMH = 25.0      # caminos rurales / terracería
SINUOSIDAD = 1.35            # distancia por camino ≈ línea recta × 1.35
JORNADA_MAX_MIN = 390.0        # una jornada urbana
JORNADA_MAX_RURAL_MIN = 420.0  # rural / media urbana: sin el tope de 390, pero menos de 8 h y en un solo día
MIN_AHORRO_MIN = 50.0          # solo sugerir si se ahorran 50 min o más por ciclo
CASI_MIN = 25.0                # "casi califican": de 25 a 49 min, se muestran aparte para el ingeniero


def periodicidad(ciclo: Any) -> str:
    """mensual (ciclos 65–80) · bimestral (01–36) · '' si no se reconoce."""
    try:
        c = int(str(ciclo).strip()[:2])
    except Exception:
        return ""
    if 65 <= c <= 80:
        return "mensual"
    if 1 <= c <= 36:
        return "bimestral"
    return ""


def misma_periodicidad(ca: Any, cb: Any) -> bool:
    pa, pb = periodicidad(ca), periodicidad(cb)
    return bool(pa) and pa == pb


def tope_jornada(poblacion: str) -> float:
    return JORNADA_MAX_MIN if (poblacion or "urbana") == "urbana" else JORNADA_MAX_RURAL_MIN
CANDIDATAS_DESTINO = 5       # cuántas rutas cercanas se prueban como destino

R_TIERRA_KM = 6371.0088
SALIDA = STORE_DIR / "reasignacion.json"


# ------------------------- geometría -------------------------
def _hav_km(lat1, lon1, lat2, lon2):
    p1, p2 = np.radians(lat1), np.radians(lat2)
    dphi = p2 - p1
    dl = np.radians(lon2) - np.radians(lon1)
    a = np.sin(dphi / 2) ** 2 + np.cos(p1) * np.cos(p2) * np.sin(dl / 2) ** 2
    return 2 * R_TIERRA_KM * np.arcsin(np.sqrt(np.clip(a, 0, 1)))


def _seg_min(d_km: np.ndarray) -> np.ndarray:
    """Minutos de traslado de cada tramo (a pie o en vehículo)."""
    d_km = np.asarray(d_km, dtype=float)
    pie = d_km / VEL_PIE_KMH * 60.0
    # más allá del umbral: lo que cuesta llegar caminando al umbral + el resto en vehículo.
    # Así el tiempo siempre crece con la distancia (sin saltos raros en el cambio pie → vehículo).
    base = UMBRAL_VEHICULO_KM / VEL_PIE_KMH * 60.0
    veh = base + (d_km - UMBRAL_VEHICULO_KM) * SINUOSIDAD / VEL_VEHICULO_KMH * 60.0
    return np.where(d_km <= UMBRAL_VEHICULO_KM, pie, veh)


def _tour(P: np.ndarray) -> Tuple[float, float]:
    """(minutos de traslado, km) de recorrer los puntos en ese orden."""
    if len(P) < 2:
        return 0.0, 0.0
    d = _hav_km(P[:-1, 0], P[:-1, 1], P[1:, 0], P[1:, 1])
    return float(_seg_min(d).sum()), float(d.sum())


def _insert_best(B: np.ndarray, G: np.ndarray) -> Tuple[float, float, int]:
    """Mejor lugar del recorrido B para meter el grupo G completo (en cualquier sentido).
    Regresa (minutos extra, km extra, posición)."""
    tg_min, tg_km = _tour(G)
    if len(B) == 0:
        return tg_min, tg_km, 0
    best = (math.inf, 0.0, 0)
    for Gx in (G, G[::-1]):
        g0, g1 = Gx[0], Gx[-1]
        # posiciones: antes del primero, entre i-1 e i, después del último
        d_in = _hav_km(B[:, 0], B[:, 1], g0[0], g0[1])       # B[k] -> g0
        d_out = _hav_km(g1[0], g1[1], B[:, 0], B[:, 1])      # g1 -> B[k]
        m_in, m_out = _seg_min(d_in), _seg_min(d_out)
        # al inicio: g1 -> B[0]
        cand = [(tg_min + m_out[0], tg_km + d_out[0], 0)]
        # al final: B[-1] -> g0
        cand.append((tg_min + m_in[-1], tg_km + d_in[-1], len(B)))
        if len(B) >= 2:
            d_bb = _hav_km(B[:-1, 0], B[:-1, 1], B[1:, 0], B[1:, 1])
            extra_min = m_in[:-1] + tg_min + m_out[1:] - _seg_min(d_bb)
            extra_km = d_in[:-1] + tg_km + d_out[1:] - d_bb
            k = int(np.argmin(extra_min))
            cand.append((float(extra_min[k]), float(extra_km[k]), k + 1))
        c = min(cand, key=lambda x: x[0])
        if c[0] < best[0]:
            best = c
    return best


# ------------------------- lectura -------------------------
def _meta_archivo(name: str) -> Optional[Dict[str, str]]:
    m = re.search(r"Detallado\w*?[_-]([A-Z]{2}\d{2}[A-Z])-(\d+)\w*-(\d{6})", name, re.I)
    if not m:
        return None
    return {"zona": m.group(1).upper(), "tarea": m.group(2).zfill(4), "periodo": m.group(3)}


def elegir_archivos(files: List[Path], zona: Optional[str], hasta: Optional[str]) -> Dict[str, Path]:
    """El Detallado más reciente de cada tarea (sin pasar de --hasta)."""
    mejor: Dict[Tuple[str, str], Tuple[str, Path]] = {}
    for f in files:
        mt = _meta_archivo(f.name)
        if not mt or (zona and mt["zona"] != zona.upper()) or (hasta and mt["periodo"] > hasta):
            continue
        if gps_dudoso(f.name):
            continue
        k = (mt["zona"], mt["tarea"])
        prev = mejor.get(k)
        # mismo periodo duplicado (.xls y .xls.xlsx): quedarse con el primero
        if prev is None or mt["periodo"] > prev[0]:
            mejor[k] = (mt["periodo"], f)
    return {f"{z}|{t}": p for (z, t), (_, p) in mejor.items()}


def cargar_ruta(path: Path) -> Optional[Dict[str, Any]]:
    df = leer_detallado(path)
    if df is None or df.empty or "Latitud" not in df.columns or "Longitud" not in df.columns:
        return None
    mt = _meta_archivo(path.name) or {}
    d = df.copy()
    d["Latitud"] = pd.to_numeric(d["Latitud"], errors="coerce")
    d["Longitud"] = pd.to_numeric(d["Longitud"], errors="coerce")
    d = d[d["Latitud"].between(14, 33) & d["Longitud"].between(-118, -86)]
    if "Procesado" in d.columns:
        p = d[d["Procesado"].astype(str).str.strip().str.upper() == "P"]
        if len(p) >= max(5, 0.5 * len(d)):
            d = p
    if "FechaHora" in d.columns:
        d = d.assign(_t=pd.to_datetime(d["FechaHora"], errors="coerce")).sort_values(["_t"], na_position="last")
    elif "Orden" in d.columns:
        d = d.sort_values("Orden")
    d = solo_cve1(d).drop_duplicates("Rpu")   # fotovoltaicos: siempre el Cve 1, no depende del orden
    if len(d) < 5:
        return None
    cuentas = d["Cuenta"].tolist() if "Cuenta" in d.columns else []
    pob = clasificar_poblacion(cuentas, d["Latitud"].to_numpy(float), d["Longitud"].to_numpy(float))
    disperso = pob.get("perfil_sugerido") == "disperso"
    te = tiempos_efectivos(df, PAUSA_MAX_DISPERSO_MIN if disperso else PAUSA_MAX_URBANA_MIN)
    rids = [p["ruta_id"] for p in (parse_cuenta(c) for c in cuentas) if p]
    tarea = mt.get("tarea") or ""
    return {
        "tarea": tarea,
        "ciclo": tarea[:2],
        "zona": mt.get("zona") or (pob.get("zona_agencia") or ""),
        "periodo": mt.get("periodo") or "",
        "source": path.name,
        "ruta_id": Counter(rids).most_common(1)[0][0] if rids else "",
        "poblacion": pob.get("poblacion") or "",
        "rpu": d["Rpu"].astype(str).tolist(),
        "dir": (d["Direccion"].fillna("").astype(str).tolist() if "Direccion" in d.columns else [""] * len(d)),
        "P": d[["Latitud", "Longitud"]].to_numpy(float),
        "min_efectivos": te["min_efectivos"],
        "dias": te["dias"],
    }


# ------------------------- análisis -------------------------
def _grupos(P: np.ndarray) -> np.ndarray:
    from sklearn.cluster import DBSCAN
    lab = DBSCAN(eps=GRUPO_RADIO_M / 1000.0 / R_TIERRA_KM, min_samples=1, metric="haversine",
                 algorithm="ball_tree").fit_predict(np.radians(P))
    return lab


def _dwell_min(r: Dict[str, Any]) -> float:
    """Minutos de lectura por medidor (lo que no es traslado), para mover el grupo con su tiempo."""
    n = len(r["P"])
    viaje, _ = _tour(r["P"])
    lect = max(0.0, (r["min_efectivos"] or 0.0) - viaje)
    v = lect / n if n else 0.6
    return float(min(max(v, 0.3), 3.0))


def analizar_zona(rutas: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    tareas = sorted(rutas)
    # todos los medidores de la zona, para saber qué tan cerca queda cada tarea de cada grupo
    for t in tareas:
        r = rutas[t]
        r["viaje_min"], r["km"] = _tour(r["P"])
        r["dwell_min"] = _dwell_min(r)
        r["carga_min"] = float(r["min_efectivos"] or (r["viaje_min"] + r["dwell_min"] * len(r["P"])))

    candidatos: List[Dict[str, Any]] = []
    for ta in tareas:
        A = rutas[ta]
        PA = A["P"]
        if len(PA) < 8:
            continue
        lab = _grupos(PA)
        for g in np.unique(lab):
            idx = np.where(lab == g)[0]
            if len(idx) > MAX_FRACCION_GRUPO * len(PA) or len(idx) == len(PA):
                continue
            G = PA[idx]
            resto = np.delete(PA, idx, axis=0)
            # qué tan aislado está el grupo de su propia ruta
            d_own = float(min(_hav_km(G[:, None, 0], G[:, None, 1], resto[None, :, 0], resto[None, :, 1]).min(), 1e9))
            if d_own < MIN_AISLADO_KM:
                continue
            # tareas con medidores más cerca que su propia ruta
            cercanas = []
            for tb in tareas:
                if tb == ta:
                    continue
                if not misma_periodicidad(A["ciclo"], rutas[tb]["ciclo"]):
                    continue      # mensual ↔ bimestral no se permite
                PB = rutas[tb]["P"]
                d_b = float(_hav_km(G[:, None, 0], G[:, None, 1], PB[None, :, 0], PB[None, :, 1]).min())
                if d_b < d_own:
                    cercanas.append((d_b, tb))
            if not cercanas:
                continue
            cercanas.sort()
            # ahorro en la ruta de origen (sin el grupo; el grupo se lleva su tiempo de lectura)
            t_sin, km_sin = _tour(resto)
            ahorro_origen = A["viaje_min"] - t_sin
            km_origen = A["km"] - km_sin
            G_ord = G  # ya viene en el orden real de lectura
            opciones = []
            for d_b, tb in cercanas[:CANDIDATAS_DESTINO]:
                B = rutas[tb]
                extra_min, extra_km, pos = _insert_best(B["P"], G_ord)
                neto = ahorro_origen - extra_min
                opciones.append({
                    "a": tb, "dist_sugerida_km": round(d_b, 2), "costo_destino_min": round(extra_min, 1),
                    "km_destino": round(extra_km, 2), "ahorro_min": round(neto, 1),
                    "ahorro_km": round(km_origen - extra_km, 2), "posicion": int(pos),
                })
            opciones.sort(key=lambda o: -o["ahorro_min"])
            if not opciones or opciones[0]["ahorro_min"] < min(CASI_MIN, MIN_AHORRO_MIN):
                continue
            dirs = [A["dir"][i] for i in idx if A["dir"][i]]
            candidatos.append({
                "de": ta, "idx": idx.tolist(), "n": int(len(idx)),
                "centro": [round(float(G[:, 0].mean()), 6), round(float(G[:, 1].mean()), 6)],
                "dist_su_ruta_km": round(d_own, 2),
                "ahorro_origen_min": round(ahorro_origen, 1), "km_origen": round(km_origen, 2),
                "lectura_grupo_min": round(A["dwell_min"] * len(idx), 1),
                "direccion": Counter(dirs).most_common(1)[0][0] if dirs else "",
                "opciones": opciones,
            })

    # elegir: los de mayor ahorro primero, cuidando que el destino siga cabiendo en una jornada
    candidatos.sort(key=lambda c: -c["opciones"][0]["ahorro_min"])
    carga = {t: rutas[t]["carga_min"] for t in tareas}
    usados_origen = defaultdict(int)
    sugerencias = []

    def _ficha(c, o, de_antes, de_desp, a_antes, a_desp, n_id):
        A, B = rutas[c["de"]], rutas[o["a"]]
        idx = c["idx"]
        return {
            "id": f"{c['de']}>{o['a']}#{n_id}",
            "de": c["de"], "a": o["a"],
            "ciclo_de": A["ciclo"], "ciclo_a": B["ciclo"], "cambia_ciclo": A["ciclo"] != B["ciclo"],
            "periodicidad": periodicidad(A["ciclo"]),
            "n": c["n"], "direccion": c["direccion"], "centro": c["centro"],
            "dist_su_ruta_km": c["dist_su_ruta_km"], "dist_sugerida_km": o["dist_sugerida_km"],
            "ahorro_min": o["ahorro_min"], "ahorro_km": o["ahorro_km"],
            "de_antes_min": round(de_antes, 1), "de_despues_min": round(de_desp, 1),
            "a_antes_min": round(a_antes, 1), "a_despues_min": round(a_desp, 1),
            "de_dias": A["dias"], "a_dias": B["dias"],
            "de_periodo": A["periodo"], "a_periodo": B["periodo"],
            "rpus": [A["rpu"][i] for i in idx],
            "dirs": [A["dir"][i] for i in idx],
            "pts": [[round(float(A["P"][i, 0]), 6), round(float(A["P"][i, 1]), 6)] for i in idx],
        }

    usados = set()
    for ci, c in enumerate(candidatos):
        A = rutas[c["de"]]
        if usados_origen[c["de"]] + c["n"] > MAX_FRACCION_GRUPO * len(A["P"]):
            continue
        for o in c["opciones"]:
            if o["ahorro_min"] < MIN_AHORRO_MIN:
                break
            B = rutas[o["a"]]
            suma = o["costo_destino_min"] + c["lectura_grupo_min"]
            a_desp = carga[o["a"]] + suma
            if a_desp > tope_jornada(B["poblacion"]):
                continue          # la ruta destino ya no cabría en una jornada: probar la siguiente opción
            de_antes = carga[c["de"]]
            de_desp = de_antes - c["ahorro_origen_min"] - c["lectura_grupo_min"]
            a_antes = carga[o["a"]]
            carga[c["de"]] = de_desp
            carga[o["a"]] = a_desp
            usados_origen[c["de"]] += c["n"]
            usados.add(ci)
            sugerencias.append(_ficha(c, o, de_antes, de_desp, a_antes, a_desp, len(sugerencias) + 1))
            break

    # casi califican: ahorro entre CASI_MIN y MIN_AHORRO_MIN (solo informativo, con la carga actual)
    casi = []
    for ci, c in enumerate(candidatos):
        if ci in usados:
            continue
        o = c["opciones"][0]
        if o["ahorro_min"] < CASI_MIN:
            continue
        B = rutas[o["a"]]
        a_antes = carga[o["a"]]
        a_desp = a_antes + o["costo_destino_min"] + c["lectura_grupo_min"]
        cabe = bool(a_desp <= tope_jornada(B["poblacion"]))
        if o["ahorro_min"] >= MIN_AHORRO_MIN and cabe:
            continue      # (no debería pasar: ya se habría sugerido)
        de_antes = carga[c["de"]]
        de_desp = de_antes - c["ahorro_origen_min"] - c["lectura_grupo_min"]
        f = _ficha(c, o, de_antes, de_desp, a_antes, a_desp, f"c{len(casi) + 1}")
        f["casi"] = True
        f["cabe_destino"] = cabe
        f["motivo"] = ("la ruta destino se pasaría de su jornada" if not cabe else
                       f"ahorra menos de {int(MIN_AHORRO_MIN)} min")
        casi.append(f)
    casi.sort(key=lambda x: -x["ahorro_min"])
    casi = casi[:15]

    rutas_out = {}
    for t in tareas:
        r = rutas[t]
        rutas_out[t] = {
            "tarea": t, "ciclo": r["ciclo"], "ruta_id": r["ruta_id"], "periodo": r["periodo"],
            "poblacion": r["poblacion"], "n": len(r["P"]), "min_efectivos": r["min_efectivos"],
            "dias": r["dias"], "km": round(r["km"], 1), "source": r["source"],
            "pts": [[round(float(a), 5), round(float(b), 5)] for a, b in r["P"]],
        }
    return {
        "rutas": rutas_out,
        "sugerencias": sugerencias,
        "casi": casi,
        "resumen": {
            "casi": len(casi),
            "rutas": len(tareas),
            "sugerencias": len(sugerencias),
            "medidores": int(sum(s["n"] for s in sugerencias)),
            "ahorro_min": round(sum(s["ahorro_min"] for s in sugerencias), 1),
            "ahorro_km": round(sum(s["ahorro_km"] for s in sugerencias), 1),
            "cambian_ciclo": int(sum(1 for s in sugerencias if s["cambia_ciclo"])),
            "rutas_mas_de_una_jornada_antes": int(sum(1 for t in tareas if rutas[t]["carga_min"] > tope_jornada(rutas[t]["poblacion"]))),
            "rutas_varios_dias": int(sum(1 for t in tareas if (rutas[t]["dias"] or 1) > 1)),
        },
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Sugerencias de reasignación de servicios entre rutas")
    ap.add_argument("--input", type=str, default=None)
    ap.add_argument("--local", action="store_true")
    ap.add_argument("--file", type=str, default=None)
    ap.add_argument("--zona", type=str, default=None, help="DU07A, DU07B… (por defecto todas)")
    ap.add_argument("--hasta", type=str, default=None, help="último periodo a usar, ej. 202609")
    ap.add_argument("--salida", type=str, default=str(SALIDA))
    args = ap.parse_args()

    print("=" * 60)
    print("  Sugerencias de reasignación de servicios entre rutas")
    print("=" * 60)
    files = collect_files(args)
    elegidos = elegir_archivos(files, args.zona, args.hasta)
    if not elegidos:
        print("❌ No hay Detallados para analizar."); return
    por_zona: Dict[str, Dict[str, Dict[str, Any]]] = defaultdict(dict)
    sin_formato = [f.name for f in files if not _meta_archivo(f.name)]
    cuenta_z = Counter(k.split("|")[0] for k in elegidos)
    print(f"📄 {len(files)} archivos encontrados · {len(elegidos)} tareas (el Detallado más reciente de cada una)")
    print("   Tareas por zona: " + ", ".join(f"{z} {AGENCIAS.get(z, '')} = {n}" for z, n in sorted(cuenta_z.items())))
    if sin_formato:
        print(f"   ⚠️ {len(sin_formato)} archivos con nombre fuera del formato Detallado_ZONA-TAREA-AAAAMM (no se usan): {sin_formato[:5]}")
    fallidos = []
    for k, p in sorted(elegidos.items()):
        z, t = k.split("|")
        try:
            r = _reg.por_archivo("refoleo", p, cargar_ruta, ver=1)
        except Exception as e:
            r = None
            print(f"   ⚠️ {p.name}: {e}")
        if r:
            por_zona[z][t] = r
        else:
            fallidos.append(p.name)
    print(f"   📥 Refoleo: {_reg.resumen('refoleo')}")
    if fallidos:
        print(f"   ⚠️ {len(fallidos)} archivos sin coordenadas o ilegibles: {fallidos[:8]}")

    out: Dict[str, Any] = {
        "generado": datetime.now().isoformat(sep=" ", timespec="seconds"),
        "parametros": {
            "grupo_radio_m": GRUPO_RADIO_M, "min_aislado_km": MIN_AISLADO_KM, "vel_vehiculo_kmh": VEL_VEHICULO_KMH,
            "vel_pie_kmh": VEL_PIE_KMH, "sinuosidad": SINUOSIDAD, "jornada_max_min": JORNADA_MAX_MIN,
            "jornada_max_rural_min": JORNADA_MAX_RURAL_MIN,
            "min_ahorro_min": MIN_AHORRO_MIN, "casi_min": CASI_MIN, "umbral_vehiculo_km": UMBRAL_VEHICULO_KM,
        },
        "zonas": {},
    }
    for z, rutas in sorted(por_zona.items()):
        print(f"\n🗺️  {z} {AGENCIAS.get(z, '')}: {len(rutas)} tareas")
        res = analizar_zona(rutas)
        out["zonas"][z] = res
        s = res["resumen"]
        print(f"   {s['sugerencias']} sugerencias · {s['medidores']} medidores · ahorro ≈ {s['ahorro_min']} min "
              f"({s['ahorro_km']} km) por ciclo · {s['cambian_ciclo']} cambian de ciclo · "
              f"{s['casi']} casi califican ({int(CASI_MIN)}–{int(MIN_AHORRO_MIN) - 1} min)")
        for sg in res["sugerencias"][:15]:
            print(f"   • {sg['n']:>3} medidores {sg['de']} → {sg['a']}"
                  f"{'  [cambia ciclo ' + sg['ciclo_de'] + '→' + sg['ciclo_a'] + ']' if sg['cambia_ciclo'] else ''}"
                  f" | {sg['dist_su_ruta_km']} km de su ruta vs {sg['dist_sugerida_km']} km de la otra"
                  f" | ahorro {sg['ahorro_min']} min · {sg['de']}: {sg['de_antes_min']}→{sg['de_despues_min']} min"
                  f" · {sg['a']}: {sg['a_antes_min']}→{sg['a_despues_min']} min")

    salida = Path(args.salida)
    salida.parent.mkdir(parents=True, exist_ok=True)
    with open(salida, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)
    print(f"\n✓ JSON: {salida}")
    for front in FRONTEND_CANDIDATES:
        if front.is_dir():
            shutil.copy2(salida, front / "reasignacion.json")
            print(f"📋 Copia en frontend: {front / 'reasignacion.json'}")
            break


if __name__ == "__main__":
    main()
