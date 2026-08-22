#!/usr/bin/env python3
"""
Entrena Random Forest mejorado: segundos entre RPU.

Features v2:
  dist_m, log_dist_m, is_walk, hour, is_morning,
  has_anomalia, is_manual, density_50m, density_100m
"""

from __future__ import annotations

import json
from pathlib import Path
from datetime import datetime

import joblib
import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestRegressor, GradientBoostingRegressor
from sklearn.model_selection import train_test_split, cross_val_score
from sklearn.metrics import mean_absolute_error, median_absolute_error, r2_score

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


def main():
    csv_path = STORE_DIR / "tramos_features.csv"
    if not csv_path.exists():
        print("No existe store/tramos_features.csv")
        print("Corre antes: python ingest_detallado.py")
        return

    df = pd.read_csv(csv_path)

    # columnas mínimas
    for col in ["delta_seg", "dist_m"]:
        if col not in df.columns:
            print(f"Falta columna {col}")
            return

    # rellenar features nuevas si vienen de una ingesta vieja
    if "log_dist_m" not in df.columns:
        df["log_dist_m"] = np.log1p(df["dist_m"].astype(float))
    if "is_walk" not in df.columns:
        df["is_walk"] = (df["dist_m"] <= 80).astype(int)
    if "is_morning" not in df.columns:
        df["is_morning"] = (df.get("hour", 12) < 12).astype(int)
    if "density_50m" not in df.columns:
        df["density_50m"] = 0
    if "density_100m" not in df.columns:
        df["density_100m"] = 0
    if "hour" not in df.columns:
        df["hour"] = 10
    if "has_anomalia" not in df.columns:
        df["has_anomalia"] = 0
    if "is_manual" not in df.columns:
        df["is_manual"] = 0

    df = df.dropna(subset=["delta_seg", "dist_m"])
    # filtro más estricto: quitar gaps de descanso
    df = df[(df["delta_seg"] >= 3) & (df["delta_seg"] <= 480)]
    df = df[df["dist_m"] >= 0]

    if len(df) < 30:
        print(f"Pocos tramos ({len(df)}). Agrega más Detallado.")
        return

    X = df[FEATURE_COLS].astype(float)
    y = df["delta_seg"].astype(float)

    X_train, X_test, y_train, y_test = train_test_split(
        X, y, test_size=0.2, random_state=42
    )

    # Random Forest principal (robusto, como ColdTrack)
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

    # cross-val rápido para estabilidad
    cv_scores = cross_val_score(
        model, X, y, cv=min(5, max(2, len(df) // 50)),
        scoring="neg_mean_absolute_error", n_jobs=-1
    )
    cv_mae = float(-cv_scores.mean())

    metrics = {
        "n_samples": int(len(df)),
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
    }

    joblib.dump(model, MODELS_DIR / "time_rf_model.pkl")
    joblib.dump(FEATURE_COLS, MODELS_DIR / "time_feature_columns.pkl")
    with open(MODELS_DIR / "time_metrics.json", "w", encoding="utf-8") as f:
        json.dump(metrics, f, indent=2, ensure_ascii=False)

    print("✅ Modelo entrenado (v2)")
    print(json.dumps(metrics, indent=2, ensure_ascii=False))

    # comparación rápida vs baseline solo-distancia (ignorar NaN)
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
                f"\nBaseline solo-distancia → MAE {mean_absolute_error(y_test.loc[mask_te], pred_lr):.1f}s "
                f"| R² {r2_score(y_test.loc[mask_te], pred_lr):.3f}"
            )
            print(f"Random Forest v2      → MAE {mae:.1f}s | R² {r2:.3f}")
    except Exception as e:
        print(f"(Baseline omitido: {e})")


if __name__ == "__main__":
    main()
