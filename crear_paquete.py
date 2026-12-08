#!/usr/bin/env python3
"""
Arma un paquete del Optimizador de rutas para instalarlo en otra computadora.

  python crear_paquete.py completo
      Para uso interno de CFE (por ejemplo, la laptop del asesor). Lleva código, modelos
      entrenados, historial resumido y tableros. NO lleva Detallados, ni la carpeta
      historial, ni bitácoras, ni llaves (ngrok, .env). El historial resumido sí contiene
      RPU y coordenadas: entréguelo solo por medios internos de CFE.

  python crear_paquete.py demo --rutas "G:\\Mi unidad\\CFE_Valles_Detallados\\urbanas\\Detallado_DU07A-1301-202609.xlsx"
      Para presentar en otras agencias. Igual que el completo, pero con datos seudonimizados:
      RPU, cuentas, medidores, nombres de clientes y de lecturistas se reemplazan por claves
      falsas consistentes (el historial y las anomalías siguen funcionando con las rutas de
      ejemplo). Con --rutas se incluyen rutas de ejemplo ya seudonimizadas.

El paquete se guarda como .zip en el Escritorio (o en --salida).
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import secrets
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BACK = ROOT / "backend"
ML = BACK / "ml_rutas"
FRONT = ROOT / "frontend"

EXCLUIR_DIRS = {"historial", "__pycache__", "models_respaldo", ".git", "node_modules", ".venv", "venv"}
EXCLUIR_NOMBRES = re.compile(r"(?i)(^ngrok|\.env$|\.log$|_log\.txt$|sync_log|drive_manifest|\.entrenando\.lock|\.bak$|\.xlsx?$|\.xls\.xlsx$|^ultimo_entrenamiento)")
STORE_ARCHIVOS = ("rutas_resumen.json", "anomalias.json", "anomalias_reincidentes.json", "coords_rpu.json",
                  "fraccion_sin_pausas.json",
                  "mejores_recorridos.json", "atajos.json")
PAQUETES = ["fastapi", "uvicorn", "requests", "ortools", "pydantic", "pandas", "numpy", "scikit-learn",
            "joblib", "openpyxl", "xlrd", "lxml", "beautifulsoup4", "scipy"]
RPU_RE = re.compile(r"^\d{12}$")
CUENTA_RE = re.compile(r"^(\d{2}[A-Z]{2}\d\d[A-Z][A-Z0-9]{2}\d{3})(\d{4})$")
CLAVES_PERSONA = {"lecturista", "nombre", "rpe", "lecturistas"}
CLAVES_QUITAR = {"mensajes", "foto", "telefono", "correo"}


# ----------------------------------------------------------------------------- seudónimos
class Seudo:
    def __init__(self):
        self.sal = secrets.token_hex(16)          # no se guarda: no se puede revertir
        self.personas: dict[str, str] = {}

    def _h(self, s: str, n: int) -> str:
        return str(int(hashlib.sha256((self.sal + s).encode()).hexdigest(), 16) % 10 ** n).zfill(n)

    def rpu(self, v: str) -> str:
        return "99" + self._h(v, 10)

    def cuenta(self, v: str) -> str:
        m = CUENTA_RE.match(v)
        return m.group(1) + self._h(v, 4) if m else v

    def medidor(self, v: str) -> str:
        return "M" + self._h(v, 7)

    def persona(self, v: str) -> str:
        v = str(v).strip()
        if not v or v.lower() in ("nan", "none", "-"):
            return v
        if v not in self.personas:
            self.personas[v] = f"Lecturista {len(self.personas) + 1:02d}"
        return self.personas[v]

    def valor(self, v):
        if isinstance(v, str):
            s = v.strip()
            if RPU_RE.match(s):
                return self.rpu(s)
            if CUENTA_RE.match(s):
                return self.cuenta(s)
        return v

    def json(self, o, clave: str | None = None):
        if isinstance(o, dict):
            out = {}
            for k, v in o.items():
                kl = str(k).lower()
                if kl in CLAVES_QUITAR:
                    continue
                k2 = self.rpu(k) if isinstance(k, str) and RPU_RE.match(k) else k
                if kl in CLAVES_PERSONA:
                    out[k2] = [self.persona(x) for x in v] if isinstance(v, list) else self.persona(v) if isinstance(v, str) else v
                else:
                    out[k2] = self.json(v, kl)
            return out
        if isinstance(o, list):
            return [self.json(x, clave) for x in o]
        return self.valor(o)

    def texto_libre(self, s: str) -> str:
        """Reemplaza nombres de lecturistas que aparezcan dentro de textos (alertas, notas)."""
        for real, alias in sorted(self.personas.items(), key=lambda kv: -len(kv[0])):
            if len(real) >= 5:
                s = s.replace(real, alias)
        return re.sub(r"\b94\d{10}\b", lambda m: self.rpu(m.group(0)), s)


# ----------------------------------------------------------------------------- copia
def copiar_arbol(src: Path, dst: Path, filtro_extra=None) -> None:
    for p in src.rglob("*"):
        rel = p.relative_to(src)
        if any(part in EXCLUIR_DIRS or part.startswith("store_") for part in rel.parts):
            continue
        if p.is_dir():
            continue
        if EXCLUIR_NOMBRES.search(p.name):
            continue
        if filtro_extra and not filtro_extra(rel):
            continue
        (dst / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, dst / rel)


def requirements() -> str:
    from importlib import metadata
    lineas = []
    for pq in PAQUETES:
        try:
            lineas.append(f"{pq}=={metadata.version(pq)}")
        except metadata.PackageNotFoundError:
            lineas.append(pq)
    return "\n".join(lineas) + "\n"


def seudonimizar_paquete(pk: Path, sd: Seudo) -> None:
    store = pk / "backend" / "ml_rutas" / "store"
    jsons = [store / n for n in ("rutas_resumen.json", "anomalias.json", "anomalias_reincidentes.json",
                                 "mejores_recorridos.json", "atajos.json")]
    jsons += [pk / "frontend" / n for n in ("productividad.json", "reasignacion.json")]
    datos = {}
    for f in jsons:                           # 1a pasada: claves y personas
        if f.exists():
            datos[f] = sd.json(json.loads(f.read_text(encoding="utf-8")))
    for f, d in datos.items():                # 2a pasada: nombres dentro de textos
        txt = sd.texto_libre(json.dumps(d, ensure_ascii=False))
        f.write_text(txt, encoding="utf-8")
    c = store / "coords_rpu.json"
    if c.exists():                            # RPU → coordenada: el RPU va seudonimizado
        d = json.loads(c.read_text(encoding="utf-8"))
        c.write_text(json.dumps({sd.rpu(k): v for k, v in d.items()}, separators=(",", ":")), encoding="utf-8")
    t = store / "tramos_features.csv"
    if t.exists():
        tmp = t.with_suffix(".tmp")
        with t.open(encoding="utf-8", newline="") as fi, tmp.open("w", encoding="utf-8", newline="") as fo:
            r = csv.DictReader(fi)
            w = csv.DictWriter(fo, fieldnames=r.fieldnames)
            w.writeheader()
            for row in r:
                for c in ("rpu_from", "rpu_to"):
                    if row.get(c):
                        row[c] = sd.rpu(row[c].strip())
                w.writerow(row)
        tmp.replace(t)


def rutas_demo(pk: Path, rutas: list[str], sd: Seudo) -> list[str]:
    if not rutas:
        return []
    sys.path.insert(0, str(ML))
    from ingest_detallado import load_detallado  # noqa
    import pandas as pd
    keep = ["CveTarea", "Tarea", "Rpu", "Cuenta", "Nombre", "Direccion", "Tar", "Orden", "Lecturista", "FechaHora",
            "Latitud", "Longitud", "EnDom", "Obs.Campo", "UbMedidor", "Medidor", "Marca", "Anomalia", "CausaLManual", "Captura"]
    out_dir = pk / "rutas_demo"
    out_dir.mkdir(exist_ok=True)
    hechos = []
    for r in rutas:
        p = Path(r)
        df = load_detallado(p)
        cols = [c for c in keep if c in df.columns]
        df = df[cols].copy()
        if "Rpu" in df:
            df["Rpu"] = df["Rpu"].astype(str).str.strip().map(lambda v: sd.rpu(v) if RPU_RE.match(v) else v)
        if "Cuenta" in df:
            df["Cuenta"] = df["Cuenta"].astype(str).str.strip().map(sd.cuenta)
        if "Medidor" in df:
            df["Medidor"] = df["Medidor"].astype(str).map(sd.medidor)
        if "Lecturista" in df:
            df["Lecturista"] = df["Lecturista"].astype(str).map(sd.persona)
        if "Nombre" in df:
            df["Nombre"] = [f"Cliente {i + 1:04d}" for i in range(len(df))]
        tarea = str(df["Tarea"].iloc[0]) if "Tarea" in df and len(df) else p.stem
        dest = out_dir / f"DEMO_ruta_{tarea}.xlsx"
        df.to_excel(dest, index=False)
        hechos.append(dest.name)
    return hechos


# ----------------------------------------------------------------------------- lanzadores
INSTALAR = r"""@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === Instalando el Optimizador de rutas (solo la primera vez) ===
set PY=
where py >nul 2>&1 && set PY=py -3
if not defined PY where python >nul 2>&1 && set PY=python
if not defined PY (
  echo.
  echo No se encontro Python en esta computadora.
  echo Instale Python 3.11 o mas reciente desde https://www.python.org/downloads/
  echo y marque la casilla "Add python.exe to PATH". Si el equipo no permite instalar,
  echo pida apoyo a TI.
  pause & exit /b 1
)
%PY% --version
%PY% -m venv .venv || (echo No se pudo crear el entorno. & pause & exit /b 1)
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt || (echo Fallo la instalacion de librerias. Revise la conexion a internet o el proxy de CFE. & pause & exit /b 1)
echo.
echo Listo. Para usarlo, abra INICIAR_OPTIMIZADOR.bat
pause
"""

INICIAR = r"""@echo off
chcp 65001 >nul
cd /d "%~dp0backend"
if not exist "..\.venv\Scripts\python.exe" (
  echo Primero ejecute INSTALAR.bat
  pause & exit /b 1
)
echo === Optimizador de rutas CFE ===
echo Se abrira el navegador en http://localhost:8000
echo NO cierre esta ventana mientras use la aplicacion.
start "" cmd /c "timeout /t 6 >nul & start http://localhost:8000"
"..\.venv\Scripts\python.exe" -m uvicorn main:app --host 127.0.0.1 --port 8000
pause
"""

INICIAR_RED = r"""@echo off
chcp 65001 >nul
cd /d "%~dp0backend"
if not exist "..\.venv\Scripts\python.exe" (echo Primero ejecute INSTALAR.bat & pause & exit /b 1)
echo === Optimizador de rutas CFE (visible en la misma red) ===
echo Desde una tableta o celular conectado a la MISMA red, abra:  http://IP-DE-ESTA-PC:8000
ipconfig | findstr /i "IPv4"
echo Windows puede pedir permiso en el firewall: acepte solo para redes privadas.
start "" cmd /c "timeout /t 6 >nul & start http://localhost:8000"
"..\.venv\Scripts\python.exe" -m uvicorn main:app --host 0.0.0.0 --port 8000
pause
"""


def leeme(modo: str, demos: list[str]) -> str:
    pyver = ".".join(sys.version.split()[0].split(".")[:2])
    base = f"""OPTIMIZADOR DE RUTAS DE TOMA DE LECTURA - CFE ZONA VALLES
