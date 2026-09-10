#!/usr/bin/env python3
"""
CFE Valles - Ingesta de archivos Detallado (Control de tiempo / lecturas reales).

Mejoras v2:
- Features de densidad local (50m / 100m)
- log_dist, is_walk
- Mejor filtrado de gaps (descansos)
- Resumen por tarea + mejor día

Uso:
  python ingest_detallado.py
  python ingest_detallado.py --file historial/Detallado_xxx.xlsx
"""

from __future__ import annotations

import argparse
import json
import math
import re
from pathlib import Path
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import numpy as np

BASE_DIR = Path(__file__).resolve().parent
HISTORIAL_DIR = BASE_DIR / "historial"
STORE_DIR = BASE_DIR / "store"

STORE_DIR.mkdir(parents=True, exist_ok=True)
HISTORIAL_DIR.mkdir(parents=True, exist_ok=True)


def haversine_m(lat1, lon1, lat2, lon2) -> float:
    R = 6371008.8
    p1, p2 = math.radians(float(lat1)), math.radians(float(lat2))
    dphi = math.radians(float(lat2) - float(lat1))
    dl = math.radians(float(lon2) - float(lon1))
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def find_header_row(path: Path) -> int:
    raw = pd.read_excel(path, header=None, nrows=15, engine="openpyxl")
    for i in range(len(raw)):
        vals = [str(x).strip().lower() if pd.notna(x) else "" for x in raw.iloc[i].tolist()]
        if "rpu" in vals:
            return i
    return 0


def load_detallado(path: Path) -> pd.DataFrame:
    header = find_header_row(path)
    df = pd.read_excel(path, header=header, engine="openpyxl")
    df.columns = [str(c).strip() for c in df.columns]

    rename = {}
    for c in df.columns:
        cl = c.lower().replace(" ", "")
        if cl == "rpu":
            rename[c] = "Rpu"
        elif cl == "orden":
            rename[c] = "Orden"
        elif "fechahora" in cl:
            rename[c] = "FechaHora"
        elif cl == "latitud":
            rename[c] = "Latitud"
        elif cl == "longitud":
            rename[c] = "Longitud"
        elif cl == "anomalia":
            rename[c] = "Anomalia"
        elif cl == "tarea":
            rename[c] = "Tarea"
        elif cl == "lecturista":
            rename[c] = "Lecturista"
        elif cl == "direccion":
            rename[c] = "Direccion"
        elif cl == "nombre":
            rename[c] = "Nombre"
        elif cl == "captura":
            rename[c] = "Captura"
    df = df.rename(columns=rename)

    if "Rpu" not in df.columns:
        raise ValueError(f"{path.name}: falta columna Rpu. Columnas: {list(df.columns)[:20]}")

    df = df.dropna(subset=["Rpu"])

    if "FechaHora" in df.columns:
        df["FechaHora"] = pd.to_datetime(df["FechaHora"], errors="coerce")
    if "Orden" in df.columns:
        df["Orden"] = pd.to_numeric(df["Orden"], errors="coerce")
    if "Latitud" in df.columns:
        df["Latitud"] = pd.to_numeric(df["Latitud"], errors="coerce")
    if "Longitud" in df.columns:
        df["Longitud"] = pd.to_numeric(df["Longitud"], errors="coerce")

    if "Tarea" in df.columns:
        df["Tarea"] = df["Tarea"].astype(str).str.strip()
    else:
        m = re.search(r"(\d{3,5})", path.stem)
        df["Tarea"] = m.group(1) if m else path.stem

    df["_source"] = path.name
    return df


def first_visits_by_time(df: pd.DataFrame) -> pd.DataFrame:
    if "FechaHora" not in df.columns:
        if "Orden" in df.columns:
            return df.sort_values("Orden").drop_duplicates("Rpu", keep="first")
        return df.drop_duplicates("Rpu", keep="first")
    v = df.dropna(subset=["FechaHora"]).sort_values("FechaHora")
    return v.drop_duplicates("Rpu", keep="first").sort_values("FechaHora")


