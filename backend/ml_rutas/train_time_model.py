#!/usr/bin/env python3
"""
CFE Valles — Entrena DOS modelos Random Forest de tiempos entre RPU:

  1) urbana   → models/time_rf_urbana.pkl
  2) disperso → models/time_rf_disperso.pkl   (mensual + rural)

Solo aprende de los últimos 12 meses de Detallados (CFE_VENTANA_MESES) y guarda los modelos comprimidos.

Uso:
  python train_time_model.py
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import joblib
import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestRegressor
from sklearn.metrics import mean_absolute_error, median_absolute_error, r2_score
from sklearn.model_selection import cross_val_score, train_test_split

BASE_DIR = Path(__file__).resolve().parent
STORE_DIR = BASE_DIR / "store"
MODELS_DIR = BASE_DIR / "models"
MODELS_DIR.mkdir(parents=True, exist_ok=True)

FEATURE_COLS = [
    "dist_m",
    "log_dist_m",
    "is_walk",
    "hour",
    "is_morning",
    "has_anomalia",
    "is_manual",
    "density_50m",
    "density_100m",
]

# perfil → filtro de tramos y nombre de archivo
PROFILES = {
    "urbana": {
        "tipos": {"urbana"},
        "delta_min": 3.0,
        "delta_max": 480.0,   # 8 min (gaps urbanos = descanso)
        "min_samples": 40,
        "pkl": "time_rf_urbana.pkl",
        "metrics": "time_metrics_urbana.json",
    },
    "disperso": {
        "tipos": {"mensual", "rural", "disperso"},
        "delta_min": 3.0,
        "delta_max": 1200.0,  # 20 min: tramos en vehículo más largos
        "min_samples": 30,
        "pkl": "time_rf_disperso.pkl",
        "metrics": "time_metrics_disperso.json",
    },
}


def _ensure_features(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    if "log_dist_m" not in df.columns:
        df["log_dist_m"] = np.log1p(df["dist_m"].astype(float))
    if "is_walk" not in df.columns:
        df["is_walk"] = (df["dist_m"] <= 80).astype(int)
    if "hour" not in df.columns:
        df["hour"] = 10
    if "is_morning" not in df.columns:
        df["is_morning"] = (df["hour"].astype(float) < 12).astype(int)
    if "has_anomalia" not in df.columns:
        df["has_anomalia"] = 0
    if "is_manual" not in df.columns:
        df["is_manual"] = 0
    if "density_50m" not in df.columns:
        df["density_50m"] = 0
    if "density_100m" not in df.columns:
        df["density_100m"] = 0
    if "tipo_ruta" not in df.columns:
        # sin columna: asumir urbana (compatibilidad con CSV viejos)
        df["tipo_ruta"] = "urbana"
    df["tipo_ruta"] = (
        df["tipo_ruta"].astype(str).str.strip().str.lower().replace({"": "urbana", "nan": "urbana"})
    )
    return df


def _train_one(
    df: pd.DataFrame,
    profile_name: str,
    cfg: Dict[str, Any],
) -> Optional[Tuple[Any, Dict[str, Any]]]:
    tipos = cfg["tipos"]
    sub = df[df["tipo_ruta"].isin(tipos)].copy()
    sub = sub.dropna(subset=["delta_seg", "dist_m"])
    sub = sub[
        (sub["delta_seg"] >= cfg["delta_min"])
        & (sub["delta_seg"] <= cfg["delta_max"])
        & (sub["dist_m"] >= 0)
    ]

    n = len(sub)
    print(f"\n── Perfil {profile_name} ──")
    print(f"   tipos={sorted(tipos)} | tramos útiles={n}")

    if n < cfg["min_samples"]:
        print(
            f"   ⚠️ Pocos tramos ({n} < {cfg['min_samples']}). "
            f"No se entrena {cfg['pkl']}. Agrega Detallados de ese tipo."
        )
        return None

    X = sub[FEATURE_COLS].astype(float)
    y = sub["delta_seg"].astype(float)

    X_train, X_test, y_train, y_test = train_test_split(
        X, y, test_size=0.2, random_state=42
    )

    model = RandomForestRegressor(
        n_estimators=200,
        max_depth=14,
        min_samples_leaf=2,
        min_samples_split=4,
        max_features="sqrt",
        random_state=42,
        n_jobs=-1,
    )
    model.fit(X_train, y_train)

    pred = model.predict(X_test)
    mae = mean_absolute_error(y_test, pred)
    medae = median_absolute_error(y_test, pred)
    r2 = r2_score(y_test, pred)

    cv = min(5, max(2, n // 50))
    cv_scores = cross_val_score(
        model, X, y, cv=cv, scoring="neg_mean_absolute_error", n_jobs=-1
    )
    cv_mae = float(-cv_scores.mean())

    metrics: Dict[str, Any] = {
        "profile": profile_name,
        "tipos_ruta": sorted(tipos),
        "n_samples": int(n),
        "mae_seg": round(float(mae), 2),
        "medae_seg": round(float(medae), 2),
        "r2": round(float(r2), 3),
        "cv_mae_seg": round(cv_mae, 2),
        "y_median": round(float(y.median()), 2),
        "y_mean": round(float(y.mean()), 2),
        "feature_importance": {
            col: round(float(imp), 4)
            for col, imp in sorted(
                zip(FEATURE_COLS, model.feature_importances_),
                key=lambda x: -x[1],
            )
        },
        "trained_at": datetime.now().isoformat(sep=" ", timespec="seconds"),
        "features": FEATURE_COLS,
        "delta_seg_range": [cfg["delta_min"], cfg["delta_max"]],
    }

    pkl_path = MODELS_DIR / cfg["pkl"]
    # comprimido: pesa varias veces menos en disco y al publicar; en memoria ocupa lo mismo
    joblib.dump(model, pkl_path, compress=3)
    with open(MODELS_DIR / cfg["metrics"], "w", encoding="utf-8") as f:
        json.dump(metrics, f, indent=2, ensure_ascii=False)

    print(f"   ✅ Guardado {pkl_path.name}")
    print(f"   MAE {mae:.1f}s | MedAE {medae:.1f}s | R² {r2:.3f} | CV MAE {cv_mae:.1f}s")

    # baseline distancia
    try:
        from sklearn.linear_model import LinearRegression

        cols_base = ["dist_m", "log_dist_m"]
        mask_tr = X_train[cols_base].notna().all(axis=1)
        mask_te = X_test[cols_base].notna().all(axis=1)
        if mask_tr.sum() > 10 and mask_te.sum() > 5:
            lr = LinearRegression().fit(
                X_train.loc[mask_tr, cols_base], y_train.loc[mask_tr]
            )
            pred_lr = lr.predict(X_test.loc[mask_te, cols_base])
            print(
                f"   Baseline solo-distancia → MAE "
                f"{mean_absolute_error(y_test.loc[mask_te], pred_lr):.1f}s | "
                f"R² {r2_score(y_test.loc[mask_te], pred_lr):.3f}"
            )
    except Exception as e:
        print(f"   (Baseline omitido: {e})")

    return model, metrics


def main() -> None:
    csv_path = STORE_DIR / "tramos_features.csv"
    if not csv_path.exists():
        print("No existe store/tramos_features.csv")
        print("Corre antes: python ingest_detallado.py")
        return

    df = pd.read_csv(csv_path)
    for col in ["delta_seg", "dist_m"]:
        if col not in df.columns:
            print(f"Falta columna {col}")
            return

    df = _ensure_features(df)

    # Seguro contra basura: un tramo idéntico (mismo recorrido, mismos medidores, mismo tiempo) cuenta una vez.
    # Repetido, el modelo lo aprende doble y además puede caer en el examen, y la calificación sale inflada.
    n0 = len(df)
    df = df.drop_duplicates().reset_index(drop=True)
    if n0 - len(df):
        print(f"♻️ {n0 - len(df)} tramos repetidos ignorados ({len(df)} únicos de {n0})")

    # Solo los últimos VENTANA_MESES meses (mismo criterio que la ingesta)
    try:
        from ingest_detallado import recortar_ventana, VENTANA_MESES
        df, n_viejos = recortar_ventana(df)
        if "mes" in df.columns and df["mes"].notna().any():
            print(f"🗓️ Entrenando con {df['mes'].dropna().min()} a {df['mes'].dropna().max()} "
                  f"(ventana de {VENTANA_MESES} meses; {n_viejos} tramos más viejos fuera)")
    except Exception as e:  # noqa: BLE001
        print(f"(ventana de meses omitida: {e})")

    print("Distribución tipo_ruta en tramos:")
    print(df["tipo_ruta"].value_counts(dropna=False).to_string())

    # features compartidas (mismas columnas en ambos modelos)
    joblib.dump(FEATURE_COLS, MODELS_DIR / "time_feature_columns.pkl")

    trained: Dict[str, Dict[str, Any]] = {}
    models_ok: Dict[str, Any] = {}

    for name, cfg in PROFILES.items():
        result = _train_one(df, name, cfg)
        if result is not None:
            model, metrics = result
            models_ok[name] = model
            trained[name] = metrics

    if not trained:
        print("\n❌ No se entrenó ningún modelo. Revisa tipo_ruta en el CSV y cantidad de Detallados.")
        return

    # Legado: antes se guardaba time_rf_model.pkl = copia del urbano (166 MB más en disco y en memoria).
    # Ya no se usa: el optimizador carga urbana/disperso. Se borra la copia vieja si existe.
    legacy_name = "urbana" if "urbana" in models_ok else next(iter(models_ok))
    try:
        (MODELS_DIR / "time_rf_model.pkl").unlink()
    except OSError:
        pass
    with open(MODELS_DIR / "time_metrics.json", "w", encoding="utf-8") as f:
        json.dump(trained[legacy_name], f, indent=2, ensure_ascii=False)

    summary = {
        "trained_at": datetime.now().isoformat(sep=" ", timespec="seconds"),
        "profiles": trained,
        "legacy_model": legacy_name,
        "files": {
            "urbana": "time_rf_urbana.pkl",
            "disperso": "time_rf_disperso.pkl",
            "features": "time_feature_columns.pkl",
        },
    }
    with open(MODELS_DIR / "time_models_summary.json", "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)

    print("\n========== RESUMEN ==========")
    for name, m in trained.items():
        print(
            f"  {name}: n={m['n_samples']} | MAE={m['mae_seg']}s | R²={m['r2']}"
        )
    print("Listo. Reinicia el backend para cargar los modelos nuevos.")


if __name__ == "__main__":
    main()
    