Paquete: {modo.upper()}   ·   Generado: {datetime.now():%d/%m/%Y %H:%M}

INSTALACIÓN (solo la primera vez)
  1. Descomprima el .zip en una carpeta (por ejemplo, Documentos\\Optimizador_Rutas).
  2. Instale Python {pyver} (la MISMA versión con la que se creó el paquete, para que los
     modelos entrenados abran sin errores) desde https://www.python.org/downloads/
     marcando "Add python.exe to PATH". Si el equipo no permite instalar, pida apoyo a TI.
  3. Doble clic en INSTALAR.bat. Necesita internet para bajar las librerías (unos 5 minutos).

USO
  - Doble clic en INICIAR_OPTIMIZADOR.bat. Se abre el navegador en http://localhost:8000.
  - Cargue el Excel o CSV de una ruta (Detallado del sistema de CFE) y pulse Generar viajes.
  - No cierre la ventana negra mientras use la aplicación.
  - INICIAR_EN_RED.bat permite abrirla desde una tableta conectada a la misma red.
  - El mapa necesita internet; sin él, los puntos y el orden siguen funcionando.

QUÉ INCLUYE
  - Código de la aplicación y del servidor.
  - Modelos de tiempos ya entrenados (no hace falta entrenar).
  - Historial resumido, anomalías reincidentes, tablero de productividad y refoleo.