def compute_densities(lats: np.ndarray, lons: np.ndarray, radii=(50.0, 100.0)) -> Dict[str, np.ndarray]:
    """Cuenta vecinos dentro de cada radio (excluyendo el propio punto)."""
    n = len(lats)
    out = {f"density_{int(r)}m": np.zeros(n, dtype=np.int32) for r in radii}
    if n == 0:
        return out
    # O(n²) aceptable para rutas de ~1000-2000 puntos
    for i in range(n):
        if np.isnan(lats[i]) or np.isnan(lons[i]):
            continue
        for j in range(n):
            if i == j or np.isnan(lats[j]) or np.isnan(lons[j]):
                continue
            d = haversine_m(lats[i], lons[i], lats[j], lons[j])
            for r in radii:
                if d <= r:
                    out[f"density_{int(r)}m"][i] += 1
    return out


def summarize_route(df: pd.DataFrame, source: str) -> Dict[str, Any]:
    tarea = str(df["Tarea"].iloc[0]) if "Tarea" in df.columns else "unknown"
    first = first_visits_by_time(df)
    n = len(first)

    t0 = t1 = None
    span_min = None
    seg_median = seg_mean = None
    deltas = []

    if "FechaHora" in first.columns and first["FechaHora"].notna().any():
        t0 = first["FechaHora"].iloc[0]
        t1 = first["FechaHora"].iloc[-1]
        span_min = (t1 - t0).total_seconds() / 60.0

        # Span absurdo (noche / error de reloj) → no usar como budget
        SPAN_MIN_OK, SPAN_MAX_OK = 60.0, 480.0
        if span_min is not None and (span_min < SPAN_MIN_OK or span_min > SPAN_MAX_OK):
            print(
                f"   ⚠️ Span {span_min:.1f} min fuera de rango "
                f"[{SPAN_MIN_OK:.0f}-{SPAN_MAX_OK:.0f}] → no se usa como budget"
            )
            span_min = None

        times = first["FechaHora"].tolist()
        for a, b in zip(times, times[1:]):
            dt = (b - a).total_seconds()
            # solo tramos de trabajo reales (descartar descansos > 8 min)
            if 0 < dt < 480:
                deltas.append(dt)
        if deltas:
            seg_median = float(np.median(deltas))
            seg_mean = float(np.mean(deltas))

    orden_rpu = [str(x) for x in first["Rpu"].tolist()]

    km = 0.0
    if "Latitud" in first.columns and "Longitud" in first.columns:
        prev = None
        for _, row in first.iterrows():
            if pd.isna(row["Latitud"]) or pd.isna(row["Longitud"]):
                continue
            cur = (float(row["Latitud"]), float(row["Longitud"]))
            if prev is not None:
                km += haversine_m(prev[0], prev[1], cur[0], cur[1]) / 1000.0
            prev = cur

    anom = []
    if "Anomalia" in df.columns:
        a = df["Anomalia"].fillna("").astype(str).str.strip()
        mask = ~a.isin(["", "-", "nan", "None"])
        anom = (
            df.loc[mask, ["Rpu", "Anomalia"]]
            .astype(str)
            .drop_duplicates()
            .to_dict(orient="records")
        )

    lecturista = None
    if "Lecturista" in df.columns and df["Lecturista"].notna().any():
        lecturista = str(df["Lecturista"].dropna().iloc[0])

    return {
        "tarea": tarea,
        "source": source,
        "n_rpu": n,
        "lecturista": lecturista,
        "inicio": t0.isoformat(sep=" ") if t0 is not None and hasattr(t0, "isoformat") else None,
        "fin": t1.isoformat(sep=" ") if t1 is not None and hasattr(t1, "isoformat") else None,
        "span_min": round(span_min, 1) if span_min is not None else None,
        "seg_mediano_entre_rpu": round(seg_median, 1) if seg_median is not None else None,
        "seg_promedio_entre_rpu": round(seg_mean, 1) if seg_mean is not None else None,
        "km_recorridos_aprox": round(km, 2),
        "rpu_por_hora": round(n / (span_min / 60.0), 1) if span_min and span_min > 0 else None,
        "orden_rpu": orden_rpu,
        "n_anomalias_unicas": len(anom),
        "anomalias_sample": anom[:30],
        "updated_at": datetime.now().isoformat(sep=" ", timespec="seconds"),
    }


