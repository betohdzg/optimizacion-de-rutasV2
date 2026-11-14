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
      ("rutas_resumen.json", "anomalias.json", "anomalias_reincidentes.json", "tramos_features.csv",
       "mejores_recorridos.json", "atajos.json")],
    (FRONT / "productividad.json", "frontend/productividad.json"),
    (FRONT / "reasignacion.json", "frontend/reasignacion.json"),
]


def destino_configurado(explicito: str | None = None) -> Path | None:
    if explicito:
        return Path(explicito)
    if CONFIG.exists():
        t = CONFIG.read_text(encoding="utf-8").strip().strip('"')
        if t:
            return Path(t)
    return DESTINO_DEFAULT if DESTINO_DEFAULT.parent.exists() else None


def publicar(destino: Path, log=print) -> bool:
    destino.mkdir(parents=True, exist_ok=True)
    tmp = destino / "_subiendo"
    if tmp.exists():
        shutil.rmtree(tmp)
    (tmp / "store").mkdir(parents=True)
    (tmp / "frontend").mkdir()
    n = 0
    for src, rel in ARCHIVOS:
        if src.exists():
            shutil.copy2(src, tmp / rel)
            n += 1
    models = HERE / "models"
    if models.exists():
        shutil.copytree(models, tmp / "models")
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
    (tmp / "version.json").write_text(json.dumps(version, ensure_ascii=False, indent=1), encoding="utf-8")
    # cambiar de golpe: primero se borra lo viejo y luego se mueve lo nuevo; version.json va al final
    for nombre in ("store", "frontend", "models"):
        if (destino / nombre).exists():
            shutil.rmtree(destino / nombre)
        if (tmp / nombre).exists():
            shutil.move(str(tmp / nombre), str(destino / nombre))
    shutil.move(str(tmp / "version.json"), str(destino / "version.json"))
    shutil.rmtree(tmp, ignore_errors=True)
    log(f"📤 Publicado en {destino} (versión {version['version']}, {version.get('rutas', '?')} rutas)")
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
