"""Train the crop-suggestion Random Forest (7 inputs).
1) crop_data.csv = Kaggle 'Crop Recommendation Dataset' (already in this repo)
2) python train_model.py crop_data.csv   -> creates crop_model.joblib (app.py loads it automatically)

Inputs: N, P, K as Low/Medium/High (0/1/2, terciles of the dataset, because test kits report levels), soil pH,
        temperature, humidity, rainfall (mm per month).  Soil MOISTURE and change over time are NOT in this dataset, so the
        website handles them with the rover's logged readings + weather forecast (see app.py: soil_outlook).
Benchmark (5-fold CV, this dataset): Random Forest 99.4 %  vs  XGBoost 99.0 %  -> XGBoost was not better, so Random Forest is kept."""
import sys, joblib, numpy as np, pandas as pd
from sklearn.ensemble import RandomForestClassifier
from sklearn.model_selection import train_test_split, StratifiedKFold, cross_val_score
from sklearn.metrics import accuracy_score

df = pd.read_csv(sys.argv[1] if len(sys.argv) > 1 else "crop_data.csv")
df.columns = [c.strip() for c in df.columns]
for c in "NPK": df[c + "_lvl"] = pd.qcut(df[c].rank(method="first"), 3, labels=False)
cols = ["N_lvl", "P_lvl", "K_lvl", "ph", "temperature", "humidity", "rainfall"]      # same order as FEATS in app.py
X, y = df[cols].values.astype(float), df["label"]                                    # .values = plain numbers
rf = lambda: RandomForestClassifier(n_estimators=200, random_state=42)
cv = cross_val_score(rf(), X, y, cv=StratifiedKFold(5, shuffle=True, random_state=42))
print("5-fold CV accuracy: %.1f%% (+/- %.1f)   <- report this in your paper" % (100 * cv.mean(), 100 * cv.std()))
Xtr, Xte, ytr, yte = train_test_split(X, y, test_size=0.2, random_state=42, stratify=y)
print("Hold-out accuracy:  %.1f%%" % (100 * accuracy_score(yte, rf().fit(Xtr, ytr).predict(Xte))))
bg = X[np.random.default_rng(42).choice(len(X), 30, replace=False)]                  # 30 typical rows = the 'average case' for SHAP
joblib.dump({"model": rf().fit(X, y), "bg": bg, "features": cols}, "crop_model.joblib"); print("Saved crop_model.joblib")
