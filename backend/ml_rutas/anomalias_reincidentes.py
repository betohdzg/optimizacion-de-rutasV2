#!/usr/bin/env python3
"""
CFE Valles — Anomalías reincidentes por RACHA DE CICLOS CONSECUTIVOS.

Regla (desde 2026-11-28):
  Una anomalía de un servicio (RPU) es reincidente solo si aparece en ciclos
  CONSECUTIVOS de lectura y la racha sigue vigente en el ciclo más reciente
  de su ruta. Si en un ciclo intermedio el servicio se leyó SIN esa anomalía,
  la racha se reinicia (lo anterior ya se atendió) y solo cuenta la racha actual.

    May ✔  Jul ✔  Sep ✔  -> reincidente (3 ciclos)
    May ✔  Jul ✘  Sep ✔  -> NO reincidente (Jul limpio reinicia)
    May ✔  Jul ✔  Sep ✘  -> NO reincidente (ya se atendió)

  "Consecutivo" = el siguiente ciclo de la ruta (bimestral: +2 meses; las rutas
  mensuales: +1 mes). La cadencia se deduce de los Detallados de cada grupo de
  ruta (zona + 2 primeros dígitos de la ruta, p. ej. DU07A-13xx), porque un
  servicio puede cambiar entre 1301/1303/1304 de un ciclo a otro.

  Si en un ciclo esperado NO hay lectura del servicio, la racha NO se rompe a
  ciegas: se anota como hueco ("sin_detallado" si falta el archivo de ese
  ciclo para el grupo; "sin_lectura" si hay archivos pero el RPU no viene) y
  se reporta. Más de 2 huecos seguidos sí cortan la racha (sin evidencia).

  Las variantes "SERVICIO SIN USO | CAUSA CC:..." se agrupan por la anomalía
  base (texto antes de "|").

Uso:
  python anomalias_reincidentes.py                 # Drive (o historial/)
  python anomalias_reincidentes.py --local         # solo historial/
  python anomalias_reincidentes.py --out C:\\tmp    # escribir en otra carpeta

Salida (en store/ o --out):
  anomalias_reincidentes.json
  anomalias.json                    (compat: lista "repetidas")
  anomalias_reincidentes_reporte.txt
"""

from __future__ import annotations

import argparse
import json
import re
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import pandas as pd

from paths_config import (
    BASE_DIR,
    STORE_DIR,
    HISTORIAL_DIR,
    DRIVE_DETALLADOS,
    resolve_detallados_root,
    collect_detallado_files,
)
STORE_DIR.mkdir(parents=True, exist_ok=True)
import cache_archivos as _reg  # registro de Detallados ya procesados

# Anomalías "vacías" (no cuentan como incidente)
EMPTY_ANOM = {"", "-", "—", "N/A", "NA", "NAN", "SIN ANOMALIA", "NINGUNA", "NONE", "NULL"}

MESES = ["Ene", "Feb", "Mar", "Abr", "May", "Jun", "Jul", "Ago", "Sep", "Oct", "Nov", "Dic"]
MAX_HUECOS_SEGUIDOS = 2


def normalize_anom(raw: Any) -> str:
    s = ("" if raw is None else str(raw)).strip().upper()
    s = re.sub(r"\s+", " ", s)
    if s in EMPTY_ANOM:
        return ""
    return s


def base_anom(full: str) -> str:
    """'SERVICIO SIN USO | CAUSA CC:CASA VACIA' -> 'SERVICIO SIN USO'."""
    return full.split("|")[0].strip() or full


def normalize_rpu(raw: Any) -> str:
    s = ("" if raw is None else str(raw)).strip()
    # quitar .0 de excel
    if re.match(r"^\d+\.0$", s):
        s = s[:-2]
    return s


def detect_tarea_from_name(name: str) -> Optional[str]:
    s = str(name)
    m = re.search(r"DU\d+[A-Z]?[-_](\d{3,5})[-_]", s, re.I)
    if m:
        return m.group(1)
    m = re.search(r"[-_](\d{4})[-_]", s)
    if m:
        return m.group(1)
    m = re.search(r"\b(20\d{2}|11\d{2}|13\d{2}|34\d{2}|17\d{2}|78\d{2})\b", s)
    return m.group(1) if m else None


