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
      → lee directo de G:\Mi unidad\CFE_Valles_Detallados\Comercial (valles/mensuales/santos/Tamazunchale/…)
        Solo abre los Detallados nuevos o cambiados; los demás salen del registro (cache_archivos.py).
        CFE_SIN_CACHE=1 obliga a releer todo.
  python ingest_detallado.py --local
      → usa ml_rutas/historial (legado)
  python ingest_detallado.py --input "D:\otra\carpeta"
  python ingest_detallado.py --file "G:\...\Detallado_xxx.xlsx"
"""

from __future__ import annotations

import argparse
import json
import math
import os
import pickle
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
        elif cl == "cve":
            rename[c] = "Cve"      # fotovoltaicos: 1 = consumo de la red, 2 = producción del cliente
        elif cl == "ftv":
            rename[c] = "FTV"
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
    if "Cve" in df.columns:
        # 1 = consumo, 2 = producción (fotovoltaico), '4 | Directa' = demanda, 5 = otro registro
        df["Cve"] = pd.to_numeric(df["Cve"].astype(str).str.extract(r"^\s*(\d+)")[0], errors="coerce")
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


def _engines_disponibles() -> tuple:
    try:
        import python_calamine  # noqa: F401
        return ("calamine", "openpyxl", "xlrd")
    except Exception:
        return ("openpyxl", "xlrd")


_ENGINES = _engines_disponibles()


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
    # calamine (python-calamine) lee .xlsx ~10 veces más rápido que openpyxl; si no está instalado se usa openpyxl.
    for engine in _ENGINES:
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


def solo_cve1(df: pd.DataFrame) -> pd.DataFrame:
    """
    Fotovoltaicos: el Detallado trae DOS renglones con el mismo Rpu, distinguidos por la columna Cve
    (1 = consumo que entrega CFE, 2 = producción del cliente; las tarifas con varios registros traen
    también 4 = demanda y 5). Comercial trabaja solo con el Cve 1:
    se quitan los renglones Cve ≠ 1 de los Rpu que sí traen su Cve 1, sin importar el orden en que
    vengan. Sin columna Cve (o sin Cve 2) regresa el mismo DataFrame.
    """
    if "Cve" not in df.columns or "Rpu" not in df.columns:
        return df
    cve = pd.to_numeric(df["Cve"], errors="coerce")
    otro = cve.notna() & (cve != 1)
    if not otro.any():
        return df
    con_cve1 = set(df.loc[cve == 1, "Rpu"])
    return df[~(otro & df["Rpu"].isin(con_cve1))]


def clasificar_poblacion(df: pd.DataFrame) -> Dict[str, Any]:
    """Urbana / media urbana / rural con la Cuenta + medidores por km² (ver poblacion.py)."""
    u = solo_cve1(df).drop_duplicates("Rpu") if "Rpu" in df.columns else df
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
    df = solo_cve1(df)   # fotovoltaicos: siempre el renglón Cve 1 (consumo de la red)
    if "FechaHora" not in df.columns:
        if "Orden" in df.columns:
            return df.sort_values("Orden").drop_duplicates("Rpu", keep="first")
        return df.drop_duplicates("Rpu", keep="first")
    v = df.dropna(subset=["FechaHora"]).sort_values("FechaHora")
    return v.drop_duplicates("Rpu", keep="first").sort_values("FechaHora")


def compute_densities(lats: np.ndarray, lons: np.ndarray, radii=(50.0, 100.0)) -> Dict[str, np.ndarray]:
    """Cuenta vecinos dentro de cada radio (excluyendo el propio punto).
    Vectorizado con numpy (misma fórmula haversine que haversine_m): antes era un doble ciclo
    en Python que tardaba ~3 s por archivo; ahora son centésimas."""
    lats = np.asarray(lats, dtype=float)
    lons = np.asarray(lons, dtype=float)
    n = len(lats)
    out = {f"density_{int(r)}m": np.zeros(n, dtype=np.int32) for r in radii}
    if n == 0:
        return out
    R = 6371008.8
    ok = ~(np.isnan(lats) | np.isnan(lons))
    idx = np.nonzero(ok)[0]
    if len(idx) < 2:
        return out
    la = np.radians(lats[idx])
    lo = np.radians(lons[idx])
    cla = np.cos(la)
    bloque = 512
    for a in range(0, len(idx), bloque):
        b = min(a + bloque, len(idx))
        dphi = la[None, :] - la[a:b, None]
        dl = lo[None, :] - lo[a:b, None]
        h = np.sin(dphi / 2) ** 2 + cla[a:b, None] * cla[None, :] * np.sin(dl / 2) ** 2
        d = R * 2 * np.arctan2(np.sqrt(h), np.sqrt(np.clip(1 - h, 0, None)))
        rows = np.arange(a, b)
        d[rows - a, rows] = np.inf          # sin contar el propio punto
        for r in radii:
            out[f"density_{int(r)}m"][idx[a:b]] = (d <= r).sum(axis=1).astype(np.int32)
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
            "mes": row["FechaHora"].strftime("%Y-%m") if hasattr(row["FechaHora"], "strftime") else None,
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


def _firma_ciclo(c: Dict[str, Any]) -> tuple:
    """Identidad de un recorrido: mismo inicio, fin y número de servicios = mismo recorrido aunque el archivo
    se llame distinto (p. ej. «Detallado2_…» y «Detallado_…», o 2001 y 2002 con el mismo contenido)."""
    if not c.get("inicio") or not c.get("fin"):
        return ("_src", c.get("source"))
    return (str(c.get("inicio")), str(c.get("fin")), int(c.get("n_rpu") or 0))


def quitar_ciclos_repetidos(resumen: Dict[str, Any]) -> int:
    """Quita de rutas_resumen.json los ciclos que son el mismo recorrido repetido (archivo duplicado)."""
    n = 0
    for e in resumen.values():
        cs = e.get("ciclos")
        if not isinstance(cs, list):
            continue
        vistos, limpios = set(), []
        for c in cs:
            f = _firma_ciclo(c)
            if f in vistos:
                n += 1
                continue
            vistos.add(f)
            limpios.append(c)
        if len(limpios) != len(cs):
            e["ciclos"] = limpios
            e["n_archivos"] = len(limpios)
    return n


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

    # evitar duplicar el mismo archivo fuente, o el mismo recorrido subido con otro nombre
    src = nuevo.get("source")
    if not any(c.get("source") == src or _firma_ciclo(c) == _firma_ciclo(nuevo) for c in ciclos):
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
            d = solo_cve1(df).dropna(subset=["Latitud", "Longitud"]).drop_duplicates("Rpu")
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


# ── Registro por archivo (procesamiento incremental) ─────────────────────────────────────────
# Cada Detallado se procesa UNA vez: su resumen, sus tramos y las columnas que se usan después
# (RPU, coordenadas, anomalía) se guardan comprimidos en el registro compartido (cache_archivos.py).
# En las siguientes corridas solo se leen los archivos nuevos o modificados (nombre + tamaño + fecha);
# los demás salen del registro en milisegundos y no se vuelven a bajar de Drive.
import cache_archivos as _reg  # noqa: E402

PASO_CACHE = "ingesta"
CACHE_VER = 2
_COLS_CACHE = ("Rpu", "Latitud", "Longitud", "Anomalia")


def _cache_leer(path: Path):
    ok, d = _reg.leer(PASO_CACHE, path, CACHE_VER)
    return d if ok else None


def _cache_guardar(path: Path, tipo: str, df: pd.DataFrame, s: Dict[str, Any], tr: pd.DataFrame) -> None:
    dmin = df[[c for c in _COLS_CACHE if c in df.columns]].copy()
    _reg.guardar(PASO_CACHE, path, {"tipo": tipo, "df": dmin, "s": s, "tr": tr}, CACHE_VER)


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
    n_cache = 0
    import time as _time
    t_ini = _time.time()
    for i_arch, path in enumerate(files, 1):
        c = _cache_leer(path)
        if c is not None:
            loaded.append((path, c["tipo"], c["df"], c["s"], c["tr"]))
            n_ok += 1
            n_cache += 1
            continue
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
                cmap = solo_cve1(df).drop_duplicates("Rpu").set_index("Rpu")["Cuenta"].astype(str)
                tp = tr["rpu_to"].map(cmap).str.upper().str.extract(_CUENTA_RE)[4]
                tr["poblacion_tramo"] = tp.map(lambda t: poblacion_por_tipo(t) if isinstance(t, str) else "")
        _cache_guardar(path, tipo, df, s, tr)
        loaded.append((path, tipo, df[[c for c in _COLS_CACHE if c in df.columns]], s, tr))
        n_ok += 1

    # Revisión de GPS: el mismo medidor no se mueve entre meses. Si en un archivo la mayoría de los
    # medidores cae lejos de donde estuvo en los otros meses de la MISMA ruta, sus coordenadas son
    # dudosas: el orden (por hora) sí sirve, pero sus distancias no se usan para entrenar.
    _gps_check(loaded)

    # Archivos repetidos: el mismo recorrido subido dos veces con distinto nombre. Se usa solo el primero;
    # si no, sus tramos entran dos veces al modelo (lo «aprende» doble y su examen sale mejor de lo real).
    firmas: Dict[tuple, str] = {}
    repetidos = []
    for path, tipo, df, s, tr in loaded:
        f = (str(s.get("ruta_id") or s.get("tarea")),) + _firma_ciclo(s)
        if f[1] != "_src" and f in firmas:
            repetidos.append((path.name, firmas[f]))
            continue
        firmas[f] = path.name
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
    print(f"\n📊 Ingesta: {n_ok} ok ({n_ok - n_cache} leídos de Drive, {n_cache} ya procesados antes) | {n_fail} omitidos "
          f"de {len(files)} archivos · {(_time.time() - t_ini) / 60:.1f} min")

    if repetidos:
        print(f"♻️ {len(repetidos)} archivo(s) repetidos (mismo recorrido con otro nombre); no se usan dos veces:")
        for a, b in repetidos[:20]:
            print(f"    {a}  =  {b}")
    n_rep = quitar_ciclos_repetidos(resumen)
    if n_rep:
        print(f"♻️ Resumen de rutas: se quitaron {n_rep} ciclo(s) repetidos")

    tramos_df = pd.concat(all_tramos, ignore_index=True) if all_tramos else pd.DataFrame()
    anom = build_anom_index(all_dfs)
    return resumen, tramos_df, anom


# El modelo aprende solo de los últimos VENTANA_MESES meses de Detallados: así el archivo de tramos no crece sin
# fin y el modelo refleja cómo se trabaja hoy. Se cuenta desde el mes MÁS NUEVO que haya (no desde hoy), para que
# si un tiempo no llegan Detallados el modelo no se quede vacío. 0 = sin límite.
VENTANA_MESES = int(os.environ.get("CFE_VENTANA_MESES", "12"))


def recortar_ventana(tramos: pd.DataFrame) -> Tuple[pd.DataFrame, int]:
    if VENTANA_MESES <= 0 or "mes" not in tramos.columns:
        return tramos, 0
    meses = pd.to_datetime(tramos["mes"], format="%Y-%m", errors="coerce")
    if meses.notna().sum() == 0:
        return tramos, 0
    corte = meses.max() - pd.DateOffset(months=VENTANA_MESES - 1)
    viejos = meses.notna() & (meses < corte)       # los tramos sin mes (ingestas viejas) se quedan
    return tramos[~viejos].reset_index(drop=True), int(viejos.sum())


def guardar_coords_rpu(tramos: pd.DataFrame) -> None:
    """Coordenada típica de cada RPU (mediana de sus lecturas). El optimizador solo necesita esto del archivo de
    tramos, así que se guarda aparte (unos MB) y el archivo grande ya no tiene que ir al servidor."""
    try:
        t = tramos[["rpu_to", "lat", "lon"]].dropna()
        g = t.groupby(t["rpu_to"].astype(str))[["lat", "lon"]].median().round(6)
        (STORE_DIR / "coords_rpu.json").write_text(
            json.dumps({k: [float(r.lat), float(r.lon)] for k, r in g.iterrows()}, separators=(",", ":")),
            encoding="utf-8")
        print(f"💾 Coordenadas de {len(g)} RPU → {STORE_DIR / 'coords_rpu.json'}")
        # fracción del tiempo que NO es pausa (la usa el optimizador; antes leía el archivo grande)
        frac = {}
        for perfil in ("urbana", "disperso"):
            sub = tramos[tramos["tipo_ruta"] == "urbana"] if perfil == "urbana" else tramos[tramos["tipo_ruta"] != "urbana"]
            d = pd.to_numeric(sub["delta_seg"], errors="coerce")
            d = d[(d > 0) & d.notna()]
            if len(d) > 500:
                cap = 120.0 if perfil == "urbana" else 300.0
                f = float(np.where(d <= cap, d, float(d.median())).sum() / d.sum())
                frac[perfil] = round(min(0.98, max(0.70, f)), 4)
        (STORE_DIR / "fraccion_sin_pausas.json").write_text(json.dumps(frac), encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ No se guardaron las coordenadas por RPU: {e}")


def quitar_tramos_repetidos(tramos: pd.DataFrame) -> pd.DataFrame:
    """Quita filas repetidas comparando como texto normalizado (1328 = «1328», 4.0 = «4»), para que el tipo
    con que se leyó cada parte no esconda los repetidos."""
    if not len(tramos):
        return tramos
    def norm(col):
        v = tramos[col].astype(str).str.strip()
        num = pd.to_numeric(v, errors="coerce")
        return v.where(num.isna(), num.round(4).astype(str)).replace({"nan": "", "None": ""})
    clave = pd.DataFrame({c: norm(c) for c in tramos.columns})
    return tramos[~clave.duplicated()].reset_index(drop=True)


def save_all(resumen: Dict[str, Any], tramos: pd.DataFrame, anom: Dict[str, Any], rebuild: bool = False,
             completo: bool = True) -> None:
    with open(STORE_DIR / "rutas_resumen.json", "w", encoding="utf-8") as f:
        json.dump(resumen, f, ensure_ascii=False, indent=2)

    if len(tramos):
        out = STORE_DIR / "tramos_features.csv"
        # Con el registro de procesados, «tramos» ya trae TODOS los Detallados de la carpeta, así que se escribe
        # completo y NO se pega al archivo anterior. Antes se pegaba y, como el archivo viejo se leía con números
        # y el nuevo con texto, el quitar repetidos no los reconocía: cada corrida con datos nuevos duplicaba
        # todo (el 2026-12-01 había 1.6 M de tramos y la mitad eran copia).
        if out.exists() and not rebuild and not completo:
            old = pd.read_csv(out, dtype=str)
            tramos = pd.concat([old, tramos.astype(str).replace({"nan": None, "None": None})], ignore_index=True)
        n_antes = len(tramos)
        tramos = quitar_tramos_repetidos(tramos)
        if n_antes - len(tramos):
            print(f"♻️ Tramos repetidos quitados: {n_antes - len(tramos)}")
        tramos, n_viejos = recortar_ventana(tramos)
        if n_viejos:
            print(f"🗓️ Ventana de {VENTANA_MESES} meses: se quitaron {n_viejos} tramos más viejos "
                  f"(los Detallados siguen en Drive; con --rebuild se rehace todo).")
        tramos.to_csv(out, index=False)
        print(f"💾 Tramos ML: {len(tramos)} filas → {out}")
        guardar_coords_rpu(tramos)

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

    print(f"📄 {len(files)} archivo(s) en Drive (solo se leen los nuevos; sin copiar al proyecto)")
    resumen, tramos, anom = ingest_files(files, rebuild=bool(args.rebuild))
    if not args.file:
        n = _reg.podar(PASO_CACHE, files)
        if n:
            print(f"🧹 Registro: {n} archivo(s) que ya no están en Drive se quitaron del registro")
    # --file = un solo archivo: ahí sí se agrega al archivo de tramos existente
    save_all(resumen, tramos, anom, rebuild=bool(args.rebuild), completo=not args.file)
    print("✅ Ingesta terminada")


if __name__ == "__main__":
    main()
