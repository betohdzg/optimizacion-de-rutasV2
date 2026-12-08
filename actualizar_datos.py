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
    try:   # carpetas.json (CONFIGURAR_CARPETAS.bat), p. ej. el OneDrive de CFE: gana sobre origen_datos.txt
        sys.path.insert(0, str(ML))
        from paths_config import carpeta_publicado
        p = carpeta_publicado()
        if p:
            return p
    except Exception:
        pass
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


def es_compu_que_entrena() -> bool:
    """La laptop que entrena tiene los tramos crudos (tramos_features.csv) y la marca del último
    entrenamiento; la carpeta publicada NO trae esos archivos. Esa compu nunca debe bajarse lo
    publicado: lo publicado sale de ella misma y puede ser más viejo que lo que tiene."""
    return (ML / "store" / "tramos_features.csv").exists() or (ML / "ultimo_entrenamiento.txt").exists()


def _reemplazar_carpeta(origen_dir: Path, destino: Path) -> None:
    """Copia archivo por archivo sin borrar la carpeta (en Windows rmtree truena con 'Acceso
    denegado' si la carpeta está abierta o la sincroniza Drive). Primero copia a un temporal y
    luego sustituye, así un error a la mitad no deja la carpeta vacía."""
    destino.mkdir(parents=True, exist_ok=True)
    for f in origen_dir.glob("*"):
        if not f.is_file():
            continue
        tmp = destino / (f.name + ".nuevo")
        shutil.copy2(f, tmp)
        tmp.replace(destino / f.name)


def main() -> int:
    if es_compu_que_entrena() and "--forzar" not in sys.argv:
        print("ℹ️  Esta computadora es la que entrena: se usan sus propios modelos y datos (no se baja lo publicado).")
        return 0
    src = origen()
    if src is None:
        print("ℹ️  Sin carpeta compartida configurada: se usan los datos que ya hay.")
        return 0
    vfile = src / "version.json"
    if not vfile.exists():
        print(f"⚠️  No encuentro {vfile}. ¿Está abierto Google Drive / OneDrive y sincronizada la carpeta?")
        print("    Se usan los datos que ya hay en esta computadora.")
        return 0
    remota = json.loads(vfile.read_text(encoding="utf-8"))
    local = json.loads(LOCAL_VER.read_text(encoding="utf-8")) if LOCAL_VER.exists() else {}
    if str(remota.get("version", "")) <= str(local.get("version", "")):
        print(f"✅ Datos al día (versión del {local.get('publicado', '?')}).")
        return 0
    print(f"⬇️  Actualizando datos a la versión del {remota.get('publicado')}…")
    try:
        _actualizar(src, remota)
    except Exception as e:
        print(f"⚠️  No se pudieron actualizar los datos ({e}). Se usan los que ya hay.")
    return 0


def _actualizar(src: Path, remota: dict) -> None:
    (ML / "store").mkdir(parents=True, exist_ok=True)
    for f in (src / "store").glob("*"):
        shutil.copy2(f, ML / "store" / f.name)
    for f in (src / "frontend").glob("*.json"):
        shutil.copy2(f, ROOT / "frontend" / f.name)
    if (src / "models").exists():
        _reemplazar_carpeta(src / "models", ML / "models")
    LOCAL_VER.write_text(json.dumps(remota, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"✅ Listo: {remota.get('rutas', '?')} rutas en el historial.")


if __name__ == "__main__":
    sys.exit(main())