def detect_zona_from_name(name: str) -> str:
    m = re.search(r"(DU\d+[A-Z]?)", str(name), re.I)
    return m.group(1).upper() if m else "?"


def detect_ciclo_from_name(name: str) -> str:
    """YYYYMM si aparece en el nombre; si no, 'unknown'."""
    m = re.search(r"(20\d{2})(0[1-9]|1[0-2])", str(name))
    if m:
        return m.group(1) + m.group(2)
    return "unknown"


def ciclo_idx(ciclo: str) -> int:
    return int(ciclo[:4]) * 12 + int(ciclo[4:6]) - 1


def idx_ciclo(i: int) -> str:
    return f"{i // 12:04d}{i % 12 + 1:02d}"


def ciclo_lbl(ciclo: str) -> str:
    try:
        return f"{MESES[int(ciclo[4:6]) - 1]} {ciclo[2:4]}"
    except Exception:
        return ciclo


def grupo_de(zona: str, ruta: Optional[str]) -> str:
    r = (ruta or "")
    return f"{zona}-{r[:2]}xx" if len(r) >= 3 else f"{zona}-{r or '?'}"


def _read_excel_any(path: Path, **kwargs):
    """Lee .xlsx (openpyxl) o .xls binario (xlrd)."""
    last = None
    suffix = path.suffix.lower()
    engines = ["xlrd", "openpyxl", None] if suffix == ".xls" else ["openpyxl", "xlrd", None]
    for eng in engines:
        try:
            kw = dict(kwargs)
            if eng is not None:
                kw["engine"] = eng
            return pd.read_excel(path, **kw)
        except Exception as e:
            last = e
            continue
    raise last if last else ValueError(f"No se pudo leer {path.name}")


def find_header_row(raw: pd.DataFrame) -> int:
    keys = ("RPU", "ANOMALIA", "LATITUD", "LONGITUD", "FECHA")
    for i in range(min(20, len(raw))):
        row = " ".join(str(x).upper() for x in raw.iloc[i].tolist())
        hits = sum(1 for k in keys if k in row)
        if hits >= 2:
            return i
    return 0


def col_map(columns) -> Dict[str, Optional[str]]:
    norm = {c: re.sub(r"[^A-Z0-9]", "", str(c).upper()) for c in columns}
    want = {
        "RPU": ["RPU", "CUENTARPU", "RPUCUENTA", "NORPU"],
        "ANOMALIA": ["ANOMALIA", "ANOMALIAS", "ANOM"],
        "FECHAHORA": ["FECHAHORA", "FECHA", "HORA", "TIMESTAMP", "FECHA_HORA"],
        "TAREA": ["TAREA", "RUTA", "CICLO", "NUMERORUTA"],
    }
    out: Dict[str, Optional[str]] = {k: None for k in want}
    for canon, aliases in want.items():
        for orig, n in norm.items():
            if n in aliases or any(a in n for a in aliases):
                out[canon] = orig
                break
    return out


def extract_from_file(path: Path) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """
    Devuelve (meta, filas). filas incluye TODOS los RPU leídos en el archivo,
    con anomalia="" cuando se leyó sin anomalía (eso es lo que rompe la racha).
    """
    raw = _read_excel_any(path, header=None)
    hdr = find_header_row(raw)
    df = raw.iloc[hdr + 1:].copy()
    df.columns = [str(c).strip() for c in raw.iloc[hdr].tolist()]
    cm = col_map(df.columns)
    meta = {
        "source": path.name,
        "zona": detect_zona_from_name(path.name),
        "ruta": detect_tarea_from_name(path.name),
        "ciclo": detect_ciclo_from_name(path.name),
    }
    meta["grupo"] = grupo_de(meta["zona"], meta["ruta"])
    if not cm["RPU"]:
        print(f"  ⚠️ Sin columna RPU: {path.name}")
        return meta, []

    rows: List[Dict[str, Any]] = []
    for _, r in df.iterrows():
        rpu = normalize_rpu(r.get(cm["RPU"]))
        if not rpu or rpu.lower() == "nan" or not re.search(r"\d", rpu):
            continue
        anom = normalize_anom(r.get(cm["ANOMALIA"])) if cm["ANOMALIA"] else ""
        item = {"rpu": rpu, "anomalia": anom}
        if anom:
            t = meta["ruta"]
            if cm["TAREA"] and r.get(cm["TAREA"]) is not None:
                tt = str(r.get(cm["TAREA"])).strip()
                if tt and tt.lower() != "nan":
                    t = re.sub(r"\D", "", tt) or t
            fecha = None
            if cm["FECHAHORA"]:
                try:
                    fecha = str(pd.to_datetime(r.get(cm["FECHAHORA"]), errors="coerce"))
                except Exception:
                    fecha = None
            item.update({"tarea": t or "?", "fecha": fecha})
        rows.append(item)
    return meta, rows


