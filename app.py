import os, time, hmac, math, itertools, sqlite3, requests, json
from collections import defaultdict, deque
from datetime import date, datetime, timedelta, timezone
from flask import Flask, request, jsonify, send_from_directory
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

app = Flask(__name__, static_folder="static")
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)   # Render sits behind a proxy: use the real client IP/scheme
app.config["MAX_CONTENT_LENGTH"] = 4096          # reject big request bodies
DB = os.environ.get("DB_PATH", "agrirove.db")     # local SQLite file (only used when DATABASE_URL is empty)
DATABASE_URL = os.environ.get("DATABASE_URL", "") # Render Postgres URL; empty = use the local SQLite file
PG = DATABASE_URL.startswith("postgres")
ON_CLOUD = bool(os.environ.get("RENDER"))         # Render sets RENDER=true automatically
ROVER_KEY = os.environ.get("ROVER_KEY", "")       # secret; rover sends it as X-API-Key
if PG:
    import psycopg
    from psycopg.rows import dict_row

# ---------- validation + security ----------
LIM = {"moisture": (0, 100), "ph": (0, 14), "n": (0, 1500), "p": (0, 300), "k": (0, 1500), "acres": (0.1, 10000)}
class Bad(Exception): pass

def num(d, key):
    try: v = float(d[key])
    except (KeyError, TypeError, ValueError): raise Bad(f"{key} must be a number")
    lo, hi = LIM[key]
    if not (lo <= v <= hi): raise Bad(f"{key} must be between {lo} and {hi}")   # also rejects NaN/inf
    return v

def pick(d, key, opts):
    if d.get(key) not in opts: raise Bad(f"{key} must be one of {list(opts)}")
    return d[key]

def body():
    d = request.get_json(silent=True)
    if not isinstance(d, dict): raise Bad("JSON body required")
    return d

HITS = defaultdict(deque)
@app.before_request
def rate_limit():                                  # 60 requests / minute / IP
    if request.path == "/healthz": return          # Render's health check is not rate-limited
    q, now = HITS[request.remote_addr], time.time()
    while q and now - q[0] > 60: q.popleft()
    if len(q) >= 60: return jsonify(error="Too many requests"), 429
    q.append(now)

@app.errorhandler(Bad)
def _bad(e): return jsonify(error=str(e)), 400

@app.errorhandler(Exception)
def _err(e):
    if isinstance(e, HTTPException): return jsonify(error=e.description), e.code
    app.logger.exception(e); return jsonify(error="Server error"), 500   # no internals leaked

@app.after_request
def _headers(r):
    if ON_CLOUD: r.headers["Strict-Transport-Security"] = "max-age=31536000"   # browsers must use HTTPS
    r.headers.update({"X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
                                   "font-src https://fonts.gstatic.com; img-src 'self' blob: data:; "
                                   " script-src 'self' 'unsafe-inline'"})
    return r

def connect():
    if PG: return psycopg.connect(DATABASE_URL, row_factory=dict_row)
    c = sqlite3.connect(DB); c.row_factory = sqlite3.Row; return c

def run(sql, args=(), fetch=None):
    """Run one query on Postgres (Render) or SQLite (local). fetch = None | "one" | "all"."""
    c = connect()
    try:
        cur = c.execute(sql.replace("?", "%s") if PG else sql, args)
        out = cur.fetchone() if fetch == "one" else cur.fetchall() if fetch == "all" else None
        c.commit()
        return out
    finally:
        c.close()

ID = "SERIAL PRIMARY KEY" if PG else "INTEGER PRIMARY KEY AUTOINCREMENT"
FL = "DOUBLE PRECISION" if PG else "REAL"
TS = "TEXT DEFAULT (to_char(now() AT TIME ZONE 'UTC','YYYY-MM-DD HH24:MI:SS'))" if PG else "TEXT DEFAULT CURRENT_TIMESTAMP"
run(f"CREATE TABLE IF NOT EXISTS readings(id {ID}, ts {TS}, moisture {FL}, ph {FL}, label TEXT)")
run(f"CREATE TABLE IF NOT EXISTS soil_tests(id {ID}, ts {TS}, n {FL}, p {FL}, k {FL})")
run("CREATE TABLE IF NOT EXISTS weather_cache(cache_key TEXT PRIMARY KEY, created_at DOUBLE PRECISION NOT NULL, payload TEXT NOT NULL)")

# ---------- rover + manual data ----------
def save_reading(m, ph, label):
    run("INSERT INTO readings(moisture,ph,label) VALUES(?,?,?)", (m, ph, label))

