#!/usr/bin/env python3
r"""
CFE Valles - Ingesta de archivos Detallado (Control de tiempo / lecturas reales).

Mejoras v2:
- Features de densidad local (50m / 100m)
- log_dist, is_walk
- Mejor filtrado de gaps (descansos)
- Resumen por tarea + mejor día

Uso:
  python ingest_detallado.py
      → lee directo de G:\Mi unidad\CFE_Valles_Detallados (valles/mensuales/santos/Tamazunchale)
  python ingest_detallado.py --local
      → usa ml_rutas/historial (legado)
  python ingest_detallado.py --input "D:\otra\carpeta"
  python ingest_detallado.py --file "G:\...\Detallado_xxx.xlsx"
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

from paths_config import (
    BASE_DIR,
    STORE_DIR,
    HISTORIAL_DIR,
    DRIVE_DETALLADOS,
    resolve_detallados_root,
    collect_detallado_files,
)


def haversine_m(lat1, lon1, lat2, lon2) -> float:
    R = 6371008.8
    p1, p2 = math.radians(float(lat1)), math.radians(float(lat2))
    dphi = math.radians(float(lat2) - float(lat1))
    dl = math.radians(float(lon2) - float(lon1))
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def detect_tipo_ruta(path: Path) -> str:
    """
    Clasifica según carpeta en Drive (o nombre):
      urbanas/  → urbana
      mensuales/ → mensual
      rurales/  → rural
    Por defecto: urbana.
    """
    parts = [p.lower() for p in path.parts]
    joined = "/".join(parts)
    name = path.name.lower()
    if "mensual" in joined or "mensual" in name:
        return "mensual"
    if "rural" in joined or "rural" in name:
        return "rural"
    if "urbana" in joined or "urbano" in joined:
        return "urbana"
    return ""   # sin pista en carpeta/nombre → se decide con la Cuenta y la densidad


def tipo_por_tarea_valles(path: Path, df: Optional[pd.DataFrame] = None) -> str:
    """
    Carpeta 'valles' (urbanas y rurales de Cd. Valles juntas): el tipo sale del número de tarea,
    igual que se acomodaban antes en carpetas:  69xx–79xx → mensual;  *26–*29 → rural.
    Devuelve "" si la tarea no lo dice (entonces decide la Cuenta y la densidad).
    Aplica a los archivos de Cd. Valles (DU07A en el nombre o dentro de la carpeta 'valles');
    Santos (DU07B) y Tamazunchale (DU07D) siguen por Cuenta y densidad, como antes.
    """
    path = Path(path)
    m = re.search(r"DU0(\d)([A-Z])-(\d{3,4})", path.name, re.IGNORECASE)
    en_valles = "valles" in [p.lower() for p in path.parent.parts]
    if m and m.group(1) + m.group(2).upper() != "7A":
        return ""          # otra agencia (Santos, Tamazunchale…)
    if not m and not en_valles:
        return ""
    t = m.group(3) if m else None
    if t is None and df is not None and "Tarea" in df.columns and df["Tarea"].notna().any():
        t = re.sub(r"\D", "", str(df["Tarea"].dropna().astype(str).mode().iloc[0]).split(".")[0])
    if not t:
        return ""
    n = int(t)
    if 6900 <= n <= 7999:
        return "mensual"
    if n >= 100 and 26 <= n % 100 <= 29:
        return "rural"
    return "urbana"


def _file_looks_like_html(path: Path) -> bool:
    """CFE/Kavi a veces exporta .xls que en realidad son HTML."""
    try:
        with open(path, "rb") as f:
            head = f.read(2048)
        text = head.decode("utf-8", errors="ignore").lower()
        if "<html" in text or "<table" in text or "<!doctype html" in text:
            return True
        # ZIP/xlsx empieza con PK
        if head[:2] == b"PK":
            return False
        # Binario OLE (.xls real) suele empezar con D0 CF
        if head[:2] == b"\xd0\xcf":
            return False
        # Si no es zip ni OLE y el nombre es .xls, probar HTML
        if path.suffix.lower() in (".xls", ".html", ".htm"):
            return "html" in text or "<td" in text or "rpu" in text
    except Exception:
        pass
    return False


def _read_html_detallado(path: Path) -> pd.DataFrame:
    """Lee export HTML de Kavi (a veces guardado como .xls)."""
    try:
        tables = pd.read_html(path, flavor="lxml")
    except Exception:
        tables = pd.read_html(path, flavor="bs4")
    if not tables:
        raise ValueError(f"{path.name}: HTML sin tablas")
    # elegir la tabla con más filas o que tenga algo tipo Rpu
    best = tables[0]
    for t in tables:
        cols = [str(c).strip().lower() for c in t.columns]
        if any("rpu" in c for c in cols) or len(t) > len(best):
            if any("rpu" in c for c in cols):
                best = t
                break
            best = t
    return best


def find_header_row(path: Path) -> int:
    raw = None
    for engine in ("openpyxl", "xlrd", None):
        try:
            kw = {"header": None, "nrows": 15}
            if engine:
                kw["engine"] = engine
            raw = pd.read_excel(path, **kw)
            break
        except Exception:
            continue
    if raw is None:
        return 0
    for i in range(len(raw)):
        vals = [str(x).strip().lower() if pd.notna(x) else "" for x in raw.iloc[i].tolist()]
        if "rpu" in vals:
            return i
    return 0


_SCI_RE = re.compile(r"^\d(?:\.\d+)?[eE]\+?\d+$")


def normalize_rpu(v: Any) -> Optional[str]:
    """
    RPU tal como lo usa CFE: 12 dígitos, texto, sin '.0' ni notación científica.
      943010600288 / 943010600288.0 / '943010600288' / ' 943010600288 ' → '943010600288'
    Si viene como '9.43011E+11' (Excel lo guardó así en un CSV) los últimos dígitos YA se
    perdieron: se regresa con prefijo '~' para que no se confunda con un RPU real.
    """
    if v is None:
        return None
    if isinstance(v, float):
        if math.isnan(v):
            return None
        return str(int(round(v)))
    if isinstance(v, (int, np.integer)):
        return str(int(v))
    t = str(v).strip().replace(" ", "")
    if not t or t.lower() in ("nan", "none", "-"):
        return None
    if _SCI_RE.match(t):
        return "~" + str(int(float(t)))
    t = re.sub(r"\.0+$", "", t)
    return t


def _normalize_detallado_df(df: pd.DataFrame, path: Path) -> pd.DataFrame:
    df = df.copy()
    df.columns = [str(c).strip() for c in df.columns]

    rename = {}
    for c in df.columns:
        cl = c.lower().replace(" ", "").replace(".", "")
        if cl == "rpu":
            rename[c] = "Rpu"
        elif cl == "orden":
            rename[c] = "Orden"
        elif "fechahora" in cl:
            rename[c] = "FechaHora"
        elif cl in ("latitud", "mapa", "lat"):
            # Kavi usa a veces "Mapa" para la latitud
            rename[c] = "Latitud"
        elif cl in ("longitud", "lon", "lng"):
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
        elif cl == "cuenta":
            rename[c] = "Cuenta"
    df = df.rename(columns=rename)

    # Algunos Detallados traen el encabezado de la latitud VACÍO (columna sin nombre justo antes
    # de Longitud). Si esa columna tiene valores de latitud (14–33 en México), se usa como Latitud.
    if "Latitud" not in df.columns and "Longitud" in df.columns:
        cols = list(df.columns)
        i = cols.index("Longitud")
        cand = [c for c in cols[max(0, i - 2):i] if str(c).strip() == "" or str(c).lower().startswith("unnamed")]
        for c in reversed(cand):
            v = pd.to_numeric(df[c], errors="coerce")
            if v.notna().mean() > 0.5 and v.dropna().between(14, 33).mean() > 0.9:
                df = df.rename(columns={c: "Latitud"})
                print(f"   ℹ️ {path.name}: columna de latitud sin encabezado → se usa como Latitud")
                break

    if "Rpu" not in df.columns:
        raise ValueError(f"{path.name}: falta columna Rpu. Columnas: {list(df.columns)[:20]}")

    df["Rpu"] = df["Rpu"].map(normalize_rpu)
    df = df.dropna(subset=["Rpu"])
    lossy = int(df["Rpu"].str.startswith("~").sum())
    if lossy:
        print(
            f"   ⚠️ {path.name}: {lossy} RPU vienen en notación científica (p.ej. 9.43011E+11); "
            "ya perdieron dígitos. Descarga el Detallado de nuevo sin abrirlo/guardarlo en Excel."
        )
    if "Cuenta" in df.columns:
        df["Cuenta"] = df["Cuenta"].astype(str).str.strip().str.upper().str.replace(r"\.0$", "", regex=True)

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
        # a veces viene 0226 → normalizar sin ceros a la izquierda opcionales
        df["Tarea"] = df["Tarea"].str.replace(r"\.0$", "", regex=True)
    else:
        m = re.search(r"(\d{3,5})", path.stem)
        df["Tarea"] = m.group(1) if m else path.stem

    df["_source"] = path.name
    return df


def load_detallado(path: Path) -> pd.DataFrame:
    """
    Soporta:
      - .xlsx real (openpyxl)
      - .xls binario (xlrd si está instalado)
      - .xls/.html de Kavi que en realidad son HTML
    """
    path = Path(path)

    if _file_looks_like_html(path):
        df = _read_html_detallado(path)
        return _normalize_detallado_df(df, path)

    # Excel real
    last_err: Optional[Exception] = None
    for engine in ("openpyxl", "xlrd"):
        try:
            header = 0
            try:
                raw = pd.read_excel(path, header=None, nrows=15, engine=engine)
                for i in range(len(raw)):
                    vals = [
                        str(x).strip().lower() if pd.notna(x) else ""
                        for x in raw.iloc[i].tolist()
                    ]
                    if "rpu" in vals:
                        header = i
                        break
            except Exception:
                header = 0
            df = pd.read_excel(path, header=header, engine=engine)
            return _normalize_detallado_df(df, path)
        except Exception as e:
            last_err = e
            continue

    # Último intento: tal vez es HTML mal detectado
    try:
        df = _read_html_detallado(path)
        return _normalize_detallado_df(df, path)
    except Exception:
        pass

    raise ValueError(
        f"{path.name}: no se pudo leer como Excel ni como HTML. "
        f"Último error: {last_err}"
    )


# Cuenta CFE: 22 DU0 7 A 01 226 1440
#   ciclo(2) división(3) zona(1) agencia(1) tipo de población(2) ruta(3) usuario(4)
# La TAREA puede cambiar de un mes a otro; la RUTA no. Por eso el historial se agrupa por ruta.
# Tipo de población: '01' = cabecera urbana; otro número = localidad (media urbana);
# con letra (C4, A1…) = rural.   Ej. Santos: 40 DU0 7 B 20 320 1520
_CUENTA_RE = re.compile(r"^(\d{2})([A-Z]{2}\d)(\d)([A-Z])([A-Z0-9]{2})(\d{3})(\d{4})$")

from poblacion import AGENCIAS, DENS_URBANA, DENS_RURAL, poblacion_por_tipo, clasificar as _clasificar


def clasificar_poblacion(df: pd.DataFrame) -> Dict[str, Any]:
    """Urbana / media urbana / rural con la Cuenta + medidores por km² (ver poblacion.py)."""
    u = df.drop_duplicates("Rpu") if "Rpu" in df.columns else df
    cuentas = u["Cuenta"].tolist() if "Cuenta" in u.columns else []
    if "Latitud" in u.columns and "Longitud" in u.columns:
        lats = pd.to_numeric(u["Latitud"], errors="coerce").to_numpy(float)
        lons = pd.to_numeric(u["Longitud"], errors="coerce").to_numpy(float)
    else:
        lats, lons = [], []   # sin coordenadas: se clasifica solo con la Cuenta
    try:
        return _clasificar(cuentas, lats, lons)
    except Exception as e:
        print(f"   ⚠️ No se pudo clasificar la población: {e}")
        return {"poblacion": None, "perfil_sugerido": None}


def route_id_from_df(df: pd.DataFrame) -> Optional[Dict[str, str]]:
    """Ruta de un Detallado según la columna Cuenta (la que más se repite). None si no hay Cuenta válida."""
    if "Cuenta" not in df.columns:
        return None
    vals = df["Cuenta"].dropna().astype(str).str.strip().str.upper()
    vals = vals.str.replace(r"\.0$", "", regex=True)
    parsed = [m for m in (_CUENTA_RE.match(v) for v in vals) if m]
    if not parsed:
        return None
    from collections import Counter
    rid, _ = Counter(m.group(0)[:12] for m in parsed).most_common(1)[0]
    m = next(m for m in parsed if m.group(0)[:12] == rid)
    return {
        "ruta_id": rid,
        "zona_agencia": m.group(2) + m.group(3) + m.group(4),
        "agencia_nombre": AGENCIAS.get(m.group(2) + m.group(3) + m.group(4)),
        "ciclo": m.group(1),
        "division": m.group(2),
        "zona": m.group(3),
        "agencia": m.group(4),
        "tipo_poblacion": m.group(5),
        "ruta": m.group(6),
    }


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


def summarize_route(df: pd.DataFrame, source: str, tipo_ruta: str = "urbana") -> Dict[str, Any]:
    tarea = str(df["Tarea"].iloc[0]) if "Tarea" in df.columns else "unknown"
    first = first_visits_by_time(df)
    n = len(first)

    t0 = t1 = None
    span_min = None
    seg_median = seg_mean = None
    deltas = []
    pausas_n, pausas_seg = 0, 0.0

    if "FechaHora" in first.columns and first["FechaHora"].notna().any():
        t0 = first["FechaHora"].iloc[0]
        t1 = first["FechaHora"].iloc[-1]
        span_min = (t1 - t0).total_seconds() / 60.0
        times = first["FechaHora"].tolist()
        pause_thr = 300.0 if tipo_ruta in ("mensual", "rural") else 120.0
        for a, b in zip(times, times[1:]):
            dt = (b - a).total_seconds()
            # solo tramos de trabajo reales (descartar descansos > 8 min)
            if 0 < dt < 480:
                deltas.append(dt)
            if dt >= pause_thr:
                pausas_n += 1
                pausas_seg += dt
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

    rinfo = route_id_from_df(df) or {}
    pob = clasificar_poblacion(df)
    # periodo del Detallado (…-0301-202603.xlsx → 2026-03); si no viene en el nombre, el mes de la lectura
    mper = re.search(r"-(20\d{2})(\d{2})(?:\D|$)", str(source))
    if mper:
        mes = f"{mper.group(1)}-{mper.group(2)}"
    else:
        mes = t0.strftime("%Y-%m") if t0 is not None and hasattr(t0, "strftime") else None
    return {
        "tarea": tarea,
        "ruta_id": rinfo.get("ruta_id"),
        "ruta_info": rinfo or None,
        "mes": mes,
        "pausas_n": int(pausas_n),
        "pausas_min": round(pausas_seg / 60.0, 1),
        "tiempo_sin_pausas_min": round(span_min - pausas_seg / 60.0, 1) if span_min is not None else None,
        "source": source,
        "tipo_ruta": tipo_ruta,
        "perfil": "disperso" if tipo_ruta in ("mensual", "rural") else "urbana",
        "zona_agencia": rinfo.get("zona_agencia"),
        "poblacion": pob.get("poblacion"),
        "poblacion_info": pob,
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


def build_tramos(df: pd.DataFrame, tipo_ruta: str = "urbana") -> pd.DataFrame:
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
            "tipo_ruta": tipo_ruta,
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


def _cycle_extra(s: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "tarea": s.get("tarea"),
        "ruta_id": s.get("ruta_id"),
        "mes": s.get("mes"),
        "pausas_n": s.get("pausas_n"),
        "pausas_min": s.get("pausas_min"),
        "tiempo_sin_pausas_min": s.get("tiempo_sin_pausas_min"),
        "n_anomalias_unicas": s.get("n_anomalias_unicas"),
        "gps_dudoso": bool(s.get("gps_dudoso", False)),
        "gps_desvio_m": s.get("gps_desvio_m"),
    }


def merge_resumen(existing: Dict[str, Any], nuevo: Dict[str, Any]) -> Dict[str, Any]:
    """Acumula ciclos por tarea sin perder historial (útil cuando mueven servicios)."""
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
            **_cycle_extra(nuevo),
        }]
        nuevo["span_min_mejor_dia"] = nuevo.get("span_min")
        nuevo["n_archivos"] = 1
        nuevo["tareas"] = [str(nuevo.get("tarea"))] if nuevo.get("tarea") else []
        return nuevo

    ciclos = list(existing.get("ciclos") or [])
    # si el formato viejo no tenía ciclos, reconstruir uno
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

    # evitar duplicar el mismo archivo fuente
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
            **_cycle_extra(nuevo),
        })

    spans = [c["span_min"] for c in ciclos if c.get("span_min") is not None]
    segs = [c["seg_mediano_entre_rpu"] for c in ciclos if c.get("seg_mediano_entre_rpu") is not None]

    # mejor día = menor span
    best = min(
        (c for c in ciclos if c.get("span_min") is not None),
        key=lambda c: c["span_min"],
        default=ciclos[-1],
    )

    tareas = sorted({str(c.get("tarea")) for c in ciclos if c.get("tarea")} | {str(nuevo.get("tarea"))})
    return {
        **nuevo,
        "tareas": tareas,
        "source": best.get("source"),
        "span_min": round(float(np.mean(spans)), 1) if spans else nuevo.get("span_min"),
        "span_min_mejor_dia": best.get("span_min"),
        "seg_mediano_entre_rpu": round(float(np.mean(segs)), 1) if segs else nuevo.get("seg_mediano_entre_rpu"),
        "orden_rpu": best.get("orden_rpu") or [],
        "ciclos": ciclos,
        "n_archivos": len(ciclos),
        "updated_at": datetime.now().isoformat(sep=" ", timespec="seconds"),
    }


GPS_DUDOSO_M = 40.0   # desvío mediano (m) contra los otros meses de la ruta para marcar un archivo


def _gps_check(loaded) -> None:
    """Marca s['gps_dudoso'] / s['gps_desvio_m'] comparando coordenadas por RPU entre meses de la misma ruta."""
    from collections import defaultdict
    by_route = defaultdict(list)
    for item in loaded:
        rid = item[3].get("ruta_id")
        if rid:
            by_route[rid].append(item)
    for rid, items in by_route.items():
        coords = []
        for _, _, df, s, _ in items:
            if "Latitud" not in df.columns or "Longitud" not in df.columns:
                coords.append(None)
                continue
            d = df.dropna(subset=["Latitud", "Longitud"]).drop_duplicates("Rpu")
            coords.append(d.set_index(d["Rpu"].astype(str))[["Latitud", "Longitud"]])
        if sum(c is not None for c in coords) < 3:
            continue   # con 2 meses no se sabe cuál de los dos está mal
        for k, (_, _, _, s, _) in enumerate(items):
            if coords[k] is None:
                continue
            others = [c for j, c in enumerate(coords) if j != k and c is not None]
            ref = pd.concat(others).groupby(level=0).median()
            common = coords[k].index.intersection(ref.index)
            if len(common) < 30:
                continue
            a = coords[k].loc[common]
            b = ref.loc[common]
            dy = (a["Latitud"] - b["Latitud"]) * 110540.0
            dx = (a["Longitud"] - b["Longitud"]) * 111320.0 * np.cos(np.radians(b["Latitud"]))
            dev = float(np.median(np.hypot(dx, dy)))
            s["gps_desvio_m"] = round(dev, 1)
            s["gps_dudoso"] = bool(dev > GPS_DUDOSO_M)


def ingest_files(files: List[Path], rebuild: bool = False) -> Tuple[Dict[str, Any], pd.DataFrame, Dict[str, Any]]:
    resumen_path = STORE_DIR / "rutas_resumen.json"
    if resumen_path.exists() and not rebuild:
        with open(resumen_path, "r", encoding="utf-8") as f:
            resumen: Dict[str, Any] = json.load(f)
    else:
        resumen = {}

    all_tramos = []
    all_dfs = []
    loaded = []   # (path, tipo, df, resumen, tramos)

    n_ok = 0
    n_fail = 0
    for path in files:
        tipo = detect_tipo_ruta(path)
        print(f"📥 Ingestando: {path.name}  [{tipo or 'tipo por tarea o Cuenta'}]")
        try:
            df = load_detallado(path)
        except Exception as e:
            n_fail += 1
            print(f"   ⚠️ Omitido (no legible): {e}")
            continue
        if not tipo:
            tipo = tipo_por_tarea_valles(path, df)
            if tipo:
                print(f"   Cd. Valles: tipo por número de tarea → {tipo}")
        if not tipo:
            ci = clasificar_poblacion(df)
            pob = ci.get("poblacion")
            # media urbana poco densa camina/maneja como rural → modelo disperso
            disperso = ci.get("perfil_sugerido") == "disperso"
            tipo = "rural" if disperso else "urbana"
            print(f"   población por Cuenta/densidad: {pob} → modelo {'disperso' if tipo == 'rural' else 'urbana'}")
        s = summarize_route(df, path.name, tipo_ruta=tipo)
        tr = build_tramos(df, tipo_ruta=tipo)
        if len(tr):
            tr["ruta_id"] = s.get("ruta_id") or ""
            tr["zona_agencia"] = s.get("zona_agencia") or ""
            tr["poblacion"] = s.get("poblacion") or ""
            # población del tramo según la Cuenta del medidor de llegada (rutas mixtas, p. ej. 4026)
            if "Cuenta" in df.columns:
                cmap = df.drop_duplicates("Rpu").set_index("Rpu")["Cuenta"].astype(str)
                tp = tr["rpu_to"].map(cmap).str.upper().str.extract(_CUENTA_RE)[4]
                tr["poblacion_tramo"] = tp.map(lambda t: poblacion_por_tipo(t) if isinstance(t, str) else "")
        loaded.append((path, tipo, df, s, tr))
        n_ok += 1

    # Revisión de GPS: el mismo medidor no se mueve entre meses. Si en un archivo la mayoría de los
    # medidores cae lejos de donde estuvo en los otros meses de la MISMA ruta, sus coordenadas son
    # dudosas: el orden (por hora) sí sirve, pero sus distancias no se usan para entrenar.
    _gps_check(loaded)

    for path, tipo, df, s, tr in loaded:
        all_dfs.append(df)
        key = str(s.get("ruta_id") or s["tarea"])
        resumen[key] = merge_resumen(resumen.get(key, {}), s)
        resumen[key]["tipo_ruta"] = tipo
        resumen[key]["perfil"] = s.get("perfil")
        flag = " | ⚠️ GPS dudoso (desvío mediano %.0f m): sus tramos NO se usan para entrenar" % s["gps_desvio_m"] if s.get("gps_dudoso") else ""
        print(
            f"   {path.name}: ruta {key} (tarea {s['tarea']}) | {s['n_rpu']} RPU | "
            f"{s.get('span_min')} min | mediana {s.get('seg_mediano_entre_rpu')} s | "
            f"{s.get('zona_agencia') or '?'} · población {s.get('poblacion') or '?'} "
            f"({(s.get('poblacion_info') or {}).get('medidores_km2')} med/km²){flag}"
        )
        if len(tr) and not s.get("gps_dudoso"):
            all_tramos.append(tr)
    print(f"\n📊 Ingesta: {n_ok} ok | {n_fail} omitidos de {len(files)} archivos")

    tramos_df = pd.concat(all_tramos, ignore_index=True) if all_tramos else pd.DataFrame()
    anom = build_anom_index(all_dfs)
    return resumen, tramos_df, anom


def save_all(resumen: Dict[str, Any], tramos: pd.DataFrame, anom: Dict[str, Any], rebuild: bool = False) -> None:
    with open(STORE_DIR / "rutas_resumen.json", "w", encoding="utf-8") as f:
        json.dump(resumen, f, ensure_ascii=False, indent=2)

    if len(tramos):
        out = STORE_DIR / "tramos_features.csv"
        if out.exists() and not rebuild:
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

    print(f"💾 Resumen rutas: {len(resumen)} rutas → {STORE_DIR / 'rutas_resumen.json'}")
    print(f"💾 Anomalías repetidas: {len(anom.get('repetidas', []))}")




def main():
    parser = argparse.ArgumentParser(
        description="Ingesta Detallado CFE → store ML (lee directo de Drive, sin copiar)"
    )
    parser.add_argument(
        "--input",
        type=str,
        default=None,
        help="Carpeta de Detallados. Default: Drive CFE_Valles_Detallados",
    )
    parser.add_argument("--file", type=str, default=None, help="Un solo archivo")
    parser.add_argument(
        "--rebuild",
        action="store_true",
        help="Rehacer el historial desde cero (recomendado una vez, para agrupar todo por ruta)",
    )
    parser.add_argument(
        "--local",
        action="store_true",
        help="Usar ml_rutas/historial en lugar de Drive",
    )
    args = parser.parse_args()

    files: List[Path] = []
    if args.file:
        files = [Path(args.file)]
    else:
        root = resolve_detallados_root(
            explicit=args.input,
            force_local=bool(args.local),
        )
        print(f"📂 Leyendo Detallados desde: {root}")
        files = collect_detallado_files(root)

    if not files:
        print("No hay archivos Detallado para ingerir.")
        print(f"  Drive esperado: {DRIVE_DETALLADOS}")
        print("  Subcarpetas: valles/ (urbanas y rurales)  mensuales/  santos/  Tamazunchale/")
        print("  O bien: python ingest_detallado.py --local")
        print("  O bien: python ingest_detallado.py --input \"Ruta\\a\\carpeta\"")
        return

    print(f"📄 {len(files)} archivo(s) a ingerir (sin copiar al proyecto)")
    resumen, tramos, anom = ingest_files(files, rebuild=bool(args.rebuild))
    save_all(resumen, tramos, anom, rebuild=bool(args.rebuild))
    print("✅ Ingesta terminada")


if __name__ == "__main__":
    main()