def build_index(metas: List[Dict[str, Any]], rows_by_file: List[List[Dict[str, Any]]]) -> Dict[str, Any]:
    # --- inventario de Detallados por grupo de ruta ---
    g_cycles: Dict[str, Set[int]] = defaultdict(set)
    sin_ciclo: List[str] = []
    for m in metas:
        if m["ciclo"] == "unknown":
            sin_ciclo.append(m["source"])
            continue
        g_cycles[m["grupo"]].add(ciclo_idx(m["ciclo"]))

    g_cad: Dict[str, int] = {}
    g_faltan: Dict[str, List[str]] = {}
    for g, cs in g_cycles.items():
        s = sorted(cs)
        diffs = [b - a for a, b in zip(s, s[1:]) if b > a]
        cad = 1 if (diffs and min(diffs) == 1) else 2
        g_cad[g] = cad
        falt = [idx_ciclo(c) for c in range(s[0], s[-1] + 1, cad) if c not in cs]
        if falt:
            g_faltan[g] = falt

    # --- lecturas por RPU ---
    # reads[rpu][cidx] = set(anomalías base)   (set vacío = leído sin anomalía)
    reads: Dict[str, Dict[int, Set[str]]] = defaultdict(lambda: defaultdict(set))
    last_grp: Dict[str, Tuple[int, str]] = {}
    det: Dict[Tuple[str, str, int], List[Dict[str, Any]]] = defaultdict(list)
    for m, rows in zip(metas, rows_by_file):
        if m["ciclo"] == "unknown":
            continue
        c = ciclo_idx(m["ciclo"])
        for row in rows:
            rpu = row["rpu"]
            rs = reads[rpu][c]
            if rpu not in last_grp or c >= last_grp[rpu][0]:
                last_grp[rpu] = (c, m["grupo"])
            if row["anomalia"]:
                b = base_anom(row["anomalia"])
                rs.add(b)
                det[(rpu, b, c)].append({
                    "tarea": row.get("tarea") or m["ruta"] or "?",
                    "ruta": m["ruta"],
                    "ciclo": m["ciclo"],
                    "source": m["source"],
                    "anomalia_completa": row["anomalia"],
                    "fecha": row.get("fecha"),
                })

    reincidentes = []
    n_cortadas = 0
    for rpu, rd in reads.items():
        cand: Dict[str, int] = defaultdict(int)
        for c, anoms in rd.items():
            for a in anoms:
                cand[a] += 1
        cand = {a: n for a, n in cand.items() if n >= 2}
        if not cand:
            continue
        grp = last_grp[rpu][1]
        gcs = g_cycles.get(grp, set())
        cad = g_cad.get(grp, 2)
        end = max(gcs) if gcs else max(rd)
        first = min(rd)
        for anom in cand:
            streak: List[int] = []
            huecos: List[Tuple[int, str]] = []
            pend: List[Tuple[int, str]] = []
            seguidos = 0
            c = end
            while c >= first:
                if c in rd:
                    if anom in rd[c]:
                        streak.append(c)
                        huecos.extend(pend)
                        pend, seguidos = [], 0
                    else:
                        break
                else:
                    pend.append((c, "sin_lectura" if c in gcs else "sin_detallado"))
                    seguidos += 1
                    if seguidos > MAX_HUECOS_SEGUIDOS:
                        break
                c -= cad
            if len(streak) < 2:
                n_cortadas += 1
                continue
            ciclos = [idx_ciclo(x) for x in sorted(streak)]
            hue = [{"ciclo": idx_ciclo(x), "motivo": mo} for x, mo in sorted(huecos)]
            detalle = []
            for x in sorted(streak):
                detalle.extend(det.get((rpu, anom, x), []))
            rutas = sorted({d["ruta"] for d in detalle if d.get("ruta")})
            tareas = sorted({str(d["tarea"]) for d in detalle} | set(rutas))
            lbls = ", ".join(ciclo_lbl(x) for x in ciclos)
            alerta = f"REINCIDENTE: {anom} en {len(ciclos)} ciclos consecutivos ({lbls})"
            if hue:
                faltan = [ciclo_lbl(h["ciclo"]) for h in hue]
                alerta += f" — sin Detallado/lectura de {', '.join(faltan)}, no se pudo confirmar"
            reincidentes.append({
                "rpu": rpu,
                "anomalia": anom,
                "n_apariciones": len(ciclos),
                "n_ciclos": len(ciclos),
                "ciclos": ciclos,
                "racha_desde": ciclos[0],
                "racha_hasta": ciclos[-1],
                "ultimo_ciclo_ruta": idx_ciclo(end),
                "grupo_ruta": grp,
                "huecos": hue,
                "tareas": tareas,
                "rutas": rutas,
                "sources": [d["source"] for d in detalle],
                "detalle": detalle,
                "alerta": alerta,
            })

    reincidentes.sort(key=lambda x: (-x["n_apariciones"], x["rpu"]))

    by_rpu: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for item in reincidentes:
        by_rpu[item["rpu"]].append({
            "anomalia": item["anomalia"],
            "n_apariciones": item["n_apariciones"],
            "ciclos": item["ciclos"],
            "huecos": item["huecos"],
            "tareas": item["tareas"],
            "alerta": item["alerta"],
        })
    for lst in by_rpu.values():
        lst.sort(key=lambda a: -a["n_apariciones"])

    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "regla": "racha de ciclos consecutivos vigente en el último ciclo de la ruta",
        "n_reincidentes": len(reincidentes),
        "n_con_huecos": sum(1 for x in reincidentes if x["huecos"]),
        "n_descartadas_por_racha_rota": n_cortadas,
        "detallados_faltantes": g_faltan,
        "archivos_sin_ciclo": sin_ciclo,
        "reincidentes": reincidentes,
        "by_rpu": dict(by_rpu),
    }


