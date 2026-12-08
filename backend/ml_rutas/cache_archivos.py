#!/usr/bin/env python3
"""
Registro de Detallados ya procesados (procesamiento incremental).

Cada paso del entrenamiento (ingesta, anomalías, productividad, atajos, refoleo) procesa cada
Detallado UNA sola vez y guarda aquí lo que sacó de él (comprimido, unos KB por archivo).
En las siguientes corridas solo se abren los Detallados nuevos o cambiados; los demás salen
del registro en milisegundos y NO se vuelven a bajar de Google Drive.

Un archivo se reconoce por  nombre + tamaño + fecha de modificación.  Por eso moverlo de
carpeta en Drive (p. ej. a Comercial\\valles) no hace que se vuelva a procesar.

El registro vive FUERA del proyecto (no infla Documentos ni los paquetes):
    %LOCALAPPDATA%\\CFE_Valles\\registro_detallados\\<paso>\\<archivo>.pkz
Argos y el Optimizador comparten el mismo registro (usan el mismo código).

    CFE_SIN_CACHE=1   → ignora el registro y vuelve a leer todo (no lo borra).
"""
from __future__ import annotations

import os
import pickle
import zlib
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

_BASE_DEF = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "CFE_Valles" / "registro_detallados"
CACHE_BASE = Path(os.environ.get("CFE_REGISTRO_DIR") or _BASE_DEF)
USAR_CACHE = os.environ.get("CFE_SIN_CACHE", "") != "1"

# contadores por paso para el resumen de cada script: {"paso": [del_registro, leidos]}
ESTADISTICAS: dict = {}


def _dir(paso: str) -> Path:
    return CACHE_BASE / paso


def _ruta(paso: str, path: Path) -> Path:
    return _dir(paso) / (path.name.lower() + ".pkz")


def llave(path: Path) -> str:
    """Identidad del archivo: tamaño + fecha (segundos). Igual en cualquier carpeta."""
    st = Path(path).stat()
    return f"{st.st_size}-{int(st.st_mtime)}"


def leer(paso: str, path: Path, ver: int = 1):
    """(True, valor) si el archivo ya se procesó con esta versión; (False, None) si no."""
    if not USAR_CACHE:
        return False, None
    try:
        c = _ruta(paso, path)
        if not c.exists():
            return False, None
        d = pickle.loads(zlib.decompress(c.read_bytes()))
        if d.get("v") == ver and d.get("llave") == llave(path):
            return True, d.get("x")
    except Exception:
        pass
    return False, None


def guardar(paso: str, path: Path, valor: Any, ver: int = 1) -> None:
    try:
        d = _dir(paso)
        d.mkdir(parents=True, exist_ok=True)
        blob = zlib.compress(pickle.dumps({"v": ver, "llave": llave(path), "x": valor},
                                          protocol=pickle.HIGHEST_PROTOCOL), 6)
        dest = _ruta(paso, path)
        tmp = dest.with_suffix(".tmp")
        tmp.write_bytes(blob)
        os.replace(tmp, dest)
    except Exception as e:  # noqa: BLE001  (sin registro solo es más lento, no falla)
        print(f"   ⚠️ No se guardó en el registro {path.name}: {e}")


def por_archivo(paso: str, path: Path, fn: Callable[[Path], Any], ver: int = 1) -> Any:
    """
    fn(path) con registro. Los errores NO se guardan (se reintenta en la siguiente corrida) y
    tampoco los resultados None (archivo ilegible o incompleto mientras Drive lo baja).
    """
    est = ESTADISTICAS.setdefault(paso, [0, 0])
    ok, val = leer(paso, path, ver)
    if ok:
        est[0] += 1
        return val
    val = fn(path)
    est[1] += 1
    if val is not None:
        guardar(paso, path, val, ver)
    return val


def resumen(paso: str) -> str:
    c, l = ESTADISTICAS.get(paso, [0, 0])
    return f"{l} leído(s) de Drive · {c} del registro (ya procesados)"


def podar(paso: str, vigentes: Iterable[Path]) -> int:
    """
    Borra del registro los archivos que ya no están en Drive (basura). Solo se llama con una
    lista NO vacía, para no vaciar el registro si Drive no está montado.
    """
    nombres = {Path(p).name.lower() + ".pkz" for p in vigentes}
    d = _dir(paso)
    if not nombres or not d.exists():
        return 0
    n = 0
    for f in d.iterdir():
        if f.suffix == ".tmp" or (f.suffix == ".pkz" and f.name not in nombres):
            try:
                f.unlink()
                n += 1
            except OSError:
                pass
    return n


def tamano_mb() -> float:
    if not CACHE_BASE.exists():
        return 0.0
    return sum(f.stat().st_size for f in CACHE_BASE.rglob("*") if f.is_file()) / 1024 ** 2