@app.post("/api/readings")                          # rover endpoint (needs X-API-Key if ROVER_KEY is set)
def add_reading():
    if ON_CLOUD and not ROVER_KEY: return jsonify(error="ROVER_KEY is not set on the server"), 503   # never leave the public endpoint open
    if ROVER_KEY and not hmac.compare_digest(request.headers.get("X-API-Key", ""), ROVER_KEY):
        return jsonify(error="Unauthorized"), 401
    d = body(); save_reading(num(d, "moisture"), num(d, "ph"), "rover")
    return jsonify(ok=True)

@app.post("/api/manual-reading")                    # website form
def manual_reading():
    d = body(); save_reading(num(d, "moisture"), num(d, "ph"), "web")
    return jsonify(ok=True)

@app.get("/api/readings")
def list_readings():
    rows = run("SELECT * FROM readings ORDER BY id DESC LIMIT 20", fetch="all")
    return jsonify([dict(r) for r in rows])

@app.post("/api/soil-test")
def add_soil_test():
    d = body(); n, p, k = num(d, "n"), num(d, "p"), num(d, "k")
    run("INSERT INTO soil_tests(n,p,k) VALUES(?,?,?)", (n, p, k))
    return jsonify(ok=True)

@app.get("/api/soil-test")
def last_soil_test():
    r = run("SELECT * FROM soil_tests ORDER BY id DESC LIMIT 1", fetch="one")
    return jsonify(dict(r) if r else None)

# ---------- weather (built in) ----------
class Upstream(Exception): pass                     # weather service problem (message is safe to show)
CACHE = {}                                          # key -> (time, value): fewer calls = fewer rate-limit errors
HEADERS = {"User-Agent": "AgriRove/1.0 (college project)"}

def fetch_json(url, params):
    """GET weather data. Quota/429 errors are not retried; transient failures get at most 2 retries."""
    last = "no answer"
    for attempt in range(3):
        try:
            r = requests.get(url, params=params, headers=HEADERS, timeout=15)
            try: j = r.json()
            except ValueError: j = {}
            reason = (j.get("reason") or j.get("message")) if isinstance(j, dict) else None
            if r.status_code == 200 and not (isinstance(j, dict) and j.get("error")): return j
            last = reason or f"HTTP {r.status_code}"
            quota = r.status_code == 429 or any(x in str(last).lower() for x in ("daily api request limit", "quota", "rate limit"))
            app.logger.warning("Weather provider failed: %s (%s)", last, url)
            if quota: raise Upstream(str(last))
            if r.status_code < 500 and r.status_code != 408: raise Upstream(str(last))
        except Upstream:
            raise
        except requests.RequestException as e:
            last = type(e).__name__
        if attempt < 2: time.sleep(1.0 * (attempt + 1))
    raise Upstream(last)

def cached(key, ttl, make):
    """Use PostgreSQL/SQLite cache across worker restarts; keep memory cache as a fallback."""
    now = time.time()
    # Existing callers use both strings and tuples; DB cache keys must always be text.
    cache_id = json.dumps(key, sort_keys=True, default=str)
    try:
        row = run("SELECT created_at, payload FROM weather_cache WHERE cache_key=?", (cache_id,), fetch="one")
        if row and now - float(row["created_at"]) < ttl:
            value = json.loads(row["payload"])
            CACHE[key] = (float(row["created_at"]), value)
            return value
    except Exception:
        pass
    hit = CACHE.get(key)
    if hit and now - hit[0] < ttl: return hit[1]
    val = make()
    try:
        run("INSERT INTO weather_cache(cache_key,created_at,payload) VALUES(?,?,?) ON CONFLICT(cache_key) DO UPDATE SET created_at=excluded.created_at,payload=excluded.payload",
            (cache_id, now, json.dumps(val)))
    except Exception as e:
        app.logger.warning("Persistent weather cache unavailable: %s", type(e).__name__)
    if len(CACHE) > 500: CACHE.clear()
    CACHE[key] = (now, val)
    return val

def hargreaves_et0(lat, day, tmin, tmax):
    """Approximate daily reference ET0 (mm/day) using Hargreaves-Samani; not measured FAO Penman-Monteith ET0."""
    j = day.timetuple().tm_yday
    phi = math.radians(lat)
    dr = 1 + 0.033 * math.cos(2 * math.pi * j / 365)
    delta = 0.409 * math.sin(2 * math.pi * j / 365 - 1.39)
    ws = math.acos(max(-1.0, min(1.0, -math.tan(phi) * math.tan(delta))))
    ra = (24 * 60 / math.pi) * 0.0820 * dr * (ws * math.sin(phi) * math.sin(delta) + math.cos(phi) * math.cos(delta) * math.sin(ws))
    return max(0.0, 0.0023 * (0.5 * (tmax + tmin) + 17.8) * math.sqrt(max(0.0, tmax - tmin)) * ra)

