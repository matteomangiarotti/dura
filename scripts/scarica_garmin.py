#!/usr/bin/env python3
"""
scarica_garmin.py — il giro del mattino
───────────────────────────────────────
1. Scarica le nuove attivita' da Garmin Connect
2. Aggiorna scarpe, sonno, HRV e passi (garmin_extra.py)
3. Cifra i dati privati (gps_vault.py) e salva tutto in data/
4. Mette su Garmin le prossime sedute (garmin_allenamenti.py)
5. Pubblica su GitHub
"""

import threading
import os, sys, json, time, logging, subprocess
from datetime import datetime, timezone, timedelta
from pathlib import Path
import math

import garmin_allenamenti
import garmin_extra
import gps_vault
import strava_sync

# ── Logging ───────────────────────────────────────────────────────────────────
LOG_FILE = Path(__file__).parent / "garmin_sync.log"
GEAR_RECHECK_DAYS = 3  # giorni in cui il gear viene ricontrollato su Garmin
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ]
)
log = logging.getLogger(__name__)

# Quante attivita' rileggere da Garmin; GARMIN_FETCH_LIMIT la alza per
# recuperare lo storico (es. 300 per tornare a marzo 2026).
FETCH_LIMIT   = int(os.environ.get("GARMIN_FETCH_LIMIT", "30"))
# SOLO_LOCALE=1: scarica e salva sul PC, senza Strava e senza pubblicare.
SOLO_LOCALE   = os.environ.get("SOLO_LOCALE") == "1"
RUNNING_TYPES = {"running", "trail_running", "treadmill_running"}

# ── FC Max history ─────────────────────────────────────────────────────────────
# La fonte di verita' e' il file data/fc_max_history.json (condiviso con la
# dashboard, che puo' aggiungere nuove entry direttamente da li').
# Questa lista qui sotto e' solo il FALLBACK usato se il file non esiste.
#
# IMPORTANTE sulla data di ogni entry: e' il giorno dell'ALLENAMENTO/GIORNO in
# cui Garmin ha effettivamente registrato il nuovo valore, NON la data in cui
# viene salvata la entry. Le attivita' PRIMA di quella data continuano ad
# usare il valore precedente; quelle DA quella data in poi usano il nuovo.
FC_MAX_HISTORY_FALLBACK = [
    {"date": "2026-01-01", "fc_max": 198},
    {"date": "2026-06-19", "fc_max": 205},
]

def load_fc_max_history(repo_path):
    """Carica FC_MAX_HISTORY da data/fc_max_history.json. Se il file non
    esiste o e' malformato, usa il fallback qui sopra e lo ricrea."""
    path = Path(repo_path) / "data" / "fc_max_history.json"
    try:
        with open(path, encoding="utf-8") as f:
            history = json.load(f)
        if isinstance(history, list) and history:
            return sorted(history, key=lambda e: e["date"])
    except Exception as e:
        log.warning("fc_max_history.json non leggibile (%s), uso il fallback.", e)
    return list(FC_MAX_HISTORY_FALLBACK)

FC_MAX_HISTORY = list(FC_MAX_HISTORY_FALLBACK)  # sovrascritta in main() da load_fc_max_history()

# Zone Garmin: percentuali fisse (lower bound di ogni zona)
# Z1: 65%, Z2: 74%, Z3: 81%, Z4: 88%, Z5: 94%, tetto: 100%
GARMIN_ZONE_PCT = [
    ("Z1", 0.652, 0.742),
    ("Z2", 0.742, 0.808),
    ("Z3", 0.808, 0.884),
    ("Z4", 0.884, 0.939),
    ("Z5", 0.939, 1.000),
]

def get_fc_max_for_date(date_str):
    """Restituisce la FC max valida per una data (YYYY-MM-DD).
    Usa l'ultima entry in FC_MAX_HISTORY con date <= date_str."""
    fc = FC_MAX_HISTORY[0]["fc_max"]
    for entry in FC_MAX_HISTORY:
        if entry["date"] <= date_str:
            fc = entry["fc_max"]
        else:
            break
    return fc

def compute_hr_zones(fc_max):
    """Calcola i BPM di ogni zona Garmin dato un FC max."""
    zones = []
    for name, lo, hi in GARMIN_ZONE_PCT:
        zones.append({
            "name": name,
            "min":  round(fc_max * lo),
            "max":  round(fc_max * hi),
        })
    return zones

# ══════════════════════════════════════════════════════════════════════════════
# SEZIONE 1 — CARICA .env
# ══════════════════════════════════════════════════════════════════════════════

IN_GITHUB = os.environ.get("GITHUB_ACTIONS") == "true"

if IN_GITHUB:
    # Il repo e' pubblico, quindi anche i log dell'azione: a schermo vanno solo
    # avvisi ed errori, mai i dettagli delle corse (contengono le coordinate).
    for h in logging.getLogger().handlers:
        if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler):
            h.setLevel(logging.WARNING)

