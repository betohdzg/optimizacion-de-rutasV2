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
from paths_config import DRIVE_DETALLADOS, DRIVE_RAIZ, MODELS_DIR, STORE_DIR, collect_detallado_files  # noqa: E402

MANIFIESTO = STORE_DIR / "drive_manifest.json"
CANDADO = STORE_DIR / ".entrenando.lock"
RESPALDO = HERE / "models_respaldo"
LOG = HERE / "auto_entrenar_log.txt"
ESTADO = HERE / "ultimo_entrenamiento.txt"
MIN_EDAD_SEG = 10 * 60          # archivo "estable" en Drive
CANDADO_MAX_H = 6               # candado viejo = corrida anterior que se cayó
SERVIDOR = "http://127.0.0.1:8000"


def log(msg: str) -> None:
    """
    Escribe en pantalla y en la bitácora. Nunca debe tumbar el entrenamiento: si Google Drive
    (respaldo de Documentos) o VS Code tienen el archivo ocupado un instante, reintenta y, si no,
    lo deja pasar.
    """
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    try:
        print(line, flush=True)
    except Exception:
        pass
    for intento in range(10):
        try:
            with LOG.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
            return
        except OSError:
            time.sleep(0.5 + intento * 0.5)


def manifiesto_actual(root: Path):
    """
    {nombre_archivo: [tamaño, fecha_mod]} de los Detallados estables, y los que aún se sincronizan.
    La llave es solo el NOMBRE (en minúsculas): mover un archivo de carpeta en Drive no lo vuelve "nuevo".
    """
    ahora = time.time()
    estables, recientes = {}, []
    for p in collect_detallado_files(root):
        try:
            st = p.stat()
        except OSError:
            continue
        if ahora - st.st_mtime < MIN_EDAD_SEG:
            recientes.append(p.name)
            continue
        estables[p.name.lower()] = [st.st_size, int(st.st_mtime)]
    return estables, recientes