def met_norway_forecast(lat, lon):
    """Free MET Norway fallback. Returns up to 9 daily forecast days; ET0 is Hargreaves-estimated."""
    url = "https://api.met.no/weatherapi/locationforecast/2.0/compact"
    r = requests.get(url, params={"lat": lat, "lon": lon},
                     headers={"User-Agent": "AgriRove/1.0 (https://github.com/akashrajbj2026/Agri-rover)"}, timeout=20)
    if r.status_code != 200: raise Upstream(f"MET Norway HTTP {r.status_code}")
    try: points = r.json()["properties"]["timeseries"]
    except (ValueError, KeyError, TypeError): raise Upstream("MET Norway returned an unexpected reply")
    grouped = {}
    for point in points:
        try:
            dt = datetime.fromisoformat(point["time"].replace("Z", "+00:00"))
            data = point["data"]; instant = data["instant"]["details"]; day = dt.date().isoformat()
            g = grouped.setdefault(day, {"temps": [], "rhs": [], "rain": 0.0})
            temp, rh = instant.get("air_temperature"), instant.get("relative_humidity")
            if temp is not None: g["temps"].append(float(temp))
            if rh is not None: g["rhs"].append(float(rh))
            precip = ((data.get("next_1_hours") or {}).get("details") or {}).get("precipitation_amount")
            if precip is not None: g["rain"] += max(0.0, float(precip))
        except (KeyError, TypeError, ValueError): continue
    days = []
    for day, g in sorted(grouped.items())[:9]:
        if not g["temps"]: continue
        d = date.fromisoformat(day); tmin, tmax = min(g["temps"]), max(g["temps"])
        days.append(dict(date=day, rain=round(g["rain"], 2), prob=100 if g["rain"] >= 1 else 0,
                         et0=round(hargreaves_et0(lat, d, tmin, tmax), 2), tmax=tmax,
                         tmean=round(sum(g["temps"]) / len(g["temps"]), 1),
                         rh=round(sum(g["rhs"]) / len(g["rhs"]), 1) if g["rhs"] else None))
    if len(days) < 3: raise Upstream("MET Norway forecast has insufficient daily data")
    return days

def geocode(place):
    def make():
        try:
            r = fetch_json("https://geocoding-api.open-meteo.com/v1/search", {"name": place, "count": 1})
            if r.get("results"):
                x = r["results"][0]
                return x["latitude"], x["longitude"], f'{x["name"]}, {x.get("admin1", "")}'
            return None
        except Upstream as primary_error:
            app.logger.warning("Open-Meteo geocoding unavailable; trying Nominatim: %s", primary_error)
            try:
                r = requests.get("https://nominatim.openstreetmap.org/search",
                    params={"q": place, "format": "jsonv2", "limit": 1},
                    headers={"User-Agent": "AgriRove/1.0 (https://github.com/akashrajbj2026/Agri-rover)"}, timeout=15)
                r.raise_for_status()
                results = r.json()
                if not results: return None
                x = results[0]
                return float(x["lat"]), float(x["lon"]), x.get("display_name", place)
            except (requests.RequestException, ValueError, KeyError, TypeError) as fallback_error:
                raise Upstream(f"Open-Meteo geocoding: {primary_error}; Nominatim fallback: {type(fallback_error).__name__}")
    return cached("geo:" + place.lower(), 86400, make)

def day_rh(hourly, i):
    """Average relative humidity (%) of day i from the 24 hourly values; None if the API did not send them."""
    v = [x for x in hourly[i * 24:(i + 1) * 24] if x is not None]
    return sum(v) / len(v) if v else None

def rain_monthly(lat, lon):
    """Average rainfall in mm per month over the last 12 months (Open-Meteo archive). Same unit as the training dataset's 'rainfall'."""
    def make():
        end = date.today() - timedelta(days=7); start = end - timedelta(days=365)
        r = fetch_json("https://archive-api.open-meteo.com/v1/archive", {"latitude": lat, "longitude": lon,
            "start_date": start.isoformat(), "end_date": end.isoformat(), "daily": "precipitation_sum", "timezone": "auto"})
        v = [x for x in (r.get("daily") or {}).get("precipitation_sum", []) if x is not None]
        if len(v) < 300: raise Upstream("not enough rainfall history")
        return sum(v) / len(v) * 30.4
    return cached(("rain", round(lat, 1), round(lon, 1)), 86400, make)

