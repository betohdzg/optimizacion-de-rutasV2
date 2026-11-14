#!/usr/bin/env python3
"""
Tipo de población de una ruta CFE (urbana / media urbana / rural).

Dos señales:
  1) La Cuenta.  09 DU0 7 A 01 093 3645
                 ciclo(2) división(3) zona(1) agencia(1) TIPO(2) ruta(3) folio(4)
     TIPO = '01'            → urbana (cabecera)
     TIPO = otro número     → media urbana (localidad: 20, 61, 68…)
     TIPO con letra (C4…)   → rural
  2) La densidad: medidores por km² (envolvente convexa sin GPS aberrantes).
     Confirma o corrige lo que dice la Cuenta.

Umbrales medidos con los Detallados de Valles/Santos (oct-2026):
  rutas 01 de Valles: mediana ≈ 2 000 med/km² (p10 ≈ 1 000)
  1828 (localidad 68/61): ≈ 130     ·     4026 Santos (20 + C4): ≈ 26
"""

from __future__ import annotations

import math
import re
from typing import Any, Dict, Iterable, Optional, Sequence

import numpy as np

CUENTA_RE = re.compile(r"^(\d{2})([A-Z]{2}\d)(\d)([A-Z])([A-Z0-9]{2})(\d{3})(\d{4})$")

AGENCIAS = {"DU07A": "Ciudad Valles", "DU07B": "Santos", "DU07D": "Tamazunchale"}

DENS_URBANA = 500.0   # ≥ esto camina como ciudad
DENS_RURAL = 80.0     # < esto es campo abierto


def parse_cuenta(v: Any) -> Optional[Dict[str, str]]:
    m = CUENTA_RE.match(str(v or "").strip().upper().replace(" ", ""))
    if not m:
        return None
    za = m.group(2) + m.group(3) + m.group(4)
    return {
        "cuenta": m.group(0),
        "ruta_id": m.group(0)[:12],
        "ciclo": m.group(1),
        "division": m.group(2),
        "zona": m.group(3),
        "agencia": m.group(4),
        "zona_agencia": za,
        "agencia_nombre": AGENCIAS.get(za),
        "tipo_poblacion": m.group(5),
        "ruta": m.group(6),
        "folio": m.group(7),
    }


def poblacion_por_tipo(tipo: Any) -> str:
    t = str(tipo or "").upper()
    if re.search(r"[A-Z]", t):
        return "rural"
    if t == "01":
        return "urbana"
    return "media urbana"


def metricas_densidad(lats: Sequence[float], lons: Sequence[float]) -> Dict[str, Optional[float]]:
    out: Dict[str, Optional[float]] = {"medidores_km2": None, "area_km2": None, "vecino_mediano_m": None}
    lat = np.asarray(lats, dtype=float)
    lon = np.asarray(lons, dtype=float)
    if lat.shape != lon.shape or lat.size == 0:
        return out
    ok = np.isfinite(lat) & np.isfinite(lon) & (lat > 14) & (lat < 33) & (lon > -118) & (lon < -86)
    lat, lon = lat[ok], lon[ok]
    if len(lat) < 10:
        return out
    x = np.radians(lon) * 6371008.8 * math.cos(math.radians(float(np.median(lat))))
    y = np.radians(lat) * 6371008.8
    P = np.unique(np.round(np.c_[x, y], 1), axis=0)
    if len(P) < 4:
        return out
    c = np.median(P, axis=0)
    r = np.hypot(*(P - c).T)
    P = P[r <= max(np.percentile(r, 98), 1.0)]
    try:
        from scipy.spatial import ConvexHull, cKDTree
        area = ConvexHull(P).volume / 1e6
        dist, _ = cKDTree(P).query(P, k=2)
        out["vecino_mediano_m"] = round(float(np.median(dist[:, 1])), 1)
    except Exception:
        area = float(np.ptp(P[:, 0]) * np.ptp(P[:, 1]) / 1e6)
    area = max(area, 0.01)
    out["area_km2"] = round(area, 3)
    out["medidores_km2"] = round(len(P) / area, 1)
    return out


def clasificar(cuentas: Iterable[Any], lats: Sequence[float], lons: Sequence[float]) -> Dict[str, Any]:
    """Cuentas y coordenadas de los medidores (sin repetir) de UNA ruta."""
    dens = metricas_densidad(lats, lons)
    comp: Dict[str, int] = {}
    tipos: Dict[str, int] = {}
    zonas: Dict[str, int] = {}
    for v in cuentas:
        p = parse_cuenta(v)
        if not p:
            continue
        tipos[p["tipo_poblacion"]] = tipos.get(p["tipo_poblacion"], 0) + 1
        zonas[p["zona_agencia"]] = zonas.get(p["zona_agencia"], 0) + 1
        k = poblacion_por_tipo(p["tipo_poblacion"])
        comp[k] = comp.get(k, 0) + 1
    tot = sum(comp.values())
    por_cuenta = max(comp, key=comp.get) if comp else None
    dk = dens.get("medidores_km2")
    motivo = "cuenta"
    if por_cuenta is None:
        motivo = "densidad"
        pob = None if dk is None else (
            "urbana" if dk >= DENS_URBANA else "media urbana" if dk >= DENS_RURAL else "rural")
    else:
        pob = por_cuenta
        if comp.get("rural", 0) / tot >= 0.25 and dk is not None and dk < DENS_RURAL:
            pob, motivo = "rural", "cuenta+densidad"     # buena parte con letra y muy dispersa
        elif pob == "urbana" and dk is not None and dk < DENS_RURAL * 2:
            pob, motivo = "media urbana", "cuenta+densidad"
        elif pob == "media urbana" and dk is not None and dk < DENS_RURAL:
            pob, motivo = "rural", "cuenta+densidad"
    # perfil del modelo de tiempos: media urbana poco densa se camina/maneja como rural
    disperso = pob == "rural" or (pob == "media urbana" and dk is not None and dk < DENS_URBANA)
    za = max(zonas, key=zonas.get) if zonas else None
    return {
        "poblacion": pob,
        "poblacion_por_cuenta": por_cuenta,
        "motivo": motivo,
        "perfil_sugerido": None if pob is None else ("disperso" if disperso else "urbana"),
        "composicion": {k: round(v / tot, 3) for k, v in comp.items()} if tot else {},
        "tipos_cuenta": dict(sorted(tipos.items(), key=lambda kv: -kv[1])[:5]),
        "zona_agencia": za,
        "agencia_nombre": AGENCIAS.get(za) if za else None,
        **dens,
    }
