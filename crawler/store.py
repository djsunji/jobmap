"""Ablage der Stellen in Kacheln, damit die Website nur lädt, was im gewählten Umkreis liegt.

data/jobs/index.json   Übersicht: Stand, Anzahl, Quellen, Raster und Anzahl Stellen pro Kachel
data/jobs/punkte.json  alle Stellen als Punkt (Ort, Branche, Alter) – für «weitere ausserhalb» und graue Punkte
data/jobs/t<r>-<c>.json  die Stellen einer Kachel (ca. 28 × 27 km)
"""
from __future__ import annotations

import datetime as dt
import json
import math
from pathlib import Path

from common import log

GRID = {"lat0": 45.75, "lon0": 5.9, "dlat": 0.25, "dlon": 0.35}
CATS = ["Informatik", "Gesundheit & Pflege", "Detailhandel", "Gastronomie & Hotellerie", "Bau & Handwerk",
        "Logistik & Transport", "Finanzen & Versicherung", "Verwaltung & Büro", "Bildung & Soziales",
        "Industrie & Technik", "Weitere Berufe"]


def tile_of(lat: float, lon: float) -> str:
    return f"{math.floor((lat - GRID['lat0']) / GRID['dlat'])}-{math.floor((lon - GRID['lon0']) / GRID['dlon'])}"


def load(folder: Path, legacy: Path | None = None) -> list[dict]:
    """Stellen vom letzten Lauf lesen (Kacheln, sonst die alte einzelne jobs.json)."""
    idx = folder / "index.json"
    jobs: list[dict] = []
    if idx.exists():
        try:
            tiles = json.loads(idx.read_text(encoding="utf-8")).get("tiles", {})
            for key in tiles:
                f = folder / f"t{key}.json"
                if f.exists():
                    jobs += json.loads(f.read_text(encoding="utf-8")).get("jobs", [])
            return jobs
        except (OSError, ValueError) as e:
            log.warning("Alte Kacheln nicht lesbar: %s", e)
    if legacy and legacy.exists():
        try:
            return json.loads(legacy.read_text(encoding="utf-8")).get("jobs", [])
        except (OSError, ValueError):
            pass
    return []


def save(folder: Path, jobs: list[dict], now: dt.datetime, by_source: dict) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("t*.json"):
        old.unlink()
    tiles: dict[str, list] = {}
    for j in jobs:
        tiles.setdefault(tile_of(j["lat"], j["lon"]), []).append(j)
    for key, items in tiles.items():
        (folder / f"t{key}.json").write_text(json.dumps({"jobs": items}, ensure_ascii=False, separators=(",", ":")),
                                            encoding="utf-8")
    today = now.date()
    pts = []
    for j in jobs:
        try:
            days = (today - dt.date.fromisoformat(j["posted"])).days
        except (KeyError, ValueError):
            days = 99
        cat = CATS.index(j["cat"]) if j.get("cat") in CATS else len(CATS) - 1
        pts.append([round(j["lat"], 3), round(j["lon"], 3), cat, max(0, days)])
    (folder / "punkte.json").write_text(json.dumps({"cats": CATS, "p": pts}, separators=(",", ":")), encoding="utf-8")
    (folder / "index.json").write_text(json.dumps({
        "generated": now.isoformat(timespec="seconds"), "count": len(jobs), "sources": by_source,
        "grid": GRID, "tiles": {k: len(v) for k, v in sorted(tiles.items())}}, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8")
    log.info("Gespeichert: %s Stellen in %s Kacheln (%s)", len(jobs), len(tiles), folder)
