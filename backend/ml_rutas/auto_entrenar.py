#!/usr/bin/env python3
"""
Entrenamiento automático: revisa la carpeta de Detallados en Google Drive y, si hay
archivos nuevos o modificados desde la última vez, corre todo el proceso:

    ingesta → modelo de tiempos → anomalías reincidentes → productividad → refoleo

Pensado para ejecutarse solo, una vez al día, con el Programador de tareas de Windows
(ver programar_entrenamiento_diario.bat). También se puede correr a mano:

    python auto_entrenar.py              # entrena solo si hay cambios
    python auto_entrenar.py --revisar    # solo dice qué cambió, no entrena
    python auto_entrenar.py --forzar     # entrena aunque no haya cambios

Reglas de seguridad:
  - Si Google Drive no está disponible (unidad G: sin montar), NO entrena: evita entrenar
    con una copia local incompleta.
  - Ignora archivos modificados hace menos de 10 minutos (Drive aún los está bajando).
  - Respalda los modelos antes de entrenar y los restaura si el entrenamiento falla.
  - Un candado evita que dos entrenamientos corran al mismo tiempo.
  - Al terminar, si el servidor está encendido en esta PC, le pide recargar los modelos.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from paths_config import DRIVE_DETALLADOS, MODELS_DIR, STORE_DIR, collect_detallado_files  # noqa: E402

MANIFIESTO = STORE_DIR / "drive_manifest.json"
CANDADO = STORE_DIR / ".entrenando.lock"
RESPALDO = HERE / "models_respaldo"
LOG = HERE / "auto_entrenar_log.txt"
ESTADO = HERE / "ultimo_entrenamiento.txt"
MIN_EDAD_SEG = 10 * 60          # archivo "estable" en Drive
CANDADO_MAX_H = 6               # candado viejo = corrida anterior que se cayó
SERVIDOR = "http://127.0.0.1:8000"


def log(msg: str) -> None:
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def manifiesto_actual(root: Path):
    """{ruta_relativa: [tamaño, fecha_mod]} de los Detallados estables, y los que aún se sincronizan."""
    ahora = time.time()
    estables, recientes = {}, []
    for p in collect_detallado_files(root):
        try:
            st = p.stat()
        except OSError:
            continue
        rel = str(p.relative_to(root)) if str(p).startswith(str(root)) else p.name
        if ahora - st.st_mtime < MIN_EDAD_SEG:
            recientes.append(rel)
            continue
        estables[rel] = [st.st_size, int(st.st_mtime)]
    return estables, recientes


def cambios(previo: dict, actual: dict):
    nuevos = sorted(k for k in actual if k not in previo)
    modif = sorted(k for k in actual if k in previo and list(previo[k]) != list(actual[k]))
    borrados = sorted(k for k in previo if k not in actual)
    return nuevos, modif, borrados


def tomar_candado() -> bool:
    if CANDADO.exists():
        edad_h = (time.time() - CANDADO.stat().st_mtime) / 3600
        if edad_h < CANDADO_MAX_H:
            log(f"Ya hay un entrenamiento en curso (candado de hace {edad_h:.1f} h). No se inicia otro.")
            return False
        log("Candado viejo encontrado (corrida anterior interrumpida); se reemplaza.")
    CANDADO.write_text(f"{os.getpid()} {datetime.now():%Y-%m-%d %H:%M:%S}", encoding="utf-8")
    return True


def correr(paso: str, args: list[str], root: Path) -> bool:
    cmd = [sys.executable, str(HERE / args[0]), *args[1:]]
    if "--input" not in args and args[0] not in ("train_time_model.py", "mejores_recorridos.py"):
        cmd += ["--input", str(root)]
    log(f"--- {paso}: {' '.join(Path(c).name if i == 1 else c for i, c in enumerate(cmd[1:], 1))}")
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    t0 = time.time()
    with LOG.open("a", encoding="utf-8") as f:
        r = subprocess.run(cmd, cwd=str(HERE), env=env, stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    log(f"    {paso}: {'OK' if r.returncode == 0 else 'FALLÓ (código %d)' % r.returncode} en {time.time() - t0:.0f} s")
    return r.returncode == 0


def respaldar_modelos() -> None:
    if MODELS_DIR.exists() and any(MODELS_DIR.iterdir()):
        if RESPALDO.exists():
            shutil.rmtree(RESPALDO)
        shutil.copytree(MODELS_DIR, RESPALDO)
        log(f"Modelos respaldados en {RESPALDO.name}/")


def restaurar_modelos() -> None:
    if RESPALDO.exists():
        if MODELS_DIR.exists():
            shutil.rmtree(MODELS_DIR)
        shutil.copytree(RESPALDO, MODELS_DIR)
        log("⚠️ Se restauraron los modelos anteriores.")


def avisar_servidor() -> None:
    """Si el optimizador está encendido en esta PC, recarga modelos sin reiniciarlo."""
    try:
        import urllib.request
        req = urllib.request.Request(SERVIDOR + "/ml/reload", method="POST")
        with urllib.request.urlopen(req, timeout=20) as r:
            log(f"Servidor avisado: modelos recargados ({r.status}).")
    except Exception:
        log("Servidor no encendido en esta PC (o sin /ml/reload): tomará los modelos nuevos al iniciar.")


def main() -> int:
    ap = argparse.ArgumentParser(description="Entrenamiento automático desde Google Drive")
    ap.add_argument("--forzar", action="store_true", help="Entrenar aunque no haya cambios")
    ap.add_argument("--revisar", action="store_true", help="Solo mostrar cambios, no entrenar")
    ap.add_argument("--input", type=str, default=None, help="Carpeta de Detallados (default: Drive)")
    args = ap.parse_args()

    root = Path(args.input) if args.input else DRIVE_DETALLADOS
    log("=" * 60)
    log(f"Revisión de Detallados en: {root}")
    if not root.exists():
        log("❌ Google Drive no está disponible (¿está abierto Google Drive para escritorio?). No se entrena hoy.")
        return 2

    actual, recientes = manifiesto_actual(root)
    if recientes:
        log(f"{len(recientes)} archivo(s) aún sincronizándose; se tomarán en la próxima revisión: {', '.join(recientes[:5])}")
    previo = json.loads(MANIFIESTO.read_text(encoding="utf-8")) if MANIFIESTO.exists() else {}
    nuevos, modif, borrados = cambios(previo, actual)
    log(f"Detallados: {len(actual)} | nuevos: {len(nuevos)} | modificados: {len(modif)} | quitados: {len(borrados)}")
    for k in (nuevos + modif)[:20]:
        log(f"    + {k}")
    if len(nuevos + modif) > 20:
        log(f"    … y {len(nuevos + modif) - 20} más")

    hay_cambios = bool(nuevos or modif or borrados)
    if args.revisar:
        log("Modo revisar: no se entrena.")
        return 0
    if not hay_cambios and not args.forzar:
        log("Sin cambios desde el último entrenamiento. Nada que hacer.")
        return 0
    if not previo and not args.forzar:
        log("Primera revisión: se entrena con todos los Detallados.")

    if not tomar_candado():
        return 3
    t0 = time.time()
    ok = True
    try:
        respaldar_modelos()
        pasos = [
            ("Ingesta", ["ingest_detallado.py"]),
            ("Modelo de tiempos", ["train_time_model.py"]),
            ("Anomalías reincidentes", ["anomalias_reincidentes.py"]),
            ("Mejor recorrido por ruta", ["mejores_recorridos.py"]),
            ("Atajos de los lecturistas", ["aprender_atajos.py"]),
            ("Productividad", ["generar_productividad.py", "--optimizar"]),
            ("Refoleo", ["reasignacion.py"]),
        ]
        avisos = []
        for nombre, a in pasos:
            if not correr(nombre, a, root):
                if nombre in ("Ingesta", "Modelo de tiempos"):
                    ok = False
                    restaurar_modelos()
                    break
                # pasos secundarios (anomalías, mejor recorrido, atajos, productividad, refoleo):
                # el modelo nuevo sí sirve; se avisa, pero no se repite toda la ingesta mañana
                avisos.append(nombre)
        if ok or MODELS_DIR.exists():
            if ok:
                MANIFIESTO.write_text(json.dumps(actual, ensure_ascii=False, indent=0), encoding="utf-8")
                try:  # compartir resultados con la otra computadora (carpeta compartida)
                    from publicar import destino_configurado, publicar
                    dest = destino_configurado()
                    if dest is not None:
                        publicar(dest, log=log)
                    else:
                        log("Sin carpeta de publicación configurada (publicar_destino.txt): no se comparte.")
                except Exception as e:
                    log(f"⚠️ No se pudo publicar: {e}")
            avisar_servidor()
    finally:
        CANDADO.unlink(missing_ok=True)

    dur = (time.time() - t0) / 60
    avisos = locals().get("avisos") or []
    estado = ("OK" if ok and not avisos else f"OK con avisos ({', '.join(avisos)} falló)" if ok else "CON ERRORES") + f" · {datetime.now():%Y-%m-%d %H:%M} · {dur:.0f} min · " \
             f"{len(nuevos)} nuevos, {len(modif)} modificados · ver auto_entrenar_log.txt"
    ESTADO.write_text(estado + "\n", encoding="utf-8")
    log(("✅ Entrenamiento terminado: " if ok and not avisos else "⚠️ Entrenamiento terminado con avisos: " if ok
         else "❌ Entrenamiento con errores: ") + estado)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