def load_env():
    env_file = Path(__file__).parent / ".env"
    if not env_file.exists():
        if IN_GITHUB:
            return  # su GitHub i valori arrivano dai Secrets
        log.error(".env non trovato in %s", env_file.parent)
        sys.exit(1)
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())

# ══════════════════════════════════════════════════════════════════════════════
# SEZIONE 2 — DATI DELLE CORSE
# ══════════════════════════════════════════════════════════════════════════════

def fmt_pace(spk):
    if not spk or spk <= 0: return "---"
    return f"{int(spk//60)}:{int(spk%60):02d}"

def activity_date(act):
    raw = act.get("startTimeLocal") or act.get("startTimeGMT","")
    return raw[:10] if raw else ""

def parse_laps(laps_raw):
    parsed = []
    for i, lap in enumerate(laps_raw or [], start=1):
        dist = lap.get("distance") or 0
        dur  = lap.get("duration") or lap.get("elapsedDuration") or 0
        hr   = lap.get("averageHR") or lap.get("averageHeartRate")
        pace = (dur/(dist/1000)) if dist > 50 else None
        # intensityType da Garmin: "WARMUP", "ACTIVE", "COOLDOWN", "REST", ecc.
        intensity = (lap.get("intensityType") or lap.get("lapType") or "").upper() or None
        parsed.append({
            "lap_index":     i,
            "distance_m":    round(dist),
            "duration_s":    round(dur),
            "avg_pace_s_km": round(pace) if pace else None,
            "avg_pace_fmt":  fmt_pace(pace),
            "avg_hr":        round(hr) if hr else None,
            "max_hr":        round(lap["maxHR"]) if lap.get("maxHR") else None,
            "avg_cadence":   round(lap["averageRunCadence"]) if lap.get("averageRunCadence") else None,
            "elevation_gain":round(lap["elevationGain"]) if lap.get("elevationGain") is not None else None,
            "elevation_loss":round(lap["elevationLoss"]) if lap.get("elevationLoss") is not None else None,
            "avg_power":     round(lap["averagePower"]) if lap.get("averagePower") else None,
            "intensity":     intensity,
        })
    return parsed

GPS_TOLERANCE_M = 2  # scarto massimo dal percorso vero dopo la semplificazione


def simplify_polyline(points, tolerance_m=GPS_TOLERANCE_M):
    """Douglas-Peucker: tiene solo i punti che servono a non allontanarsi dal
    percorso piu' di tolerance_m metri (fitti in curva, radi sui rettilinei)."""
    if len(points) < 3:
        return points
    kx = 111320 * math.cos(math.radians(points[0][0]))
    ky = 110540
    xy = [(lon * kx, lat * ky) for lat, lon in points]
    keep = [False] * len(points)
    keep[0] = keep[-1] = True
    stack = [(0, len(points) - 1)]
    while stack:
        a, b = stack.pop()
        (x1, y1), (x2, y2) = xy[a], xy[b]
        dx, dy = x2 - x1, y2 - y1
        length = math.hypot(dx, dy)
        best, best_i = 0.0, None
        for i in range(a + 1, b):
            x, y = xy[i]
            d = (abs(dy * x - dx * y + x2 * y1 - y2 * x1) / length) if length else math.hypot(x - x1, y - y1)
            if d > best:
                best, best_i = d, i
        if best_i is not None and best > tolerance_m:
            keep[best_i] = True
            stack += [(a, best_i), (best_i, b)]
    return [p for p, k in zip(points, keep) if k]


def fetch_gps_polyline(client, activity_id):
    """Scarica il percorso GPS (lat/lon) di un'attivita' a piena risoluzione
    (un punto al secondo), lo semplifica entro GPS_TOLERANCE_M metri e
    arrotonda a 5 decimali (~1 m). Ritorna [] se non disponibile (es. corsa
    su tapis roulant)."""
    try:
        detail = client.get_activity_details(activity_id, maxpoly=10000)
        poly = (detail or {}).get("geoPolylineDTO", {}).get("polyline") or []
        points = [[p["lat"], p["lon"]] for p in poly if p.get("lat") is not None and p.get("lon") is not None]
        return [[round(lat, 5), round(lon, 5)] for lat, lon in simplify_polyline(points)]
    except Exception as e:
        log.warning("    GPS non disponibile: %s", e)
        return []


def fetch_hr_zone_time(client, activity_id):
    """DEPRECATA: usava le zone di Garmin (soglie percentuali diverse dalle
    nostre, causava incoerenza col resto della dashboard). Non piu' usata,
    lasciata solo per riferimento. Usa compute_hr_zone_time_from_laps() al
    suo posto, che calcola le zone dai lap con le NOSTRE soglie."""
    try:
        zones = client.get_activity_hr_in_timezones(activity_id)
        result = {}
        for z in zones or []:
            idx = z.get("zoneNumber")
            secs = z.get("secsInZone")
            if idx and secs is not None:
                result[f"z{idx}"] = round(secs)
        return result
    except Exception as e:
        log.warning("    Zone FC (Garmin) non disponibili: %s", e)
        return {}