def build_tramos(df: pd.DataFrame) -> pd.DataFrame:
    first = first_visits_by_time(df).reset_index(drop=True)
    if len(first) < 2:
        return pd.DataFrame()

    lats = first["Latitud"].to_numpy(dtype=float) if "Latitud" in first.columns else np.full(len(first), np.nan)
    lons = first["Longitud"].to_numpy(dtype=float) if "Longitud" in first.columns else np.full(len(first), np.nan)
    dens = compute_densities(lats, lons, radii=(50.0, 100.0))

    rows = []
    for i in range(1, len(first)):
        prev = first.iloc[i - 1]
        row = first.iloc[i]

        if "FechaHora" not in first.columns or pd.isna(row.get("FechaHora")) or pd.isna(prev.get("FechaHora")):
            continue

        dt = (row["FechaHora"] - prev["FechaHora"]).total_seconds()
        # filtrar descansos / gaps grandes (> 8 min) y ruido < 2 s
        if dt < 2 or dt >= 480:
            continue

        dist_m = 0.0
        if (
            pd.notna(prev.get("Latitud"))
            and pd.notna(prev.get("Longitud"))
            and pd.notna(row.get("Latitud"))
            and pd.notna(row.get("Longitud"))
        ):
            dist_m = haversine_m(
                prev["Latitud"], prev["Longitud"],
                row["Latitud"], row["Longitud"],
            )

        anom_prev = str(prev.get("Anomalia") or "").strip()
        anom_cur = str(row.get("Anomalia") or "").strip()
        has_anom = int(
            anom_prev not in ("", "-", "nan", "None")
            or anom_cur not in ("", "-", "nan", "None")
        )
        captura = str(row.get("Captura") or prev.get("Captura") or "").strip().lower()
        is_manual = int("manual" in captura)
        hour = int(row["FechaHora"].hour) if hasattr(row["FechaHora"], "hour") else 12
        is_morning = int(hour < 12)

        # densidad del punto de llegada (más relevante para el tiempo de lectura + entorno)
        d50 = int(dens["density_50m"][i])
        d100 = int(dens["density_100m"][i])

        rows.append({
            "tarea": str(row.get("Tarea") or prev.get("Tarea") or ""),
            "rpu_from": str(prev["Rpu"]),
            "rpu_to": str(row["Rpu"]),
            "dist_m": round(dist_m, 1),
            "log_dist_m": round(math.log1p(dist_m), 4),
            "is_walk": int(dist_m <= 80.0),
            "delta_seg": round(dt, 1),
            "hour": hour,
            "is_morning": is_morning,
            "has_anomalia": has_anom,
            "is_manual": is_manual,
            "density_50m": d50,
            "density_100m": d100,
            "lat": float(row["Latitud"]) if pd.notna(row.get("Latitud")) else None,
            "lon": float(row["Longitud"]) if pd.notna(row.get("Longitud")) else None,
        })
    return pd.DataFrame(rows)