def forecast(lat, lon):
    def make():
        try:
            r = fetch_json("https://api.open-meteo.com/v1/forecast", {
                "latitude": lat, "longitude": lon, "forecast_days": 10, "timezone": "auto",
                "daily": "precipitation_sum,precipitation_probability_max,et0_fao_evapotranspiration,temperature_2m_max,temperature_2m_mean",
                "hourly": "relative_humidity_2m"})
            try: hr, daily = (r.get("hourly") or {}).get("relative_humidity_2m") or [], r["daily"]
            except KeyError: raise Upstream("Open-Meteo returned an unexpected reply")
            return [dict(date=daily["time"][i], rain=daily["precipitation_sum"][i] or 0,
                         prob=daily["precipitation_probability_max"][i] or 0,
                         et0=daily["et0_fao_evapotranspiration"][i] or 0,
                         tmax=daily["temperature_2m_max"][i], tmean=daily["temperature_2m_mean"][i] or 0,
                         rh=day_rh(hr, i), provider="Open-Meteo") for i in range(len(daily["time"]))]
        except Upstream as primary_error:
            app.logger.warning("Open-Meteo unavailable; trying MET Norway: %s", primary_error)
            try:
                return [dict(d, provider="MET Norway (ET0 estimated)") for d in met_norway_forecast(lat, lon)]
            except (Upstream, requests.RequestException) as fallback_error:
                raise Upstream(f"Open-Meteo: {primary_error}; MET Norway fallback: {fallback_error}")
    return cached(f"fc:{round(lat, 2)}:{round(lon, 2)}", 1800, make)

# ---------- optional ML model (train with train_model.py) ----------
try:
    import joblib, numpy as np
    _b = joblib.load("crop_model.joblib") if os.path.exists("crop_model.joblib") else None   # only load a file you trained yourself
    BUNDLE = _b if isinstance(_b, dict) else None          # an old-style model file must be retrained
except Exception:
    BUNDLE = None
MODEL = BUNDLE["model"] if BUNDLE else None
FEATS = ["N level", "P level", "K level", "Soil pH", "Temperature", "Humidity", "Rainfall"]

def shap_all(x, bg):
    """Exact Shapley (SHAP) values: how many probability points each of the 7 inputs added to / removed from every crop's
    score, compared with an average case (bg = 30 typical training rows). 2^7 = 128 input combinations are evaluated."""
    n = len(x); masks = list(itertools.product((0, 1), repeat=n)); rows = []
    for m in masks:                                         # m[j]=1: feature j keeps the farmer's value, 0: replaced by a typical value
        z = bg.copy()
        for j in range(n):
            if m[j]: z[:, j] = x[j]
        rows.append(z)
    P = MODEL.predict_proba(np.vstack(rows)).reshape(len(masks), len(bg), -1).mean(axis=1)    # score of each combination, per crop
    v = {m: P[i] for i, m in enumerate(masks)}; fact = [math.factorial(i) for i in range(n + 1)]
    phi = np.zeros((n, P.shape[1]))
    for j in range(n):
        for m in masks:
            if m[j] == 0:
                s_ = sum(m); w = fact[s_] * fact[n - s_ - 1] / fact[n]
                phi[j] += w * (v[m[:j] + (1,) + m[j + 1:]] - v[m])
    return v[(0,) * n], phi                                 # base score per crop, contribution [feature][crop]

def ml_crops(area, sl, ph, m0=None, avail=1):
    """Random Forest top-5 from N/P/K level, pH, 10-day temperature + humidity, and 12-month average rainfall, with a SHAP 'why'."""
    if MODEL is None: return None
    if not (2 <= len(area) <= 80): return dict(error="Enter your area to use the AI model.")
    try:
        g = geocode(area)
        if not g: return dict(error="Area not found.")
        days = forecast(g[0], g[1]); rain = rain_monthly(g[0], g[1])
        rh = [x["rh"] for x in days if x.get("rh") is not None]
        if not rh: raise Upstream("humidity forecast missing")
        t, h = sum(x["tmean"] for x in days) / len(days), sum(rh) / len(rh)
        x = np.array([*sl, ph, t, h, rain], dtype=float)
        base, phi = shap_all(x, BUNDLE["bg"]); pr = MODEL.predict_proba([x])[0]
        shown = [LV[sl[0]], LV[sl[1]], LV[sl[2]], f"{ph:g}", f"{t:.1f} °C", f"{h:.0f} %", f"{rain:.0f} mm/month"]
        out = []
        wc = [water_check(str(MODEL.classes_[i]), m0, days, avail) for i in range(len(pr))]     # (factor, % of water need met)
        adj = [float(pr[i]) * wc[i][0] for i in range(len(pr))]; tot = sum(adj) or 1.0          # AI confidence x water check
        for rank, i in enumerate(sorted(range(len(pr)), key=lambda i: -adj[i])[:5]):
            why = sorted([dict(factor=FEATS[j], value=shown[j], points=round(float(phi[j][i]) * 100, 1)) for j in range(7)],
                         key=lambda w: -abs(w["points"])) if rank < 3 else None
            out.append(dict(crop=str(MODEL.classes_[i]).title(), prob=round(float(pr[i]) * 100), final=round(adj[i] / tot * 100),
                            water=wc[i][1], factor=wc[i][0], why=why))
        return dict(crops=out, place=g[2], inputs=dict(temp=round(t, 1), humidity=round(h), rain=round(rain)))
    except Upstream as e:
        return dict(error=f"Weather data unavailable ({e}). Showing rule-based results only.")
    except Exception:
        app.logger.exception("ML failed"); return dict(error="AI model could not run. Showing rule-based results only.")

