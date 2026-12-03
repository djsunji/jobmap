#!/usr/bin/env python3
"""Jobmap-Crawler: holt Stellen aus erlaubten Quellen und schreibt data/jobs.json für die Website.

Aufruf:  python crawler/crawl.py            (Einstellungen in crawler/sources.yaml)
         python crawler/crawl.py --dry-run  (nur zählen, nichts speichern)
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import logging
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import yaml  # noqa: E402

from classify import classify, employment_type, level, pensum, work_mode  # noqa: E402
from common import ROOT, Http, log, norm  # noqa: E402
from geocode import Geocoder  # noqa: E402
from sources import adzuna, ats, careerjet, jooble, jsonld  # noqa: E402
import discover  # noqa: E402
from registry import Registry, key_of  # noqa: E402

CH_BOX = (45.8, 47.9, 5.9, 10.6)  # lat min/max, lon min/max


def in_ch(lat, lon) -> bool:
    try:
        return CH_BOX[0] <= float(lat) <= CH_BOX[1] and CH_BOX[2] <= float(lon) <= CH_BOX[3]
    except (TypeError, ValueError):
        return False


def parse_date(v):
    if not v:
        return None
    try:
        s = str(v).strip().replace("Z", "+00:00")
        d = dt.datetime.fromisoformat(s) if "T" in s or len(s) > 10 else dt.datetime.fromisoformat(s[:10])
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return d
    except ValueError:
        return None


FOREIGN = re.compile(r"\b(usa|u\.s\.|united states|canada|mexico|brazil|germany|deutschland|france|frankreich|italy|italia|"
                     r"italien|austria|österreich|osterreich|united kingdom|england|london|ireland|spain|espana|portugal|"
                     r"netherlands|belgium|poland|polska|czech|romania|india|china|singapore|japan|australia|"
                     r"remote\s*[-–(]\s*(?:us|uk|eu|emea|americas))\b", re.I)
SWISS = re.compile(r"schweiz|switzerland|suisse|svizzera|\bch\b|\b[1-9]\d{3}\b", re.I)


def plausible(hit: dict, text: str) -> bool:
    """Schützt vor Fehltreffern der Ortssuche (z. B. «United States» → «Uster»)."""
    t = norm(text or "")
    if FOREIGN.search(t) and not SWISS.search(t):
        return False
    if hit.get("plz") and hit["plz"] in t:
        return True
    words = [w for w in re.findall(r"[a-z]{3,}", norm(hit.get("place") or ""))]
    return any(re.search(r"\b" + re.escape(w), t) for w in words)


def salary(r: dict, type_: str):
    lo, hi, per = r.get("salary_min"), r.get("salary_max"), r.get("salary_period") or "year"
    vals = [v for v in (lo, hi) if isinstance(v, (int, float)) and v > 0]
    if not vals:
        return None
    lo, hi = min(vals), max(vals)
    if per == "month":
        if type_ == "Lehrstelle" or hi < 2500:
            return {"monthly": int(round(hi, -1))}
        lo, hi = lo * 12, hi * 12
    elif per != "year":
        return None
    if not (20000 <= hi <= 400000):
        return None
    return {"min": int(round(lo, -3)), "max": int(round(hi, -3))}


def build(r: dict, geo: Geocoder, now: dt.datetime, max_age: int):
    title = re.sub(r"\s*[\(\[]?\b[mwfdhx]\s*/\s*[mwfdhx](\s*/\s*[mwfdhx])?\b[\)\]]?", "", (r.get("title") or "")).strip(" -–|,")
    title = re.sub(r"\s*[\(\[]\s*(?:[mwfdhxa]\s*/\s*)*[mwfdhxa]\s*[\)\]]|\s*\((?:all genders?|alle)\)", "", title, flags=re.I)
    title = re.sub(r"\s{2,}", " ", title).strip(" -–|,")
    if not title or not r.get("url"):
        return None
    posted = parse_date(r.get("posted"))
    if posted and (now - posted).days > max_age:
        return None
    valid = parse_date(r.get("valid_through"))
    if valid and valid < now:
        return None

    lat, lon = r.get("lat"), r.get("lon")
    plz, place = str(r.get("postal_code") or ""), r.get("city") or ""
    if not in_ch(lat, lon) or not place:
        hit = geo.lookup(postal_code=plz, city=place, text=r.get("location") or "")
        if hit and not plausible(hit, f"{plz} {place} {r.get('location') or ''}"):
            hit = None
        if hit:
            if not in_ch(lat, lon):
                lat, lon = hit["lat"], hit["lon"]
            plz = plz or hit["plz"]
            place = place or hit["place"]
    if not in_ch(lat, lon):
        return None  # nicht in der Schweiz oder Ort unbekannt
    place = place or (r.get("location") or "").split(",")[0].strip() or "Schweiz"
    place = re.sub(r"[\s,]+(CH|Schweiz|Switzerland|Suisse)$", "", place, flags=re.I) or place

    text = f"{title} {r.get('description') or ''}"
    type_ = employment_type(title, r.get("employment_raw"))
    cat, sub = classify(title, r.get("category_hint"))
    return {
        "uid": hashlib.sha1((r.get("source_id") or r["url"]).encode()).hexdigest()[:12],
        "title": title[:140],
        "company": (r.get("company") or "Unbekannte Firma").strip()[:80],
        "cat": cat, "sub": sub,
        "place": place, "plz": plz,
        "lat": round(float(lat), 5), "lon": round(float(lon), 5),
        "type": type_,
        "pensum": pensum(title, r.get("contract_time")) or pensum(r.get("description") or ""),
        "level": level(title, type_),
        "sal": salary(r, type_),
        "mode": work_mode(text, r.get("remote")),
        "posted": (posted or now).date().isoformat(),
        "url": r["url"],
        "source": r.get("source") or "",
        "logo": r.get("logo") or None,
        "desc": short(r.get("description") or "", 240),
    }


def inspect_urls(http: Http, urls: str):
    """Rohansicht von Adressen (zum Einbauen neuer Quellen): Status, robots.txt, JSON-LD und Anfang der Seite."""
    for u in [x.strip() for x in urls.split(",") if x.strip()]:
        r = http.get(u, retries=0)
        allowed = http.allowed(u)
        if r is None:
            log.info("=== %s: keine Antwort (robots erlaubt: %s)", u, allowed)
            continue
        body = r.text or ""
        log.info("=== %s → %s %s, %s Zeichen, robots erlaubt: %s, JobPosting: %s, Endadresse: %s", u, r.status_code,
                 r.headers.get("content-type"), len(body), allowed, "JobPosting" in body, r.url)
        print(re.sub(r"\s+", " ", body)[:6000])
        print("=== Links:", " ".join(sorted(set(re.findall(r'href=["\']([^"\']+)', body)))[:80]))


def test_company(cfg: dict, http: Http, geo: Geocoder, now: dt.datetime, name: str):
    """Eine Firma von Hand prüfen: gefundene Quellen und die ersten Stellen ausgeben."""
    reg = Registry()
    c = reg.items.get(key_of(name)) or reg.learn(name, "Test")
    if c["status"] in ("none", "skip"):
        c["status"] = "candidate"
    if not c.get("feeds"):
        discover.run(Http(cfg.get("user_agent", "JobmapBot/0.1"), 2), reg, minutes=5, only=c)
    log.info("Quellen von %s: %s", c["name"], c.get("feeds"))
    for f in c.get("feeds", []):
        if f.get("type") in ats.HANDLERS:
            jobs = ats.HANDLERS[f["type"]](http, f["slug"], c["name"])
        else:
            jobs = jsonld.fetch(http, [{"name": c["name"], "urls": [f["url"]], "sitemap": f.get("sitemap"),
                                        "include": f.get("include"), "max_pages": 20}])
        for j in jobs:
            if c.get("place") and not (j.get("location") or j.get("city") or j.get("postal_code") or j.get("lat")):
                j["location"] = c["place"]
        built = [j for j in (build(r, geo, now, 365) for r in jobs) if j]
        if jobs and not built:
            log.info("  Beispiel roh: %s", {k: jobs[0].get(k) for k in ("title", "location", "city", "postal_code", "url")})
        log.info("%s: %s Stellen roh, %s in der Schweiz verwertbar", f.get("type"), len(jobs), len(built))
        for j in built[:10]:
            log.info("  %s | %s %s | %s", j["title"], j["plz"], j["place"], j["url"])


PORTALS = {"Adzuna", "Jooble", "Careerjet"}


def short(text: str, n: int) -> str:
    """Kurzbeschreibung für die Karte; die volle Beschreibung steht im Inserat selbst."""
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= n:
        return text
    cut = text[:n].rsplit(" ", 1)[0].rstrip(",.;:-–")
    return cut + " …"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(ROOT / "crawler" / "sources.yaml"))
    ap.add_argument("--out", default=str(ROOT / "data" / "jobs.json"))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--discover-minutes", type=float, default=None, help="Zeitbudget für die Firmensuche (Standard aus sources.yaml)")
    ap.add_argument("--no-discover", action="store_true", help="keine neuen Firmen suchen, nur bekannte Quellen abholen")
    ap.add_argument("--discover-only", action="store_true", help="nur Firmensuche (Register), keine Stellen abholen")
    ap.add_argument("--survey", type=int, metavar="N", help="Bestandesaufnahme: N Firmen-Websites nach Bewerbungssystemen durchsehen")
    ap.add_argument("--test", metavar="FIRMA", help="nur diese Firma suchen und ihre Stellen zeigen (speichert nichts)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")

    cfg = yaml.safe_load(Path(args.config).read_text(encoding="utf-8")) or {}
    http = Http(cfg.get("user_agent", "JobmapBot/0.1"), float(cfg.get("delay_seconds", 2)))
    geo = Geocoder(http, ROOT / "crawler" / "cache" / "geocache.json")
    now = dt.datetime.now(dt.timezone.utc)

    if args.test and args.test.startswith("http"):
        return inspect_urls(http, args.test)
    if args.test:
        return test_company(cfg, http, geo, now, args.test)
    if args.discover_only:
        dcfg = cfg.get("discovery") or {}
        reg = Registry()
        discover.run(Http(cfg.get("user_agent", "JobmapBot/0.1"), float(dcfg.get("delay_seconds", 2))), reg,
                     minutes=args.discover_minutes or float(dcfg.get("minutes", 15)), max_companies=100000,
                     retry_days=int(dcfg.get("retry_days", 30)), guess_domains=bool(dcfg.get("guess_domains", True)),
                     api_delay=float(dcfg.get("api_delay_seconds", 0.5)), workday=bool(dcfg.get("workday", False)))
        reg.save()
        return
    if args.survey:
        return discover.survey(http, Registry(), n=args.survey)

    # 1) Stellenportale (Adzuna, Jooble, Careerjet)
    portal: list[dict] = []
    if (cfg.get("adzuna") or {}).get("enabled", True):
        portal += adzuna.fetch(http, cfg.get("adzuna") or {})
    if (cfg.get("jooble") or {}).get("enabled", True):
        portal += jooble.fetch(http, cfg.get("jooble") or {})
    if (cfg.get("careerjet") or {}).get("enabled", False):
        portal += careerjet.fetch(http, cfg.get("careerjet") or {})
    else:
        log.info("Careerjet ist in sources.yaml ausgeschaltet.")

    # 2) Lernen: jede Firma, die als Arbeitgeber auftaucht, kommt ins Register
    reg = Registry()
    for r in portal:
        reg.learn(r.get("company"), r.get("source") or "Portal",
                  place=", ".join(filter(None, [str(r.get("postal_code") or ""), r.get("city") or ""])) or None)
    for c in cfg.get("ats_companies") or []:
        reg.learn(c.get("name") or c.get("slug"), "Liste")
    for s in cfg.get("seed_domains") or []:
        s = {"domain": s} if isinstance(s, str) else s
        dom = re.sub(r"^https?://|/.*$", "", s.get("domain", "")).lower()
        if dom:
            reg.learn(s.get("name") or dom.removeprefix("www.").split(".")[0], "Liste", dom)

    dcfg0 = cfg.get("discovery") or {}
    if not dcfg0.get("workday", False):  # Workday blockiert Abfragen von Servern; solche Quellen entfernen
        for c in reg.items.values():
            if any(f.get("type") == "workday" for f in c.get("feeds", [])):
                c["feeds"] = [f for f in c["feeds"] if f.get("type") != "workday"]
                if c["status"] == "active" and not c["feeds"]:
                    c["status"], c["checked"], c["note"] = "none", reg.today, "nur Workday (gesperrt)"

    # 3) Firmensuche mit Zeitbudget: neue Firmen auf eigene Stellenquellen prüfen
    dcfg = cfg.get("discovery") or {}
    if not args.no_discover and dcfg.get("enabled", True):
        probe_http = Http(cfg.get("user_agent", "JobmapBot/0.1"), float(dcfg.get("delay_seconds", 2)))
        minutes = args.discover_minutes if args.discover_minutes is not None else float(dcfg.get("minutes", 15))
        discover.run(probe_http, reg, minutes=minutes, max_companies=int(dcfg.get("max_companies", 400)),
                     retry_days=int(dcfg.get("retry_days", 30)), guess_domains=bool(dcfg.get("guess_domains", True)),
                     api_delay=float(dcfg.get("api_delay_seconds", 0.5)), workday=bool(dcfg.get("workday", False)))

    # 4) Eigene Quellen der Firmen abholen (Links führen direkt zur Firma)
    direct: list[dict] = []
    for c, f in reg.active_feeds():
        try:
            if f.get("type") in ats.HANDLERS:
                jobs = ats.HANDLERS[f["type"]](http, f["slug"], c["name"])
            elif f.get("type") == "site":
                jobs = jsonld.fetch(http, [{"name": c["name"], "urls": [f["url"]], "sitemap": f.get("sitemap"),
                                            "include": f.get("include"), "max_pages": int(dcfg.get("site_max_pages", 60))}])
            else:
                continue
            if len(jobs) > int(dcfg.get("portal_threshold", 1500)):
                reg.mark_portal(c, f"{len(jobs)} Stellen in einer Quelle – vermutlich ein Stellenportal")
                log.warning("%s liefert %s Stellen – als Stellenportal aussortiert.", c["name"], len(jobs))
                continue
            reg.record_feed(f, len(jobs), True)
            for j in jobs:  # Inserat ohne Ort: bekannten Ort der Firma verwenden
                if c.get("place") and not (j.get("location") or j.get("city") or j.get("postal_code") or j.get("lat")):
                    j["location"] = c["place"]
            direct += jobs
        except Exception as e:  # eine kaputte Quelle soll den Rest nicht stoppen
            reg.record_feed(f, 0, False)
            log.warning("Fehler bei %s (%s): %s", c["name"], f.get("type"), e)
    reg.prune()
    log.info("Direkt bei Firmen: %s Stellen aus %s Quellen", len(direct), len(reg.active_feeds()))

    # Direkte Quellen zuerst: bei Doppelten gewinnt der Link zur Firma
    raw: list[dict] = direct
    raw += ats.fetch(http, cfg.get("ats_companies") or [])
    raw += jsonld.fetch(http, cfg.get("career_sites") or [])
    raw += portal
    log.info("Rohdaten: %s Stellen", len(raw))

    jobs, seen = [], set()
    for r in raw:
        j = build(r, geo, now, int(cfg.get("max_age_days", 45)))
        if not j:
            continue
        key = re.sub(r"\W+", " ", norm(f"{j['title']}|{j['company']}|{j['place']}")).strip()
        if key in seen:
            continue
        seen.add(key)
        jobs.append(j)
    # Stellen aus Portalen sammeln sich an: was heute nicht neu geholt wurde, bleibt bis keep_days alt
    keep_days = int((cfg.get("adzuna") or {}).get("keep_days", 0))
    if keep_days and Path(args.out).exists():
        try:
            old = json.loads(Path(args.out).read_text(encoding="utf-8")).get("jobs", [])
        except (OSError, ValueError):
            old = []
        uids, kept = {j["uid"] for j in jobs}, 0
        cutoff = (now - dt.timedelta(days=keep_days)).date().isoformat()
        for j in old:
            if j.get("source") not in PORTALS or j.get("uid") in uids or (j.get("posted") or "") < cutoff:
                continue
            key = re.sub(r"\W+", " ", norm(f"{j['title']}|{j['company']}|{j['place']}")).strip()
            if key in seen:
                continue
            seen.add(key)
            jobs.append(j)
            kept += 1
        log.info("Aus früheren Läufen behalten: %s Portal-Stellen (jünger als %s Tage)", kept, keep_days)
    jobs.sort(key=lambda j: j["posted"], reverse=True)
    # Obergrenze, damit die Seite auch auf dem Handy schnell lädt: alle direkten Stellen, dann die neusten aus Portalen
    max_jobs = int(cfg.get("max_jobs", 10000))
    if len(jobs) > max_jobs:
        direct_jobs = [j for j in jobs if j["source"] not in PORTALS]
        portal_jobs = [j for j in jobs if j["source"] in PORTALS][:max(0, max_jobs - len(direct_jobs))]
        jobs = sorted(direct_jobs + portal_jobs, key=lambda j: j["posted"], reverse=True)
        log.info("Auf %s Stellen begrenzt (max_jobs)", len(jobs))

    by_source: dict[str, int] = {}
    for j in jobs:
        by_source[j["source"]] = by_source.get(j["source"], 0) + 1
    log.info("Fertig: %s Stellen nach Bereinigung %s", len(jobs), by_source)

    geo.save()
    if not args.dry_run:
        reg.save()
    if args.dry_run:
        return
    if not jobs:
        log.warning("Keine Stellen gefunden – bestehende jobs.json bleibt unverändert.")
        return
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"generated": now.isoformat(timespec="seconds"), "count": len(jobs),
                               "sources": by_source, "jobs": jobs}, ensure_ascii=False, separators=(",", ":")),
                   encoding="utf-8")
    log.info("Gespeichert: %s", out)


if __name__ == "__main__":
    main()
