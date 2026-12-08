#!/usr/bin/env python3
"""
CFE Valles - Genera productividad.json agrupado por RUTA (no por tarea).

La tarea cambia de un mes a otro (0201 → 0202).
La ruta es estable y se obtiene del número de Cuenta:

    Cuenta: 16DU07A011620005
            │││────││││││││││
            ciclo  ││││││ usuario
                 zona││ ruta (3 dígitos) ← posiciones [9:12]
                    tipo población

    ruta = Cuenta[9:12]  →  "162"
    clave = zona-ruta    →  "DU07A-162"   (DU07A = Cd. Valles, DU07B = Santos, DU07D = Tamazunchale)

    tipo de población = Cuenta[7:9]:  01 urbana · otro número media urbana · letra (C4…) rural
    (se confirma con la densidad de medidores por km², ver poblacion.py)

Lee los Detallados igual que ingest_detallado.py: .xlsx, .xls y los .xls "formato web" (HTML)
que baja el sistema de CFE; RPU sin notación científica y "Mapa" = Latitud.

Fórmula CFE:
    Productividad = (L.Tomadas / Minutos) × 390

Dos versiones de "Minutos":
  · bruta (la de CFE): de la primera a la última lectura del archivo. Si el Detallado abarca
    varios días o trae la comida en medio, los minutos se inflan y la productividad se hunde.
  · efectiva: solo el tiempo trabajando = suma de los intervalos entre lecturas consecutivas
    que no pasan de PAUSA_MAX (20 min urbana / 30 min rural o media urbana). Las noches entre
    días y las comidas quedan fuera.

Además marca registros sospechosos (jornada < 60 min efectivos, < 30 lecturas, GPS dudoso…)
y, con --optimizar, corre el optimizador sobre el último ciclo de cada ruta para comparar
el tiempo real contra el estimado (se guarda en store/optimizado_cache.json, solo se recalcula
lo nuevo).

Uso (desde backend/ml_rutas):
    python generar_productividad.py
        → lee Detallados del Drive (igual que ingest_detallado.py)

    python generar_productividad.py --input "G:\\Mi unidad\\CFE_Valles_Detallados"
    python generar_productividad.py --local
    python generar_productividad.py --file "ruta\\a\\un\\Detallado.xlsx"
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd

try:  # mismo lector y clasificador que la ingesta del modelo
    from ingest_detallado import load_detallado as _load_detallado
except Exception:  # pragma: no cover
    _load_detallado = None
try:  # fotovoltaicos: quedarse con el renglón Cve 1 (consumo de la red), no con el Cve 2 (producción)
    from ingest_detallado import solo_cve1
except Exception:  # pragma: no cover
    def solo_cve1(df):
        if "Cve" not in df.columns or "Rpu" not in df.columns:
            return df
        cve = pd.to_numeric(df["Cve"], errors="coerce")
        otro = cve.notna() & (cve != 1)
        return df[~(otro & df["Rpu"].isin(set(df.loc[cve == 1, "Rpu"])))] if otro.any() else df
try:
    from colonias import colonias_de, resumen_colonias, colonia_de_direccion
except Exception:  # pragma: no cover
    def colonias_de(_d):
        return Counter(), Counter(), 0

    def colonia_de_direccion(_a):
        return ""

    def resumen_colonias(_c, _p, _n):
        return {"colonia": "", "colonias": [], "pct_con_colonia": 0.0, "cps": []}
try:
    import ubicacion as _ubicacion
except Exception:  # pragma: no cover
    _ubicacion = None
try:
    from poblacion import clasificar as _clasificar_poblacion, parse_cuenta as _parse_cuenta, AGENCIAS
except Exception:  # pragma: no cover
    _clasificar_poblacion = None
    _parse_cuenta = None
    AGENCIAS = {"DU07A": "Ciudad Valles", "DU07B": "Santos", "DU07D": "Tamazunchale"}

# ---------------------------------------------------------------------------
# Rutas del proyecto
# ---------------------------------------------------------------------------
HERE = Path(__file__).resolve().parent
STORE_DIR = HERE / "store"
DEFAULT_SALIDA = STORE_DIR / "productividad.json"

FRONTEND_CANDIDATES = [
    HERE.parent.parent / "frontend",  # backend/ml_rutas → ../../frontend
    HERE.parent / "frontend",
]

META_MINUTOS = 390
PAUSA_MAX_URBANA_MIN = 20.0
PAUSA_MAX_DISPERSO_MIN = 30.0
PARADA_URBANA_MIN = 2.0      # hueco de 2 min o más entre lecturas = parada (mismo criterio que el mejor recorrido)
PARADA_DISPERSO_MIN = 5.0    # en rural los traslados entre casas son largos: parada desde 5 min
MIN_EFECTIVOS_MIN = 60.0     # menos que esto: archivo incompleto o ruta partida
MIN_LECTURAS = 30
MAX_PUNTOS_RUTA = 250        # puntos GPS por ruta de Cuenta y mes para ubicar la ruta (colonia / localidad)
MAX_EFECTIVOS_MIN = 720.0    # más de 12 h efectivas: datos raros

_GPS_POR_ARCHIVO: Optional[Dict[str, bool]] = None


def gps_dudoso(source: str) -> bool:
    """Lo marca la ingesta (store/rutas_resumen.json) cuando el GPS del archivo no cuadra con otros meses."""
    global _GPS_POR_ARCHIVO
    if _GPS_POR_ARCHIVO is None:
        _GPS_POR_ARCHIVO = {}
        try:
            with open(STORE_DIR / "rutas_resumen.json", encoding="utf-8") as f:
                res = json.load(f)
            for r in res.values():
                for c in r.get("ciclos") or []:
                    if c.get("source"):
                        _GPS_POR_ARCHIVO[str(c["source"])] = bool(c.get("gps_dudoso"))
        except Exception:
            pass
    return _GPS_POR_ARCHIVO.get(source, False)


def tiempos_efectivos(df: pd.DataFrame, pausa_max_min: float, parada_min: float = 2.0) -> Dict[str, Any]:
    """
    Minutos trabajando (sin noches ni pausas largas), días y pausas, con las lecturas tomadas.
    Además separa las PARADAS: huecos entre lecturas de parada_min a pausa_max_min (platicar con el
    cliente, buscar el medidor, perro, cruzar avenida...). Siguen contando en min_efectivos.
    """
    out = {"min_efectivos": 0.0, "dias": 0, "pausas_n": 0, "pausas_min": 0.0, "paradas_n": 0, "paradas_min": 0.0}
    if "FechaHora" not in df.columns:
        return out
    d = df
    if "Procesado" in d.columns:
        p = d[d["Procesado"].astype(str).str.strip().str.upper() == "P"]
        if len(p) >= 2:
            d = p
    t = pd.to_datetime(d["FechaHora"], errors="coerce").dropna().sort_values()
    if len(t) < 2:
        return out
    tv = t.to_numpy()
    gaps = (tv[1:] - tv[:-1]).astype("timedelta64[s]").astype(float) / 60.0
    dias = t.dt.normalize().to_numpy()
    mismo_dia = dias[1:] == dias[:-1]
    largas = (gaps > pausa_max_min) & mismo_dia      # pausas dentro de la jornada (comida, etc.)
    out["min_efectivos"] = round(float(gaps[gaps <= pausa_max_min].sum()), 1)
    out["dias"] = int(len(set(dias.tolist())))
    out["pausas_n"] = int(largas.sum())
    out["pausas_min"] = round(float(gaps[largas].sum()), 1)
    paradas = (gaps >= parada_min) & (gaps <= pausa_max_min)
    out["paradas_n"] = int(paradas.sum())
    out["paradas_min"] = round(float(gaps[paradas].sum()), 1)
    return out

MESES = {
    1: "Ene", 2: "Feb", 3: "Mar", 4: "Abr",
    5: "May", 6: "Jun", 7: "Jul", 8: "Ago",
    9: "Sep", 10: "Oct", 11: "Nov", 12: "Dic",
}


# ---------------------------------------------------------------------------
# Parseo de Cuenta / nombre de archivo
# ---------------------------------------------------------------------------
def extraer_ruta_de_cuenta(cuenta: Any) -> Optional[str]:
    """
    Cuenta CFE típica (16 chars):
        16 DU07A 01 162 0005
        ciclo zona tipo RUTA usuario
    ruta = caracteres [9:12]
    """
    if cuenta is None or (isinstance(cuenta, float) and pd.isna(cuenta)):
        return None
    s = re.sub(r"\s+", "", str(cuenta).strip().upper())
    if len(s) < 12:
        return None
    # Formato esperado: 2 ciclo + 5 zona (DU07A) + 2 tipo + 3 ruta + ...
    ruta = s[9:12]
    if ruta.isdigit():
        return ruta
    # Fallback: buscar 3 dígitos después de la zona
    m = re.search(r"DU\d{2}[A-Z][A-Z0-9]{2}(\d{3})", s)
    if m:
        return m.group(1)
    return None


def extraer_zona_de_cuenta(cuenta: Any) -> Optional[str]:
    if cuenta is None or (isinstance(cuenta, float) and pd.isna(cuenta)):
        return None
    s = re.sub(r"\s+", "", str(cuenta).strip().upper())
    m = re.search(r"(DU\d{2}[A-Z])", s)
    return m.group(1) if m else None


def parse_filename(nombre: str) -> Dict[str, Optional[str]]:
    """Detallado_DU07A-1602-202608.xls → zona, tarea_archivo, periodo."""
    m = re.search(r"Detallado[_-]?([A-Z0-9]+)-(\d+)-(\d{6})", nombre, re.I)
    if not m:
        return {"zona": None, "tarea_archivo": None, "periodo": None}
    return {
        "zona": m.group(1).upper(),
        "tarea_archivo": m.group(2),
        "periodo": m.group(3),
    }


def periodo_a_mes(periodo: Optional[str], fecha=None) -> str:
    if fecha is not None and not pd.isna(fecha):
        try:
            return MESES.get(int(fecha.month), "???")
        except Exception:
            pass
    if periodo and len(str(periodo)) >= 6:
        return MESES.get(int(str(periodo)[4:6]), "???")
    return "???"


def ruta_dominante(series: pd.Series) -> Optional[str]:
    """Moda de rutas extraídas de la columna Cuenta."""
    rutas = []
    for v in series.dropna():
        r = extraer_ruta_de_cuenta(v)
        if r:
            rutas.append(r)
    if not rutas:
        return None
    return Counter(rutas).most_common(1)[0][0]


# ---------------------------------------------------------------------------
# Lectura de un Detallado
# ---------------------------------------------------------------------------
def leer_detallado(path: Path) -> Optional[pd.DataFrame]:
    if _load_detallado is not None:
        try:
            return _load_detallado(path)
        except Exception as e:
            print(f"  ⚠ Error leyendo {path.name}: {e}")
            return None
    try:
        df = pd.read_excel(path, header=2)
    except Exception:
        try:
            df = pd.read_excel(path, skiprows=2)
        except Exception as e:
            print(f"  ⚠ Error leyendo {path.name}: {e}")
            return None
    if df is None or df.empty:
        return None
    # Normalizar nombres de columnas
    df.columns = [str(c).strip() for c in df.columns]
    if "FechaHora" in df.columns:
        df["FechaHora"] = pd.to_datetime(df["FechaHora"], errors="coerce")
    return df


def servicios_aislados(df: pd.DataFrame, disperso: bool) -> List[Dict[str, Any]]:
    """
    Grupos de 1 a 3 medidores lejos del cuerpo principal de la ruta (urbana > 250 m, rural > 1 km).
    Misma regla que el aviso del optimizador.
    """
    try:
        import numpy as np
        from sklearn.cluster import DBSCAN
        if not {"Latitud", "Longitud"} <= set(df.columns):
            return []
        u = solo_cve1(df).drop_duplicates("Rpu") if "Rpu" in df.columns else df
        lat = pd.to_numeric(u["Latitud"], errors="coerce")
        lon = pd.to_numeric(u["Longitud"], errors="coerce")
        ok = lat.notna() & lon.notna() & (lat.abs() > 1) & (lon.abs() > 1)
        u, lat, lon = u[ok], lat[ok].to_numpy(float), lon[ok].to_numpy(float)
        n = len(u)
        if n < 15:
            return []
        kx = 111320.0 * np.cos(np.radians(np.median(lat)))
        xy = np.column_stack([(lon - np.median(lon)) * kx, (lat - np.median(lat)) * 110540.0])
        eps, thr = (400.0, 1000.0) if disperso else (120.0, 250.0)
        max_grp = 3 if n >= 60 else 1
        lab = DBSCAN(eps=eps, min_samples=1).fit_predict(xy)
        sizes = pd.Series(lab).value_counts()
        main_body = np.where(sizes.loc[lab].to_numpy() > max_grp)[0]
        if len(main_body) == 0:
            return []
        out = []
        for L in sizes.index[sizes <= max_grp]:
            grp = np.where(lab == L)[0]
            dist = float(np.sqrt(((xy[grp][:, None, :] - xy[main_body][None, :, :]) ** 2).sum(axis=2)).min())
            if dist < thr:
                continue
            dirs = [str(u["Direccion"].iloc[i]).strip() if "Direccion" in u.columns else "" for i in grp]
            out.append({"n": int(len(grp)), "dist_m": round(dist), "ida_vuelta_min": round(2 * dist / 1.1 / 60, 1),
                        "dirs": dirs, "lat": round(float(lat[grp].mean()), 6), "lon": round(float(lon[grp].mean()), 6)})
        out.sort(key=lambda a: -a["dist_m"])
        return out[:6]
    except Exception:
        return []


def procesar_archivo(path: Path) -> Optional[Dict[str, Any]]:
    """
    Un Detallado = una ejecución de una ruta en un mes.
    Devuelve un registro de productividad con clave por RUTA.
    """
    meta = parse_filename(path.name)
    df = leer_detallado(path)
    if df is None or df.empty:
        return None

    # --- Ruta estable desde Cuenta ---
    ruta = None
    zona_cuenta = None
    cuentas_grupo: Dict[str, int] = {}
    _colonias_cuenta: Dict[str, Any] = {}
    if "Cuenta" in df.columns:
        ruta = ruta_dominante(df["Cuenta"])
        # "Grupo completo": las rutas de Cuenta (ciclo+agencia+localidad+ruta = 12 caracteres) que trae
        # este Detallado, con al menos 2 servicios. Ej. 03DU07BB6031 + 03DU07BQ4031.
        cc = df["Cuenta"].dropna().astype(str).str.strip().str.upper().str.replace(r"\.0$", "", regex=True)
        cc = cc[cc.str.match(r"^\d{2}DU\d{2}[A-Z]")]
        vc = cc.str[:12].value_counts()
        cuentas_grupo = {k: int(v) for k, v in vc[vc >= 2].items()}
        # colonia / localidad de cada ruta de Cuenta, sacada de las direcciones (para el catálogo de rutas)
        if "Direccion" in df.columns:
            try:
                cu = df["Cuenta"].astype(str).str.strip().str.upper().str.replace(r"\.0$", "", regex=True).str[:12]
                lat_s = pd.to_numeric(df["Latitud"], errors="coerce") if "Latitud" in df.columns else None
                lon_s = pd.to_numeric(df["Longitud"], errors="coerce") if "Longitud" in df.columns else None
                for pref in cuentas_grupo:
                    m = cu == pref
                    cols, cps, n = colonias_de(df.loc[m, "Direccion"])
                    pts, lab = [], []
                    if lat_s is not None and lon_s is not None:
                        sub = pd.DataFrame({"la": lat_s[m], "lo": lon_s[m], "d": df.loc[m, "Direccion"]}).dropna(subset=["la", "lo"])
                        sub = sub[(sub.la.abs() > 1) & (sub.lo.abs() > 1)]
                        sub = sub.drop_duplicates(subset=["la", "lo"])
                        if len(sub) > MAX_PUNTOS_RUTA:
                            pts = sub.sample(MAX_PUNTOS_RUTA, random_state=0)[["la", "lo"]].round(6).values.tolist()
                        else:
                            pts = sub[["la", "lo"]].round(6).values.tolist()
                        for la, lo, d in sub.itertuples(index=False):
                            c = colonia_de_direccion(d)
                            if c:
                                lab.append((round(la, 6), round(lo, 6), c))
                    _colonias_cuenta[pref] = {"cols": dict(cols), "cps": dict(cps), "n": n, "pts": pts, "lab": lab}
            except Exception:
                pass
        # zona desde la cuenta más frecuente
        zonas_c = []
        for v in df["Cuenta"].dropna().head(50):
            z = extraer_zona_de_cuenta(v)
            if z:
                zonas_c.append(z)
        if zonas_c:
            zona_cuenta = Counter(zonas_c).most_common(1)[0][0]

    zona = zona_cuenta or meta.get("zona") or "DU07A"

    # --- Tipo de población (Cuenta + densidad) ---
    pob: Dict[str, Any] = {}
    if _clasificar_poblacion is not None:
        try:
            u = solo_cve1(df).drop_duplicates("Rpu") if "Rpu" in df.columns else df
            pob = _clasificar_poblacion(
                u["Cuenta"].tolist() if "Cuenta" in u.columns else [],
                u["Latitud"].to_numpy(float) if {"Latitud", "Longitud"} <= set(u.columns) else [],
                u["Longitud"].to_numpy(float) if {"Latitud", "Longitud"} <= set(u.columns) else [],
            )
        except Exception as e:
            print(f"  ⚠ {path.name}: no se pudo clasificar la población ({e})")

    if not ruta:
        # Sin cuenta válida no podemos identificar la ruta
        print(f"  ⚠ {path.name}: no se pudo extraer ruta de Cuenta")
        return None

    # --- Tarea del mes (puede cambiar) ---
    tarea_mes = meta.get("tarea_archivo")
    if "Tarea" in df.columns and pd.notna(df["Tarea"].iloc[0]):
        try:
            tarea_mes = str(int(float(df["Tarea"].iloc[0]))).zfill(4)
        except Exception:
            tarea_mes = str(df["Tarea"].iloc[0]).zfill(4)
    if tarea_mes:
        tarea_mes = str(tarea_mes).zfill(4)

    ciclo = (tarea_mes[:2] if tarea_mes else "") or ""
    es_mensual = ciclo.isdigit() and 65 <= int(ciclo) <= 80

    # --- Lecturista ---
    lecturista = ""
    if "Lecturista" in df.columns and pd.notna(df["Lecturista"].iloc[0]):
        lecturista = str(df["Lecturista"].iloc[0]).strip()

    # --- L.Tomadas / minutos ---
    if "Procesado" in df.columns:
        l_tomadas = int((df["Procesado"].astype(str).str.strip().str.upper() == "P").sum())
    else:
        l_tomadas = len(df)

    inicio = df["FechaHora"].min() if "FechaHora" in df.columns else None
    fin = df["FechaHora"].max() if "FechaHora" in df.columns else None

    if inicio is None or fin is None or pd.isna(inicio) or pd.isna(fin):
        minutos = 0.0
    else:
        minutos = round((fin - inicio).total_seconds() / 60.0, 1)

    prod = round((l_tomadas / minutos) * META_MINUTOS, 2) if minutos > 0 and l_tomadas > 0 else 0.0

    ruta_id = ""
    if _parse_cuenta is not None and "Cuenta" in df.columns:
        rids = [p["ruta_id"] for p in (_parse_cuenta(v) for v in df["Cuenta"].dropna()) if p]
        if rids:
            ruta_id = Counter(rids).most_common(1)[0][0]

    # --- Minutos efectivos (sin noches ni pausas largas) ---
    disperso = pob.get("perfil_sugerido") == "disperso"
    te = tiempos_efectivos(df, PAUSA_MAX_DISPERSO_MIN if disperso else PAUSA_MAX_URBANA_MIN,
                           PARADA_DISPERSO_MIN if disperso else PARADA_URBANA_MIN)
    min_ef = te["min_efectivos"]
    prod_ef = round((l_tomadas / min_ef) * META_MINUTOS, 2) if min_ef > 0 and l_tomadas > 0 else 0.0

    # --- Alertas ---
    alertas: List[str] = []
    if te["dias"] > 1:
        alertas.append(f"abarca {te['dias']} días")
    if min_ef < MIN_EFECTIVOS_MIN:
        alertas.append("jornada muy corta")
    if min_ef > MAX_EFECTIVOS_MIN:
        alertas.append("jornada muy larga")
    if l_tomadas < MIN_LECTURAS:
        alertas.append("pocas lecturas")
    gps_mal = gps_dudoso(path.name)
    if gps_mal:
        alertas.append("GPS dudoso")
    # sospechoso = no sirve para comparar productividad (los "varios días" sí sirven en la efectiva)
    sospechoso = bool(min_ef < MIN_EFECTIVOS_MIN or l_tomadas < MIN_LECTURAS or min_ef > MAX_EFECTIVOS_MIN)
    n_lect = 0
    if "Lecturista" in df.columns:
        n_lect = int(df["Lecturista"].dropna().astype(str).str.strip().replace("", pd.NA).dropna().nunique())

    periodo = meta.get("periodo") or ""
    if not periodo and inicio is not None and not pd.isna(inicio):
        periodo = f"{inicio.year}{inicio.month:02d}"
    mes = periodo_a_mes(periodo, inicio)

    clave = f"{zona}-{ruta}"

    return {
        # Clave principal para el dashboard: RUTA (estable)
        # Se pone en "tarea" para que el dashboard agrupe por ruta sin cambiar el HTML.
        "tarea": ruta,              # ← ruta (ej. "162") — lo que ves en tablas/gráficas
        "ruta": ruta,               # explícito
        "tarea_mes": tarea_mes or "",  # tarea CFE de ese mes (ej. "1602")
        "cuentas_grupo": cuentas_grupo,
        "_colonias_cuenta": _colonias_cuenta,   # se junta en "catalogo_rutas" y se quita del registro
        "ciclo": ciclo,
        "zona": zona,
        "agencia": AGENCIAS.get(zona, ""),
        "poblacion": pob.get("poblacion") or "",
        "tipos_cuenta": pob.get("tipos_cuenta") or {},
        "medidores_km2": pob.get("medidores_km2"),
        "grupo": clave,             # DU07A-162
        "clave": clave,
        "mes": mes,
        "periodo": periodo or "",
        "lecturista": lecturista,
        "l_tomadas": l_tomadas,
        "total_registros": int(len(df)),
        "fecha_inicio": inicio.isoformat(sep=" ") if inicio is not None and not pd.isna(inicio) else None,
        "fecha_fin": fin.isoformat(sep=" ") if fin is not None and not pd.isna(fin) else None,
        "minutos": minutos,
        "productividad": prod,
        "min_efectivos": min_ef,
        "productividad_efectiva": prod_ef,
        "dias": te["dias"],
        "pausas_n": te["pausas_n"],
        "pausas_min": te["pausas_min"],
        # en mensuales los huecos de 2-20 min son traslados en vehículo entre clientes, no paradas
        "paradas_n": None if es_mensual else te["paradas_n"],
        "paradas_min": None if es_mensual else te["paradas_min"],
        "aislados": servicios_aislados(df, disperso),
        "n_lecturistas": n_lect,
        "alertas": alertas,
        "sospechoso": sospechoso,
        "gps_dudoso": gps_mal,
        "ruta_id": ruta_id,
        "pct_jornada": round((minutos / META_MINUTOS) * 100, 1) if META_MINUTOS else 0,
        "source": path.name,
    }


PROD_CACHE_VER = 1


def procesar_archivo_cache(path: Path) -> Optional[Dict[str, Any]]:
    """
    procesar_archivo con registro: cada Detallado se abre una sola vez (ver cache_archivos.py).
    Lo único que depende de OTROS archivos (GPS dudoso, lo marca la ingesta) se recalcula siempre.
    """
    import cache_archivos as _reg
    reg = _reg.por_archivo("productividad", path, procesar_archivo, ver=PROD_CACHE_VER)
    if reg:
        g = gps_dudoso(path.name)
        reg["gps_dudoso"] = g
        reg["alertas"] = [a for a in (reg.get("alertas") or []) if a != "GPS dudoso"] + (["GPS dudoso"] if g else [])
    return reg


# ---------------------------------------------------------------------------
# Recolección de archivos
# ---------------------------------------------------------------------------
def collect_files(args) -> List[Path]:
    if args.file:
        p = Path(args.file)
        return [p] if p.exists() else []

    # Intentar paths_config del proyecto (mismo que ingest_detallado)
    try:
        from paths_config import resolve_detallados_root, collect_detallado_files

        root = resolve_detallados_root(
            explicit=args.input,
            force_local=bool(args.local),
        )
        print(f"📂 Leyendo Detallados desde: {root}")
        files = collect_detallado_files(root)
        return files
    except ImportError:
        pass

    # Fallback: carpeta explícita o local
    if args.input:
        root = Path(args.input)
    else:
        root = HERE / "historial"
        if not root.exists():
            root = HERE

    print(f"📂 Buscando Detallados en: {root}")
    files: List[Path] = []
    for pat in ("**/Detallado*.xls", "**/Detallado*.xlsx", "**/Detallado*.xls.xlsx"):
        files.extend(root.glob(pat))
    # Únicos, solo archivos
    seen = set()
    out = []
    for f in sorted(files):
        if f.is_file() and f.resolve() not in seen:
            seen.add(f.resolve())
            out.append(f)
    return out


# ---------------------------------------------------------------------------
# Real vs optimizado (opcional: --optimizar)
# ---------------------------------------------------------------------------
OFICINAS = {"DU07A": (21.980566, -98.997984), "DU07B": (21.5980, -98.9680), "DU07D": (21.2600, -98.7900)}
CACHE_OPT = STORE_DIR / "optimizado_cache.json"
CACHE_VER = 1


def _cargar_optimizador():
    import sys, logging
    backend = HERE.parent
    if str(backend) not in sys.path:
        sys.path.insert(0, str(backend))
    logging.disable(logging.INFO)          # el optimizador habla mucho
    import main as optimizador             # backend/main.py
    return optimizador


def optimizar_rutas(filas: List[Dict[str, Any]], files: List[Path]) -> Dict[str, Dict[str, Any]]:
    """
    Para el último ciclo válido de cada ruta corre el optimizador y compara:
      · base = tiempo del ORDEN REAL según el mismo modelo (si el optimizador lo trae en su historial),
               si no, los minutos efectivos reales;
      · optimizado = tiempo estimado del orden propuesto.
    """
    import asyncio
    import time as _t

    try:
        opt = _cargar_optimizador()
    except Exception as e:
        print(f"⚠️ No se pudo cargar el optimizador (backend/main.py): {e}")
        return {}
    por_nombre = {f.name: f for f in files}
    try:
        cache = json.load(open(CACHE_OPT, encoding="utf-8"))
        if cache.get("_ver") != CACHE_VER:
            cache = {"_ver": CACHE_VER}
    except Exception:
        cache = {"_ver": CACHE_VER}

    ultimos: Dict[str, Dict[str, Any]] = {}
    for f in filas:
        if f.get("sospechoso") or f.get("gps_dudoso"):
            continue
        k = f["clave"]
        if k not in ultimos or str(f.get("periodo")) > str(ultimos[k].get("periodo")):
            ultimos[k] = f

    out: Dict[str, Dict[str, Any]] = {}
    total = len(ultimos)
    for i, (k, f) in enumerate(sorted(ultimos.items()), 1):
        path = por_nombre.get(f["source"])
        if path is None:
            continue
        st = path.stat()
        ck = f"{f['source']}|{int(st.st_mtime)}|{st.st_size}"
        if ck in cache:
            out[k] = cache[ck]
            continue
        t0 = _t.time()
        try:
            df = leer_detallado(path)
            d = df.dropna(subset=["Latitud", "Longitud"])
            if "Procesado" in d.columns:
                p = d[d["Procesado"].astype(str).str.strip().str.upper() == "P"]
                d = p if len(p) >= 10 else d
            d = solo_cve1(d).drop_duplicates("Rpu")
            nodes = [
                opt.Node(
                    id=j, lat=float(r["Latitud"]), lon=float(r["Longitud"]), rpu=str(r["Rpu"]),
                    direccion=str(r.get("Direccion") or "") or None,
                    cuenta=str(r.get("Cuenta") or "") or None,
                )
                for j, (_, r) in enumerate(d.iterrows())
            ]
            lat0, lon0 = OFICINAS.get(f["zona"], (nodes[0].lat, nodes[0].lon))
            req = opt.OptimizeRequest(
                start_lat=lat0, start_lon=lon0, nodes=nodes,
                tarea=f.get("tarea_mes") or None, zona_agencia=f.get("zona"),
            )
            res = asyncio.run(opt.optimize_routes(req))
            est = res.get("estimated_lectura_min")
            mes = f"{str(f['periodo'])[:4]}-{str(f['periodo'])[4:6]}"
            hist = ((res.get("decision") or {}).get("route_history")) or []
            mismo = next((h for h in hist if h.get("mes") == mes and h.get("orden_con_modelo_min")), None)
            if mismo:
                base, metodo = float(mismo["orden_con_modelo_min"]), "modelo"
            else:
                base, metodo = float(f.get("min_efectivos") or 0), "real"
            ahorro = (base - float(est)) if (est is not None and base > 0) else None
            # ahorro negativo = el orden real ya era igual o más rápido (la propuesta prioriza calles completas)
            r = {
                "periodo": f["periodo"],
                "source": f["source"],
                "real_min": f.get("min_efectivos"),
                "base_min": round(base, 1) if base else None,
                "optimizado_min": round(float(est), 1) if est is not None else None,
                "metodo": metodo,                       # modelo = mismo modelo para los dos órdenes
                "ahorro_min": round(ahorro, 1) if ahorro is not None else None,
                "ahorro_pct": round(100.0 * ahorro / base, 1) if (ahorro is not None and base > 0) else None,
                "perfil": res.get("perfil"),
                "propuesta": (res.get("decision") or {}).get("winner_label"),
                "seg_calculo": round(_t.time() - t0, 1),
            }
            cache[ck] = r
            out[k] = r
            print(f"  ⚙️ [{i}/{total}] {k} {f['periodo']}: base {r['base_min']} ({metodo}) → "
                  f"optimizado {r['optimizado_min']} min | ahorro {r['ahorro_min']} min ({r['ahorro_pct']} %) "
                  f"· {r['seg_calculo']} s")
        except Exception as e:
            print(f"  ⚠️ [{i}/{total}] {k}: no se pudo optimizar ({e})")
        if i % 10 == 0:
            json.dump(cache, open(CACHE_OPT, "w", encoding="utf-8"), ensure_ascii=False)
    json.dump(cache, open(CACHE_OPT, "w", encoding="utf-8"), ensure_ascii=False)
    return out


# ---------------------------------------------------------------------------
# JSON de salida
# ---------------------------------------------------------------------------
CATALOGOS_DIR = Path(__file__).resolve().parent / "catalogos"


MESES_ES = {"ene": 1, "feb": 2, "mar": 3, "abr": 4, "may": 5, "jun": 6, "jul": 7, "ago": 8,
            "sep": 9, "oct": 10, "nov": 11, "dic": 12}


def cargar_catalogos() -> Dict[str, Any]:
    """
    Catálogos de rutas (opcional): Excel en backend/ml_rutas/catalogos/ con las columnas de
    "Sacar productividad 2026": Mes, Tarea, Tarea Original, Grupo Completo, Rutas.
      exacto[(agencia, AAAAMM, tarea_original)] = tarea   → para los meses que ya están en el control
      perfil[(agencia, tarea)] = {ruta_de_cuenta: servicios} → para meses nuevos, por parecido
    """
    exacto: Dict[tuple, str] = {}
    perfil: Dict[tuple, Dict[str, int]] = {}
    if not CATALOGOS_DIR.exists():
        return {}
    for f in sorted(CATALOGOS_DIR.glob("*.xls*")):
        try:
            raw = pd.read_excel(f, header=None, dtype=str)
            fila = next(i for i in range(min(30, len(raw)))
                        if raw.iloc[i].astype(str).str.strip().str.lower().isin(["grupo completo"]).any())
            df = pd.read_excel(f, header=fila, dtype=str)
            df.columns = [str(c).strip() for c in df.columns]
            n = 0
            for _, r in df.dropna(subset=["Tarea"]).iterrows():
                tarea = str(r["Tarea"]).strip().split(".")[0].zfill(4)
                rutas = {a: int(b) for a, b in re.findall(r"(\d{2}DU\d{2}[A-Z]\w{5})\s*\((\d+)\)", str(r.get("Rutas") or ""))}
                if not rutas:
                    rutas = {x.strip().upper(): 1 for x in str(r.get("Grupo Completo") or "").split("+") if x.strip()}
                if not rutas:
                    continue
                agencia = next(iter(rutas))[2:7]
                prf = perfil.setdefault((agencia, tarea), {})
                for k, v in rutas.items():
                    prf[k] = max(prf.get(k, 0), v)
                m = re.match(r"\s*([A-Za-z]{3})\w*\s+(\d{4})", str(r.get("Mes") or ""))
                orig = str(r.get("Tarea Original") or "").strip().split(".")[0]
                if m and orig and m.group(1).lower() in MESES_ES:
                    exacto[(agencia, f"{m.group(2)}{MESES_ES[m.group(1).lower()]:02d}", orig.zfill(4))] = tarea
                n += 1
            print(f"📒 Catálogo de rutas: {f.name} ({n} registros)")
        except Exception as e:
            print(f"⚠️ No se pudo leer el catálogo {f.name}: {e}")
    return {"exacto": exacto, "perfil": perfil} if (exacto or perfil) else {}


def tarea_de_catalogo(cat: Dict[str, Any], zona: str, periodo: str, tarea_mes: str,
                      cuentas: Dict[str, int]) -> Optional[str]:
    """Tarea del catálogo: primero por (mes, tarea original); si el mes es nuevo, por parecido de Cuentas."""
    if not cat:
        return None
    t = cat["exacto"].get((zona, periodo, (tarea_mes or "").zfill(4)))
    if t:
        return t
    if not cuentas:
        return None
    tot = sum(cuentas.values())
    best, score = None, 0.0
    for (ag, tarea), prf in cat["perfil"].items():
        if ag != zona:
            continue
        inter = sum(min(v, prf.get(k, 0)) for k, v in cuentas.items())
        sc = inter / max(tot, sum(prf.values()), 1)
        if sc > score:
            best, score = tarea, sc
    return best if score >= 0.5 else None


def separar_tareas_que_comparten_ruta(filas: List[Dict[str, Any]]) -> int:
    """
    Nombra las rutas de Santos, Tamazunchale, etc. como en el control "Sacar productividad"
    (Tarea consecutiva del Detalle Rutas: 0301, 0302…), porque ahí ni el número de ruta de la Cuenta
    ("031" se repite en varias localidades) ni el número de tarea del sistema (326…330 cambia cada mes)
    sirven para seguir una ruta en el tiempo.

    - Con catálogo (backend/ml_rutas/catalogos/*.xlsx con "Tarea" y "Grupo Completo"): cada Detallado
      se busca por mes + tarea original (igual que tu control); para meses nuevos, por la ruta del
      catálogo con las mismas rutas de Cuenta (12 caracteres). Si no se parece a ninguna (≥ 50 %),
      se queda con su tarea del sistema (como lo amarillo).
    - Sin catálogo: el sistema une solo los Detallados que comparten la mayoría de sus rutas de Cuenta
      (aunque la tarea cambie cada mes) y numera ciclo + consecutivo.
    - Cd. Valles (DU07A) no cambia: ruta de la Cuenta ("130"); solo si en un mismo mes ese número trae dos
      grupos distintos (ej. la 161 de la cabecera y la 161 de la localidad 65) se separa: la de la cabecera
      se queda "161" y la otra queda "161-65".
    """
    def cnt(r) -> Dict[str, int]:
        return r.get("cuentas_grupo") or {}

    def principal(r):
        c = cnt(r)
        return max(sorted(c), key=lambda k: c[k]) if c else None

    n = 0
    catalogo = cargar_catalogos()
    sin_cat: Dict[tuple, set] = {}
    for r in filas:
        if r.get("zona") == "DU07A" or not cnt(r):
            continue
        lab = None
        if catalogo:
            # en el catálogo → su tarea; si no aparece (amarillo en tu control) → la tarea del sistema
            lab = tarea_de_catalogo(catalogo, r.get("zona"), r.get("periodo") or "", r.get("tarea_mes") or "", cnt(r)) \
                or ((r.get("tarea_mes") or "").zfill(4) or None)
            if lab:
                r["_lab"] = lab
        else:
            p = principal(r)
            sin_cat.setdefault((r.get("zona"), p[:2]), set()).add(p)
            r["_p"] = p
    # Sin catálogo: el sistema reconoce la ruta solo. Une los Detallados (de cualquier mes) que comparten
    # la mayoría de sus servicios por ruta de Cuenta; cada grupo resultante es una ruta, aunque la tarea
    # del sistema cambie cada mes. Se nombra ciclo + consecutivo, ordenando los grupos por su ruta de Cuenta
    # (la misma numeración del Detalle Rutas en 773 de 781 registros de Santos 2026).
    etiqueta = {}
    pend = [r for r in filas if r.get("_p")]
    padre = list(range(len(pend)))

    def raiz(i):
        while padre[i] != i:
            padre[i] = padre[padre[i]]
            i = padre[i]
        return i
    for i in range(len(pend)):
        ci = cnt(pend[i])
        ti = sum(ci.values()) or 1
        for j in range(i + 1, len(pend)):
            if pend[j].get("zona") != pend[i].get("zona") or pend[j]["_p"][:2] != pend[i]["_p"][:2]:
                continue
            cj = cnt(pend[j])
            inter = sum(min(v, cj.get(k, 0)) for k, v in ci.items())
            if inter / max(ti, sum(cj.values()) or 1) >= 0.5:
                padre[raiz(i)] = raiz(j)
    comp: Dict[int, List[Dict[str, Any]]] = {}
    for i, r in enumerate(pend):
        comp.setdefault(raiz(i), []).append(r)
    por_ciclo: Dict[tuple, List[tuple]] = {}
    for rows in comp.values():
        rutas_g = sorted({k for r in rows for k in cnt(r)})
        r0 = rows[0]
        por_ciclo.setdefault((r0.get("zona"), r0["_p"][:2]), []).append((rutas_g, rows))
    for (zona, ciclo), grupos in por_ciclo.items():
        for i, (rutas_g, rows) in enumerate(sorted(grupos, key=lambda x: x[0]), start=1):
            for r in rows:
                r["_lab"] = f"{ciclo}{i:02d}"
    for r in filas:
        r.pop("_p", None)
        lab = r.pop("_lab", None)
        if lab:
            r["ruta_cuenta"] = r.get("ruta")
            r["ruta"] = r["tarea"] = lab
            r["clave"] = r["grupo"] = f"{r.get('zona')}-{lab}"
            r["grupo_cuentas"] = " + ".join(sorted(cnt(r)))
            n += 1

    # --- Cd. Valles: separar solo si el número de ruta trae dos rutas de Cuenta principales en el mismo mes ---
    por_clave: Dict[str, List[Dict[str, Any]]] = {}
    for r in filas:
        if r.get("zona") == "DU07A":
            por_clave.setdefault(r["clave"], []).append(r)
    for clave, rows in por_clave.items():
        por_mes: Dict[str, set] = {}
        for r in rows:
            if principal(r):
                por_mes.setdefault(r.get("periodo") or "", set()).add(principal(r))
        if not any(len(v) > 1 for v in por_mes.values()):
            continue
        # Nombre de cada grupo: el de la cabecera (localidad 01 y el ciclo más común) se queda con el
        # número de ruta ("161"); los demás llevan su localidad ("161-65") o su ciclo ("331-c29").
        ciclo_comun = Counter((principal(r) or "")[:2] for r in rows).most_common(1)[0][0]
        ruta0 = clave.split("-", 1)[1]
        ult: Dict[str, str] = {}
        usados: set = set()
        grupos = sorted({principal(r) for r in rows if principal(r)},
                        key=lambda q: (q[7:9] != "01", q[:2] != ciclo_comun, q))
        cab = next((q for q in grupos if q[7:9] == "01"), None)
        if cab:
            ciclo_comun = cab[:2]          # el ciclo de la cabecera manda
        for p_ in grupos:
            loc, cic = p_[7:9], p_[:2]
            if p_ == cab:
                lab = ruta0
            elif cic == ciclo_comun:
                lab = f"{ruta0}-{loc}"
            else:
                lab = f"{ruta0}-c{cic}" + ("" if loc == "01" else f"-{loc}")
            while lab in usados:
                lab += "b"
            usados.add(lab)
            ult[p_] = lab
        for r in rows:
            lab = ult.get(principal(r)) or r.get("ruta")
            r["ruta_cuenta"] = r.get("ruta")
            r["ruta"] = r["tarea"] = lab
            r["clave"] = r["grupo"] = f"{r.get('zona')}-{lab}"
            r["grupo_cuentas"] = " + ".join(sorted(cnt(r)))
            n += 1
    return n


def mejores_por_clave(filas: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Mejor marca de cada ruta (store/mejores_recorridos.json, de mejores_recorridos.py), sin el orden de RPU."""
    p = STORE_DIR / "mejores_recorridos.json"
    if not p.exists():
        return {}
    try:
        rutas = (json.load(open(p, encoding="utf-8")) or {}).get("rutas", {})
    except Exception:
        return {}
    clave_de = {}
    for f in filas:
        if f.get("ruta_id") and f.get("clave"):
            clave_de.setdefault(f["ruta_id"], f["clave"])
    out = {}
    for rid, e in rutas.items():
        k = clave_de.get(rid)
        if not k:
            continue
        m = {kk: vv for kk, vv in (e.get("mejor") or {}).items() if kk != "orden_rpu"}
        out[k] = {"mejor": m, "n_meses": e.get("n_meses"), "ranking": (e.get("ranking") or [])[:8],
                  "diferencia_mejor_vs_peor_seg": e.get("diferencia_mejor_vs_peor_seg")}
    return out


def cargar_nombres_rutas() -> Dict[str, str]:
    """
    Nombres corregidos a mano (opcional): catalogos/nombres_rutas.xlsx con columnas
    "Ruta de Cuenta" (ej. 13DU07A01134) y "Colonia" (ej. Fracc. Praderas del Río).
    Ese nombre manda sobre el que se saca de las direcciones.
    """
    out: Dict[str, str] = {}
    for f in sorted(CATALOGOS_DIR.glob("nombres_rutas*.xls*")) if CATALOGOS_DIR.exists() else []:
        try:
            df = pd.read_excel(f, dtype=str)
            df.columns = [str(c).strip().lower() for c in df.columns]
            cr = next(c for c in df.columns if "ruta" in c)
            cc = next(c for c in df.columns if "colonia" in c or "localidad" in c or "nombre" in c)
            for _, r in df.iterrows():
                k = str(r[cr] or "").strip().upper()
                v = str(r[cc] or "").strip()
                if re.match(r"^\d{2}DU\d{2}[A-Z]", k) and v and v.lower() != "nan":
                    out[k[:12]] = v
            print(f"📒 Nombres de rutas corregidos: {f.name} ({len(out)})")
        except Exception as e:
            print(f"⚠️ No se pudo leer {f.name}: {e}")
    return out


def catalogo_rutas(filas: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Una fila por ruta de Cuenta completa (12 caracteres, ej. 13DU07A01134) con la colonia o localidad,
    la ruta del tablero a la que pertenece, los meses en que aparece y los CP.

    El nombre sale, en este orden de preferencia:
      1. catalogos/nombres_rutas.xlsx (corregido a mano)
      2. el GPS de los servicios (ubicacion.py): localidades de INEGI y colonias por vecinos etiquetados
      3. las direcciones que traen la colonia (lo de antes)
    Quita de cada registro los datos en bruto (pesan mucho en el JSON).
    """
    import random
    nombres = cargar_nombres_rutas()
    acc: Dict[str, Dict[str, Any]] = {}
    etiquetas: Dict[str, List[tuple]] = defaultdict(list)     # por agencia
    vistos_lab: set = set()
    for r in filas:
        raw = r.pop("_colonias_cuenta", None) or {}
        for pref, n_serv in (r.get("cuentas_grupo") or {}).items():
            a = acc.setdefault(pref, {"cols": Counter(), "cps": Counter(), "n": 0, "rutas": Counter(),
                                      "tareas": set(), "meses": set(), "servicios": 0, "pts": [],
                                      "poblacion": Counter(), "zona": r.get("zona")})
            d = raw.get(pref) or {}
            a["cols"].update(d.get("cols") or {})
            a["cps"].update(d.get("cps") or {})
            a["n"] += int(d.get("n") or 0)
            a["pts"].extend(d.get("pts") or [])
            for la, lo, c in d.get("lab") or []:
                k = (round(la, 5), round(lo, 5), c)
                if k not in vistos_lab:
                    vistos_lab.add(k)
                    etiquetas[pref[2:7]].append((la, lo, c))
            a["rutas"][str(r.get("tarea") or r.get("ruta") or "")] += 1
            if r.get("tarea_mes"):
                a["tareas"].add(str(r["tarea_mes"]))
            if r.get("periodo"):
                a["meses"].add(str(r["periodo"]))
            a["servicios"] = max(a["servicios"], int(n_serv))
            if r.get("poblacion"):
                a["poblacion"][r["poblacion"]] += 1
    rnd = random.Random(0)
    for a in acc.values():
        uniq = list({(round(p[0], 5), round(p[1], 5)) for p in a["pts"]})
        a["pts"] = rnd.sample(uniq, 600) if len(uniq) > 600 else uniq

    # --- ubicar por GPS (INEGI + colonias por vecinos) ---
    ub = None
    colonias_por_ag: Dict[str, Any] = {}
    if _ubicacion is not None and acc:
        try:
            muestra = [p for a in acc.values() for p in a["pts"][:40]]
            ub = _ubicacion.cargar_ubicador(muestra)
            if ub is None:
                print("ℹ️  Sin catálogo de INEGI (¿sin internet?): las localidades se sacan solo de las direcciones.")
            for ag, et in etiquetas.items():
                colonias_por_ag[ag] = _ubicacion.Colonias(et, ub)
            print(f"🏘️ Colonias por GPS: {sum(len(v) for v in etiquetas.values())} servicios con colonia en la dirección "
                  f"sirven de referencia para ubicar a los demás.")
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ No se pudo ubicar por GPS: {e}")

    out = []
    for pref in sorted(acc):
        a = acc[pref]
        res = resumen_colonias(a["cols"], a["cps"], a["n"])
        gps: Dict[str, Any] = {}
        if _ubicacion is not None and a["pts"]:
            try:
                gps = _ubicacion.nombrar_ruta(a["pts"], ub, colonias_por_ag.get(pref[2:7]))
            except Exception:  # noqa: BLE001
                gps = {}
        manual = nombres.get(pref)
        ciclo = pref[:2]
        try:
            per = "Mensual" if 65 <= int(ciclo) <= 80 else "Bimestral"
        except ValueError:
            per = ""
        if manual:
            nombre, fuente, conf = manual, "corregida", "Corregida"
        elif gps.get("nombre"):
            nombre, fuente, conf = gps["nombre"], gps["fuente"], gps["confianza"]
        elif res["colonia"]:
            n_top = res["colonias"][0][1] if res["colonias"] else 0
            nombre, fuente = res["colonia"], "direcciones"
            conf = "Alta" if n_top >= 20 else ("Media" if n_top >= 5 else "Baja (revisar)")
        else:
            nombre, fuente, conf = "", "", "Sin dato"
        out.append({
            "ruta_cuenta": pref,
            "ciclo": ciclo,
            "agencia": pref[2:7],
            "localidad_cod": pref[7:9],
            "ruta_num": pref[9:12],
            "ruta_tablero": a["rutas"].most_common(1)[0][0] if a["rutas"] else "",
            "colonia": nombre,
            "colonia_fuente": fuente,
            "confianza": conf,
            "localidades": gps.get("localidades") or [],      # [[nombre, %], ...] por GPS
            "colonias_gps": gps.get("colonias") or [],        # [[nombre, %], ...] por GPS
            "municipio": gps.get("municipio") or "",
            "pct_urbana": gps.get("pct_urbana"),
            "otras_colonias": [c for c, _ in res["colonias"][1:5] if c not in (res["colonia"] or "").split(" / ")][:3],
            "colonia_direcciones": res["colonia"],
            "pct_con_colonia": res["pct_con_colonia"],
            "colonia_n": res["colonias"][0][1] if res["colonias"] else 0,
            "cps": res["cps"],
            "poblacion": a["poblacion"].most_common(1)[0][0] if a["poblacion"] else "",
            "periodicidad": per,
            "servicios": a["servicios"],
            "tareas": sorted(a["tareas"]),
            "meses": sorted(a["meses"]),
            "zona": a["zona"],
        })
    return out


def armar_json(filas: List[Dict[str, Any]], origen: str, optimizacion: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    prods = [f["productividad"] for f in filas if f.get("productividad", 0) > 0]
    zonas = sorted({f["zona"] for f in filas if f.get("zona")})
    rutas_unicas = sorted({f.get("clave") or f.get("ruta") or f.get("tarea") for f in filas if f.get("ruta") or f.get("tarea")})

    return {
        "generado": datetime.now().isoformat(sep=" ", timespec="seconds"),
        "origen": origen,
        "meta_minutos": META_MINUTOS,
        "agrupacion": "ruta",  # documenta que la clave es ruta, no tarea CFE
        "version": 2,
        "criterios": {
            "pausa_max_urbana_min": PAUSA_MAX_URBANA_MIN,
            "pausa_max_disperso_min": PAUSA_MAX_DISPERSO_MIN,
            "parada_urbana_min": PARADA_URBANA_MIN,
            "parada_disperso_min": PARADA_DISPERSO_MIN,
            "min_efectivos_min": MIN_EFECTIVOS_MIN,
            "min_lecturas": MIN_LECTURAS,
            "max_efectivos_min": MAX_EFECTIVOS_MIN,
        },
        "optimizacion": optimizacion or {},
        "catalogo_rutas": catalogo_rutas(filas),   # antes de "tareas": quita las colonias en bruto
        "mejores": mejores_por_clave(filas),
        "zonas": zonas,
        "agencias": {z: AGENCIAS.get(z, "") for z in zonas},
        "poblaciones": sorted({f["poblacion"] for f in filas if f.get("poblacion")}),
        "resumen": {
            "total_registros": len(filas),
            "total_rutas": len(rutas_unicas),
            "total_tareas": len(filas),  # compat dashboard (registros mes×ruta)
            "productividad_media": round(sum(prods) / len(prods), 2) if prods else 0,
            "productividad_max": max(prods) if prods else 0,
            "productividad_min": min(prods) if prods else 0,
            "minutos_media": round(
                sum(f.get("minutos", 0) for f in filas) / len(filas), 1
            ) if filas else 0,
        },
        # Nombre "tareas" se mantiene por compatibilidad con dashboard.html;
        # cada elemento es una ejecución de RUTA en un mes.
        "tareas": filas,
        "rutas": rutas_unicas,
    }


def copiar_a_frontend(json_path: Path) -> None:
    for front in FRONTEND_CANDIDATES:
        if front.is_dir():
            dest = front / "productividad.json"
            shutil.copy2(json_path, dest)
            print(f"📋 Copia en frontend: {dest}")
            return
    print("ℹ️  No se encontró carpeta frontend/ (opcional).")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> None:
    parser = argparse.ArgumentParser(
        description="Genera productividad.json agrupado por RUTA (desde Cuenta)"
    )
    parser.add_argument("--input", type=str, default=None, help="Carpeta de Detallados")
    parser.add_argument("--file", type=str, default=None, help="Un solo archivo Detallado")
    parser.add_argument("--local", action="store_true", help="Usar historial local")
    parser.add_argument(
        "--salida", type=str, default=str(DEFAULT_SALIDA), help="Ruta de salida JSON"
    )
    parser.add_argument(
        "--optimizar", action="store_true",
        help="Corre el optimizador en el último ciclo de cada ruta (real vs optimizado). "
             "La primera vez tarda; luego solo calcula lo nuevo.",
    )
    args = parser.parse_args()

    salida_path = Path(args.salida)

    print("=" * 60)
    print("  Generar Productividad CFE — por RUTA (Cuenta[9:12])")
    print("=" * 60)

    files = collect_files(args)
    if not files:
        print("❌ No hay archivos Detallado para procesar.")
        print("   Prueba: python generar_productividad.py --input \"ruta\\a\\carpeta\"")
        print("   O bien: python ingest_detallado.py  y asegúrate de tener Detallados en Drive")
        return

    print(f"📄 {len(files)} archivo(s) a procesar\n")

    filas: List[Dict[str, Any]] = []
    import cache_archivos as _reg
    for path in files:
        reg = procesar_archivo_cache(path)
        if reg:
            filas.append(reg)
            print(
                f"  ✓ {path.name}\n"
                f"      Ruta {reg['ruta']} ({reg['clave']}) | "
                f"Tarea mes {reg['tarea_mes']} | {reg['mes']} | "
                f"L.Tom={reg['l_tomadas']} | Min={reg['minutos']} | "
                f"Prod={reg['productividad']} | {reg['poblacion'] or '?'}"
            )

    print("")
    print(f"📥 Productividad: {_reg.resumen('productividad')}")
    if not args.file:
        _reg.podar("productividad", files)
    if not filas:
        print("❌ Ningún archivo produjo datos válidos.")
        return

    # Detallados repetidos: el mismo archivo guardado con dos nombres (ej. Detallado_DU07A-2002-202602
    # trae exactamente lo mismo que el de la 2001). Se cuenta una sola vez y se avisa.
    vistos: Dict[tuple, str] = {}
    unicos: List[Dict[str, Any]] = []
    for r in filas:
        k = (r.get("zona"), r.get("fecha_inicio"), r.get("fecha_fin"), r.get("l_tomadas"), r.get("total_registros"))
        if r.get("fecha_inicio") and k in vistos:
            print(f"  ⚠️ {r['source']} es igual a {vistos[k]} (mismo contenido): se cuenta una sola vez.")
            continue
        vistos[k] = r["source"]
        unicos.append(r)
    if len(unicos) < len(filas):
        print(f"\n🧹 {len(filas) - len(unicos)} Detallado(s) repetido(s) con otro nombre: se ignoraron.")
    filas = unicos

    n_sep = separar_tareas_que_comparten_ruta(filas)
    if n_sep:
        print(f"\n🔀 {n_sep} registro(s) identificados por su grupo completo de rutas de Cuenta (Santos/Tamazunchale y casos como la 355).")
    filas.sort(key=lambda r: (r.get("zona") or "", r.get("ruta") or "", r.get("periodo") or ""))
    optimizacion: Dict[str, Any] = {}
    if args.optimizar:
        print("\n⚙️ Real vs optimizado (último ciclo de cada ruta)…")
        optimizacion = optimizar_rutas(filas, files)
    else:
        # conservar lo ya calculado antes
        try:
            cache = json.load(open(CACHE_OPT, encoding="utf-8"))
            by_src = {v.get("source"): v for k, v in cache.items() if isinstance(v, dict)}
            for f in filas:
                v = by_src.get(f["source"])
                if v:
                    optimizacion[f["clave"]] = v
        except Exception:
            pass
    data = armar_json(filas, origen=str(files[0].parent) if files else "", optimizacion=optimizacion)

    salida_path.parent.mkdir(parents=True, exist_ok=True)
    with open(salida_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    print()
    print(f"✓ JSON : {salida_path}")
    print(f"  Registros (ruta×mes) : {data['resumen']['total_registros']}")
    print(f"  Rutas únicas         : {data['resumen']['total_rutas']}")
    print(f"  Zonas                : {', '.join(data['zonas']) or '—'}")
    print(f"  Prod. media          : {data['resumen']['productividad_media']}")
    print(f"  Prod. máxima         : {data['resumen']['productividad_max']}")
    print(f"  Prod. mínima         : {data['resumen']['productividad_min']}")
    n_sos = sum(1 for f in filas if f.get("sospechoso"))
    n_dias = sum(1 for f in filas if (f.get("dias") or 0) > 1)
    print(f"  Sospechosos          : {n_sos}  ·  abarcan varios días: {n_dias} (corregidos en la efectiva)")
    efs = [f["productividad_efectiva"] for f in filas if f.get("productividad_efectiva") and not f.get("sospechoso")]
    if efs:
        print(f"  Prod. efectiva media : {round(sum(efs) / len(efs), 2)} (sin sospechosos)")
    if optimizacion:
        print(f"  Real vs optimizado   : {len(optimizacion)} rutas")

    copiar_a_frontend(salida_path)
    print("=" * 60)
    print("Abre el dashboard con el botón 📊 Ver Productividad del optimizador.")


if __name__ == "__main__":
    main()