def compute_hr_zone_time_from_laps(laps_raw, fc_max):
    """Calcola i secondi trascorsi in ciascuna delle NOSTRE zone FC (le stesse
    percentuali della legenda in dashboard, GARMIN_ZONE_PCT), usando la FC
    media e la durata di ogni lap. Coerente al 100% con le zone mostrate nel
    resto della dashboard (a differenza delle zone native di Garmin, che
    seguono soglie percentuali diverse e causerebbero incoerenza)."""
    zones = compute_hr_zones(fc_max)  # [{'name':'Z1','min':..,'max':..}, ...]
    result = {}
    for lap in laps_raw or []:
        hr = lap.get("averageHR")
        dur = lap.get("duration") or lap.get("elapsedDuration") or 0
        if not hr or not dur:
            continue
        matched = None
        for z in zones:
            if z["min"] <= hr <= z["max"]:
                matched = z["name"]
                break
        if matched is None:
            matched = zones[0]["name"] if hr < zones[0]["min"] else zones[-1]["name"]
        key = matched.lower()
        result[key] = result.get(key, 0) + dur
    return {k: round(v) for k, v in result.items()}


def find_training_effect_anywhere(obj):
    """Cerca aerobicTrainingEffect/anaerobicTrainingEffect ovunque siano annidati
    nella risposta di get_activity(): a volte non stanno in summaryDTO o hanno
    nomi diversi dal previsto. In particolare Garmin chiama il valore aerobico
    semplicemente "trainingEffect" (non "aerobicTrainingEffect" come ci si
    aspetterebbe, mentre quello anaerobico e' "anaerobicTrainingEffect" —
    nomenclatura asimmetrica confermata via debug_training_effect.py)."""
    found = {"aerobic": None, "anaerobic": None}

    def walk(o):
        if found["aerobic"] is not None and found["anaerobic"] is not None:
            return
        if isinstance(o, dict):
            for k, v in o.items():
                lk = k.lower()
                if lk in ("aerobictrainingeffect", "trainingeffect") and isinstance(v, (int, float)) and found["aerobic"] is None:
                    found["aerobic"] = v
                elif lk == "anaerobictrainingeffect" and isinstance(v, (int, float)) and found["anaerobic"] is None:
                    found["anaerobic"] = v
                elif isinstance(v, (dict, list)):
                    walk(v)
        elif isinstance(o, list):
            for item in o:
                walk(item)

    walk(obj)
    return found["aerobic"], found["anaerobic"]


def find_sweat_loss_anywhere(obj):
    """Cerca la stima di liquidi persi (sweat loss) ovunque annidata nella
    risposta di get_activity(): Garmin la chiama "waterEstimated" (non
    "sweatLoss"/"estimatedSweatLoss" come ci si aspetterebbe — confermato
    via debug_sweat.py), e il valore puo' arrivare come stringa numerica."""
    found = {"value": None}

    def as_number(v):
        if isinstance(v, (int, float)):
            return v
        if isinstance(v, str):
            try:
                return float(v.replace(",", "."))
            except ValueError:
                return None
        return None

    def walk(o):
        if found["value"] is not None:
            return
        if isinstance(o, dict):
            for k, v in o.items():
                lk = k.lower()
                if "sweat" in lk or lk == "waterestimated":
                    num = as_number(v)
                    if num is not None and found["value"] is None:
                        found["value"] = num
                        continue
                if isinstance(v, (dict, list)):
                    walk(v)
        elif isinstance(o, list):
            for item in o:
                walk(item)

    walk(obj)
    return found["value"]


def extract_gear(act_detail):
    """Estrae nome e km scarpa dai dettagli attivita Garmin."""
    if not act_detail:
        return None, None
    # Il gear sta in metadataDTO.associatedWorkoutId o in activityDetail
    # Garmin lo mette in act_detail come lista 'metadataDTO' o 'gear'
    gear = act_detail.get("metadataDTO", {}).get("associatedCourseId")  # non questo
    # Percorso corretto: act_detail["activityDetail"]["measurements"] no
    # Garmin usa: act_detail -> "gear" lista oppure dentro "metadataDTO"
    gear_list = act_detail.get("gear") or []
    if not gear_list:
        # Prova dentro metadataDTO
        meta = act_detail.get("metadataDTO") or {}
        gear_list = meta.get("gear") or []
    if gear_list:
        g = gear_list[0] if isinstance(gear_list, list) else gear_list
        name = g.get("displayName") or g.get("customMakeModel") or g.get("makeModel")
        km   = g.get("totalDistanceMeters")
        km   = round(km/1000, 0) if km else None
        return name, km
    return None, None

