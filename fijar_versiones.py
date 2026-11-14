#!/usr/bin/env python3
"""Escribe requirements_fijo.txt con las versiones EXACTAS de esta computadora (la que entrena).
Así la otra computadora instala las mismas y los modelos abren sin errores.
Correr una vez (y de nuevo si actualizas librerías):   python fijar_versiones.py"""
import sys
from importlib import metadata
from pathlib import Path

PAQUETES = ["fastapi", "uvicorn", "requests", "ortools", "pydantic", "pandas", "numpy", "scikit-learn",
            "joblib", "openpyxl", "xlrd", "lxml", "beautifulsoup4", "scipy"]
lineas = [f"# Python {sys.version.split()[0]} (instale la misma versión en la otra computadora)"]
for p in PAQUETES:
    try:
        lineas.append(f"{p}=={metadata.version(p)}")
    except metadata.PackageNotFoundError:
        lineas.append(p)
out = Path(__file__).resolve().parent / "requirements_fijo.txt"
out.write_text("\n".join(lineas) + "\n", encoding="utf-8")
print(out.read_text(encoding="utf-8"))
print(f"✅ Guardado en {out}")