def cargar_manifiesto() -> dict:
    """Manifiesto anterior. Los viejos tenían la ruta relativa (valles\archivo.xlsx): se pasa a solo nombre."""
    try:
        m = json.loads(MANIFIESTO.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return {Path(k.replace("\\", "/")).name.lower(): v for k, v in m.items()}


def rotar_log(max_mb: float = 5.0) -> None:
    """La bitácora no crece sin fin: al pasar de 5 MB se guarda como .old (se pisa la anterior)."""
    try:
        if LOG.exists() and LOG.stat().st_size > max_mb * 1024 ** 2:
            os.replace(LOG, LOG.with_suffix(".old.txt"))
    except OSError:
        pass


def cambios(previo: dict, actual: dict):
    nuevos = sorted(k for k in actual if k not in previo)
    modif = sorted(k for k in actual if k in previo and list(previo[k]) != list(actual[k]))
    borrados = sorted(k for k in previo if k not in actual)
    return nuevos, modif, borrados


def _pid_vivo(pid: int) -> bool:
    """¿Sigue corriendo ese proceso? (para saber si el candado es de un entrenamiento real o de uno cortado)"""
    if pid <= 0:
        return False
    try:
        if os.name == "nt":
            import ctypes
            k = ctypes.windll.kernel32
            h = k.OpenProcess(0x1000, False, pid)      # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return False
            code = ctypes.c_ulong()
            k.GetExitCodeProcess(h, ctypes.byref(code))
            k.CloseHandle(h)
            return code.value == 259                    # STILL_ACTIVE
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def tomar_candado() -> bool:
    if CANDADO.exists():
        edad_h = (time.time() - CANDADO.stat().st_mtime) / 3600
        try:
            pid = int(CANDADO.read_text(encoding="utf-8").split()[0])
        except Exception:
            pid = 0
        if edad_h < CANDADO_MAX_H and _pid_vivo(pid):
            log(f"Ya hay un entrenamiento en curso (candado de hace {edad_h:.1f} h). No se inicia otro.")
            return False
        log("Candado de una corrida anterior que se cortó; se reemplaza.")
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


def _vaciar(carpeta: Path) -> None:
    """Borra el CONTENIDO de la carpeta (no la carpeta: Windows a veces la tiene ocupada)."""
    for f in carpeta.iterdir():
        try:
            if f.is_dir():
                shutil.rmtree(f, ignore_errors=True)
            else:
                f.unlink()
        except OSError as e:
            log(f"   (no se pudo borrar {f.name}: {e})")


def _mover_archivos(origen: Path, destino: Path) -> None:
    destino.mkdir(parents=True, exist_ok=True)
    for f in list(origen.iterdir()):
        os.replace(f, destino / f.name)


def respaldar_modelos() -> bool:
    """
    Respalda los modelos MOVIENDO los archivos (no copiándolos: son ~500 MB) a models_respaldo/.
    No borra ni renombra las carpetas, porque en Windows suelen estar "ocupadas" (Explorador,
    Google Drive, el servidor) y eso daba "Acceso denegado". Si aun así no se puede, entrena
    sin respaldo y lo avisa.
    """
    if not (MODELS_DIR.exists() and any(MODELS_DIR.iterdir())):
        return False
    try:
        RESPALDO.mkdir(parents=True, exist_ok=True)
        _vaciar(RESPALDO)
        _mover_archivos(MODELS_DIR, RESPALDO)
        log(f"Modelos respaldados en {RESPALDO.name}/")
        return True
    except OSError as e:
        # si algo quedó a medias, regresar lo que sí se movió
        try:
            _mover_archivos(RESPALDO, MODELS_DIR)
        except OSError:
            pass
        log(f"⚠️ No se pudo respaldar los modelos ({e}). Se entrena sin respaldo.")
        return False


def restaurar_modelos() -> None:
    if RESPALDO.exists() and any(RESPALDO.iterdir()):
        MODELS_DIR.mkdir(parents=True, exist_ok=True)
        _vaciar(MODELS_DIR)
        _mover_archivos(RESPALDO, MODELS_DIR)
        log("⚠️ Se restauraron los modelos anteriores.")


def espacio_libre_gb(p: Path) -> float:
    try:
        return shutil.disk_usage(str(p)).free / 1024 ** 3
    except Exception:
        return 99.0


MIN_LIBRE_GB = 2.0   # ingesta (~250 MB) + modelos nuevos (~500 MB) + margen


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

    rotar_log()
    root = Path(args.input) if args.input else DRIVE_DETALLADOS
    log("=" * 60)
    log(f"Revisión de Detallados en: {root}")
    if not root.exists():
        log("❌ No encuentro la carpeta de Detallados de Comercial. ¿Está abierto Google Drive para escritorio "
            f"y existe {DRIVE_RAIZ / 'Comercial'}? No se entrena hoy.")
        return 2

    actual, recientes = manifiesto_actual(root)
    if recientes:
        log(f"{len(recientes)} archivo(s) aún sincronizándose; se tomarán en la próxima revisión: {', '.join(recientes[:5])}")
    previo = cargar_manifiesto()
    nuevos, modif, borrados = cambios(previo, actual)
    log(f"Detallados: {len(actual)} | nuevos: {len(nuevos)} | modificados: {len(modif)} | quitados: {len(borrados)}")
    for k in (nuevos + modif)[:20]:
        log(f"    + {k}")
    if len(nuevos + modif) > 20:
        log(f"    … y {len(nuevos + modif) - 20} más")

    # Solo archivos nuevos o cambiados disparan el entrenamiento. Si solo se quitaron (o se movieron a
    # otra área), lo ya aprendido se conserva y no hay nada que leer.
    hay_cambios = bool(nuevos or modif)
    if borrados and not hay_cambios and not args.revisar:
        MANIFIESTO.write_text(json.dumps(actual, ensure_ascii=False, indent=0), encoding="utf-8")
        log(f"{len(borrados)} archivo(s) ya no están en la carpeta: se actualiza el registro, no hace falta entrenar.")
    if args.revisar:
        log("Modo revisar: no se entrena.")
        return 0
    if not hay_cambios and not args.forzar:
        log("Sin cambios desde el último entrenamiento. Nada que hacer.")
        return 0
    if not previo and not args.forzar:
        log("Primera revisión: se entrena con todos los Detallados.")

    libre = espacio_libre_gb(HERE)
    log(f"Espacio libre en el disco: {libre:.1f} GB")
    if libre < MIN_LIBRE_GB:
        msg = (f"❌ Muy poco espacio libre en el disco ({libre:.1f} GB; se necesitan al menos {MIN_LIBRE_GB:.0f} GB). "
               "No se entrena hoy: libera espacio (Papelera, Descargas, archivos temporales).")
        log(msg)
        ESTADO.write_text(f"NO SE ENTRENÓ · {datetime.now():%Y-%m-%d %H:%M} · {msg}\n", encoding="utf-8")
        return 4
    if not tomar_candado():
        return 3
    # Si una corrida anterior se cortó a medias (se cerró la ventana, se apagó la PC…) los modelos
    # pueden haberse quedado en models_respaldo/: regresarlos antes de empezar.
    if RESPALDO.exists() and any(RESPALDO.iterdir()) and not (MODELS_DIR.exists() and any(MODELS_DIR.iterdir())):
        log("Una corrida anterior se cortó a medias: se regresan los modelos del respaldo.")
        try:
            restaurar_modelos()
        except OSError as e:
            log(f"⚠️ No se pudieron regresar los modelos: {e}")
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
                # el entrenamiento salió bien: el respaldo ya no hace falta (libera ~500 MB)
                if RESPALDO.exists():
                    _vaciar(RESPALDO)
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
    except Exception as e:
        # que el error quede escrito (antes la ventana se cerraba y no se veía qué pasó)
        import traceback
        ok = False
        log("❌ Error inesperado:\n" + traceback.format_exc())
        if isinstance(e, OSError) and getattr(e, "errno", None) == 28:
            log("   → El disco está lleno. Libera espacio y vuelve a intentar.")
        try:
            restaurar_modelos()
        except Exception as e2:
            log(f"   No se pudieron restaurar los modelos: {e2}")
    finally:
        CANDADO.unlink(missing_ok=True)

    try:
        import cache_archivos
        log(f"Registro de Detallados procesados: {cache_archivos.tamano_mb():.0f} MB en {cache_archivos.CACHE_BASE}")
    except Exception:
        pass
    dur = (time.time() - t0) / 60
    avisos = locals().get("avisos") or []
    estado = ("OK" if ok and not avisos else f"OK con avisos ({', '.join(avisos)} falló)" if ok else "CON ERRORES") + f" · {datetime.now():%Y-%m-%d %H:%M} · {dur:.0f} min · " \
             f"{len(nuevos)} nuevos, {len(modif)} modificados · ver auto_entrenar_log.txt"
    ESTADO.write_text(estado + "\n", encoding="utf-8")
    log(("✅ Entrenamiento terminado: " if ok and not avisos else "⚠️ Entrenamiento terminado con avisos: " if ok
         else "❌ Entrenamiento con errores: ") + estado)
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except BaseException:
        # cualquier error que se escape queda en un archivo aparte (la ventana programada se cierra sola)
        import traceback
        txt = f"[{datetime.now():%Y-%m-%d %H:%M:%S}]\n{traceback.format_exc()}\n"
        for _ in range(10):
            try:
                with (HERE / "auto_entrenar_error.txt").open("a", encoding="utf-8") as f:
                    f.write(txt)
                break
            except OSError:
                time.sleep(1)
        raise