# ---------- 1. irrigation advisory ----------
MM_TO_PCT = 0.7          # assumption: 1 mm water ~ 0.7 % soil moisture (tune after field calibration)
LOW, TARGET = 30, 45     # irrigate-below and refill-to moisture (%)

# Crop water parameters: approximate FAO-56 mid-season crop coefficient Kc and FAO-33 yield-response factor Ky.
# These are typical values entered from memory: verify against the FAO papers before citing them.
WATER = {"rice": (1.20, 1.09), "wheat": (1.15, 1.00), "maize": (1.20, 1.25), "ragi (finger millet)": (1.00, 0.80),
 "sorghum (jowar)": (1.00, 0.90), "groundnut": (1.15, 0.70), "green gram (moong)": (1.05, 0.90), "black gram (urad)": (1.05, 0.90),
 "chickpea": (1.00, 0.85), "cotton": (1.15, 0.85), "sugarcane": (1.25, 1.20), "tomato": (1.15, 1.05), "chilli": (1.05, 1.10),
 "brinjal": (1.05, 1.05), "onion": (1.05, 1.10), "turmeric": (1.10, 1.00), "cucumber / gourds": (1.00, 1.10), "mustard": (1.05, 0.90),
 "sunflower": (1.10, 0.95), "banana": (1.20, 1.20),
 # names used by the AI model's 22 crops
 "kidneybeans": (1.15, 1.15), "pigeonpeas": (1.15, 0.90), "mothbeans": (1.00, 0.80), "mungbean": (1.05, 0.90), "blackgram": (1.05, 0.90),
 "lentil": (1.10, 0.85), "pomegranate": (0.80, 0.80), "mango": (0.95, 0.90), "grapes": (0.85, 0.85), "watermelon": (1.00, 1.10),
 "muskmelon": (1.05, 1.10), "apple": (1.20, 1.00), "orange": (0.70, 1.00), "papaya": (1.00, 1.20), "coconut": (1.00, 0.90),
 "jute": (1.15, 0.90), "coffee": (1.05, 1.00)}
WP = 15                                  # wilting point (% moisture): below this the crop cannot take up water (assumption)
COVER = {0: 0.0, 1: 0.5, 2: 1.0}         # share of a water shortage the farmer can cover by irrigating (water availability Low/Medium/High)

def water_check(crop, m0, days, avail):
    """Links soil moisture, forecast rain, evaporation (temperature + humidity) and the crop's water need over the next 10 days.
    Returns (factor 0-1 that scales the crop's score, % of the crop's water need that can be met)."""
    kcky = WATER.get(crop.lower())
    if m0 is None or kcky is None: return 1.0, None
    kc, ky = kcky; m, need, got = m0, 0.0, 0.0
    for d in days:
        eff = d["rain"] if d["prob"] >= 50 else d["rain"] * d["prob"] / 100
        etc = kc * d["et0"]                                                    # water the crop wants today (mm)
        eta = etc * (1.0 if m >= LOW else max(0.0, (m - WP) / (LOW - WP)))     # dry soil -> crop can take up less
        need += etc; got += eta
        m = max(0, min(60, m + (eff - eta) * MM_TO_PCT))                       # soil moisture carried to the next day
    sat = got / need if need > 0 else 1.0
    sat += COVER[avail] * (1 - sat)                                            # irrigation covers part of the shortage
    return round(max(0.0, 1 - ky * (1 - sat)), 3), round(sat * 100)            # FAO-33: relative yield = 1 - Ky (1 - supply/need)

