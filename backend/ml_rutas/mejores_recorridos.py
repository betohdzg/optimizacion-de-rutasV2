#!/usr/bin/env python3
"""
Memoria del MEJOR RECORRIDO de cada ruta.

Con cada entrenamiento revisa todos los meses de cada ruta (store/rutas_resumen.json) y guarda
cuál fue el recorrido más rápido, para que el optimizador pueda decir:
  "Tu mejor marca en esta ruta fue <mes> con <lecturista>: X min. La propuesta de hoy: Y min."

"Más rápido" = segundos de trabajo por servicio SIN las pausas largas (comida, lluvia, etc.),
porque las pausas no dependen del orden. Solo cuentan los meses que leyeron casi toda la ruta
(al menos 80 % de los servicios del mes más completo), para no premiar un mes que leyó la mitad.

Salida: store/mejores_recorridos.json
  { ruta_id: { "tarea", "mejor": {mes, lecturista, n_rpu, real_total_min, real_sin_pausas_min,
                                  pausas_min, seg_por_servicio, km, source, orden_rpu},
               "ranking": [ {mes, lecturista, seg_por_servicio, real_sin_pausas_min, ...}, ... ] } }

Uso:  python mejores_recorridos.py
"""
from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from paths_config import STORE_DIR  # noqa: E402

MIN_COBERTURA = 0.80


def _f(v):
    try:
        return float(v) if v is not None else None
    except Exception:
        return None


def main() -> int:
    rp = STORE_DIR / "rutas_resumen.json"
    if not rp.exists():
        print(f"❌ No existe {rp}. Corre primero ingest_detallado.py")
        return 1
    resumen = json.loads(rp.read_text(encoding="utf-8"))
    out = {}
    for rid, entry in resumen.items():
        ciclos = entry.get("ciclos") if isinstance(entry.get("ciclos"), list) and entry.get("ciclos") else [entry]
        n_max = max((int(c.get("n_rpu") or 0) for c in ciclos), default=0)
        filas = []
        for c in ciclos:
            n = int(c.get("n_rpu") or 0)
            work = _f(c.get("tiempo_sin_pausas_min")) or _f(c.get("span_min"))
            if n < 30 or not work or n < MIN_COBERTURA * n_max:
                continue
            filas.append({
                "mes": c.get("mes"),
                "tarea": c.get("tarea"),
                "lecturista": c.get("lecturista"),
                "n_rpu": n,
                "real_total_min": _f(c.get("span_min")),
                "real_sin_pausas_min": round(work, 1),
                "pausas_n": c.get("pausas_n"),
                "pausas_min": _f(c.get("pausas_min")),
                "seg_por_servicio": round(work * 60.0 / n, 1),
                "km": _f(c.get("km_recorridos_aprox")),
                "rpu_por_hora": _f(c.get("rpu_por_hora")),
                "source": c.get("source"),
                "_orden": c.get("orden_rpu") or [],
            })
        if not filas:
            continue
        filas.sort(key=lambda r: r["seg_por_servicio"])
        mejor = dict(filas[0])
        mejor["orden_rpu"] = mejor.pop("_orden")
        ranking = [{k: v for k, v in r.items() if k != "_orden"} for r in filas]
        peor = ranking[-1]["seg_por_servicio"]
        out[rid] = {
            "tarea": entry.get("tarea"),
            "n_meses": len(ranking),
            "mejor": mejor,
            "ranking": ranking,
            "diferencia_mejor_vs_peor_seg": round(peor - mejor["seg_por_servicio"], 1),
        }
    meta = {"generado": datetime.now().strftime("%Y-%m-%d %H:%M"), "rutas": out}
    p = STORE_DIR / "mejores_recorridos.json"
    p.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"🏆 Mejor recorrido guardado para {len(out)} rutas → {p}")
    for rid, e in list(out.items())[:6]:
        m = e["mejor"]
        print(f"   · {rid} (tarea {e['tarea']}): {m['mes']} · {m['lecturista']} · "
              f"{m['real_sin_pausas_min']:.0f} min sin pausas · {m['seg_por_servicio']:.1f} s/servicio "
              f"({e['n_meses']} meses comparados)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
