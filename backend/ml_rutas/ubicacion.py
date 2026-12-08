#!/usr/bin/env python3
"""
¿Dónde queda cada ruta?  Localidad (INEGI) y colonia, a partir del GPS de los servicios del Detallado.

1) LOCALIDADES — Catálogo Único de Claves Geoestadísticas de INEGI (servicio público gaia.inegi.org.mx):
   - todas las localidades de San Luis Potosí con su nombre, ámbito (urbana/rural), coordenadas y población;
   - el contorno (polígono) de las localidades con manzanas (ciudades y pueblos) de los municipios con servicios;
   - los asentamientos (colonias, fraccionamientos, barrios…) de esos municipios, para escribir bien los nombres.
   Se descargan UNA sola vez a store/inegi/ y luego funciona sin internet.
   Solo se BAJAN catálogos públicos: no se envía a internet ningún dato de CFE (ni RPU, ni direcciones, ni GPS).

2) COLONIAS — Unas cuantas direcciones sí traen la colonia ("... COL DIANA", "... FRACC PRAD DEL R").
   Juntando las de TODOS los Detallados (todas las rutas y meses) quedan miles de puntos GPS "etiquetados";
   cada servicio sin colonia toma la de sus vecinos etiquetados más cercanos (a menos de 200 m).
   Así una ruta donde solo 1 % de las direcciones trae la colonia igual queda nombrada.

3) NOMBRES — Las variantes ("PRAD DEL R", "P DEL RIO") se juntan y se cambian por el nombre oficial de INEGI
   cuando se parece ("Fracc. Praderas del Río").

Uso:
    python ubicacion.py --descargar     baja (o actualiza) los catálogos de INEGI de San Luis Potosí
    python ubicacion.py --probar        muestra qué hay en store/inegi/ (para revisar que bajó bien)
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
import unicodedata
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from colonias import _parecidos, _tokens, _titulo, _bonito  # noqa: E402

HERE = Path(__file__).resolve().parent
INEGI_DIR = HERE / "store" / "inegi"
BASE = "https://gaia.inegi.org.mx/wscatgeo/v2"
ESTADO = "24"            # San Luis Potosí
N_MUNICIPIOS = 58

RADIO_LOC_M = 2500.0     # un servicio fuera de los polígonos se asigna a la localidad más cercana hasta 2.5 km
RADIO_COL_M = 200.0      # vecinos etiquetados con colonia hasta 200 m
CELDA_COL = 0.002        # ~200 m
CELDA_LOC = 0.03         # ~3 km

TIPOS_ASEN = {
    "COLONIA": "Col.", "FRACCIONAMIENTO": "Fracc.", "BARRIO": "Barrio", "EJIDO": "Ejido", "PUEBLO": "Pueblo",
    "RANCHO": "Rancho", "RANCHERIA": "Ranchería", "UNIDAD HABITACIONAL": "U. Hab.", "CONDOMINIO": "Condominio",
    "AMPLIACION": "Ampl.", "CONJUNTO HABITACIONAL": "Conj.", "ZONA INDUSTRIAL": "Zona Ind.", "LOCALIDAD": "Loc.",
    "COMUNIDAD": "Comunidad", "PARAJE": "Paraje", "HACIENDA": "Hacienda", "RESIDENCIAL": "Resid.",
}


# ---------------------------------------------------------------------------
# Descarga y lectura de INEGI (tolerante: el formato puede ser GeoJSON o {"datos": [...]})
# ---------------------------------------------------------------------------
def _get(url: str, intentos: int = 2, timeout: int = 60) -> Optional[Any]:
    for k in range(intentos):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (optimizador-rutas CFE)"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except Exception as e:  # noqa: BLE001
            err = e
            time.sleep(1.5 * (k + 1))
    print(f"   ⚠️ No se pudo bajar {url}: {err}")
    return None


def _registros(js: Any) -> List[dict]:
    if isinstance(js, list):
        return [x for x in js if isinstance(x, dict)]
    if isinstance(js, dict):
        for k in ("datos", "features", "data", "resultado"):
            v = js.get(k)
            if isinstance(v, list):
                return [x for x in v if isinstance(x, dict)]
    return []


def _props(e: dict) -> dict:
    return e["properties"] if isinstance(e.get("properties"), dict) else e


def _campo(p: dict, *nombres) -> Any:
    low = {str(k).lower(): v for k, v in p.items()}
    for n in nombres:
        if n in low and low[n] not in (None, ""):
            return low[n]
    return None


def _num(v) -> Optional[float]:
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    try:
        return float(s)
    except ValueError:
        pass
    m = re.match(r"\s*(-?\d+)\D+(\d+)\D+([\d.]+)\D*([NSEWO])?", s)   # 21°59'03.2" N
    if m:
        g = abs(float(m.group(1))) + float(m.group(2)) / 60 + float(m.group(3)) / 3600
        neg = s.startswith("-") or (m.group(4) or "") in ("S", "W", "O")
        return -g if neg else g
    return None


def _ambito(v) -> str:
    s = str(v or "").strip().upper()
    return "U" if s.startswith("U") else ("R" if s.startswith("R") else "")


def _latlon(e: dict) -> Tuple[Optional[float], Optional[float]]:
    p = _props(e)
    lat = _num(_campo(p, "lat_decimal", "latitud_dec", "latitud", "lat"))
    lon = _num(_campo(p, "lon_decimal", "longitud_dec", "longitud", "lon", "lng"))
    g = e.get("geometry") or {}
    if (lat is None or lon is None) and g.get("type") == "Point":
        lon, lat = (g.get("coordinates") or [None, None])[:2]
    if lon is not None and lon > 0:       # algunas fuentes guardan la longitud sin signo
        lon = -lon
    return lat, lon


def descargar_municipios() -> Dict[str, str]:
    js = _get(f"{BASE}/mgem/{ESTADO}", intentos=1, timeout=30)
    out = {}
    for e in _registros(js):
        p = _props(e)
        cve = str(_campo(p, "cve_agem", "cve_mun", "cvegeo") or "")[-3:]
        nom = _campo(p, "nomgeo", "nom_agem", "nom_mun", "nombre")
        if cve and nom:
            out[cve.zfill(3)] = str(nom)
    return out


def descargar_localidades(log=print) -> Dict[str, Any]:
    """Todas las localidades de SLP (puntos). Guarda store/inegi/localidades_24.json."""
    INEGI_DIR.mkdir(parents=True, exist_ok=True)
    marca = INEGI_DIR / "_sin_conexion.txt"
    hoy = time.strftime("%Y-%m-%d")
    if marca.exists() and marca.read_text(encoding="utf-8").strip() == hoy:
        return {}                      # ya se intentó hoy sin éxito: no hacer esperar otra vez
    munis = descargar_municipios()
    primero = None
    if not munis:
        primero = _get(f"{BASE}/localidades/{ESTADO}/013", intentos=1)
        if primero is None:
            marca.write_text(hoy, encoding="utf-8")
            log("   ❌ No hubo conexión con INEGI; se vuelve a intentar mañana (o: python ubicacion.py --descargar).")
            return {}
        munis = {f"{i:03d}": "" for i in range(1, N_MUNICIPIOS + 1)}
    locs = []
    for cve in sorted(munis):
        js = primero if (cve == "013" and primero is not None) else _get(f"{BASE}/localidades/{ESTADO}/{cve}")
        n0 = len(locs)
        for e in _registros(js):
            p = _props(e)
            lat, lon = _latlon(e)
            nom = _campo(p, "nom_loc", "nomgeo", "nombre")
            if nom and lat is not None and lon is not None and 14 < lat < 33 and -118 < lon < -86:
                locs.append([cve, str(_campo(p, "cve_loc") or "")[-4:], str(nom), _ambito(_campo(p, "ambito")),
                             round(lat, 6), round(lon, 6), int(_num(_campo(p, "pob_total", "pob")) or 0)])
        log(f"   · municipio {cve} {munis.get(cve, '')}: {len(locs) - n0} localidades")
        time.sleep(0.2)
    if not locs:
        log("   ❌ INEGI no regresó localidades (¿sin internet?).")
        return {}
    data = {"estado": ESTADO, "municipios": munis, "localidades": locs,
            "campos": ["mun", "cve_loc", "nombre", "ambito", "lat", "lon", "pob"],
            "descargado": time.strftime("%Y-%m-%d %H:%M")}
    (INEGI_DIR / f"localidades_{ESTADO}.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    log(f"✅ {len(locs)} localidades de INEGI guardadas en {INEGI_DIR}")
    return data


def _anillos(geom: dict) -> List[List[List[float]]]:
    if not isinstance(geom, dict):
        return []
    t, c = geom.get("type"), geom.get("coordinates") or []
    polys = [c] if t == "Polygon" else (c if t == "MultiPolygon" else [])
    out = []
    for poly in polys:
        if not poly:
            continue
        ring = poly[0]                         # solo el contorno exterior
        if len(ring) < 4 or abs(ring[0][0]) > 180:   # proyectado (metros): no sirve aquí
            continue
        paso = max(1, len(ring) // 1500)     # aligerar contornos muy detallados
        out.append([[round(x, 6), round(y, 6)] for x, y in ring[::paso]])
    return out


def descargar_poligonos_y_asentamientos(munis: Iterable[str], log=print) -> None:
    INEGI_DIR.mkdir(parents=True, exist_ok=True)
    for cve in sorted(set(munis)):
        fp = INEGI_DIR / f"poligonos_{ESTADO}_{cve}.json"
        if not fp.exists():
            js = _get(f"{BASE}/geo/localidades/pol/{ESTADO}/{cve}", timeout=120)
            pols = []
            for e in _registros(js):
                p = _props(e)
                nom = _campo(p, "nom_loc", "nomgeo", "nombre")
                rings = _anillos(e.get("geometry"))
                if nom and rings:
                    pols.append({"cve_loc": str(_campo(p, "cve_loc") or "")[-4:], "nombre": str(nom),
                                 "ambito": _ambito(_campo(p, "ambito")), "anillos": rings})
            if js is not None:
                fp.write_text(json.dumps(pols, ensure_ascii=False), encoding="utf-8")
                log(f"   · contornos municipio {cve}: {len(pols)} localidades con manzanas")
        fa = INEGI_DIR / f"asentamientos_{ESTADO}_{cve}.json"
        if not fa.exists():
            js = _get(f"{BASE}/asentamientos/{ESTADO}/{cve}")
            asen = []
            for e in _registros(js):
                p = _props(e)
                nom = _campo(p, "nom_asen", "nomgeo", "nombre", "nom_asentamiento")
                tipo = _campo(p, "tipo_asen", "nom_tipo_asen", "tipo", "desc_tipo_asen")
                if nom:
                    asen.append([str(nom), str(tipo or ""), str(_campo(p, "cve_loc") or "")[-4:]])
            if js is not None:
                fa.write_text(json.dumps(asen, ensure_ascii=False), encoding="utf-8")
                log(f"   · asentamientos municipio {cve}: {len(asen)}")
        time.sleep(0.2)


# ---------------------------------------------------------------------------
# Geometría
# ---------------------------------------------------------------------------
def _dist_m(lat1, lon1, lat2, lon2) -> float:
    kx = 111320.0 * math.cos(math.radians((lat1 + lat2) / 2))
    return math.hypot((lon2 - lon1) * kx, (lat2 - lat1) * 110540.0)


def _dentro(lon: float, lat: float, ring: List[List[float]]) -> bool:
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / ((yj - yi) or 1e-12) + xi:
            inside = not inside
        j = i
    return inside


class Ubicador:
    """Localidad de INEGI de un punto: primero por contorno, si no, la más cercana (≤ 2.5 km)."""

    def __init__(self, data: Dict[str, Any]):
        self.munis = data.get("municipios") or {}
        self.locs = data.get("localidades") or []
        self.grid: Dict[Tuple[int, int], List[int]] = defaultdict(list)
        for i, l in enumerate(self.locs):
            self.grid[(int(l[4] // CELDA_LOC), int(l[5] // CELDA_LOC))].append(i)
        self.pols: List[dict] = []
        self.asen: Dict[str, List[list]] = {}
        self._cargar_extras()

    def _cargar_extras(self):
        self.pols = []
        for fp in sorted(INEGI_DIR.glob(f"poligonos_{ESTADO}_*.json")):
            mun = fp.stem.split("_")[-1]
            try:
                for p in json.loads(fp.read_text(encoding="utf-8")):
                    for r in p["anillos"]:
                        xs, ys = [q[0] for q in r], [q[1] for q in r]
                        self.pols.append({"mun": mun, "nombre": p["nombre"], "ambito": p.get("ambito") or "U",
                                          "ring": r, "bbox": (min(xs), min(ys), max(xs), max(ys))})
            except Exception:
                pass
        self.asen = {}
        for fp in sorted(INEGI_DIR.glob(f"asentamientos_{ESTADO}_*.json")):
            try:
                self.asen[fp.stem.split("_")[-1]] = json.loads(fp.read_text(encoding="utf-8"))
            except Exception:
                pass

    def cercana(self, lat: float, lon: float):
        ci, cj = int(lat // CELDA_LOC), int(lon // CELDA_LOC)
        best, bd = None, 1e18
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                for i in self.grid.get((ci + di, cj + dj), ()):
                    l = self.locs[i]
                    d = _dist_m(lat, lon, l[4], l[5])
                    if d < bd:
                        best, bd = l, d
        return best, bd

    def localidad(self, lat: float, lon: float) -> Optional[Tuple[str, str, str]]:
        """(municipio, nombre, ámbito) o None."""
        for p in self.pols:
            x0, y0, x1, y1 = p["bbox"]
            if x0 <= lon <= x1 and y0 <= lat <= y1 and _dentro(lon, lat, p["ring"]):
                return p["mun"], p["nombre"], p["ambito"]
        l, d = self.cercana(lat, lon)
        if l is not None and d <= RADIO_LOC_M:
            return l[0], l[2], l[3] or "R"
        return None

    def municipio(self, cve: str) -> str:
        return self.munis.get(cve, "")


def cargar_ubicador(puntos_muestra: List[Tuple[float, float]], descargar: bool = True, log=print) -> Optional[Ubicador]:
    """Carga los catálogos de INEGI (los baja la primera vez) y los contornos de los municipios con servicios."""
    fp = INEGI_DIR / f"localidades_{ESTADO}.json"
    data = None
    if fp.exists():
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            data = None
    if not data and descargar:
        log("🌎 Bajando el catálogo de localidades de INEGI (solo la primera vez, ~1 min)…")
        data = descargar_localidades(log)
    if not data:
        return None
    ub = Ubicador(data)
    if descargar and puntos_muestra:
        munis = Counter()
        for lat, lon in puntos_muestra[:: max(1, len(puntos_muestra) // 3000)]:
            l, d = ub.cercana(lat, lon)
            if l is not None and d <= RADIO_LOC_M:
                munis[l[0]] += 1
        faltan = [m for m in munis if not (INEGI_DIR / f"poligonos_{ESTADO}_{m}.json").exists()]
        if faltan:
            log(f"🌎 Bajando contornos y colonias de INEGI de {len(faltan)} municipio(s)…")
            descargar_poligonos_y_asentamientos(faltan, log)
            ub._cargar_extras()
    return ub


# ---------------------------------------------------------------------------
# Colonias por vecinos
# ---------------------------------------------------------------------------
def _clave_nombre(nombre: str) -> str:
    t = _tokens(nombre)
    amp = nombre.upper().startswith("AMPL")
    return ("AMPL " if amp else "") + " ".join(t)


def agrupar_variantes(etiquetas: List[Tuple[float, float, str]]) -> Dict[str, str]:
    """
    variante → nombre representativo, juntando escrituras del mismo lugar ("COL P DEL RIO" ≈ "FRACC PRAD DEL R")
    solo si además están cerca (centros a menos de 2.5 km): dos barrios "La Cruz" de pueblos distintos no se juntan.
    """
    cnt: Counter = Counter()
    sx: Dict[str, List[float]] = defaultdict(lambda: [0.0, 0.0])
    for lat, lon, n in etiquetas:
        cnt[n] += 1
        sx[n][0] += lat
        sx[n][1] += lon
    cen = {n: (sx[n][0] / c, sx[n][1] / c) for n, c in cnt.items()}
    cubetas: Dict[str, List[str]] = defaultdict(list)
    for n in cnt:
        k = _clave_nombre(n)
        cubetas[(k[:1] if not k.startswith("AMPL ") else "A" + k[5:6])].append(n)
    rep: Dict[str, str] = {}
    for _, nombres in cubetas.items():
        grupos: List[List[str]] = []
        for n in sorted(nombres, key=lambda x: -cnt[x]):
            for g in grupos:
                if (n.upper().startswith("AMPL") == g[0].upper().startswith("AMPL")
                        and _dist_m(*cen[n], *cen[g[0]]) < 4000 and any(_parecidos(v, n) for v in g[:6])):
                    g.append(n)
                    break
            else:
                grupos.append([n])
        for g in grupos:
            mx = cnt[g[0]]
            r = max((v for v in g if cnt[v] >= 0.3 * mx), key=lambda v: (len(_tokens(v)), sum(map(len, _tokens(v))), cnt[v]))
            r = _completar(r, g)
            for v in g:
                rep[v] = _bonito(r)
    return rep


def _completar(rep: str, variantes: List[str]) -> str:
    """Completa palabras abreviadas con otras escrituras del mismo lugar: "Fracc. Praderas del R" + "Col. P del Rio"
    → "Fracc. Praderas del Rio"."""
    pal = rep.split(" ")
    for i in range(1, len(pal)):
        w = pal[i].upper()
        if w in ("DE", "DEL", "LA", "LAS", "LOS", "EL", "Y") or len(w) > 3:
            continue
        mejor = w
        for v in variantes:
            for x in v.upper().split(" ")[1:]:
                if len(x) > len(mejor) and x.startswith(w) and _igual_oficial(_tokens(rep), _tokens(v)):
                    mejor = x
        if mejor != w:
            pal[i] = mejor.capitalize()
    return " ".join(pal)


class Colonias:
    """Colonia de un punto según sus vecinos etiquetados (≤ 200 m), con nombres oficiales de INEGI si se parecen."""

    def __init__(self, etiquetas: List[Tuple[float, float, str]], ub: Optional[Ubicador] = None):
        rep = agrupar_variantes(etiquetas)
        self.oficial: Dict[str, str] = {}
        if ub is not None and ub.asen:
            todas = []
            for lista in ub.asen.values():
                for nom, tipo, _ in lista:
                    t = TIPOS_ASEN.get(_sin_acentos(str(tipo)).upper().strip(), "")
                    todas.append(f"{t} {_titulo(_sin_acentos(nom).upper())}".strip() if t else _titulo(_sin_acentos(nom).upper()))
            idx: Dict[str, List[str]] = defaultdict(list)
            for o in todas:
                tk = _tokens(o if " " in o else "X " + o)
                if tk:
                    idx[tk[0][:1]].append(o)
            for r in set(rep.values()):
                tk = _tokens(r)
                if not tk:
                    continue
                cand = [o for o in idx.get(tk[0][:1], []) if _igual_oficial(tk, _tokens(o if " " in o else "X " + o))]
                if cand:
                    mejor = max(cand, key=lambda o: sum(map(len, _tokens(o))))
                    self.oficial[r] = _con_acentos_inegi(mejor, r)
        self.grid: Dict[Tuple[int, int], List[Tuple[float, float, str]]] = defaultdict(list)
        for lat, lon, n in etiquetas:
            nom = rep.get(n, n)
            nom = self.oficial.get(nom, nom)
            self.grid[(int(lat // CELDA_COL), int(lon // CELDA_COL))].append((lat, lon, nom))
        self.n = len(etiquetas)

    def colonia(self, lat: float, lon: float) -> Optional[str]:
        ci, cj = int(lat // CELDA_COL), int(lon // CELDA_COL)
        votos: Counter = Counter()
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                for la, lo, n in self.grid.get((ci + di, cj + dj), ()):
                    d = _dist_m(lat, lon, la, lo)
                    if d <= RADIO_COL_M:
                        votos[n] += 1.0 / (d + 15.0)
        return votos.most_common(1)[0][0] if votos else None


def _igual_oficial(ta: List[str], tb: List[str]) -> bool:
    """Mismo número de palabras y cada una igual o abreviatura de la otra ("PRADERAS R" = "PRADERAS RIO")."""
    if not ta or len(ta) != len(tb):
        return False
    return all(x == y or (len(x) < len(y) and y.startswith(x)) or (len(y) < len(x) and x.startswith(y))
               for x, y in zip(ta, tb))


def _sin_acentos(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", str(s)) if unicodedata.category(c) != "Mn")


def _con_acentos_inegi(oficial: str, _rep: str) -> str:
    return oficial


# ---------------------------------------------------------------------------
# Nombre de una ruta
# ---------------------------------------------------------------------------
def _top(c: Counter, total: int, minimo: float, maximo: int = 3) -> List[List]:
    return [[k, round(100.0 * v / total)] for k, v in c.most_common(maximo) if total and v / total >= minimo]


def nombrar_ruta(puntos: List[Tuple[float, float]], ub: Optional[Ubicador], col: Optional[Colonias]) -> Dict[str, Any]:
    """
    Localidades y colonias que abarca una ruta, con el % de servicios en cada una.
    nombre: en ciudad → las colonias principales; en rural → las localidades principales.
    """
    locs: Counter = Counter()
    munis: Counter = Counter()
    urb = 0
    cols: Counter = Counter()
    n = 0
    for lat, lon in puntos:
        if not (14 < lat < 33 and -118 < lon < -86):
            continue
        n += 1
        if ub is not None:
            r = ub.localidad(lat, lon)
            if r:
                mun, nom, amb = r
                locs[nom] += 1
                munis[mun] += 1
                if amb == "U":
                    urb += 1
        if col is not None:
            c = col.colonia(lat, lon)
            if c:
                cols[c] += 1
    out: Dict[str, Any] = {"n_puntos": n, "localidades": _top(locs, n, 0.05, 4), "colonias": _top(cols, n, 0.08, 4),
                           "municipio": ub.municipio(munis.most_common(1)[0][0]) if (ub and munis) else "",
                           "pct_urbana": round(100.0 * urb / n) if n else 0,
                           "pct_con_colonia": round(100.0 * sum(cols.values()) / n) if n else 0}
    if not n:
        out.update(nombre="", fuente="", confianza="Sin dato")
        return out
    # ciudad (más de la mitad dentro de una localidad urbana) y las colonias cubren la ruta → colonias
    usa_colonias = out["colonias"] and (out["pct_urbana"] >= 50 or not out["localidades"]) and out["pct_con_colonia"] >= 30
    if usa_colonias:
        principales = [c for c, p in out["colonias"] if p >= 20][:2] or [out["colonias"][0][0]]
        nombre = " / ".join(principales)
        cobertura = out["pct_con_colonia"]
        fuente = "colonias (GPS de los servicios)"
    elif out["localidades"]:
        principales = [l for l, p in out["localidades"] if p >= 15][:3] or [out["localidades"][0][0]]
        nombre = " · ".join(principales)
        cobertura = sum(p for _, p in out["localidades"])
        fuente = "localidades INEGI (GPS)"
    elif out["colonias"]:
        nombre = out["colonias"][0][0]
        cobertura = out["pct_con_colonia"]
        fuente = "colonias (GPS de los servicios)"
    else:
        out.update(nombre="", fuente="", confianza="Sin dato")
        return out
    out["nombre"] = nombre
    out["fuente"] = fuente
    out["confianza"] = "Alta" if cobertura >= 70 else ("Media" if cobertura >= 40 else "Baja (revisar)")
    return out


# ---------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--descargar", action="store_true", help="Baja de nuevo las localidades de INEGI")
    ap.add_argument("--probar", action="store_true", help="Muestra qué hay guardado en store/inegi/")
    a = ap.parse_args()
    if a.descargar:
        try:
            (INEGI_DIR / "_sin_conexion.txt").unlink()
        except OSError:
            pass
        data = descargar_localidades()
        if data:
            # contornos y colonias de los municipios de la Zona Valles (los demás se bajan solos cuando hagan falta)
            ub = Ubicador(data)
            munis = {m for m, n in ub.munis.items() if any(k in _sin_acentos(n).upper() for k in (
                "VALLES", "TAMUIN", "TAMAZUNCHALE", "SANTOS", "EBANO", "TANLAJAS", "AQUISMON", "XILITLA",
                "AXTLA", "MATLAPA", "TANCANHUITZ", "SAN VICENTE", "TAMPAMOLON", "COXCATLAN", "HUEHUETLAN",
                "SAN ANTONIO", "TAMPACAN", "SAN MARTIN", "TANQUIAN", "TAMASOPO", "EL NARANJO"))}
            descargar_poligonos_y_asentamientos(munis)
    fp = INEGI_DIR / f"localidades_{ESTADO}.json"
    if a.probar or not a.descargar:
        if not fp.exists():
            print("No hay catálogo todavía. Corre:  python ubicacion.py --descargar")
            return 1
        data = json.loads(fp.read_text(encoding="utf-8"))
        ub = Ubicador(data)
        print(f"Localidades: {len(ub.locs)} · municipios: {len(ub.munis)} · contornos: {len(ub.pols)} · "
              f"municipios con asentamientos: {len(ub.asen)} ({sum(len(v) for v in ub.asen.values())})")
        for l in ub.locs[:5]:
            print("  ", l)
        for mun, lista in list(ub.asen.items())[:2]:
            print(f"   asentamientos {mun}:", lista[:5])
        # prueba con el centro de Ciudad Valles
        print("   Centro de Cd. Valles →", ub.localidad(21.9846, -99.0137))
    return 0


if __name__ == "__main__":
    sys.exit(main())