def lookup_rpu(index: Dict[str, Any], rpu: str) -> List[Dict[str, Any]]:
    rpu = normalize_rpu(rpu)
    return list(index.get("by_rpu", {}).get(rpu, []))


def lookup_many(index: Dict[str, Any], rpus: List[str]) -> Dict[str, List[Dict[str, Any]]]:
    out = {}
    for r in rpus:
        hits = lookup_rpu(index, r)
        if hits:
            out[normalize_rpu(r)] = hits
    return out


def write_report(index: Dict[str, Any], path: Path, n_files: int, omitidos: List[str]) -> None:
    L = []
    L.append(f"Anomalías reincidentes — {index['generated_at']}")
    L.append(f"Regla: {index['regla']}")
    L.append(f"Detallados leídos: {n_files}   omitidos por error: {len(omitidos)}")
    L.append(f"Reincidentes: {index['n_reincidentes']}   (con huecos sin confirmar: {index['n_con_huecos']})")
    L.append(f"Descartadas porque la racha se rompió o ya se atendió: {index['n_descartadas_por_racha_rota']}")
    L.append("")
    L.append("DETALLADOS FALTANTES (ciclo esperado sin archivo en ese grupo de ruta):")
    if index["detallados_faltantes"]:
        for g, cs in sorted(index["detallados_faltantes"].items()):
            L.append(f"  {g}: {', '.join(ciclo_lbl(c) for c in cs)}")
    else:
        L.append("  (ninguno)")
    if index["archivos_sin_ciclo"]:
        L.append("")
        L.append("Archivos sin ciclo YYYYMM en el nombre (no entran al cálculo):")
        for s in index["archivos_sin_ciclo"]:
            L.append(f"  {s}")
    if omitidos:
        L.append("")
        L.append("Archivos omitidos:")
        L.extend(f"  {s}" for s in omitidos)
    L.append("")
    L.append("REINCIDENTES CON HUECOS (la racha se mantuvo pero falta evidencia de algún ciclo):")
    for x in index["reincidentes"]:
        if x["huecos"]:
            h = ", ".join(f"{ciclo_lbl(y['ciclo'])} ({y['motivo']})" for y in x["huecos"])
            L.append(f"  {x['rpu']} | {x['anomalia']} | {', '.join(ciclo_lbl(c) for c in x['ciclos'])} | huecos: {h}")
    path.write_text("\n".join(L) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description="Construir alertas de anomalías reincidentes")
    parser.add_argument("--input", type=str, default=None, help="Carpeta Detallados (default: Drive)")
    parser.add_argument("--file", type=str, default=None, help="(solo prueba) un archivo")
    parser.add_argument("--local", action="store_true", help="Usar historial/ local")
    parser.add_argument("--out", type=str, default=None, help="Carpeta de salida (default: store/)")
    args = parser.parse_args()

    if args.file:
        files = [Path(args.file)]
    else:
        root = resolve_detallados_root(explicit=args.input, force_local=bool(args.local))
        print(f"📂 Leyendo Detallados desde: {root}")
        files = collect_detallado_files(root)

    if not files:
        print("No hay archivos Detallado.")
        print(f"  Drive esperado: {DRIVE_DETALLADOS}")
        return

    metas, rows_by_file, omitidos = [], [], []
    for i, f in enumerate(files, 1):
        try:
            meta, rows = _reg.por_archivo("anomalias", f, extract_from_file, ver=1)
        except Exception as e:
            print(f"  ⚠️ Omitido {f.name}: {e}")
            omitidos.append(f"{f.name}: {e}")
            continue
        metas.append(meta)
        rows_by_file.append(rows)
        if i % 200 == 0 or i == len(files):
            print(f"📥 {i}/{len(files)} archivos revisados")

    print(f"📥 Anomalías: {_reg.resumen('anomalias')}")
    if not args.file:
        _reg.podar("anomalias", files)
    index = build_index(metas, rows_by_file)
    out_dir = Path(args.out) if args.out else STORE_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "anomalias_reincidentes.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(index, f, ensure_ascii=False, indent=1)

    legacy = {
        "repetidas": [
            {
                "rpu": x["rpu"],
                "anomalia": x["anomalia"],
                "count": x["n_apariciones"],
                "ciclos": x["ciclos"],
                "alerta": x["alerta"],
            }
            for x in index["reincidentes"]
        ],
        "generated_at": index["generated_at"],
    }
    with open(out_dir / "anomalias.json", "w", encoding="utf-8") as f:
        json.dump(legacy, f, ensure_ascii=False, indent=1)

    rep = out_dir / "anomalias_reincidentes_reporte.txt"
    write_report(index, rep, len(metas), omitidos)

    print(f"\n✅ Reincidentes (racha consecutiva vigente): {index['n_reincidentes']} → {out_path}")
    print(f"   Con huecos sin confirmar: {index['n_con_huecos']} | descartadas por racha rota: {index['n_descartadas_por_racha_rota']}")
    if index["detallados_faltantes"]:
        print(f"   ⚠️ Grupos con Detallados faltantes: {len(index['detallados_faltantes'])} (ver {rep.name})")
    for x in index["reincidentes"][:15]:
        print(f"   • {x['rpu']} | {x['anomalia']} | ciclos={x['ciclos']}" + (f" | huecos={len(x['huecos'])}" if x["huecos"] else ""))
    if index["n_reincidentes"] > 15:
        print(f"   … y {index['n_reincidentes'] - 15} más")


if __name__ == "__main__":
    main()