def fetch_weather(lat, lon, start_time_local):
    """Chiama Open-Meteo per ottenere temperatura e condizione meteo all'ora dell'attività.

    Restituisce (temp_c, condition_str) oppure (None, None) in caso di errore.
    WMO weather codes: https://open-meteo.com/en/docs#weathervariables
    """
    if not lat or not lon or not start_time_local:
        return None, None
    try:
        import urllib.request, json as _json
        from datetime import date as _date
        date_str = start_time_local[:10]
        hour = int(start_time_local[11:13]) if len(start_time_local) >= 13 else 0
        # Usa archive per date passate (>5 giorni fa), forecast per recenti/future
        act_date = _date.fromisoformat(date_str)
        days_ago = (_date.today() - act_date).days
        is_archive = days_ago > 5
        if is_archive:
            base_url = "https://archive-api.open-meteo.com/v1/archive"
            hourly_param = "temperature_2m,weather_code"
        else:
            base_url = "https://api.open-meteo.com/v1/forecast"
            hourly_param = "temperature_2m,weathercode"
        url = (
            f"{base_url}"
            f"?latitude={lat}&longitude={lon}"
            f"&hourly={hourly_param}"
            f"&start_date={date_str}&end_date={date_str}"
            f"&timezone=auto"
        )
        req = urllib.request.Request(url, headers={"User-Agent": "garmin-dashboard/1.0"})
        resp = urllib.request.urlopen(req, timeout=8)
        data = _json.loads(resp.read())
        times = data.get("hourly", {}).get("time", [])
        temps = data.get("hourly", {}).get("temperature_2m", [])
        codes = data.get("hourly", {}).get("weather_code", data.get("hourly", {}).get("weathercode", []))
        if not times:
            return None, None
        # Trova l'indice dell'ora più vicina
        target = f"{date_str}T{hour:02d}:00"
        idx = next((i for i, t in enumerate(times) if t == target), None)
        if idx is None:
            idx = min(range(len(times)), key=lambda i: abs(int(times[i][11:13]) - hour))
        temp = round(temps[idx]) if idx < len(temps) and temps[idx] is not None else None
        code = codes[idx] if idx < len(codes) and codes[idx] is not None else None

        # WMO weather code → descrizione italiana
        WMO_IT = {
            0: "Sereno", 1: "Prevalentemente sereno", 2: "Parzialmente nuvoloso", 3: "Nuvoloso",
            45: "Nebbia", 48: "Nebbia gelata",
            51: "Pioviggine leggera", 53: "Pioviggine", 55: "Pioviggine intensa",
            61: "Pioggia leggera", 63: "Pioggia", 65: "Pioggia intensa",
            71: "Neve leggera", 73: "Neve", 75: "Neve intensa",
            80: "Rovesci leggeri", 81: "Rovesci", 82: "Rovesci intensi",
            95: "Temporale", 96: "Temporale con grandine", 99: "Temporale forte",
        }
        condition = WMO_IT.get(code, f"Codice {code}") if code is not None else None
        return temp, condition
    except Exception as e:
        log.warning("    Meteo non disponibile: %s", e)
        return None, None