def build_anom_index(dfs: List[pd.DataFrame]) -> Dict[str, Any]:
    counts: Dict[str, Dict[str, int]] = {}
    for df in dfs:
        if "Anomalia" not in df.columns:
            continue
        sub = df.copy()
        sub["_anom"] = sub["Anomalia"].fillna("").astype(str).str.strip()
        sub = sub[~sub["_anom"].isin(["", "-", "nan", "None"])]
        sub = sub.drop_duplicates(subset=["Rpu", "_anom"])
        for _, r in sub.iterrows():
            rpu = str(r["Rpu"])
            an = str(r["_anom"])
            counts.setdefault(rpu, {})
            counts[rpu][an] = counts[rpu].get(an, 0) + 1

    repetidas = []
    for rpu, anoms in counts.items():
        for an, c in anoms.items():
            if c >= 2:
                repetidas.append({"rpu": rpu, "anomalia": an, "ciclos": c})

    return {
        "por_rpu": counts,
        "repetidas": sorted(repetidas, key=lambda x: -x["ciclos"]),
    }


def merge_resumen(existing: Dict[str, Any], nuevo: Dict[str, Any]) -> Dict[str, Any]:
    """Acumula ciclos por tarea sin perder historial (útil cuando mueven servicios)."""
    SPAN_MIN_OK, SPAN_MAX_OK = 60.0, 480.0

    def span_ok(c: Dict[str, Any]) -> bool:
        s = c.get("span_min")
        return s is not None and SPAN_MIN_OK <= float(s) <= SPAN_MAX_OK

    if not existing:
        nuevo = dict(nuevo)
        nuevo["ciclos"] = [{
            "source": nuevo.get("source"),
            "n_rpu": nuevo.get("n_rpu"),
            "lecturista": nuevo.get("lecturista"),
            "inicio": nuevo.get("inicio"),
            "fin": nuevo.get("fin"),
            "span_min": nuevo.get("span_min"),
            "seg_mediano_entre_rpu": nuevo.get("seg_mediano_entre_rpu"),
            "orden_rpu": nuevo.get("orden_rpu") or [],
            "km_recorridos_aprox": nuevo.get("km_recorridos_aprox"),
        }]
        nuevo["span_min_mejor_dia"] = (
            nuevo.get("span_min") if span_ok(nuevo) else None
        )
        nuevo["n_archivos"] = 1
        return nuevo

    ciclos = list(existing.get("ciclos") or [])
    if not ciclos:
        ciclos.append({
            "source": existing.get("source"),
            "n_rpu": existing.get("n_rpu"),
            "lecturista": existing.get("lecturista"),
            "inicio": existing.get("inicio"),
            "fin": existing.get("fin"),
            "span_min": existing.get("span_min"),
            "seg_mediano_entre_rpu": existing.get("seg_mediano_entre_rpu"),
            "orden_rpu": existing.get("orden_rpu") or [],
            "km_recorridos_aprox": existing.get("km_recorridos_aprox"),
        })

    src = nuevo.get("source")
    if not any(c.get("source") == src for c in ciclos):
        ciclos.append({
            "source": src,
            "n_rpu": nuevo.get("n_rpu"),
            "lecturista": nuevo.get("lecturista"),
            "inicio": nuevo.get("inicio"),
            "fin": nuevo.get("fin"),
            "span_min": nuevo.get("span_min"),
            "seg_mediano_entre_rpu": nuevo.get("seg_mediano_entre_rpu"),
            "orden_rpu": nuevo.get("orden_rpu") or [],
            "km_recorridos_aprox": nuevo.get("km_recorridos_aprox"),
        })

    spans = [c["span_min"] for c in ciclos if span_ok(c)]
    segs = [
        c["seg_mediano_entre_rpu"]
        for c in ciclos
        if c.get("seg_mediano_entre_rpu") is not None
    ]

    valid = [c for c in ciclos if span_ok(c)]
    best = min(valid, key=lambda c: c["span_min"], default=ciclos[-1])

    return {
        **nuevo,
        "source": best.get("source"),
        "span_min": round(float(np.mean(spans)), 1) if spans else None,
        "span_min_mejor_dia": best.get("span_min") if span_ok(best) else None,
        "seg_mediano_entre_rpu": (
            round(float(np.mean(segs)), 1) if segs else nuevo.get("seg_mediano_entre_rpu")
        ),
        "orden_rpu": best.get("orden_rpu") or [],
        "ciclos": ciclos,
        "n_archivos": len(ciclos),
        "updated_at": datetime.now().isoformat(sep=" ", timespec="seconds"),
    }


