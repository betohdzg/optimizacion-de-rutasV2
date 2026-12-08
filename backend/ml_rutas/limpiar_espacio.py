#!/usr/bin/env python3
r"""
Libera espacio en disco que dejó el método anterior de entrenamiento. NO toca los Detallados de Drive.

Borra (solo si existen):
  - backend\ml_rutas\historial\   copias locales de Detallados. Solo borra cada archivo si el MISMO
                                  nombre está en G:\Mi unidad\CFE_Valles_Detallados (en cualquier área).
  - backend\ml_rutas\store\ingest_cache\   caché viejo sin comprimir (el nuevo está en el registro).
  - backend\ml_rutas\models_respaldo\      respaldo temporal de modelos (si no hay entrenamiento en curso).
  - G:\Mi unidad\CFE_Optimizador_Publicado\_subiendo\   restos de una publicación cortada.

Lo hace en Argos y en "Optimizacion de rutas". Además revisa si la carpeta suelta
G:\Mi unidad\CFE_Valles_Detallados\Valles es una copia exacta de Comercial\Valles (para saber si se puede borrar a mano).

    python limpiar_espacio.py            # pregunta antes de borrar
    python limpiar_espacio.py --si       # sin preguntar
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from paths_config import DRIVE_RAIZ, PUBLICADO_DEFAULT, carpeta_area, carpeta_publicado  # noqa: E402

DOCS = Path.home() / "Documents"
PROYECTOS = [DOCS / "Argos" / "backend" / "ml_rutas", DOCS / "Optimizacion de rutas" / "backend" / "ml_rutas"]
PUBLICADO = carpeta_publicado() or PUBLICADO_DEFAULT


def mb(p: Path) -> float:
    if p.is_file():
        return p.stat().st_size / 1024 ** 2
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) / 1024 ** 2 if p.exists() else 0.0


def main() -> int:
    sin_preguntar = "--si" in sys.argv
    if not DRIVE_RAIZ.exists():
        print(f"❌ No encuentro {DRIVE_RAIZ}. Abre Google Drive para escritorio y vuelve a intentar.")
        return 1
    en_drive = {f.name.lower() for f in DRIVE_RAIZ.rglob("*") if f.is_file()}

    plan = []   # (descripcion, lista de rutas a borrar)
    for ml in PROYECTOS:
        if not ml.exists():
            continue
        hist = ml / "historial"
        if hist.exists():
            arch = [f for f in hist.rglob("*") if f.is_file()]
            ok = [f for f in arch if f.name.lower() in en_drive]
            if len(ok) < len(arch):
                print(f"ℹ️ {hist}: {len(arch) - len(ok)} archivo(s) NO están en Drive; esos se dejan.")
            if ok:
                plan.append((f"{hist} ({len(ok)} copias de Detallados)", ok, hist))
        for sub in ("store/ingest_cache", "models_respaldo"):
            d = ml / sub
            if d.exists() and any(d.iterdir()):
                if sub == "models_respaldo" and (ml / "store" / ".entrenando.lock").exists():
                    print(f"ℹ️ {d}: hay un entrenamiento en curso; no se toca.")
                    continue
                plan.append((str(d), [d], None))
    if (PUBLICADO / "_subiendo").exists():
        plan.append((str(PUBLICADO / "_subiendo"), [PUBLICADO / "_subiendo"], None))

    if not plan:
        print("✅ No hay nada que limpiar.")
    else:
        total = 0.0
        print("Se va a borrar:")
        for desc, rutas, _ in plan:
            t = sum(mb(r) for r in rutas)
            total += t
            print(f"  · {desc}: {t:.0f} MB")
        print(f"  Total: {total:.0f} MB")
        if not sin_preguntar:
            try:
                r = input("¿Borrar? (s/N): ").strip().lower()
            except EOFError:
                r = ""
            if r not in ("s", "si", "sí"):
                print("Cancelado.")
                plan = []
        for desc, rutas, carpeta in plan:
            for r in rutas:
                try:
                    shutil.rmtree(r) if r.is_dir() else r.unlink()
                except OSError as e:
                    print(f"  ⚠️ No se pudo borrar {r}: {e}")
            if carpeta is not None:
                try:
                    if not any(carpeta.rglob("*")):
                        carpeta.rmdir()
                except OSError:
                    pass
        if plan:
            print(f"✅ Listo: se liberaron unos {total:.0f} MB.")

    # carpeta suelta "Valles" en la raíz de Drive: solo se revisa, no se borra
    suelta = next((d for d in DRIVE_RAIZ.iterdir() if d.is_dir() and d.name.lower() == "valles"), None)
    if suelta is not None:
        com = carpeta_area("valles", carpeta_area("Comercial"))
        en_com = {f.name.lower(): f.stat().st_size for f in com.glob("*") if f.is_file()} if com.exists() else {}
        arch = [f for f in suelta.glob("*") if f.is_file() and f.name.lower() != "desktop.ini"]
        faltan = [f.name for f in arch if en_com.get(f.name.lower()) != f.stat().st_size]
        print("")
        if faltan:
            print(f"⚠️ La carpeta suelta {suelta} tiene {len(faltan)} archivo(s) que NO están igual en {com}:")
            for n in faltan[:10]:
                print(f"     {n}")
            print("   Muévelos a Comercial\\valles antes de borrarla.")
        else:
            print(f"ℹ️ La carpeta suelta {suelta} es copia exacta de {com} ({len(arch)} archivos).")
            print("   Se puede borrar a mano desde el Explorador (los programas ya la ignoran).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
