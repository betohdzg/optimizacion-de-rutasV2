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
# (Respaldo: ya casi no se usa, porque el historial se busca por los RPU de la ruta.)
# Según la columna Cuenta, 1303 y 1304 son la misma ruta (13DU07A01134); 1301 es otra (…01135).
TAREA_ALIASES: Dict[str, List[str]] = {
    "1303": ["1303", "1304"],
    "1304": ["1304", "1303"],
}


class CFERouteIntelligence:
    def __init__(self, base_dir: Optional[Path] = None):
        self.base = Path(base_dir) if base_dir else BASE_DIR
        self.store = self.base / "store"
        self.models = self.base / "models"
        self.resumen: Dict[str, Any] = {}
        self.anomalias: Dict[str, Any] = {}
        self.model = None  # legado / default
        self.model_urbana = None
        self.model_disperso = None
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

        # Mejor recorrido de cada ruta (mejores_recorridos.py) y atajos de los lecturistas (aprender_atajos.py)
        self.mejores: Dict[str, Any] = {}
        self.atajos: Dict[str, Any] = {}
        for fname, attr in (("mejores_recorridos.json", "mejores"), ("atajos.json", "atajos")):
            fp_ = self.store / fname
            if fp_.exists():
                try:
                    with open(fp_, "r", encoding="utf-8") as f:
                        setattr(self, attr, (json.load(f) or {}).get("rutas", {}))
                except Exception as e:
                    print(f"⚠️ No se pudo leer {fname}:", e)

        try:
            import joblib
        except Exception as e:
            print("⚠️ joblib no disponible:", e)
            return

        fp = self.models / "time_feature_columns.pkl"
        if fp.exists():
            try:
                self.feature_columns = joblib.load(fp)
            except Exception as e:
                print("⚠️ No se pudieron cargar feature columns:", e)

        # Modelos por perfil
        self.model_urbana = None
        self.model_disperso = None
        for name, attr in (
            ("time_rf_urbana.pkl", "model_urbana"),
            ("time_rf_disperso.pkl", "model_disperso"),
        ):
            p = self.models / name
            if p.exists():
                try:
                    setattr(self, attr, joblib.load(p))
                except Exception as e:
                    print(f"⚠️ No se pudo cargar {name}:", e)

        # Legado (compat)
        mp = self.models / "time_rf_model.pkl"
        if mp.exists() and self.model_urbana is None and self.model_disperso is None:
            try:
                self.model = joblib.load(mp)
            except Exception as e:
                print("⚠️ No se pudo cargar modelo legado:", e)
                self.model = None
        if self.model is None:
            self.model = self.model_urbana or self.model_disperso

    def resolve_tipo_ruta(self, tarea: Optional[str] = None, tipo_ruta: Optional[str] = None) -> str:
        """Devuelve urbana | mensual | rural (default urbana)."""
        if tipo_ruta:
            t = str(tipo_ruta).strip().lower()
            if t in ("urbana", "mensual", "rural", "disperso"):
                return "mensual" if t == "disperso" else t
        if tarea:
            for k in self._candidate_keys(str(tarea)):
                entry = self.resumen.get(k) or {}
                tr = str(entry.get("tipo_ruta") or "").strip().lower()
                if tr in ("urbana", "mensual", "rural"):
                    return tr
                # mirar ciclos
                for c in entry.get("ciclos") or []:
                    tr = str(c.get("tipo_ruta") or "").strip().lower()
                    if tr in ("urbana", "mensual", "rural"):
                        return tr
        return "urbana"

    def resolve_perfil(self, tarea: Optional[str] = None, tipo_ruta: Optional[str] = None) -> str:
        tipo = self.resolve_tipo_ruta(tarea, tipo_ruta)
        return "disperso" if tipo in ("mensual", "rural") else "urbana"

    def _model_for(self, perfil: str):
        if perfil == "disperso":
            return self.model_disperso or self.model or self.model_urbana
        return self.model_urbana or self.model or self.model_disperso

    def reload(self) -> None:
        self._ref_coords = None
        self._route_sets = None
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

    def _cycles_by_rpus(self, current_rpus: Optional[Sequence[str]], min_cov: float = 0.5) -> List[Dict[str, Any]]:
        """
        Ciclos de la MISMA RUTA que los RPU actuales, sin depender del número de tarea
        (la tarea cambia entre meses; la ruta no). Se elige la ruta con más servicios en común.
        """
        if not current_rpus:
            return []
        cur = {str(r).strip() for r in current_rpus if r}
        if not cur:
            return []
        best_key, best_cov, found = None, 0.0, []
        if getattr(self, "_route_sets", None) is None:
            # conjuntos de RPU por ruta (una sola vez; se rehace con reload())
            self._route_sets = {}
            for k, entry in self.resumen.items():
                cyc = entry.get("ciclos") if isinstance(entry.get("ciclos"), list) and entry.get("ciclos") else [entry]
                self._route_sets[k] = [
                    {str(x).strip() for x in (c.get("orden_rpu") or [])} for c in cyc
                ]
        for k, sets_ in self._route_sets.items():
            covs = [len(cur & hs) / float(len(cur)) for hs in sets_ if hs]
            if covs and max(covs) > best_cov:
                best_key, best_cov = k, max(covs)
        if best_key is None or best_cov < min_cov:
            return []
        entry = self.resumen[best_key]
        cyc = entry.get("ciclos") if isinstance(entry.get("ciclos"), list) and entry.get("ciclos") else [entry]
        for c in cyc:
            found.append({**c, "_key": best_key})
        return found

    def _cycles_for(self, tarea: str, current_rpus: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
        by_route = self._cycles_by_rpus(current_rpus)
        if by_route:
            return by_route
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
        cycles = self._cycles_for(tarea, current_rpus)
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
        cycles = self._cycles_for(tarea, current_rpus)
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

            span_ = c.get("span_min") or c.get("span_min_mejor_dia")
            work_ = c.get("tiempo_sin_pausas_min")
            out.append({
                "orden_rpu": orden,
                "source": c.get("source"),
                "key": c.get("_key"),
                "ruta_id": c.get("ruta_id") or c.get("_key"),
                "tarea": c.get("tarea"),
                "mes": c.get("mes"),
                "lecturista": c.get("lecturista"),
                "span_min": span_,
                "tiempo_sin_pausas_min": work_,
                "pausas_n": c.get("pausas_n"),
                "pausas_min": c.get("pausas_min"),
                "km": c.get("km_recorridos_aprox"),
                "n_anomalias": c.get("n_anomalias_unicas"),
                "coverage": round(coverage, 3),
                "overlap_rpu": overlap,
                "label": f"hist:{c.get('source') or c.get('_key')}",
            })

        # Primero los ciclos que cubren casi toda la ruta actual; entre ellos, el MÁS RÁPIDO.
        # "Más rápido" = tiempo de trabajo sin pausas largas (las pausas no dependen del orden);
        # si el ciclo no trae ese dato, su tiempo total.
        if out:
            top_cov = max(x.get("coverage") or 0 for x in out)

            def _speed(x):
                v = x.get("tiempo_sin_pausas_min") or x.get("span_min")
                return float(v) if v else 9999.0
            out.sort(key=lambda x: (0 if (x.get("coverage") or 0) >= 0.9 * top_cov else 1, _speed(x)))
        return out[:max_candidates]

    def mejor_recorrido(self, ruta_id: Optional[str] = None,
                        current_rpus: Optional[Sequence[str]] = None) -> Optional[Dict[str, Any]]:
        """Mejor marca guardada de la ruta (por ruta_id o, si no, por los RPU del día)."""
        if not self.mejores:
            return None
        rid = ruta_id if ruta_id in self.mejores else None
        if rid is None and current_rpus:
            cyc = self._cycles_by_rpus(current_rpus)
            if cyc:
                rid = cyc[0].get("_key")
        if rid is None or rid not in self.mejores:
            return None
        return {"ruta_id": rid, **self.mejores[rid]}

    def atajos_para(self, current_rpus: Optional[Sequence[str]]) -> List[Dict[str, Any]]:
        """Atajos aprendidos cuyos dos servicios están en la ruta de hoy: [{rpu_a, rpu_b, calle_a, ...}]."""
        if not self.atajos or not current_rpus:
            return []
        cur = {str(r).strip() for r in current_rpus if r}
        out = []
        for rid, lst in self.atajos.items():
            for a in lst:
                for cr in a.get("cruces") or []:
                    if cr.get("rpu_a") in cur and cr.get("rpu_b") in cur:
                        out.append({**{k: v for k, v in a.items() if k != "cruces"},
                                    "ruta_id": rid, "rpu_a": cr["rpu_a"], "rpu_b": cr["rpu_b"]})
        return out

    def reference_coords(self) -> Dict[str, Any]:
        """Coordenada típica (mediana) de cada RPU según los Detallados ingeridos con GPS bueno."""
        if getattr(self, "_ref_coords", None) is not None:
            return self._ref_coords
        self._ref_coords = {}
        try:
            pj = self.store / "coords_rpu.json"
            if pj.exists():
                self._ref_coords = {k: (float(v[0]), float(v[1])) for k, v in
                                    json.loads(pj.read_text(encoding="utf-8")).items()}
                return self._ref_coords
            import pandas as pd
            p = self.store / "tramos_features.csv"
            if p.exists():
                t = pd.read_csv(p, usecols=["rpu_to", "lat", "lon"]).dropna()
                g = t.groupby(t["rpu_to"].astype(str))[["lat", "lon"]].median()
                self._ref_coords = {k: (float(r.lat), float(r.lon)) for k, r in g.iterrows()}
        except Exception as e:
            print("⚠️ coordenadas de referencia:", e)
        return self._ref_coords

    def route_history(self, tarea: Optional[str], current_rpus: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
        """Todos los ciclos de la ruta (para comparar meses en el panel), del más viejo al más nuevo."""
        cands = self.get_order_candidates(str(tarea or ""), current_rpus=current_rpus, max_candidates=50)
        return sorted(cands, key=lambda x: str(x.get("mes") or x.get("source") or ""))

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
        tipo_ruta: Optional[str] = None,
        tarea: Optional[str] = None,
    ) -> float:
        dist_m = float(max(0.0, dist_m))
        perfil = self.resolve_perfil(tarea=tarea, tipo_ruta=tipo_ruta)
        model = self._model_for(perfil)

        if model is not None and self.feature_columns:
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
            pred = float(model.predict(X)[0])
            # en disperso permitir tramos más largos (vehículo)
            cap = 900.0 if perfil == "disperso" else 600.0
            return max(4.0, min(pred, cap))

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
