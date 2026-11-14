#!/usr/bin/env python3
"""
CFE Valles — Anomalías reincidentes (RPU + anomalía en 2+ ciclos).

Uso:
  # Tras tener Detallados en historial/ (o tras ingest):
  python anomalias_reincidentes.py

  # Solo un archivo (agrega a la base):
  python anomalias_reincidentes.py --file historial/Detallado_DU07A-2001-202608.xls.xlsx

Salida:
  store/anomalias_reincidentes.json
  store/anomalias.json  (compat: lista "repetidas")
"""

from __future__ import annotations

import argparse
import json
import re
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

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

# Anomalías "vacías" (no cuentan como incidente)
EMPTY_ANOM = {"", "-", "—", "N/A", "NA", "SIN ANOMALIA", "NINGUNA", "NONE", "NULL"}


def normalize_anom(raw: Any) -> str:
    s = ("" if raw is None else str(raw)).strip().upper()
    s = re.sub(r"\s+", " ", s)
    if s in EMPTY_ANOM:
        return ""
    return s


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


def detect_ciclo_from_name(name: str) -> str:
    """YYYYMM si aparece en el nombre; si no, 'unknown'."""
    m = re.search(r"(20\d{2})(0[1-9]|1[0-2])", str(name))
    if m:
        return m.group(1) + m.group(2)
    return "unknown"


def _read_excel_any(path: Path, **kwargs):
    """Lee .xlsx (openpyxl) o .xls binario (xlrd)."""
    last = None
    engines = []
    suffix = path.suffix.lower()
    if suffix == ".xls":
        engines = ["xlrd", "openpyxl", None]
    else:
        engines = ["openpyxl", "xlrd", None]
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


def find_header_row(path: Path) -> int:
    raw = _read_excel_any(path, header=None, nrows=20)
    keys = ("RPU", "ANOMALIA", "LATITUD", "LONGITUD", "FECHA")
    for i in range(len(raw)):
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


def extract_from_file(path: Path) -> List[Dict[str, Any]]:
    """Lista de {rpu, anomalia, tarea, ciclo, source, fecha} con anomalía no vacía."""
    hdr = find_header_row(path)
    df = _read_excel_any(path, header=hdr)
    df.columns = [str(c).strip() for c in df.columns]
    cm = col_map(df.columns)
    if not cm["RPU"]:
        print(f"  ⚠️ Sin columna RPU: {path.name}")
        return []

    tarea = detect_tarea_from_name(path.name)
    ciclo = detect_ciclo_from_name(path.name)
    rows: List[Dict[str, Any]] = []

    for _, r in df.iterrows():
        rpu = normalize_rpu(r.get(cm["RPU"]))
        if not rpu or rpu.lower() == "nan":
            continue
        anom = ""
        if cm["ANOMALIA"]:
            anom = normalize_anom(r.get(cm["ANOMALIA"]))
        if not anom:
            continue
        t = tarea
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
        rows.append({
            "rpu": rpu,
            "anomalia": anom,
            "tarea": t or "?",
            "ciclo": ciclo,
            "source": path.name,
            "fecha": fecha,
        })
    return rows


def build_index(all_rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Index:
      by_key: "RPU||ANOMALIA" -> lista de apariciones {tarea, ciclo, source, fecha}
      reincidentes: las que tienen >= 2 ciclos distintos
    """
    by_key: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in all_rows:
        key = f"{row['rpu']}||{row['anomalia']}"
        by_key[key].append({
            "tarea": row["tarea"],
            "ciclo": row["ciclo"],
            "source": row["source"],
            "fecha": row.get("fecha"),
        })

    # dedup apariciones por (ciclo, source)
    reincidentes = []
    for key, apps in by_key.items():
        seen = set()
        uniq = []
        for a in apps:
            sig = (a["ciclo"], a["source"])
            if sig in seen:
                continue
            seen.add(sig)
            uniq.append(a)
        ciclos = sorted({a["ciclo"] for a in uniq if a["ciclo"] != "unknown"})
        if len(uniq) < 2 and len(ciclos) < 2:
            # al menos 2 fuentes o 2 ciclos
            if len(uniq) < 2:
                continue
        if len(uniq) < 2:
            continue
        rpu, anom = key.split("||", 1)
        tareas = sorted({a["tarea"] for a in uniq})
        reincidentes.append({
            "rpu": rpu,
            "anomalia": anom,
            "n_apariciones": len(uniq),
            "n_ciclos": len(ciclos) if ciclos else len(uniq),
            "ciclos": ciclos if ciclos else sorted({a["ciclo"] for a in uniq}),
            "tareas": tareas,
            "sources": [a["source"] for a in uniq],
            "detalle": uniq,
            "alerta": f"REINCIDENTE: {anom} en {len(uniq)} ciclos/archivos",
        })

    reincidentes.sort(key=lambda x: (-x["n_apariciones"], x["rpu"]))

    # índice rápido por RPU
    by_rpu: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for item in reincidentes:
        by_rpu[item["rpu"]].append({
            "anomalia": item["anomalia"],
            "n_apariciones": item["n_apariciones"],
            "ciclos": item["ciclos"],
            "tareas": item["tareas"],
            "alerta": item["alerta"],
        })

    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "n_reincidentes": len(reincidentes),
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


def main():
    parser = argparse.ArgumentParser(description="Construir alertas de anomalías reincidentes")
    parser.add_argument("--input", type=str, default=None, help="Carpeta Detallados (default: Drive)")
    parser.add_argument("--file", type=str, default=None)
    parser.add_argument("--local", action="store_true", help="Usar historial/ local")
    args = parser.parse_args()

    files: List[Path] = []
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

    all_rows: List[Dict[str, Any]] = []
    for f in files:
        print(f"📥 {f.name}")
        try:
            rows = extract_from_file(f)
        except Exception as e:
            print(f"  ⚠️ Omitido {f.name}: {e}")
            continue
        print(f"   anomalías no vacías: {len(rows)}")
        all_rows.extend(rows)

    index = build_index(all_rows)
    out_path = STORE_DIR / "anomalias_reincidentes.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(index, f, ensure_ascii=False, indent=2)

    # Compat con anomalias.json anterior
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
    with open(STORE_DIR / "anomalias.json", "w", encoding="utf-8") as f:
        json.dump(legacy, f, ensure_ascii=False, indent=2)

    print(f"\n✅ Reincidentes: {index['n_reincidentes']} → {out_path}")
    for x in index["reincidentes"][:15]:
        print(f"   • {x['rpu']} | {x['anomalia']} | ciclos={x['ciclos']} | n={x['n_apariciones']}")
    if index["n_reincidentes"] > 15:
        print(f"   … y {index['n_reincidentes'] - 15} más")


if __name__ == "__main__":
    main()
