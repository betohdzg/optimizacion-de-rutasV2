#!/usr/bin/env python3
"""
Publica los resultados entrenados en una carpeta compartida (por ejemplo, una carpeta de
Google Drive compartida solo con el asesor). La otra computadora los toma al iniciar con
actualizar_datos.py. NO publica Detallados: solo lo que la aplicación necesita.

    python publicar.py                      # usa el destino de publicar_destino.txt o el de abajo
    python publicar.py --destino "G:\\Mi unidad\\CFE_Optimizador_Publicado"

Se llama sola al final de auto_entrenar.py cuando el entrenamiento sale bien.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
FRONT = HERE.parent.parent / "frontend"
CONFIG = HERE / "publicar_destino.txt"
DESTINO_DEFAULT = Path(r"G:\Mi unidad\CFE_Optimizador_Publicado")

ARCHIVOS = [  # (origen, nombre dentro de la carpeta publicada)
    *[(HERE / "store" / n, f"store/{n}") for n in
      ("rutas_resumen.json", "anomalias.json", "anomalias_reincidentes.json", "coords_rpu.json", "fraccion_sin_pausas.json",
       "mejores_recorridos.json", "atajos.json")],
    (FRONT / "productividad.json", "frontend/productividad.json"),
    (FRONT / "reasignacion.json", "frontend/reasignacion.json"),
]


def destino_configurado(explicito: str | None = None) -> Path | None:
    if explicito:
        return Path(explicito)
    try:   # carpetas.json (CONFIGURAR_CARPETAS.bat), p. ej. el OneDrive de CFE
        sys.path.insert(0, str(HERE))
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
    return DESTINO_DEFAULT if DESTINO_DEFAULT.parent.exists() else None


def _igual(src: Path, dst: Path) -> bool:
    try:
        a, b = src.stat(), dst.stat()
        return a.st_size == b.st_size and int(a.st_mtime) == int(b.st_mtime)
    except OSError:
        return False


def _copiar_si_cambio(src: Path, dst: Path) -> bool:
    """Copia solo si cambió (tamaño/fecha). Sobrescribe en su lugar: así Drive no manda a la
    Papelera una copia completa en cada publicación (antes se borraban y subían ~200 MB cada vez)."""
    if dst.exists() and _igual(src, dst):
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".subiendo")
    shutil.copy2(src, tmp)
    os.replace(tmp, dst)
    return True


def publicar(destino: Path, log=print) -> bool:
    destino.mkdir(parents=True, exist_ok=True)
    viejo = destino / "_subiendo"          # restos del método anterior
    if viejo.exists():
        shutil.rmtree(viejo, ignore_errors=True)
    n = copiados = 0
    for src, rel in ARCHIVOS:
        if src.exists():
            n += 1
            copiados += _copiar_si_cambio(src, destino / rel)
    models = HERE / "models"
    if models.exists():
        actuales = set()
        for f in models.rglob("*"):
            if f.is_file():
                rel = f.relative_to(models)
                actuales.add(rel)
                copiados += _copiar_si_cambio(f, destino / "models" / rel)
        for f in list((destino / "models").rglob("*")) if (destino / "models").exists() else []:
            if f.is_file() and f.relative_to(destino / "models") not in actuales:
                f.unlink(missing_ok=True)       # modelo que ya no existe
    version = {
        "version": datetime.now().strftime("%Y%m%d%H%M%S"),
        "publicado": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "archivos": n,
    }
    try:
        resumen = json.loads((HERE / "store" / "rutas_resumen.json").read_text(encoding="utf-8"))
        version["rutas"] = len(resumen)
    except Exception:
        pass
    # version.json va al final: la otra PC solo actualiza cuando ya está todo
    (destino / "version.json").write_text(json.dumps(version, ensure_ascii=False, indent=1), encoding="utf-8")
    log(f"📤 Publicado en {destino} (versión {version['version']}, {version.get('rutas', '?')} rutas, "
        f"{copiados} archivo(s) cambiados)")
    return True


def main() -> int:
    ap = argparse.ArgumentParser(description="Publicar resultados entrenados en carpeta compartida")
    ap.add_argument("--destino", default=None)
    a = ap.parse_args()
    d = destino_configurado(a.destino)
    if d is None:
        print("No hay destino. Use --destino o escriba la ruta en publicar_destino.txt")
        return 1
    return 0 if publicar(d) else 1


if __name__ == "__main__":
    sys.exit(main())