def project(m0, days):
    """Soil moisture (%) day by day: likely rain adds water, evapotranspiration removes it (simple water balance)."""
    m, proj = m0, []
    for d in days:
        eff_rain = d["rain"] if d["prob"] >= 50 else d["rain"] * d["prob"] / 100
        m = max(0, min(60, m + (eff_rain - d["et0"]) * MM_TO_PCT))
        proj.append(round(m, 1))
    return proj

@app.get("/api/irrigation")
def irrigation():
    place = request.args.get("place", "").strip()
    if not (2 <= len(place) <= 80): raise Bad("Enter a valid place name")
    try: g = geocode(place)
    except Upstream as e: return jsonify(error=f"Weather service unavailable ({e}). Try again in a minute."), 502
    if not g: return jsonify(error="Place not found"), 400
    lat, lon, name = g
    row = run("SELECT * FROM readings WHERE moisture IS NOT NULL ORDER BY id DESC LIMIT 1", fetch="one")
    if not row: return jsonify(error="No rover moisture reading yet"), 400
    m0 = row["moisture"]
    try: days = forecast(lat, lon)
    except Upstream as e: return jsonify(error=f"Weather service unavailable ({e}). Try again in a minute."), 502
    proj = project(m0, days)
    rain48 = sum(d["rain"] for d in days[:2] if d["prob"] >= 60)
    first_low = next((i for i, v in enumerate(proj) if v < LOW), None)
    need_mm = round((TARGET - m0) / MM_TO_PCT, 1)
    if m0 < LOW and rain48 >= 5:
        dec, why = "WAIT", f"Soil is dry ({m0}%) but about {rain48:.0f} mm of rain is likely within 48 hours."
    elif m0 < LOW:
        dec, why = "IRRIGATE", f"Soil is dry ({m0}%, limit {LOW}%) and no meaningful rain is expected soon. Apply about {need_mm} mm."
    elif first_low is not None and first_low <= 1 and rain48 < 5:
        dec, why = "IRRIGATE", f"Moisture is {m0}% but is projected to fall below {LOW}% within 2 days with no rain."
    elif first_low is not None:
        dec, why = "NOT YET", f"Moisture {m0}% is fine now; projected to cross {LOW}% around {days[first_low]['date']}. Recheck then."
    else:
        dec, why = "NO", f"Moisture {m0}% stays above {LOW}% for the next 10 days (forecast rain included)."
    return jsonify(place=name, moisture=m0, reading_time=row["ts"], decision=dec, reason=why,
                   days=[dict(d, projected=p) for d, p in zip(days, proj)])

# ---------- 2. crop advisory ----------
def level(v, a, b): return 0 if v < a else (1 if v < b else 2)  # Low/Med/High (kg/ha, Indian ratings)

# name, pH range, seasons, N/P/K demand (0 low..2 high), water need (0..2)
CROPS = [
 ("Rice", 5.5, 7.0, ["Kharif", "Rabi"], (2, 1, 1), 2), ("Wheat", 6.0, 7.5, ["Rabi"], (2, 1, 1), 1),
 ("Maize", 5.8, 7.0, ["Kharif", "Rabi", "Zaid"], (2, 1, 1), 1), ("Ragi (finger millet)", 5.0, 7.5, ["Kharif"], (1, 0, 0), 0),
 ("Sorghum (jowar)", 5.5, 8.0, ["Kharif", "Rabi"], (1, 0, 0), 0), ("Groundnut", 6.0, 7.0, ["Kharif", "Rabi"], (0, 1, 1), 1),
 ("Green gram (moong)", 6.0, 7.5, ["Kharif", "Zaid"], (0, 1, 0), 0), ("Black gram (urad)", 6.0, 7.5, ["Kharif", "Rabi"], (0, 1, 0), 0),
 ("Chickpea", 6.0, 8.0, ["Rabi"], (0, 1, 0), 0), ("Cotton", 6.0, 8.0, ["Kharif"], (2, 1, 1), 1),
 ("Sugarcane", 6.0, 8.0, ["Kharif", "Rabi"], (2, 1, 2), 2), ("Tomato", 6.0, 7.0, ["Kharif", "Rabi", "Zaid"], (2, 2, 2), 1),
 ("Chilli", 6.0, 7.0, ["Kharif", "Rabi"], (2, 1, 1), 1), ("Brinjal", 5.5, 6.8, ["Kharif", "Rabi", "Zaid"], (2, 1, 1), 1),
 ("Onion", 6.0, 7.5, ["Rabi", "Kharif"], (1, 1, 1), 1), ("Turmeric", 5.5, 7.5, ["Kharif"], (1, 1, 2), 2),
 ("Cucumber / gourds", 6.0, 7.0, ["Zaid", "Kharif"], (1, 1, 1), 1), ("Mustard", 6.0, 7.5, ["Rabi"], (1, 1, 0), 0),
 ("Sunflower", 6.0, 7.5, ["Kharif", "Rabi", "Zaid"], (1, 1, 1), 0), ("Banana", 6.0, 7.5, ["Kharif", "Rabi", "Zaid"], (2, 1, 2), 2),
]
LV = ["low", "medium", "high"]

