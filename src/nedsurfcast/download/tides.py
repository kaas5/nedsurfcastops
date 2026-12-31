"""Download the predicted tides along the Dutch coast from Rijkswaterstaat, for the period
of a forecast file, and save them as JSON: high and low waters, and a curve of the water level.

    python -m nedsurfcast.download.tides FORECAST_JSON OUTPUT_JSON

Needs no packages. These are astronomical tides, so without the effect of wind on the
water level.
"""

import argparse
import json
import math
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

API_URL = "https://ddapi20-waterwebservices.rijkswaterstaat.nl/ONLINEWAARNEMINGENSERVICES/OphalenWaarnemingen"

# Tide locations on the North Sea coast, from south to north (codes of Rijkswaterstaat)
TIDE_LOCATIONS = [
    "cadzand.2",
    "westkapelle",
    "brouwersdam.brouwershavensegat.8",
    "hoekvanholland",
    "scheveningen",
    "ijmuiden.buitenhaven",
    "denhelder.marsdiep",
    "texel.noordzee",
]

MAX_DISTANCE = 75  # km; wave stations further from the coast get no tide location
MARGIN = timedelta(days=1)  # extra time before and after the forecast
CURVE_STEP = timedelta(minutes=10)  # time step of the series of Rijkswaterstaat


def main():
    parser = argparse.ArgumentParser(description="Download the tides for the period of a forecast.")
    parser.add_argument("forecast", type=Path, help="forecast file (input)")
    parser.add_argument("output", type=Path, help="tide file to write")
    args = parser.parse_args()

    forecast = json.loads(args.forecast.read_text(encoding="utf8"))
    times = [parse_time(step["valid_time"]) for s in forecast["stations"] for step in s["forecast"]]
    start, end = min(times) - MARGIN, max(times) + MARGIN

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = pool.map(lambda code: try_download(code, start, end), TIDE_LOCATIONS)
        locations = [location for location in results if location]
    if not locations:
        sys.exit("Tides not downloaded: no location has data")

    result = {
        "source": "Rijkswaterstaat",
        "description": "Astronomical tides, without the effect of wind",
        "created": format_time(datetime.now(timezone.utc)),
        "start": format_time(start),
        "end": format_time(end),
        "units": {"height": "m, relative to NAP", "time": "UTC"},
        "locations": locations,
        "stations": {s["id"]: nearest_location(s, locations) for s in forecast["stations"]},
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, separators=(",", ":"), ensure_ascii=False), encoding="utf8")
    print(f"Saved {args.output}")


def try_download(code, start, end):
    """One tide location, or None if it fails: stations nearby then use the next nearest one."""
    try:
        location = download_location(code, start, end)
    except (OSError, ValueError, KeyError) as err:
        print(f"Skipped {code}: {err!r}", file=sys.stderr)
        return None
    print(f"{location['name']}: {len(location['extremes'])} high and low waters, "
          f"{len(location['curve']['heights'])} curve values")
    return location


def download_location(code, start, end):
    place, extremes = download_series(code, "GETETBRKD2", start, end)  # calculated high and low waters
    _, curve = download_series(code, "", start, end)                   # every 10 minutes

    # There are almost 4 high and low waters a day; fewer means that data is missing
    days = (end - start) / timedelta(days=1)
    if len(extremes) < 3 * days:
        raise ValueError(f"only {len(extremes)} high and low waters in {days:g} days")

    return {"id": code, "name": place["Naam"], "lat": place["Lat"], "lon": place["Lon"],
            "extremes": label_extremes(extremes), "curve": make_curve(curve, start, end)}


def download_series(code, group, start, end):
    """The location and the [(time, cm relative to NAP), ...] of one series of water levels."""
    data = post({
        "Locatie": {"Code": code},
        "AquoPlusWaarnemingMetadata": {
            "AquoMetadata": {
                "Compartiment": {"Code": "OW"},
                "Grootheid": {"Code": "WATHTE"},  # water level
                "Hoedanigheid": {"Code": "NAP"},
                "Groepering": {"Code": group},
                "ProcesType": "astronomisch",
            },
        },
        "Periode": {"Begindatumtijd": api_time(start), "Einddatumtijd": api_time(end)},
    })

    series = [s for s in data.get("WaarnemingenLijst") or [] if s["AquoMetadata"]["Groepering"]["Code"] == group]
    if len(series) != 1:
        raise ValueError(f"expected 1 series {group!r}, got {len(series)}")

    values = sorted(
        (datetime.fromisoformat(m["Tijdstip"]), m["Meetwaarde"]["Waarde_Numeriek"])
        for m in series[0]["MetingenLijst"]
    )
    if any(abs(cm) >= 1000 for _, cm in values):  # the API uses huge numbers for missing values
        raise ValueError("invalid value")
    return series[0]["Locatie"], values


def make_curve(values, start, end):
    """Only the heights, as their times follow from the start and the fixed step."""
    by_time = dict(values)
    count = int((end - start) / CURVE_STEP) + 1
    heights = [by_time.get(start + i * CURVE_STEP) for i in range(count)]
    if None in heights:
        raise ValueError(f"{heights.count(None)} of {count} values of the curve are missing")
    return {
        "start": format_time(start),
        "step_minutes": int(CURVE_STEP / timedelta(minutes=1)),
        "heights": [round(cm / 100, 2) for cm in heights],
    }


def label_extremes(values):
    """A value is a high water if it is above its neighbor in time, otherwise a low water."""
    extremes = []
    for i, (moment, cm) in enumerate(values):
        neighbor = values[i - 1] if i > 0 else values[1]
        extremes.append({
            "time": format_time(moment),
            "type": "high" if cm > neighbor[1] else "low",
            "height": round(cm / 100, 2),
        })
    return extremes


def nearest_location(station, locations):
    """The nearest tide location of a wave station, or None if it is too far away."""
    km, code = min((distance(station, location), location["id"]) for location in locations)
    return {"location": code, "distance_km": round(km)} if km <= MAX_DISTANCE else None


def distance(a, b):
    """Distance in km between two points with lat and lon in degrees."""
    x = math.radians(b["lon"] - a["lon"]) * math.cos(math.radians((a["lat"] + b["lat"]) / 2))
    y = math.radians(b["lat"] - a["lat"])
    return math.hypot(x, y) * 6371


def post(body, attempts=3):
    """POST to the API, with a few attempts in case the service is briefly unavailable."""
    request = urllib.request.Request(
        API_URL, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return {} if response.status == 204 else json.load(response)  # 204: no data
        except OSError as err:
            wrong_request = isinstance(err, urllib.error.HTTPError) and err.code < 500
            if wrong_request or attempt == attempts:
                raise
            time.sleep(5 * attempt)


def parse_time(text):
    """"2026-12-28T06:00Z" -> datetime"""
    return datetime.strptime(text, "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)


def format_time(moment):
    """datetime -> "2026-12-28T06:00Z", the same format as in the forecast file"""
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def api_time(moment):
    return moment.isoformat(timespec="milliseconds")


if __name__ == "__main__":
    main()