QUÉ NO INCLUYE (a propósito)
  - Reportes Detallado originales ni la carpeta historial.
  - Bitácoras, respaldos ni llaves de servicios externos.
"""
    if modo == "completo":
        base += """
CONFIDENCIALIDAD
  El historial resumido contiene RPU y coordenadas de servicios. Es información de CFE:
  manténgalo en equipos institucionales, no lo suba a internet ni lo comparta fuera de CFE.
  Para presentar en otras agencias use el paquete DEMO.
"""
    else:
        base += """
DATOS DE DEMOSTRACIÓN
  RPU, cuentas, medidores, nombres de clientes y de lecturistas fueron reemplazados por
  claves falsas que no se pueden revertir. Las direcciones (calle y número) y coordenadas
  se conservan porque el ordenamiento por calle las necesita.
"""
        if demos:
            base += "  Rutas de ejemplo (carpeta rutas_demo): " + ", ".join(demos) + "\n"
    return base


def verificar(pk: Path, modo: str, sd: Seudo | None) -> list[str]:
    avisos = []
    for p in pk.rglob("*"):
        if p.is_file() and p.suffix.lower() in (".xls",) or (p.is_file() and p.name.lower().startswith("detallado")):
            avisos.append(f"Archivo Detallado encontrado: {p.relative_to(pk)}")
    if modo == "demo":
        patron = re.compile(r"\b94\d{10}\b")
        for p in pk.rglob("*"):
            if p.is_file() and p.suffix.lower() in (".json", ".csv"):
                n = len(patron.findall(p.read_text(encoding="utf-8", errors="ignore")))
                if n:
                    avisos.append(f"{n} posibles RPU reales en {p.relative_to(pk)}")
            if p.is_file() and p.suffix.lower() in (".json", ".csv") and sd:
                txt = p.read_text(encoding="utf-8", errors="ignore")
                for real in sd.personas:
                    if len(real) >= 5 and real in txt:
                        avisos.append(f"Nombre de lecturista sin reemplazar en {p.relative_to(pk)}")
                        break
    return avisos


def main() -> int:
    ap = argparse.ArgumentParser(description="Crear paquete del Optimizador de rutas")
    ap.add_argument("modo", choices=["completo", "demo"])
    ap.add_argument("--rutas", nargs="*", default=[], help="Detallados para incluir como rutas de ejemplo (solo demo)")
    ap.add_argument("--salida", default=None, help="Carpeta donde dejar el .zip (por defecto, Escritorio)")
    a = ap.parse_args()

    salida = Path(a.salida) if a.salida else (Path.home() / "Desktop" if (Path.home() / "Desktop").exists() else ROOT)
    nombre = f"Optimizador_Rutas_CFE_{a.modo}_{datetime.now():%Y%m%d}"
    with tempfile.TemporaryDirectory() as td:
        pk = Path(td) / nombre
        # backend sin store (se copia aparte, solo lo necesario)
        copiar_arbol(BACK, pk / "backend", lambda rel: not (len(rel.parts) > 2 and rel.parts[:2] == ("ml_rutas", "store")))
        st = pk / "backend" / "ml_rutas" / "store"
        st.mkdir(parents=True, exist_ok=True)
        for n in STORE_ARCHIVOS:
            if (ML / "store" / n).exists():
                shutil.copy2(ML / "store" / n, st / n)
        copiar_arbol(FRONT, pk / "frontend")
        for n in ("productividad.json", "reasignacion.json"):   # los tableros sí se llevan
            if (FRONT / n).exists():
                shutil.copy2(FRONT / n, pk / "frontend" / n)
        sd = None
        demos: list[str] = []
        if a.modo == "demo":
            sd = Seudo()
            seudonimizar_paquete(pk, sd)
            demos = rutas_demo(pk, a.rutas, sd)
        (pk / "requirements.txt").write_text(requirements(), encoding="utf-8")
        (pk / "INSTALAR.bat").write_text(INSTALAR.replace("\n", "\r\n"), encoding="utf-8")
        (pk / "INICIAR_OPTIMIZADOR.bat").write_text(INICIAR.replace("\n", "\r\n"), encoding="utf-8")
        (pk / "INICIAR_EN_RED.bat").write_text(INICIAR_RED.replace("\n", "\r\n"), encoding="utf-8")
        (pk / "LEEME.txt").write_text(leeme(a.modo, demos), encoding="utf-8")

        avisos = verificar(pk, a.modo, sd)
        if avisos:
            print("⚠️  Revisión de privacidad:")
            for x in avisos:
                print("   -", x)
            if a.modo == "demo":
                print("No se creó el paquete demo. Corrija lo anterior.")
                return 1
        zip_path = shutil.make_archive(str(salida / nombre), "zip", root_dir=td, base_dir=nombre)
    mb = Path(zip_path).stat().st_size / 1e6
    print(f"✅ Paquete {a.modo} creado: {zip_path} ({mb:.1f} MB)")
    if demos:
        print("   Rutas de ejemplo:", ", ".join(demos))
    if a.modo == "completo":
        print("   Contiene RPU y coordenadas: entréguelo solo por medios internos de CFE.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
