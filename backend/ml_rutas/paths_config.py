#!/usr/bin/env python3
"""Rutas del proyecto CFE Valles — Detallados en Google Drive (sin copiar al repo)."""
from __future__ import annotations

from pathlib import Path
from typing import List

BASE_DIR = Path(__file__).resolve().parent
STORE_DIR = BASE_DIR / "store"
MODELS_DIR = BASE_DIR / "models"
HISTORIAL_DIR = BASE_DIR / "historial"  # legado opcional

# Google Drive para escritorio (Windows)
DRIVE_DETALLADOS = Path(r"G:\Mi unidad\CFE_Valles_Detallados")

STORE_DIR.mkdir(parents=True, exist_ok=True)
MODELS_DIR.mkdir(parents=True, exist_ok=True)


def resolve_detallados_root(explicit: str | None = None, force_local: bool = False) -> Path:
    """Carpeta raíz donde están los Detallado_*.xlsx."""
    if explicit:
        return Path(explicit)
    if force_local:
        return HISTORIAL_DIR
    if DRIVE_DETALLADOS.exists():
        return DRIVE_DETALLADOS
    if HISTORIAL_DIR.exists() and any(HISTORIAL_DIR.glob("*.xls*")):
        print("")
        print("!" * 70)
        print(f"⚠️  NO SE ENCONTRÓ GOOGLE DRIVE: {DRIVE_DETALLADOS}")
        print("    Se usará la copia local 'historial', que puede estar INCOMPLETA")
        print("    (por ejemplo, sin Santos ni Tamazunchale).")
        print("    Abre Google Drive para escritorio y espera a que aparezca la unidad G:,")
        print("    o indica la carpeta con --input \"H:\\Mi unidad\\CFE_Valles_Detallados\".")
        print("!" * 70)
        import sys
        if not sys.stdin or not sys.stdin.isatty():
            return HISTORIAL_DIR   # corrida programada / con salida a log: no se puede preguntar
        try:
            r = input("¿Continuar de todos modos con 'historial'? (s/N): ").strip().lower()
        except EOFError:
            r = "s"
        if r not in ("s", "si", "sí", "y", "yes"):
            raise SystemExit("Cancelado: abre Google Drive y vuelve a correr.")
        return HISTORIAL_DIR
    return DRIVE_DETALLADOS  # mensaje de error lo da el caller


def collect_detallado_files(root: Path | None = None) -> List[Path]:
    """Lista Excel Detallado en Drive (o root) recursivo. Omite duplicados '(1)'."""
    root = root or resolve_detallados_root()
    if not root.exists():
        return []
    patterns = ("*.xlsx", "*.xls", "*.XLSX", "*.XLS")
    found: List[Path] = []
    for pat in patterns:
        found.extend(root.glob(pat))
        found.extend(root.rglob(pat))
    uniq = {}
    for p in found:
        name = p.name
        if " (1)." in name or " (1)" in name:
            continue
        key = name.lower()
        if key not in uniq:
            uniq[key] = p
    return sorted(uniq.values(), key=lambda p: p.name.lower())