def soil_levels(n, p, k): return level(n, 280, 560), level(p, 10, 25), level(k, 110, 280)

# Typical recommended nutrient dose, kg per hectare (N, P2O5, K2O) for medium-fertility soil. Approximate values from
# common state/ICAR-style guides: VERIFY with TNAU / your local agriculture office before relying on them.
DOSE = {"Rice": (120, 40, 40), "Wheat": (120, 60, 40), "Maize": (135, 62, 50), "Ragi (finger millet)": (60, 30, 30),
        "Sorghum (jowar)": (80, 40, 40), "Groundnut": (25, 50, 75), "Green gram (moong)": (25, 50, 25),
        "Black gram (urad)": (25, 50, 25), "Chickpea": (25, 50, 25), "Cotton": (80, 40, 40), "Sugarcane": (275, 62, 112),
        "Tomato": (120, 80, 60), "Chilli": (120, 60, 30), "Brinjal": (100, 50, 50), "Onion": (60, 60, 30),
        "Turmeric": (125, 60, 108), "Cucumber / gourds": (60, 50, 50), "Mustard": (80, 40, 40),
        "Sunflower": (60, 90, 60), "Banana": (200, 60, 300)}
FACT = (1.25, 1.0, 0.75)        # soil test Low -> 125 % of the dose, Medium -> 100 %, High -> 75 %

def fert_plan(crop, sl):
    """Nutrient amounts (kg/ha) adjusted for the soil's N/P/K level, converted to urea (46 % N), DAP (18-46-0), MOP (60 % K2O)."""
    base = DOSE.get(crop)
    if not base: return None
    N, P, K = (round(b * FACT[l]) for b, l in zip(base, sl))
    dap = P / 0.46; urea = max(0.0, (N - dap * 0.18) / 0.46); mop = K / 0.60     # DAP also supplies some N, so urea is reduced
    ac = 1 / 2.471                                                               # hectare -> acre
    return dict(N=N, P2O5=P, K2O=K, per_ha=dict(urea=round(urea), dap=round(dap), mop=round(mop)),
                per_acre=dict(urea=round(urea * ac), dap=round(dap * ac), mop=round(mop * ac)))

def to_dt(v):
    try:
        if isinstance(v, str): v = datetime.fromisoformat(v.replace("Z", "+00:00"))
        return v.astimezone(timezone.utc).replace(tzinfo=None) if v.tzinfo else v
    except Exception: return None

def soil_outlook(area):
    """Soil change over time: moisture now, its trend over the last 7 days, and the 10-day projection from the forecast."""
    rows = run("SELECT moisture, ts FROM readings WHERE moisture IS NOT NULL ORDER BY id DESC LIMIT 50", fetch="all") or []
    if not rows: return None
    out, now, pts = dict(moisture=rows[0]["moisture"]), datetime.utcnow(), []
    for r in rows:
        t = to_dt(r["ts"])
        if t and (now - t).total_seconds() <= 7 * 86400: pts.append((t, r["moisture"]))
    if len(pts) >= 2:
        pts.sort(); span = (pts[-1][0] - pts[0][0]).total_seconds() / 86400
        if span >= 0.5: out["trend"] = round((pts[-1][1] - pts[0][1]) / span, 1)        # % per day
    if 2 <= len(area) <= 80:
        try:
            g = geocode(area)
            if g:
                proj = project(out["moisture"], forecast(g[0], g[1]))
                out.update(min_proj=min(proj), end_proj=proj[-1], stress=min(proj) < LOW)
        except Upstream: pass
    return out