def build_activity(act, laps_raw, gear_name=None, gear_km=None, gps_polyline=None, hr_zones=None):
    dist = act.get("distance") or 0
    dur  = act.get("duration") or act.get("movingDuration") or 0
    hr   = act.get("averageHR") or act.get("averageHeartRate")
    max_hr = act.get("maxHR") or act.get("maxHeartRate")
    pace = (dur/(dist/1000)) if dist > 50 else None
    lat  = act.get("startLatitude")
    lon  = act.get("startLongitude")
    start_local = act.get("startTimeLocal", "")[:19]
    weather_temp, weather_condition = fetch_weather(lat, lon, start_local)
    cadence = act.get("averageRunningCadenceInStepsPerMinute") or act.get("averageRunCadence")
    sweat_loss = act.get("waterEstimated") or act.get("estimatedSweatLoss") or act.get("sweatLoss")
    te_label = (act.get("trainingEffectLabel") or "").lower()
    return {
        "garmin_id":          act.get("activityId"),
        "date":               activity_date(act),
        "start_time":         start_local,
        "name":               act.get("activityName","Corsa"),
        "type":               act.get("activityType",{}).get("typeKey","running"),
        "distance_m":         round(dist),
        "distance_km":        round(dist/1000, 2),
        "duration_s":         round(dur),
        "avg_hr":             round(hr) if hr else None,
        "max_hr":             round(max_hr) if max_hr else None,
        "avg_pace_s_km":      round(pace) if pace else None,
        "avg_pace_fmt":       fmt_pace(pace),
        "calories":           act.get("calories"),
        "sweat_loss_ml":      round(sweat_loss) if sweat_loss else None,
        "elevation_gain":     round(act["elevationGain"]) if act.get("elevationGain") is not None else None,
        "elevation_loss":     round(act["elevationLoss"]) if act.get("elevationLoss") is not None else None,
        "avg_cadence":        round(cadence) if cadence else None,
        "training_effect_aerobic":   act.get("aerobicTrainingEffect"),
        "training_effect_anaerobic": act.get("anaerobicTrainingEffect"),
        "te_label":           te_label if te_label not in ("", "unknown") else None,
        "gear_name":          gear_name,
        "gear_km":            gear_km,
        "laps":               parse_laps(laps_raw),
        "gps_polyline":       gps_polyline or [],
        "hr_zones":           hr_zones or {},
        "start_lat":          lat,
        "start_lon":          lon,
        "weather_temp":       weather_temp,
        "weather_condition":  weather_condition,
        "fetched_at":         datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def build_other_activity(act):
    """Attivita' che non e' una corsa: solo il riassunto, senza percorso GPS.
    Durata in movimento quando c'e' (una camminata con l'orologio lasciato
    acceso non deve durare ore), altrimenti quella totale (es. calcetto)."""
    dist = act.get("distance") or 0
    dur  = act.get("movingDuration") or act.get("duration") or 0
    hr   = act.get("averageHR") or act.get("averageHeartRate")
    max_hr = act.get("maxHR") or act.get("maxHeartRate")
    return {
        "garmin_id":      act.get("activityId"),
        "date":           activity_date(act),
        "start_time":     act.get("startTimeLocal", "")[:19],
        "type":           act.get("activityType",{}).get("typeKey","other"),
        "distance_m":     round(dist),
        "distance_km":    round(dist/1000, 2),
        "duration_s":     round(dur),
        "avg_hr":         round(hr) if hr else None,
        "max_hr":         round(max_hr) if max_hr else None,
        "calories":       act.get("calories"),
        "elevation_gain": round(act["elevationGain"]) if act.get("elevationGain") is not None else None,
        "fetched_at":     datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


# ══════════════════════════════════════════════════════════════════════════════
# SEZIONE 3 — SCARPE
# ══════════════════════════════════════════════════════════════════════════════

def fetch_garmin_gear(client, activity_id):
    """Recupera nome scarpa da Garmin Connect per una singola attivita."""
    try:
        gear_list = client.get_activity_gear(activity_id)
        if gear_list:
            g = gear_list[0]
            return g.get("customMakeModel") or g.get("displayName") or g.get("gearModelName")
    except Exception as e:
        log.warning("Garmin gear fallito per %s: %s", activity_id, e)
    return None

# ══════════════════════════════════════════════════════════════════════════════
# SEZIONE 4 — PUBBLICAZIONE
# ══════════════════════════════════════════════════════════════════════════════

SYNCED_PATHS = ["data/activities.json", "data/gps.enc.json", "data/salute.enc.json",
                "data/gear.json", "data/gear", "data/strava.json", "data/strava_status.json"]

def git_push(repo_path):
    def git(*args):
        subprocess.run(["git", "-C", repo_path, *args], check=True)

    try:
        # strava_status.json esiste solo dopo il primo giro con Strava
        git("add", *[p for p in SYNCED_PATHS if (Path(repo_path) / p).exists()])
        r = subprocess.run(["git","-C",repo_path,"diff","--cached","--quiet"], capture_output=True)
        if r.returncode == 0:
            log.info("Nessuna modifica da committare.")
        else:
            git("commit", "-m", "chore: aggiorna dati Garmin [skip ci]")
        # Il bot del piano aggiorna GitHub ogni ora: senza riallinearsi il push
        # viene rifiutato. Si prosegue anche senza nuove modifiche, per inviare
        # un salvataggio rimasto indietro da un giro precedente.
        git("fetch", "origin", "main")
        git("rebase", "--autostash", "origin/main")
        git("push", "origin", "main")
        log.info("Push su GitHub completato.")
        return True
    except subprocess.CalledProcessError as e:
        log.error("Errore git: %s", e)
        subprocess.run(["git","-C",repo_path,"rebase","--abort"], capture_output=True)
        return False

def save_tokens(client):
    """Su GitHub: salva il token Garmin rinnovato, che l'azione rimette nei
    Secrets. Il file sta fuori dal repo e non viene mai committato."""
    out = os.environ.get("GARMIN_TOKENS_OUT", "").strip()
    if not out:
        return
    try:
        Path(out).write_text(client.client.dumps(), encoding="utf-8")
    except Exception as e:
        log.warning("Token Garmin non salvato: %s", type(e).__name__)

# ══════════════════════════════════════════════════════════════════════════════
# SEZIONE 5 — IL GIRO COMPLETO
# ══════════════════════════════════════════════════════════════════════════════

def main():
    load_env()
    email     = os.environ.get("GARMIN_EMAIL","").strip()
    password  = os.environ.get("GARMIN_PASSWORD","").strip()
    repo_path = os.environ.get("REPO_PATH","").strip()

    # Su GitHub si entra col token (GARMINTOKENS), senza password.
    if not os.environ.get("GARMINTOKENS") and (not email or not password):
        log.error("GARMIN_EMAIL e GARMIN_PASSWORD mancano nel .env")
        sys.exit(1)
    if not repo_path or not Path(repo_path).exists():
        log.error("REPO_PATH non valido: %s", repo_path)
        sys.exit(1)
    map_password = os.environ.get("MAP_PASSWORD","")
    if not map_password:
        log.error("MAP_PASSWORD manca nel .env: serve per cifrare i dati GPS")
        sys.exit(1)

    output_file = Path(repo_path) / "data" / "activities.json"
    output_file.parent.mkdir(exist_ok=True)

    # Carica JSON esistente
    if output_file.exists():
        with open(output_file, encoding="utf-8") as f:
            data = json.load(f)
    else:
        data = {"last_updated": None, "activities": []}

    try:
        gps_vault.restore(data, repo_path, map_password)
    except gps_vault.VaultError as e:
        log.error("Dati GPS non leggibili: %s", e)
        sys.exit(1)

    seen_ids ={a["garmin_id"] for a in data.get("activities",[])}
    # Gli altri sport (camminate, calcetto, nuoto, bici...) stanno in un elenco a
    # parte: voti, scarpe, zone e backfill restano solo per le corse.
    data.setdefault("other_activities", [])
    seen_ids |= {a["garmin_id"] for a in data["other_activities"]}
    log.info("Attivita gia salvate: %d", len(seen_ids))

    # Carica FC_MAX_HISTORY da data/fc_max_history.json (fonte di verita',
    # condivisa con la dashboard)
    global FC_MAX_HISTORY
    FC_MAX_HISTORY = load_fc_max_history(repo_path)
    log.info("FC max history caricata: %s", FC_MAX_HISTORY)

    ics_path = Path(repo_path) / "data" / "piano.ics"

    # Login Garmin
    try:
        from garminconnect import Garmin
    except ImportError:
        log.error("pip install garminconnect")
        sys.exit(1)

    log.info("Login Garmin Connect come %s...", email or "token")
    try:
        # login() usa da solo GARMINTOKENS se c'e', altrimenti email e password
        client = Garmin(email or None, password or None)
        client.login()
        log.info("Login riuscito.")
    except Exception as e:
        log.error("Login fallito: %s", e)
        sys.exit(1)
    save_tokens(client)

    log.info("Scarico le ultime %d attivita...", FETCH_LIMIT)
    try:
        activities = client.get_activities(0, FETCH_LIMIT)
    except Exception as e:
        log.error("Errore recupero attivita: %s", e)
        sys.exit(1)

    new_acts = [
        a for a in activities
        if a.get("activityType",{}).get("typeKey","") in RUNNING_TYPES
        and a.get("activityId") not in seen_ids
    ]
    log.info("Nuove attivita running: %d", len(new_acts))

    new_other = [
        a for a in activities
        if a.get("activityType",{}).get("typeKey","") not in RUNNING_TYPES
        and a.get("activityId") not in seen_ids
    ]
    for act in new_other:
        rec = build_other_activity(act)
        data["other_activities"].append(rec)
        log.info("  Altro sport %s: %s", rec["date"], rec["type"])

    if not new_acts:
        log.info("Nessuna nuova attivita — procedo con backfill gear se necessario.")

    added = 0
    for act in new_acts:
        act_id   = act.get("activityId")
        act_date = activity_date(act)
        log.info("  Processo %s (%s)...", act_id, act_date)

        # Lap
        try:
            laps_raw = client.get_activity_splits(act_id).get("lapDTOs",[])
            if laps_raw: log.info("Sample lap raw: %s", laps_raw[0])
        except Exception as e:
            log.warning("    Lap non disponibili: %s", e)
            laps_raw = []

        # Gear
        gear_name = gear_km = None
        act_detail = None
        try:
            act_detail = client.get_activity(act_id)
            gear_name, gear_km = extract_gear(act_detail)
            if gear_name:
                log.info("    Gear: %s (%s km totali)", gear_name, gear_km)
        except Exception as e:
            log.warning("    Gear non disponibile: %s", e)

        # get_activities() (lista) a volte non include cadenza, training effect
        # e talvolta FC max, che invece ci sono in get_activity() (dettaglio).
        # Prima si scartava act_detail dopo il solo uso per il gear: qui
        # riempiamo i buchi di 'act' con i dati del dettaglio completo.
        act_merged = dict(act)
        if act_detail:
            detail_summary = act_detail.get("summaryDTO") or act_detail
            for k, v in detail_summary.items():
                if act_merged.get(k) in (None, "") and v not in (None, ""):
                    act_merged[k] = v
            # Aerobic/anaerobic training effect a volte non sono in summaryDTO,
            # e Garmin chiama il valore aerobico "trainingEffect" (non
            # "aerobicTrainingEffect"): cerca ricorsivamente in tutta la
            # risposta per essere sicuri di trovarlo comunque si chiami.
            if act_merged.get("aerobicTrainingEffect") is None or act_merged.get("anaerobicTrainingEffect") is None:
                aer, anaer = find_training_effect_anywhere(act_detail)
                if act_merged.get("aerobicTrainingEffect") is None and aer is not None:
                    act_merged["aerobicTrainingEffect"] = aer
                if act_merged.get("anaerobicTrainingEffect") is None and anaer is not None:
                    act_merged["anaerobicTrainingEffect"] = anaer
            # Stessa cosa per i liquidi persi (sweat loss), nome campo non garantito.
            if act_merged.get("waterEstimated") is None:
                sw = find_sweat_loss_anywhere(act_detail)
                if sw is not None:
                    act_merged["waterEstimated"] = sw

        # GPS e zone FC (per il pannello di dettaglio nella dashboard)
        gps_polyline = fetch_gps_polyline(client, act_id)
        # Fino al 4 settembre 2026 (incluso): le zone di Garmin non erano
        # ancora corrette, quindi calcoliamo noi dai lap con le nostre soglie.
        # Dal 5 settembre 2026 in poi: le zone di Garmin sono state sistemate,
        # quindi usiamo direttamente i suoi dati (piu' precisi, al secondo).
        if act_date <= "2026-09-04":
            hr_zones = compute_hr_zone_time_from_laps(laps_raw, get_fc_max_for_date(act_date))
        else:
            hr_zones = fetch_hr_zone_time(client, act_id)
        if gps_polyline:
            log.info("    GPS: %d punti", len(gps_polyline))

        record = build_activity(act_merged, laps_raw, gear_name, gear_km, gps_polyline, hr_zones)

        data["activities"].append(record)
        added += 1
        time.sleep(1.5)

    # FC max: definito manualmente in FC_MAX_HISTORY (vedi inizio file).
    # Qui salviamo solo nel JSON per il frontend.
    data["hr_history"] = FC_MAX_HISTORY
    log.info("FC max history: %s", FC_MAX_HISTORY)

    # Backfill lap: riscarica i lap per attivita che non hanno il campo intensity
    for record in data.get("activities", []):
        laps = record.get("laps") or []
        if laps and any(l.get("intensity") is None for l in laps):
            act_id = record.get("garmin_id")
            if act_id:
                try:
                    laps_raw = client.get_activity_splits(act_id).get("lapDTOs", [])
                    if laps_raw:
                        record["laps"] = parse_laps(laps_raw)
                        log.info("  Backfill lap %s: %d lap", record.get("date"), len(record["laps"]))
                except Exception as e:
                    log.warning("  Errore backfill lap %s: %s", record.get("date"), e)

    # Backfill cadenza/training effect/FC max: get_activities() (lista) a volte
    # non li include, mentre get_activity() (dettaglio) si. Prima venivano
    # richiesti solo per il gear e scartati: qui si tappano i buchi lasciati
    # nei record gia' salvati, senza toccare il resto del record.
    for record in data.get("activities", []):
        missing = (
            record.get("avg_cadence") is None
            or record.get("training_effect_aerobic") is None
            or record.get("training_effect_anaerobic") is None
            or record.get("max_hr") is None
            or record.get("sweat_loss_ml") is None
        )
        if not missing:
            continue
        act_id = record.get("garmin_id")
        if not act_id:
            continue
        try:
            act_detail = client.get_activity(act_id)
            detail_summary = act_detail.get("summaryDTO") or act_detail
            cadence = detail_summary.get("averageRunningCadenceInStepsPerMinute") or detail_summary.get("averageRunCadence")
            max_hr  = detail_summary.get("maxHR") or detail_summary.get("maxHeartRate")
            aer_deep, anaer_deep = find_training_effect_anywhere(act_detail)
            aerobic   = detail_summary.get("trainingEffect", detail_summary.get("aerobicTrainingEffect"))
            if aerobic is None:
                aerobic = aer_deep
            anaerobic = detail_summary.get("anaerobicTrainingEffect")
            if anaerobic is None:
                anaerobic = anaer_deep
            sweat = detail_summary.get("waterEstimated", detail_summary.get("estimatedSweatLoss"))
            if sweat is None:
                sweat = find_sweat_loss_anywhere(act_detail)
            changed = []
            if record.get("avg_cadence") is None and cadence:
                record["avg_cadence"] = round(cadence)
                changed.append("cadenza")
            if record.get("training_effect_aerobic") is None and aerobic is not None:
                record["training_effect_aerobic"] = aerobic
                changed.append("effetto aerobico")
            if record.get("training_effect_anaerobic") is None and anaerobic is not None:
                record["training_effect_anaerobic"] = anaerobic
                changed.append("effetto anaerobico")
            if record.get("max_hr") is None and max_hr:
                record["max_hr"] = round(max_hr)
                changed.append("FC max")
            if record.get("sweat_loss_ml") is None and sweat:
                record["sweat_loss_ml"] = round(sweat)
                changed.append("liquidi persi")
            if changed:
                log.info("  Backfill dettagli %s: %s", record.get("date"), ", ".join(changed))
        except Exception as e:
            log.warning("  Errore backfill dettagli %s: %s", record.get("date"), e)

    # Backfill fc_max_at_date: aggiorna tutte le attivita con la FC max valida alla loro data
    for record in data.get("activities", []):
        act_date = record.get("date", "2026-01-01")
        record["fc_max_at_date"] = get_fc_max_for_date(act_date)

    # Corse importate senza percorso: lo recupera e rifa' il meteo col luogo giusto.
    recent = {a.get("activityId"): a for a in activities}
    for record in data.get("activities", []):
        act = recent.get(record.get("garmin_id"))
        if not act or record.get("start_lat") is not None or act.get("startLatitude") is None:
            continue
        polyline = fetch_gps_polyline(client, record["garmin_id"])
        if polyline:
            record["gps_polyline"] = polyline
            record["start_lat"] = act["startLatitude"]
            record["start_lon"] = act["startLongitude"]
            record["weather_temp"] = record["weather_condition"] = None
            log.info("  Backfill GPS %s: %d punti", record.get("date"), len(polyline))

    # Backfill meteo per attivita senza weather_temp
    no_weather = [
        r for r in data.get("activities", [])
        if r.get("weather_temp") is None and r.get("start_time") and r.get("date")
    ]
    if no_weather:
        log.info("Backfill meteo per %d attivita...", len(no_weather))
        for record in no_weather:
            # Usa le coordinate salvate nel record; fallback a Leuven se assenti
            # (per attivita pre-aggiornamento che non hanno ancora start_lat/start_lon).
            lat = record.get("start_lat") or 50.88
            lon = record.get("start_lon") or 4.70
            start_time = record.get("start_time", "")
            temp, cond = fetch_weather(lat, lon, start_time)
            record["weather_temp"] = temp
            record["weather_condition"] = cond
            if temp is not None:
                log.info("  Meteo %s: %s°C — %s", record.get("date"), temp, cond)
            time.sleep(0.3)

    # Backfill gear da Garmin per attivita senza gear
    no_gear = [r for r in data.get("activities", []) if r.get("gear_name") is None]
    if no_gear:
        log.info("Recupero gear da Garmin per %d attivita...", len(no_gear))
        for record in no_gear:
            date   = record.get("date","")
            act_id = record.get("garmin_id")
            if act_id:
                gear_name = fetch_garmin_gear(client, act_id)
                record["gear_name"] = gear_name
                record["gear_km"]   = None
                log.info("  Gear %s: %s", date, gear_name or "nessuno")
            else:
                log.info("  Gear %s: nessuno (no activity_id)", date)

    # Ricontrolla il gear delle attivita recenti: se la scarpa e' stata
    # corretta su Garmin Connect dopo il primo sync, qui si aggiorna.
    gear_cutoff = (datetime.now() - timedelta(days=GEAR_RECHECK_DAYS)).strftime("%Y-%m-%d")
    for record in data.get("activities", []):
        act_id = record.get("garmin_id")
        if not act_id or record.get("gear_name") is None or record.get("date","") < gear_cutoff:
            continue
        gear_name = fetch_garmin_gear(client, act_id)
        if gear_name and gear_name != record.get("gear_name"):
            log.info("  Gear %s cambiato su Garmin: %s -> %s",
                     record.get("date",""), record.get("gear_name"), gear_name)
            record["gear_name"] = gear_name
            record["gear_km"]   = None

    # Scarpe, foto e km per corsa: sempre riletti interi, cosi' una correzione
    # fatta su Garmin arriva qui anche per le corse vecchie.
    gear_by_activity = None
    try:
        gear_by_activity = garmin_extra.refresh_gear(client, data, repo_path)
    except Exception as e:
        log.warning("Scarpe non aggiornate, restano i dati precedenti: %s", e)

    data["activities"].sort(key=lambda x: x.get("start_time",""), reverse=True)
    data["other_activities"].sort(key=lambda x: x.get("start_time",""), reverse=True)
    data["last_updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    gps_vault.seal(data, repo_path, map_password)
    gps_vault.seal_strava(repo_path, map_password)

    with open(output_file,"w",encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    log.info("Aggiunte %d nuove attivita.", added)

    # Strava si allinea solo a scarpe appena rilette da Garmin, mai a dati vecchi.
    def allinea_strava():
        if not strava_sync.configured() or SOLO_LOCALE:
            return
        if gear_by_activity is None:
            log.warning("Strava non aggiornato: scarpe Garmin non lette")
            return
        try:
            strava_sync.sync(garmin_extra.all_runs(client, gear_by_activity), repo_path)
        except Exception as e:
            log.warning("Strava non aggiornato: %s", e)

    # Strava e salute non dipendono uno dall'altra: vanno insieme.
    strava = threading.Thread(target=allinea_strava)
    strava.start()
    try:
        garmin_extra.refresh_salute(client, repo_path, map_password)
    except Exception as e:
        log.warning("Salute non aggiornata, restano i dati precedenti: %s", e)
    strava.join()

    # Prossime sedute con variazioni di ritmo nel calendario di Garmin.
    if IN_GITHUB:
        fresco = Path(os.environ.get("PIANO_FRESCO", ""))
        try:
            garmin_allenamenti.sincronizza(client, (fresco if fresco.is_file() else ics_path).read_text(encoding="utf-8"))
        except Exception as e:
            print(f"Allenamenti non mandati a Garmin: {type(e).__name__} {str(e)[:200]}")

    save_tokens(client)
    if SOLO_LOCALE:
        log.info("SOLO_LOCALE: dati salvati sul PC, niente pubblicazione.")
        return
    if not git_push(repo_path):
        sys.exit(1)
    if IN_GITHUB:
        print(f"Download completato: {added} nuove corse.")

if __name__ == "__main__":
    log.info("=" * 60)
    log.info("Garmin Sync -- %s", datetime.now().strftime("%Y-%m-%d %H:%M"))
    log.info("=" * 60)
    main()
