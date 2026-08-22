#!/usr/bin/env python3
"""Inferencia ML CFE (historial multi-ciclo + alias de tareas + Random Forest v2)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set

import numpy as np

BASE_DIR = Path(__file__).resolve().parent

# Alias: cuando CFE renombra / parte rutas entre ciclos
# Clave = tarea que manda el front; valor = otras claves a consultar
TAREA_ALIASES: Dict[str, List[str]] = {
    # Praderas del Río
    "1301": ["1301", "1303", "1304"],
    "1303": ["1303", "1301", "1304"],
    "1304": ["1304", "1301", "1303"],
}


class CFERouteIntelligence:
    def __init__(self, base_dir: Optional[Path] = None):
        self.base = Path(base_dir) if base_dir else BASE_DIR
        self.store = self.base / "store"
        self.models = self.base / "models"
        self.resumen: Dict[str, Any] = {}
        self.anomalias: Dict[str, Any] = {}
        self.model = None
        self.feature_columns: List[str] = []
        self._load()

    def _load(self) -> None:
        rp = self.store / "rutas_resumen.json"
        if rp.exists():
            with open(rp, "r", encoding="utf-8") as f:
                self.resumen = json.load(f)

        ap = self.store / "anomalias.json"
        if ap.exists():
            with open(ap, "r", encoding="utf-8") as f:
                self.anomalias = json.load(f)

        # Índice completo de reincidentes (RPU + anomalía en 2+ ciclos)
        self.reincidentes: Dict[str, Any] = {}
        rp = self.store / "anomalias_reincidentes.json"
        if rp.exists():
            with open(rp, "r", encoding="utf-8") as f:
                self.reincidentes = json.load(f)

        mp = self.models / "time_rf_model.pkl"
        fp = self.models / "time_feature_columns.pkl"
        if mp.exists() and fp.exists():
            try:
                import joblib
                self.model = joblib.load(mp)
                self.feature_columns = joblib.load(fp)
            except Exception as e:
                print("⚠️ No se pudo cargar modelo:", e)
                self.model = None

    def reload(self) -> None:
        self._load()

    def _candidate_keys(self, tarea: str) -> List[str]:
        key = str(tarea).strip()
        aliases = TAREA_ALIASES.get(key, [key])
        out: List[str] = []
        seen = set()
        for a in aliases:
            if a not in seen:
                out.append(a)
                seen.add(a)
        for k in self.resumen.keys():
            ks = str(k)
            if ks not in seen and (key in ks or ks in key):
                out.append(ks)
                seen.add(ks)
        return out

    def _cycles_for(self, tarea: str) -> List[Dict[str, Any]]:
        cycles: List[Dict[str, Any]] = []
        for k in self._candidate_keys(tarea):
            entry = self.resumen.get(k)
            if not entry:
                continue
            if isinstance(entry.get("ciclos"), list) and entry["ciclos"]:
                for c in entry["ciclos"]:
                    cycles.append({**c, "_key": k})
            else:
                cycles.append({**entry, "_key": k})
        return cycles

    def get_route_prior(
        self,
        tarea: str,
        current_rpus: Optional[Sequence[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Mejor prior para la tarea.
        Si hay current_rpus, elige el ciclo con mayor solape de RPU.
        Si el solape es muy bajo (<20%), no usa orden histórico (solo budget/dwell).
        """
        cycles = self._cycles_for(tarea)
        if not cycles:
            return None

        current_set: Optional[Set[str]] = None
        if current_rpus:
            current_set = {str(r).strip() for r in current_rpus if r}

        scored = []
        for c in cycles:
            orden = c.get("orden_rpu") or []
            hist_set = {str(x).strip() for x in orden}
            span = c.get("span_min_mejor_dia") or c.get("span_min")

            if current_set and hist_set:
                overlap = len(current_set & hist_set)
                coverage = overlap / max(len(current_set), 1)
                jaccard = overlap / max(len(current_set | hist_set), 1)
            else:
                overlap = 0
                coverage = 0.0
                jaccard = 0.0

            span_score = 1.0 / (1.0 + (float(span) if span else 500.0))
            score = coverage * 10.0 + jaccard * 3.0 + span_score
            if current_set and coverage < 0.15 and overlap < 30:
                score -= 5.0
            scored.append((score, coverage, overlap, c))

        scored.sort(key=lambda x: -x[0])
        best_score, best_cov, best_ov, best = scored[0]

        use_orden = True
        if current_set and best_cov < 0.20 and best_ov < 40:
            use_orden = False

        span = best.get("span_min_mejor_dia") or best.get("span_min")
        seg = best.get("seg_mediano_entre_rpu")

        segs = [
            float(c.get("seg_mediano_entre_rpu"))
            for _, cov, _, c in scored
            if c.get("seg_mediano_entre_rpu") and (cov >= 0.15 or not current_set)
        ]
        if segs:
            seg = float(np.median(segs))

        return {
            "tarea": str(tarea).strip(),
            "source_key": best.get("_key"),
            "source": best.get("source"),
            "n_rpu": best.get("n_rpu"),
            "span_min": span,
            "span_min_mejor_dia": span,
            "seg_mediano_entre_rpu": seg,
            "orden_rpu": best.get("orden_rpu") if use_orden else [],
            "use_orden_historico": use_orden,
            "overlap_rpu": best_ov,
            "coverage": round(best_cov, 3),
            "n_ciclos_considerados": len(cycles),
            "ciclos_disponibles": [
                {
                    "key": c.get("_key"),
                    "source": c.get("source"),
                    "n_rpu": c.get("n_rpu"),
                    "span_min": c.get("span_min"),
                    "inicio": c.get("inicio"),
                }
                for c in cycles
            ],
        }

    def get_order_candidates(
        self,
        tarea: str,
        current_rpus: Optional[Sequence[str]] = None,
        min_coverage: float = 0.20,
        min_overlap: int = 40,
        max_candidates: int = 6,
    ) -> List[Dict[str, Any]]:
        """
        Órdenes históricos utilizables para multi-start.
        Solo ciclos con solape razonable respecto a los RPU actuales.
        """
        cycles = self._cycles_for(tarea)
        if not cycles:
            return []

        current_set: Optional[Set[str]] = None
        if current_rpus:
            current_set = {str(r).strip() for r in current_rpus if r}

        out: List[Dict[str, Any]] = []
        seen_sig = set()

        for c in cycles:
            orden = c.get("orden_rpu") or []
            if len(orden) < 5:
                continue
            hist_set = {str(x).strip() for x in orden}
            if current_set and hist_set:
                overlap = len(current_set & hist_set)
                coverage = overlap / max(len(current_set), 1)
            else:
                # sin RPU actuales: aceptar todos los ciclos de la tarea
                overlap = len(hist_set)
                coverage = 1.0

            if current_set and coverage < min_coverage and overlap < min_overlap:
                continue

            # firma corta para no repetir el mismo orden
            sig = tuple(orden[:20]) + tuple(orden[-10:]) + (len(orden),)
            if sig in seen_sig:
                continue
            seen_sig.add(sig)

            out.append({
                "orden_rpu": orden,
                "source": c.get("source"),
                "key": c.get("_key"),
                "span_min": c.get("span_min") or c.get("span_min_mejor_dia"),
                "coverage": round(coverage, 3),
                "overlap_rpu": overlap,
                "label": f"hist:{c.get('source') or c.get('_key')}",
            })

        # preferir mayor coverage, luego menor span histórico
        out.sort(key=lambda x: (-(x.get("coverage") or 0), x.get("span_min") or 9999))
        return out[:max_candidates]

    def list_routes(self) -> List[Dict[str, Any]]:
        out = []
        for k, v in self.resumen.items():
            n_ciclos = len(v.get("ciclos") or []) or 1
            out.append({
                "tarea": k,
                "n_rpu": v.get("n_rpu"),
                "span_min": v.get("span_min_mejor_dia") or v.get("span_min"),
                "seg_mediano": v.get("seg_mediano_entre_rpu"),
                "n_ciclos": n_ciclos,
                "source": v.get("source"),
            })
        return sorted(out, key=lambda x: str(x["tarea"]))

    def suggested_day_budget(
        self,
        tarea: str,
        default: float = 390.0,
        current_rpus: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        prior = self.get_route_prior(tarea, current_rpus=current_rpus)
        if not prior:
            return {
                "source": "default",
                "max_min_day": default,
                "expected_days": None,
                "seg_mediano": None,
                "n_rpu_hist": None,
            }

        span = prior.get("span_min_mejor_dia") or prior.get("span_min")
        n = prior.get("n_rpu")
        seg = prior.get("seg_mediano_entre_rpu")

        if span is not None:
            max_min = min(430.0, max(default, float(span) * 1.03))
            expected_days = 1 if float(span) <= 430 else int(np.ceil(float(span) / default))
        else:
            max_min = default
            expected_days = None

        return {
            "source": "historial",
            "max_min_day": round(max_min, 1),
            "historical_span_min": span,
            "expected_days": expected_days,
            "seg_mediano": seg,
            "n_rpu_hist": n,
            "orden_rpu": prior.get("orden_rpu") or [],
            "use_orden_historico": prior.get("use_orden_historico", True),
            "coverage": prior.get("coverage"),
            "overlap_rpu": prior.get("overlap_rpu"),
            "tarea": prior.get("tarea"),
            "source_file": prior.get("source"),
            "n_ciclos_considerados": prior.get("n_ciclos_considerados"),
        }

    def predict_segment_seconds(
        self,
        dist_m: float,
        hour: int = 10,
        has_anomalia: int = 0,
        is_manual: int = 0,
        density_50m: int = 5,
        density_100m: int = 12,
    ) -> float:
        dist_m = float(max(0.0, dist_m))

        if self.model is not None and self.feature_columns:
            import pandas as pd
            import math

            row = {
                "dist_m": dist_m,
                "log_dist_m": math.log1p(dist_m),
                "is_walk": int(dist_m <= 80.0),
                "hour": int(hour),
                "is_morning": int(hour < 12),
                "has_anomalia": int(has_anomalia),
                "is_manual": int(is_manual),
                "density_50m": int(density_50m),
                "density_100m": int(density_100m),
            }
            X = pd.DataFrame(
                [[row.get(c, 0) for c in self.feature_columns]],
                columns=self.feature_columns,
            )
            pred = float(self.model.predict(X)[0])
            return max(4.0, min(pred, 600.0))

        if dist_m <= 15:
            base = 11.0
        elif dist_m <= 40:
            base = 14.0 + (dist_m - 15) * 0.35
        elif dist_m <= 80:
            base = 22.0 + (dist_m - 40) * 0.55
        elif dist_m <= 200:
            base = 45.0 + (dist_m - 80) * 0.9
        else:
            base = 80.0 + (dist_m - 200) / 1000.0 * 90.0

        if has_anomalia:
            base += 25.0
        if is_manual:
            base += 18.0
        if density_50m >= 8:
            base *= 0.92

        return max(5.0, min(base, 600.0))

    def repeated_anomalies(self) -> List[Dict[str, Any]]:
        """Lista completa de reincidentes (preferir índice nuevo)."""
        if self.reincidentes.get("reincidentes"):
            return list(self.reincidentes["reincidentes"])
        return list(self.anomalias.get("repetidas") or [])

    def anomaly_alerts_for_rpu(self, rpu: str) -> List[Dict[str, Any]]:
        """Alertas de reincidencia para un RPU."""
        rpu = str(rpu or "").strip()
        if rpu.endswith(".0"):
            rpu = rpu[:-2]
        by = self.reincidentes.get("by_rpu") or {}
        hits = by.get(rpu)
        if hits:
            return list(hits)
        # fallback legacy
        out = []
        for x in self.anomalias.get("repetidas") or []:
            if str(x.get("rpu", "")).strip() == rpu:
                out.append({
                    "anomalia": x.get("anomalia"),
                    "n_apariciones": x.get("count") or x.get("n_apariciones"),
                    "ciclos": x.get("ciclos") or [],
                    "alerta": x.get("alerta") or f"REINCIDENTE: {x.get('anomalia')}",
                })
        return out

    def anomaly_alerts_for_rpus(
        self, rpus: Sequence[str]
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Mapa rpu -> lista de alertas (solo los que tienen reincidencia)."""
        out: Dict[str, List[Dict[str, Any]]] = {}
        for r in rpus or []:
            if not r:
                continue
            hits = self.anomaly_alerts_for_rpu(str(r))
            if hits:
                key = str(r).strip()
                if key.endswith(".0"):
                    key = key[:-2]
                out[key] = hits
        return out


if __name__ == "__main__":
    intel = CFERouteIntelligence()
    print("Rutas:", intel.list_routes())
    print("Prior 1301:", intel.get_route_prior("1301"))
    print("Predicción 8m densos:", intel.predict_segment_seconds(8, density_50m=15), "s")