def ingest_files(files: List[Path]) -> Tuple[Dict[str, Any], pd.DataFrame, Dict[str, Any]]:
    resumen_path = STORE_DIR / "rutas_resumen.json"
    if resumen_path.exists():
        with open(resumen_path, "r", encoding="utf-8") as f:
            resumen: Dict[str, Any] = json.load(f)
    else:
        resumen = {}

    all_tramos = []
    all_dfs = []

    for path in files:
        name_l = path.name.lower()
        if " (1)." in name_l or " (2)." in name_l:
            print(f"⏭️  Omitido (duplicado de descarga): {path.name}")
            continue

        print(f"📥 Ingestando: {path.name}")
        df = load_detallado(path)
        all_dfs.append(df)
        s = summarize_route(df, path.name)
        key = str(s["tarea"])
        resumen[key] = merge_resumen(resumen.get(key, {}), s)
        print(
            f"   Tarea {key}: {s['n_rpu']} RPU | "
            f"{s.get('span_min')} min | mediana {s.get('seg_mediano_entre_rpu')} s"
        )
        tr = build_tramos(df)
        if len(tr):
            all_tramos.append(tr)
            print(f"   Tramos generados: {len(tr)}")

    tramos_df = pd.concat(all_tramos, ignore_index=True) if all_tramos else pd.DataFrame()
    anom = build_anom_index(all_dfs)
    return resumen, tramos_df, anom


def save_all(resumen: Dict[str, Any], tramos: pd.DataFrame, anom: Dict[str, Any]) -> None:
    with open(STORE_DIR / "rutas_resumen.json", "w", encoding="utf-8") as f:
        json.dump(resumen, f, ensure_ascii=False, indent=2)

    if len(tramos):
        out = STORE_DIR / "tramos_features.csv"
        if out.exists():
            old = pd.read_csv(out)
            tramos = pd.concat([old, tramos], ignore_index=True)
            tramos = tramos.drop_duplicates(
                subset=["tarea", "rpu_from", "rpu_to", "delta_seg", "dist_m"],
                keep="last",
            )
        tramos.to_csv(out, index=False)
        print(f"💾 Tramos ML: {len(tramos)} filas → {out}")

    with open(STORE_DIR / "anomalias.json", "w", encoding="utf-8") as f:
        json.dump(anom, f, ensure_ascii=False, indent=2)

    print(f"💾 Resumen rutas: {len(resumen)} tareas → {STORE_DIR / 'rutas_resumen.json'}")
    print(f"💾 Anomalías repetidas: {len(anom.get('repetidas', []))}")


def main():
    parser = argparse.ArgumentParser(description="Ingesta Detallado CFE → store ML")
    parser.add_argument("--input", type=str, default=str(HISTORIAL_DIR))
    parser.add_argument("--file", type=str, default=None)
    args = parser.parse_args()

    files: List[Path] = []
    if args.file:
        files = [Path(args.file)]
    else:
        folder = Path(args.input)
        # set() evita duplicar el mismo archivo (*.xlsx y *.XLSX / *.xls)
        files = sorted(set(
            list(folder.glob("*.xlsx"))
            + list(folder.glob("*.xls"))
            + list(folder.glob("*.XLSX"))
            + list(folder.glob("*.XLS"))
        ), key=lambda p: p.name.lower())

    if not files:
        print(f"No hay archivos en {args.input}")
        print("Copia tus Detallado_*.xlsx a ml/historial/")
        return

    resumen, tramos, anom = ingest_files(files)
    save_all(resumen, tramos, anom)
    print("✅ Ingesta terminada")


if __name__ == "__main__":
    main()
