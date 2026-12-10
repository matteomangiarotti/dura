"""Importa una volta sola le corse registrate su Strava prima di usare Garmin.

Legge l'archivio esportato da Strava (Impostazioni > Il mio account >
Scarica o elimina il tuo account > "Richiedi un archivio": file export_*.zip)
e prende le corse dell'anno indicato fatte prima della prima corsa Garmin
di data/activities.json.

Scrive:
  - data/strava.json      corse nello stesso formato di activities.json
                          (garmin_id = "strava-<id>", source = "strava"), senza
                          coordinate. Il file non si aggiorna piu' da solo.
  - data/gps.enc.json     i percorsi, cifrati con MAP_PASSWORD come quelli Garmin.

Uso (dalla cartella scripts):
  uv run --with garminconnect --with cryptography importa_strava.py <export.zip> [anno]
"""

import csv
import io
import json
import math
import os
import sys
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).parent))
import gps_vault
from scarica_garmin import load_env, simplify_polyline, fmt_pace

TZ = ZoneInfo("Europe/Rome")  # CET/CEST: vale anche per il Belgio
GPX_NS = {"g": "http://www.topografix.com/GPX/1/1"}
FERMO_MS = 0.8  # sotto questa velocita' il tempo non conta (semafori, pause)


def num(v):
    try:
        return float(v) if v not in (None, "") else None
    except ValueError:
        return None


def haversine(a, b):
    r = 6371000
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    dp, dl = p2 - p1, math.radians(b[1] - a[1])
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def read_gpx(raw):
    """Punti (lat, lon, ele, datetime) del file GPX di Strava."""
    root = ET.fromstring(raw)
    pts = []
    for p in root.iterfind(".//g:trkpt", GPX_NS):
        t = p.find("g:time", GPX_NS)
        e = p.find("g:ele", GPX_NS)
        pts.append((
            float(p.get("lat")), float(p.get("lon")),
            float(e.text) if e is not None else None,
            datetime.fromisoformat(t.text.replace("Z", "+00:00")) if t is not None else None,
        ))
    return pts


def km_laps(pts):
    """Split di 1 km calcolati dal GPS, col solo tempo in movimento."""
    laps, dist, mov, gain, loss = [], 0.0, 0.0, 0.0, 0.0

    def close():
        pace = mov / (dist / 1000) if dist > 50 else None
        laps.append({
            "lap_index": len(laps) + 1,
            "distance_m": round(dist),
            "duration_s": round(mov),
            "avg_pace_s_km": round(pace) if pace else None,
            "avg_pace_fmt": fmt_pace(pace),
            "avg_hr": None, "max_hr": None, "avg_cadence": None,
            "elevation_gain": round(gain), "elevation_loss": round(loss),
            "avg_power": None, "intensity": None,
        })

    for a, b in zip(pts, pts[1:]):
        d = haversine(a, b)
        dt = (b[3] - a[3]).total_seconds() if a[3] and b[3] else 0
        if dt > 0 and d / dt >= FERMO_MS:
            mov += dt
        dist += d
        if a[2] is not None and b[2] is not None:
            de = b[2] - a[2]
            gain, loss = gain + max(de, 0), loss + max(-de, 0)
        if dist >= 1000:
            close()
            dist, mov, gain, loss = 0.0, 0.0, 0.0, 0.0
    if dist >= 50:
        close()
    return laps


def build_record(row, gpx_pts):
    start_utc = datetime.strptime(row["Activity Date"], "%b %d, %Y, %I:%M:%S %p").replace(tzinfo=timezone.utc)
    start = start_utc.astimezone(TZ)
    dist_m = num(row["Distance_2"]) or 0
    moving = num(row["Moving Time"]) or num(row["Elapsed Time"]) or 0
    pace = moving / (dist_m / 1000) if dist_m > 50 else None
    cad = num(row["Average Cadence"])
    rec = {
        "garmin_id": f"strava-{row['Activity ID']}",
        "source": "strava",
        "date": start.date().isoformat(),
        "start_time": start.strftime("%Y-%m-%d %H:%M:%S"),
        "name": row["Activity Name"] or "Corsa",
        "type": "running",
        "distance_m": round(dist_m),
        "distance_km": round(dist_m / 1000, 2),
        "duration_s": round(moving),
        "avg_hr": num(row["Average Heart Rate"]),
        "max_hr": num(row["Max Heart Rate"]),
        "avg_pace_s_km": round(pace) if pace else None,
        "avg_pace_fmt": fmt_pace(pace),
        "calories": num(row["Calories"]),
        "elevation_gain": num(row["Elevation Gain"]),
        "elevation_loss": num(row["Elevation Loss"]),
        # Strava salva la cadenza della corsa contando un piede solo
        "avg_cadence": round(cad * 2) if cad else None,
        "gear_name": row["Activity Gear"] or None,
        "gear_km": None,
        "laps": km_laps(gpx_pts) if gpx_pts else [],
        "hr_zones": {},
    }
    if gpx_pts:
        points = [[p[0], p[1]] for p in gpx_pts]
        rec["gps_polyline"] = [[round(la, 5), round(lo, 5)] for la, lo in simplify_polyline(points)]
        rec["start_lat"], rec["start_lon"] = rec["gps_polyline"][0]
    return rec


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    export = Path(sys.argv[1])
    year = sys.argv[2] if len(sys.argv) > 2 else str(datetime.now().year)

    load_env()
    password = os.environ.get("MAP_PASSWORD", "")
    repo = Path(os.environ.get("REPO_PATH", "").strip() or Path(__file__).parent.parent)
    if not password:
        sys.exit("MAP_PASSWORD manca nel file .env")

    garmin = json.loads((repo / "data" / "activities.json").read_text(encoding="utf-8"))["activities"]
    first_garmin = min(a["date"] for a in garmin)

    with zipfile.ZipFile(export) as z:
        text = z.read("activities.csv").decode("utf-8")
        reader = csv.reader(io.StringIO(text))
        header = next(reader)
        # Il CSV ha colonne con lo stesso nome (Distance in km e poi in metri, ...):
        # la seconda copia diventa "Nome_2".
        seen, names = {}, []
        for h in header:
            seen[h] = seen.get(h, 0) + 1
            names.append(h if seen[h] == 1 else f"{h}_{seen[h]}")
        records = []
        for values in reader:
            row = dict(zip(names, values))
            if row["Activity Type"] != "Run":
                continue
            rec_date = datetime.strptime(row["Activity Date"], "%b %d, %Y, %I:%M:%S %p")
            if str(rec_date.year) != year:
                continue
            fname = row.get("Filename", "")
            pts = read_gpx(z.read(fname)) if fname.endswith(".gpx") else []
            rec = build_record(row, pts)
            if rec["date"] < first_garmin:
                records.append(rec)

    records.sort(key=lambda r: r["start_time"], reverse=True)

    # Percorsi nel file cifrato (stesse chiavi usate dalla dashboard)
    data = {"activities": records}
    gps_vault.seal(data, repo, password)

    out = {
        "_nota": f"Corse del {year} registrate su Strava prima di usare Garmin (prima del {first_garmin}). "
                 "Importate una volta dall'archivio Strava con scripts/importa_strava.py; il file non si aggiorna.",
        "activities": data["activities"],
    }
    (repo / "data" / "strava.json").write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    km = sum(r["distance_km"] for r in records)
    print(f"{len(records)} corse Strava ({km:.1f} km) prima del {first_garmin} -> data/strava.json")


if __name__ == "__main__":
    main()
