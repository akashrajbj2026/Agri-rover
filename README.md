# AgriRove Web (Flask + Postgres/SQLite + HTML frontend)

## Run locally
    pip install -r requirements.txt
    python train_model.py crop_data.csv     # trains the AI crop model (prints cross-validation accuracy), creates crop_model.joblib
    python app.py                           # http://localhost:5000   (uses local agrirove.db)

Flow (5 dots): 1 Sensor readings + NPK -> 2 Irrigation advisory (10-day forecast) -> 3 Area/Season/Water -> 4 Crops -> 5 Farming method.

## Deploy on Render
See render.yaml. Build: `pip install -r requirements.txt && python train_model.py crop_data.csv`.
Start: `gunicorn app:app --workers 1 --threads 4 --timeout 60 --bind 0.0.0.0:$PORT`.
Environment variables:
- DATABASE_URL  Postgres connection string (without it the app uses a local SQLite file, which Render's free tier wipes).
- ROVER_KEY     secret the rover sends as header `X-API-Key`. On Render the rover endpoint refuses all requests if this is unset.
- PYTHON_VERSION 3.12.3

## Rover (ESP32)
POST https://<your-app>.onrender.com/api/readings
Headers: Content-Type: application/json, X-API-Key: <ROVER_KEY>
Body: {"moisture": 34.5, "ph": 6.4}      (both fields required)
Use HTTPS (Render redirects plain HTTP). Free instances sleep after 15 min idle and need ~1 min to wake: use a 60 s timeout and retry.

## Security notes
- Inputs are range-checked in the browser AND on the server. Rate limit 60 req/min/IP (real client IP via ProxyFix).
- HTTPS + HSTS on Render. Keep ROVER_KEY secret (Render dashboard > Environment).
- Only load a .joblib file you trained yourself (it is a pickle); Render trains it during the build.

## Test-kit photo reader
Step 1 page -> "Read N, P, K or pH from a test-kit photo". Runs in the browser (photo never uploaded). Estimate by colour matching to YOUR kit's chart; moisture cannot be read reliably from a photo.

## How the crop advice works (v2)
- **AI model:** Random Forest on 7 inputs: N/P/K level, pH, 10-day temperature and humidity (forecast), average monthly rainfall of the last 12 months. 5-fold CV accuracy 99.4 %.
  XGBoost was tested on the same data and was not better (99.0 %), so Random Forest is kept. Retrain after pulling this version: old .joblib files are ignored.
- **Why this crop (SHAP):** for the top 3 crops the site shows how many points each input added or removed (exact Shapley values, code in `shap_all`).
- **Moisture and change over time:** the dataset has no moisture or time data, so these are handled by rules: moisture trend over the last 7 days (from rover readings),
  10-day moisture projection from the forecast, and a penalty for high-water crops when the soil is forecast to dry out. To *train* on them, log rover data for a season.
- **Water check (links moisture + weather + crop):** for every crop, `water_check` runs a 10-day water balance: soil moisture now, forecast rain, evaporation (from temperature/humidity),
  the crop's water need (Kc) and how much shortage the farmer can cover by irrigating (water availability). The result scales the score with the FAO-33 formula
  relative yield = 1 - Ky x (1 - supply/need). Kc/Ky values are approximate: verify with FAO. This part is a model of the physics, not trained: no public dataset has
  crop + soil moisture + forecast + outcome. To train on it, log rover readings and the farmers' crop outcomes for a season.
- **Fertiliser amounts:** `DOSE` table (kg N, P2O5, K2O per hectare), adjusted by soil level (low x1.25, medium x1.0, high x0.75) and converted to urea / DAP / MOP per acre.
  The doses are typical values: verify with TNAU / ICAR / your local agriculture office.
- Weather is now fetched only by the server (the old browser-side weather code was blocked by the page's security policy and the backend had no matching route).
