#!/usr/bin/env python3
"""
Lo usa la computadora que NO entrena (por ejemplo, la del asesor).
Toma de la carpeta compartida los resultados más recientes (modelos, historial y tableros)
y los copia a este proyecto. Lo llama INICIAR_OPTIMIZADOR.bat antes de abrir la app.

La primera vez pregunta dónde está la carpeta compartida y lo guarda en origen_datos.txt.
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ML = ROOT / "backend" / "ml_rutas"
CONFIG = ROOT / "origen_datos.txt"
LOCAL_VER = ML / "store" / "version_datos.json"


def origen() -> Path | None:
    if CONFIG.exists():
        t = CONFIG.read_text(encoding="utf-8").strip().strip('"')
        if t:
            return Path(t)
    if not sys.stdin or not sys.stdin.isatty():
        return None
    print("¿Dónde está la carpeta compartida CFE_Optimizador_Publicado en esta computadora?")
    print(r'  Ejemplo: G:\Mi unidad\CFE_Optimizador_Publicado')
    t = input("Ruta: ").strip().strip('"')
    if not t:
        return None
    CONFIG.write_text(t, encoding="utf-8")
    return Path(t)


def main() -> int:
    src = origen()
    if src is None:
        print("ℹ️  Sin carpeta compartida configurada: se usan los datos que ya hay.")
        return 0
    vfile = src / "version.json"
    if not vfile.exists():
        print(f"⚠️  No encuentro {vfile}. ¿Está abierto Google Drive y sincronizada la carpeta?")
        print("    Se usan los datos que ya hay en esta computadora.")
        return 0
    remota = json.loads(vfile.read_text(encoding="utf-8"))
    local = json.loads(LOCAL_VER.read_text(encoding="utf-8")) if LOCAL_VER.exists() else {}
    if str(remota.get("version", "")) <= str(local.get("version", "")):
        print(f"✅ Datos al día (versión del {local.get('publicado', '?')}).")
        return 0
    print(f"⬇️  Actualizando datos a la versión del {remota.get('publicado')}…")
    (ML / "store").mkdir(parents=True, exist_ok=True)
    for f in (src / "store").glob("*"):
        shutil.copy2(f, ML / "store" / f.name)
    for f in (src / "frontend").glob("*.json"):
        shutil.copy2(f, ROOT / "frontend" / f.name)
    if (src / "models").exists():
        if (ML / "models").exists():
            shutil.rmtree(ML / "models")
        shutil.copytree(src / "models", ML / "models")
    LOCAL_VER.write_text(json.dumps(remota, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"✅ Listo: {remota.get('rutas', '?')} rutas en el historial.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
