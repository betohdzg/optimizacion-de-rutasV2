#!/usr/bin/env python3
"""
Aprende los ATAJOS ("túneles") que usan los lecturistas, a partir de los Detallados.

Idea: el optimizador mide la caminata entre calles siguiendo la cuadrícula (cuadra por cuadra).
Pero en campo el lecturista a veces cruza por un andador, un callejón, un terreno o un pasillo
entre casas. En el Detallado eso se ve así: lee un medidor en la calle A y, muy poco tiempo
después, lee el siguiente en la calle B, en un tiempo que NO alcanza para rodear la cuadra.

Para cada par de lecturas seguidas en calles distintas se calcula:
  - distancia en línea recta (d) y distancia rodeando por la cuadrícula (m)
  - tiempo entre las dos lecturas (dt)
Es atajo si rodear sería bastante más largo (m >= 1.3·d y al menos 30 m más) y el tiempo no alcanza para rodear
(dt < m / 1.4 m/s, caminando rápido y sin contar el tiempo de leer). Se guarda solo si se vio al menos 2 veces
(en el mismo mes o en meses distintos), para no confundir un error del GPS con un atajo.

Salida: store/atajos.json
  { "generado": ..., "rutas": { ruta_id: [ {rpu_a, rpu_b, calle_a, calle_b, veces, meses,
                                            lecturistas, d_m, rodeo_m, seg} ... ] } }

Uso:  python aprender_atajos.py                 (Detallados de Google Drive)
      python aprender_atajos.py --input CARPETA
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from paths_config import STORE_DIR, collect_detallado_files, resolve_detallados_root  # noqa: E402
from ingest_detallado import load_detallado, first_visits_by_time, route_id_from_df  # noqa: E402
from calles import _parse_address, _canonical_keys  # noqa: E402
import cache_archivos as _reg  # noqa: E402  registro de Detallados ya procesados

MIN_D_M = 25.0         # más cerca que esto no importa (es la misma esquina)
MAX_D_M = 300.0        # más lejos ya no es un atajo, es un traslado
RODEO_MIN = 1.30       # rodear debe ser al menos 30 % más largo que la línea recta
VEL_RAPIDA = 1.4       # m/s: caminar rápido (sin contar el tiempo de leer); si dt no alcanza para rodear así, cruzó directo
MIN_VECES = 2
MIN_AHORRO_M = 30.0     # rodear menos de 30 m extra no vale la pena marcarlo


def _xy(lat, lon):
    lat0, lon0 = float(np.median(lat)), float(np.median(lon))
    kx = 111320.0 * math.cos(math.radians(lat0))
    return np.column_stack([(lon - lon0) * kx, (lat - lat0) * 110540.0])


def _grid_angle(xy, keys):
    """Ángulo de la cuadrícula (rad, 0..pi/2) con los tramos dentro de una misma calle."""
    ang, w = [], []
    for i in range(len(xy) - 1):
        if keys[i] and keys[i] == keys[i + 1]:
            v = xy[i + 1] - xy[i]
            L = float(np.hypot(*v))
            if 8.0 < L < 120.0:
                ang.append(math.atan2(v[1], v[0]) % (math.pi / 2))
                w.append(L)
    if len(ang) < 20:
        return None, 0.0
    h, edges = np.histogram(ang, bins=90, range=(0, math.pi / 2), weights=w)
    h = h + np.roll(h, 1) + np.roll(h, -1)
    k = int(np.argmax(h))
    phi = (edges[k] + edges[k + 1]) / 2
    a = np.array(ang)
    near = np.minimum(np.abs(a - phi), math.pi / 2 - np.abs(a - phi)) < math.radians(8)
    strength = float(np.sum(np.array(w)[near]) / np.sum(w))
    return phi, strength


def atajos_de_archivo(path: Path):
    df = load_detallado(path)
    rid = route_id_from_df(df)
    if not rid or "Direccion" not in df.columns or "FechaHora" not in df.columns:
        return None, []
    df["FechaHora"] = pd.to_datetime(df["FechaHora"], dayfirst=True, errors="coerce")
    df["Latitud"] = pd.to_numeric(df.get("Latitud"), errors="coerce")
    df["Longitud"] = pd.to_numeric(df.get("Longitud"), errors="coerce")
    v = first_visits_by_time(df.dropna(subset=["FechaHora", "Latitud", "Longitud"]))
    v = v[(v.Latitud.abs() > 1) & (v.Longitud.abs() > 1)].reset_index(drop=True)
    if len(v) < 50:
        return rid["ruta_id"], []
    keys = _canonical_keys([_parse_address(a)[0] for a in v["Direccion"].astype(str)])
    xy = _xy(v.Latitud.to_numpy(float), v.Longitud.to_numpy(float))
    phi, strength = _grid_angle(xy, keys)
    if phi is None or strength < 0.30:
        return rid["ruta_id"], []      # sin cuadrícula clara: el optimizador ya mide en línea recta
    c, s = math.cos(phi), math.sin(phi)
    uv = np.column_stack([xy[:, 0] * c + xy[:, 1] * s, -xy[:, 0] * s + xy[:, 1] * c])
    t = v.FechaHora.to_numpy()
    lect = str(v["Lecturista"].mode().iloc[0]) if "Lecturista" in v.columns and v["Lecturista"].notna().any() else None
    mes = pd.Timestamp(v.FechaHora.iloc[len(v) // 2]).strftime("%Y-%m")
    out = []
    for i in range(len(v) - 1):
        ka, kb = keys[i], keys[i + 1]
        if not ka or not kb or ka == kb:
            continue
        d = float(np.hypot(*(xy[i + 1] - xy[i])))
        if not (MIN_D_M <= d <= MAX_D_M):
            continue
        rodeo = float(np.abs(uv[i + 1] - uv[i]).sum())
        if rodeo < RODEO_MIN * d or rodeo - d < MIN_AHORRO_M:
            continue
        dt = float((t[i + 1] - t[i]) / np.timedelta64(1, "s"))
        if dt <= 0 or dt >= rodeo / VEL_RAPIDA:
            continue
        out.append({
            "rpu_a": str(v.Rpu.iloc[i]).strip(), "rpu_b": str(v.Rpu.iloc[i + 1]).strip(),
            "calle_a": ka, "calle_b": kb, "d_m": round(d, 1), "rodeo_m": round(rodeo, 1),
            "seg": round(dt, 1), "mes": mes, "lecturista": lect,
        })
    return rid["ruta_id"], out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input", default=None, help="Carpeta con Detallados (por defecto Google Drive)")
    args = ap.parse_args()
    root = resolve_detallados_root(args.input)
    files = collect_detallado_files(root)
    if not files:
        print(f"❌ No hay Detallados en {root}")
        return 1
    print(f"🔎 Buscando atajos de los lecturistas en {len(files)} Detallados…")
    # agrupar por ruta y por par de calles (sin importar el sentido)
    agg = defaultdict(lambda: defaultdict(list))
    for f in files:
        try:
            rid, obs = _reg.por_archivo("atajos", f, atajos_de_archivo, ver=1)
        except Exception as e:
            print(f"   ⚠️ {f.name}: {e}")
            continue
        for o in obs:
            par = tuple(sorted((o["calle_a"], o["calle_b"])))
            agg[rid][par].append(o)
    print(f"   {_reg.resumen('atajos')}")
    _reg.podar("atajos", files)
    rutas = {}
    total = 0
    for rid, pares in agg.items():
        lst = []
        for par, obs in pares.items():
            if len(obs) < MIN_VECES:
                continue
            # cada observación es un cruce real (par de RPU); se guardan todos (máx. 8) para
            # que el optimizador encuentre al menos uno entre los servicios del día
            uniq = {}
            for o in obs:
                uniq.setdefault(tuple(sorted((o["rpu_a"], o["rpu_b"]))), o)
            lst.append({
                "calle_a": par[0], "calle_b": par[1],
                "veces": len(obs),
                "meses": sorted({o["mes"] for o in obs}),
                "lecturistas": sorted({o["lecturista"] for o in obs if o["lecturista"]}),
                "d_m": round(float(np.median([o["d_m"] for o in obs])), 1),
                "rodeo_m": round(float(np.median([o["rodeo_m"] for o in obs])), 1),
                "seg": round(float(np.median([o["seg"] for o in obs])), 1),
                "cruces": [{"rpu_a": a, "rpu_b": b} for (a, b) in list(uniq)[:8]],
            })
        if lst:
            lst.sort(key=lambda x: -x["veces"])
            rutas[rid] = lst
            total += len(lst)
    out = {"generado": datetime.now().strftime("%Y-%m-%d %H:%M"), "n_archivos": len(files), "rutas": rutas}
    p = STORE_DIR / "atajos.json"
    p.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"✅ {total} atajos en {len(rutas)} rutas → {p}")
    for rid, lst in list(rutas.items())[:5]:
        a = lst[0]
        print(f"   · {rid}: {a['calle_a']} ↔ {a['calle_b']} ({a['veces']} veces, ahorra ~{a['rodeo_m'] - a['d_m']:.0f} m)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
