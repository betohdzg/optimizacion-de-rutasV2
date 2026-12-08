#!/usr/bin/env python3
"""
Nombre de la colonia / fraccionamiento / ejido de una ruta, sacado de las direcciones del Detallado.

Las direcciones de CFE a veces traen la colonia: "J ORTIZ DE DGZ 3 COL DIANA", "... EJ LA LIMA S N",
"... FRAC EL SOL", "... LOC LOS REMEDIOS". Se buscan esas marcas, se limpia el nombre
("EJ LA LIMA SLP" → "Ejido La Lima") y se juntan las variantes ("COL MORELO" ≈ "COL MORELOS").
También se cuentan los códigos postales (CP 79030), que casi todas las direcciones urbanas traen.

Si el nombre que sale no es el correcto, se corrige en catalogos/nombres_rutas.xlsx
(columnas "Ruta de Cuenta" y "Colonia"); ese nombre manda sobre el automático.
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from difflib import SequenceMatcher
from typing import Dict, Iterable, List, Tuple

TIPOS = [
    (r"FRACC?(?:IONAMIENTO)?|FRAC", "Fracc."),
    (r"COL(?:ONIA)?", "Col."),
    (r"EJ(?:ID)?(?:O)?", "Ejido"),
    (r"LOC(?:ALIDAD)?", "Loc."),
    (r"BARRIO|BO", "Barrio"),
    (r"RANCHO|RCHO|RCH", "Rancho"),
    (r"AMPL(?:IACION)?", "Ampl."),
    (r"U\s?HAB|UNIDAD\s+HAB(?:ITACIONAL)?|INFONAVIT", "U. Hab."),
    (r"POB(?:LADO)?", "Poblado"),
    (r"COM(?:UNIDAD)?", "Comunidad"),
    (r"CONJ(?:UNTO)?", "Conj."),
]
_TIPO_RE = "|".join(f"(?:{p})" for p, _ in TIPOS)
_PAT = re.compile(rf"\b({_TIPO_RE})\.?\s+([A-Z0-9Ñ][A-Z0-9Ñ\. ]{{2,40}}?)"
                  r"(?=\s+(?:CP|C\s?P|MZ|MZA|MANZ|LT|LOTE|NUM|NO|INT|ESQ|ENTRE|\d{5})\b|\s*,|$)")
_CP = re.compile(r"\b(?:C\.?\s?P\.?\s*)?(7\d{4})\b")
_COLA = re.compile(r"(\s+(S\s?/?\s?N|SN|S\s?L\s?P|SLP|S\s?L|CD\s+VALLES|VALLES|MPIO\b.*|MUNICIPIO\b.*|\d+[A-Z]?))+$")
_MALOS = {"CP", "SN", "S N", "NUM", "SLP", "CENTRO HISTORICO DE"}


def _sin_acentos(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")


def _tipo(tok: str) -> str:
    for p, nombre in TIPOS:
        if re.fullmatch(p, tok):
            return nombre
    return ""


def _titulo(s: str) -> str:
    peq = {"DE", "DEL", "LA", "LAS", "LOS", "EL", "Y"}
    pal = s.split()
    return " ".join(p.capitalize() if (i == 0 or p not in peq) else p.lower() for i, p in enumerate(pal))


def colonia_de_direccion(a) -> str:
    """'Tipo Nombre' de la colonia que trae una dirección, o "" si no trae."""
    if not isinstance(a, str) or not a.strip():
        return ""
    s = re.sub(r"\s+", " ", _sin_acentos(a.upper()).replace(".", ". ")).strip()
    m = _PAT.search(s)
    if not m:
        return ""
    nombre = _COLA.sub("", re.sub(r"\.", "", m.group(2))).strip()
    nombre = re.sub(r"\s+S$", "", nombre)                    # "EL PANDO S" (de S/N)
    nombre = re.sub(rf"^(?:{_TIPO_RE})\.?\s+", "", nombre)   # "EJ COL ZARAGOZA" → "ZARAGOZA"
    if len(nombre) < 3 or nombre in _MALOS or nombre.isdigit():
        return ""
    return f"{_tipo(re.sub(r'[.]', '', m.group(1)))} {_titulo(nombre)}".strip()


def colonias_de(direcciones: Iterable[str]) -> Tuple[Counter, Counter, int]:
    """(Counter de 'Tipo Nombre', Counter de CP, cuántas direcciones se revisaron)."""
    cols: Counter = Counter()
    cps: Counter = Counter()
    n = 0
    for a in direcciones:
        if not isinstance(a, str) or not a.strip():
            continue
        n += 1
        c = colonia_de_direccion(a)
        if c:
            cols[c] += 1
        for cp in _CP.findall(_sin_acentos(a.upper())):
            cps[cp] += 1
    return cols, cps, n


_ART = {"EL", "LA", "LOS", "LAS", "DE", "DEL", "Y"}
_ABREV = {"STA": "SANTA", "STO": "SANTO", "SN": "SAN", "FCO": "FRANCISCO", "GRAL": "GENERAL",
          "PROF": "PROFESOR", "LIC": "LICENCIADO", "NVA": "NUEVA", "NVO": "NUEVO", "PRAD": "PRADERAS"}


def _tokens(nombre: str) -> List[str]:
    t = _sin_acentos(nombre.split(" ", 1)[-1]).upper().split()
    return [_ABREV.get(x, x) for x in t if x not in _ART]


def _parecidos(a: str, b: str) -> bool:
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return False
    if ta == tb:
        return True
    # misma cantidad de palabras y cada una igual o abreviada ("L CARDENAS" = "LAZARO CARDENAS")
    if len(ta) == len(tb) and all(x == y or (len(x) <= len(y) and y.startswith(x)) or
                                  (len(y) < len(x) and x.startswith(y)) for x, y in zip(ta, tb)):
        return True
    na, nb = " ".join(ta), " ".join(tb)
    if min(len(na), len(nb)) >= 5 and (na.startswith(nb) or nb.startswith(na)):
        return True
    return SequenceMatcher(None, na, nb).ratio() >= 0.86


def _bonito(nombre: str) -> str:
    """Desabrevia para mostrar: "Ejido Sta Rosa" → "Ejido Santa Rosa"."""
    pal = nombre.split(" ")
    return " ".join([pal[0]] + [_ABREV[p.upper()].capitalize() if p.upper() in _ABREV else p for p in pal[1:]])


def juntar(cols: Counter, top: int = 5) -> List[List]:
    """Junta variantes del mismo nombre; se queda la variante más completa entre las más escritas."""
    grupos: List[List] = []        # [primer_nombre, total, {variante: n}]
    for nombre, c in cols.most_common():
        for g in grupos:
            if any(_parecidos(v, nombre) for v in g[2]):
                g[1] += c
                g[2][nombre] = c
                break
        else:
            grupos.append([nombre, c, {nombre: c}])
    # segunda pasada: un grupo puede parecerse a otro por una variante que llegó después
    # ("ZARAGOZA" ≈ "I ZARAGOZA" ≈ "IGNACIO ZARAGOZA")
    cambio = True
    while cambio:
        cambio = False
        for i in range(len(grupos)):
            for k in range(i + 1, len(grupos)):
                if any(_parecidos(a, b) for a in grupos[i][2] for b in grupos[k][2]):
                    grupos[i][1] += grupos[k][1]
                    grupos[i][2].update(grupos[k][2])
                    del grupos[k]
                    cambio = True
                    break
            if cambio:
                break
    out = []
    for g in sorted(grupos, key=lambda x: -x[1])[:top]:
        mx = max(g[2].values())
        rep = max((k for k, v in g[2].items() if v >= 0.3 * mx), key=lambda k: (len(_tokens(k)), sum(map(len, _tokens(k))), g[2][k]))
        out.append([_bonito(rep), g[1]])
    return out


def resumen_colonias(cols: Counter, cps: Counter, n_dirs: int) -> Dict:
    j = juntar(cols)
    principal = j[0][0] if j else ""
    # si la segunda colonia pesa bastante, se nombran las dos (ruta que abarca dos colonias)
    if len(j) > 1 and j[1][1] >= 0.4 * j[0][1]:
        principal = f"{j[0][0]} / {j[1][0]}"
    return {
        "colonia": principal,
        "colonias": j,
        "pct_con_colonia": round(100.0 * sum(cols.values()) / n_dirs, 1) if n_dirs else 0.0,
        "cps": [c for c, _ in cps.most_common(3)],
    }
