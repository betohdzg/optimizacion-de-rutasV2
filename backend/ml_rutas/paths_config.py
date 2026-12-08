#!/usr/bin/env python3
r"""
Rutas del proyecto CFE Valles — Detallados en Google Drive (sin copiar al repo).

Estructura en Drive (desde 2026-12):

    G:\Mi unidad\CFE_Valles_Detallados\
        Comercial\   valles\  santos\  Tamazunchale\  mensuales\  (otras agencias…)
                     → optimizador de rutas, productividad, anomalías, refoleo
        medicion\    valles\  santos\  …
                     → Argos · Medición (consumo cero)

Los nombres de carpeta se buscan SIN importar mayúsculas ("Comercial" = "comercial").
Una agencia nueva es solo otra subcarpeta: se toma sola.
Las carpetas sueltas en la raíz (p. ej. una "Valles" vieja) se ignoran.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import List

BASE_DIR = Path(__file__).resolve().parent
STORE_DIR = BASE_DIR / "store"
MODELS_DIR = BASE_DIR / "models"
HISTORIAL_DIR = BASE_DIR / "historial"  # legado opcional

# ── Dónde viven los datos (2026-12-05) ──
# Se pueden tener en Google Drive (como siempre) o en el OneDrive de CFE.
# Orden: variable CFE_DRIVE_RAIZ  >  %LOCALAPPDATA%\CFE_Valles\carpetas.json  >  Google Drive (G:).
# carpetas.json lo escribe CONFIGURAR_CARPETAS.bat (en la carpeta de Argos) y lo leen Argos y el
# Optimizador por igual:  {"detallados": "...\\CFE_Valles_Datos\\Detallados",
#                          "publicado":  "...\\CFE_Valles_Datos\\Publicado"}
DETALLADOS_DEFAULT = Path(r"G:\Mi unidad\CFE_Valles_Detallados")
PUBLICADO_DEFAULT = Path(r"G:\Mi unidad\CFE_Optimizador_Publicado")
CARPETAS_JSON = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "CFE_Valles" / "carpetas.json"


def carpetas_usuario() -> dict:
    """Lo que dice carpetas.json (vacío si no existe o está mal escrito)."""
    try:
        import json
        d = json.loads(CARPETAS_JSON.read_text(encoding="utf-8"))
        return {k: str(v).strip().strip('"') for k, v in d.items() if v} if isinstance(d, dict) else {}
    except Exception:
        return {}


def carpeta_publicado() -> Path | None:
    """Carpeta compartida de los resultados publicados, si está configurada en carpetas.json."""
    p = carpetas_usuario().get("publicado")
    return Path(p) if p else None


DRIVE_RAIZ = Path(os.environ.get("CFE_DRIVE_RAIZ") or carpetas_usuario().get("detallados") or DETALLADOS_DEFAULT)
AREA_COMERCIAL = "Comercial"
AREA_MEDICION = "medicion"

STORE_DIR.mkdir(parents=True, exist_ok=True)
MODELS_DIR.mkdir(parents=True, exist_ok=True)


def carpeta_area(area: str, raiz: Path | None = None) -> Path:
    """Subcarpeta del área (Comercial / medicion) sin importar mayúsculas."""
    raiz = Path(raiz or DRIVE_RAIZ)
    try:
        for d in raiz.iterdir():
            if d.is_dir() and d.name.lower() == area.lower():
                return d
    except OSError:
        pass
    return raiz / area


# Carpeta de Detallados del optimizador (Comercial). Se conserva el nombre por compatibilidad.
DRIVE_DETALLADOS = carpeta_area(AREA_COMERCIAL)


def resolve_detallados_root(explicit: str | None = None, force_local: bool = False) -> Path:
    """Carpeta raíz donde están los Detallado_*.xlsx de Comercial."""
    if explicit:
        return Path(explicit)   # si es la raíz de Drive, collect_detallado_files usa su carpeta Comercial
    if force_local:
        return HISTORIAL_DIR
    if DRIVE_DETALLADOS.exists():
        return DRIVE_DETALLADOS
    if HISTORIAL_DIR.exists() and any(HISTORIAL_DIR.glob("*.xls*")):
        print("")
        print("!" * 70)
        print(f"⚠️  NO SE ENCONTRÓ LA CARPETA DE DETALLADOS: {DRIVE_DETALLADOS}")
        print("    Se usará la copia local 'historial', que puede estar INCOMPLETA.")
        print("    Abre Google Drive / OneDrive y espera a que termine de sincronizar (o corre CONFIGURAR_CARPETAS.bat),")
        print("    o indica la carpeta con --input \"H:\\Mi unidad\\CFE_Valles_Detallados\\Comercial\".")
        print("!" * 70)
        import sys
        if not sys.stdin or not sys.stdin.isatty():
            return HISTORIAL_DIR   # corrida programada / con salida a log: no se puede preguntar
        try:
            r = input("¿Continuar de todos modos con 'historial'? (s/N): ").strip().lower()
        except EOFError:
            r = "s"
        if r not in ("s", "si", "sí", "y", "yes"):
            raise SystemExit("Cancelado: abre Google Drive / OneDrive y vuelve a correr.")
        return HISTORIAL_DIR
    return DRIVE_DETALLADOS  # mensaje de error lo da el caller


def _es_detallado(p: Path) -> bool:
    n = p.name
    if p.suffix.lower() not in (".xlsx", ".xls"):
        return False
    if n.startswith("~$") or " (1)" in n:     # temporales de Excel y copias duplicadas
        return False
    return True


def collect_detallado_files(root: Path | None = None) -> List[Path]:
    """
    Lista los Excel Detallado de root (recursivo: una subcarpeta por agencia).
    Si root es la raíz de Drive, solo mira Comercial (ignora carpetas sueltas).
    Un mismo nombre en dos carpetas cuenta una sola vez.
    """
    root = Path(root) if root else resolve_detallados_root()
    if not root.exists():
        return []
    try:
        if DRIVE_RAIZ.exists() and root.resolve() == DRIVE_RAIZ.resolve():
            root = carpeta_area(AREA_COMERCIAL, root)
    except OSError:
        pass
    uniq = {}
    for p in root.rglob("*"):
        if not _es_detallado(p) or not p.is_file():
            continue
        uniq.setdefault(p.name.lower(), p)
    return sorted(uniq.values(), key=lambda p: p.name.lower())