@app.post("/api/crops")
def crops():
    d = body()
    ph, season, water = num(d, "ph"), pick(d, "season", ("Kharif", "Rabi", "Zaid")), int(pick(d, "water", ("0", "1", "2", 0, 1, 2)))
    sl = soil_levels(num(d, "n"), num(d, "p"), num(d, "k"))
    area = str(d.get("area", "")).strip()
    outlook = soil_outlook(area); m0 = outlook["moisture"] if outlook else None
    days = []
    if outlook and 2 <= len(area) <= 80:
        try:
            g = geocode(area); days = forecast(g[0], g[1]) if g else []
        except Upstream: days = []
    out = []
    for name, lo, hi, seasons, need, wneed in CROPS:
        notes, score, plan = [], 0, fert_plan(name, sl)
        gap = 0 if lo <= ph <= hi else min(abs(ph - lo), abs(ph - hi))
        score += 40 if gap == 0 else (20 if gap <= 0.5 else 0)
        if gap > 0.5: notes.append(f"pH {ph} outside ideal {lo}-{hi}")
        if season in seasons: score += 30
        else: notes.append(f"not a usual {season} crop")
        for nm, nd, have, key in zip("NPK", need, sl, ("N", "P2O5", "K2O")):
            if have >= nd: score += 10
            else: notes.append(f"{nm} is {LV[have]} (crop needs {LV[nd]}): apply about {plan[key] if plan else '?'} kg {key}/ha")
        score += 10 if wneed <= water else 0
        if wneed > water: notes.append("needs more water than you have")
        f, sat = water_check(name, m0, days, water)
        if sat is not None and f < 0.95: notes.append(f"water check: soil + forecast rain meet only {sat}% of its 10-day water need")
        out.append(dict(crop=name, score=max(0, round(score * 100 / 110 * f)), notes=notes, fert=plan))
    out.sort(key=lambda x: -x["score"])
    amend = []
    if ph < 5.5: amend.append("Soil is acidic: apply agricultural lime (ask your local agriculture office for the quantity).")
    if ph > 8.0: amend.append("Soil is alkaline: apply gypsum / sulphur and organic matter.")
    return jsonify(levels=dict(N=LV[sl[0]], P=LV[sl[1]], K=LV[sl[2]]), crops=out[:6], amendments=amend,
                   ml=ml_crops(area, sl, ph, m0, water), ml_available=MODEL is not None, outlook=outlook)

# ---------- 3. farming method advisory ----------
@app.post("/api/method")
def method():
    d = body()
    size, src, budget = num(d, "acres"), pick(d, "water_source", ("rainfed", "borewell", "canal")), pick(d, "budget", ("low", "medium", "high"))
    tex, labour, ph = pick(d, "texture", ("sandy", "loam", "clay")), pick(d, "labour", ("low", "high")), num(d, "ph")
    sl = soil_levels(num(d, "n"), num(d, "p"), num(d, "k"))
    m = []
    if src in ("borewell", "canal") and budget != "low":
        m.append(("Drip irrigation + mulching", "Saves 30-50% water; fits row/vegetable crops."))
    elif src == "rainfed":
        m.append(("Rain-fed dryland farming", "Contour bunds, farm ponds, drought-tolerant crops (millets, pulses)."))
    else:
        m.append(("Furrow / basin irrigation with mulching", "Low cost; mulch to cut evaporation."))
    if budget == "low" or sum(sl) <= 2:
        m.append(("Organic / natural farming", "Compost, vermicompost, green manure; cheap and rebuilds low-fertility soil."))
    else:
        m.append(("Integrated nutrient management (INM)", "Mix chemical fertiliser with organic manure; apply only what the soil test shows is low."))
    if tex == "clay": m.append(("Raised beds / ridge-and-furrow", "Improves drainage and avoids waterlogging in heavy soil."))
    if tex == "sandy": m.append(("Heavy mulching + organic matter", "Sandy soil drains fast; add compost and irrigate in small frequent doses."))
    if size <= 1 and labour == "high": m.append(("Intercropping / multi-crop kitchen-farm", "Small plots earn more from mixed vegetables + pulses."))
    if size > 5 and labour == "low": m.append(("Mechanised sowing & row cropping", "Seed drill / power tiller to cut labour on larger land."))
    if d.get("rotation", "yes") == "yes": m.append(("Crop rotation with legumes", "Alternate cereal and pulse to restore nitrogen and break pest cycles."))
    if ph < 5.5 or ph > 8.0: m.append(("Soil reclamation first", "Correct pH (lime if acidic, gypsum/sulphur if alkaline) before intensive cropping."))
    return jsonify(methods=[dict(name=a, why=b) for a, b in m])

@app.get("/")
def home(): return send_from_directory("static", "index.html")

@app.get("/healthz")                                # Render pings this to know the app is alive
def healthz(): return "ok"

if __name__ == "__main__":
    # Local run only (on Render, gunicorn starts the app instead - see render.yaml). Never use debug in production.
    app.run(host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", 5000)), debug=False)