"""Bewerbungssysteme mit öffentlichen Stellenlisten: Refline, Abacus (abacuscity.ch), Umantis, softgarden.

Alle drei veröffentlichen pro Firma eine öffentliche Stellenliste (HTML), robots.txt erlaubt das Lesen.
Gelesen wird die Liste und – wo nötig – die einzelnen Inserate (JSON-LD JobPosting, sonst Text).
Fehlt der Arbeitsort, setzt crawl.py den bekannten Ort der Firma ein.
"""
from __future__ import annotations

import html as htmllib
import re
from urllib.parse import urljoin

from common import Http, clean_text, log
from sources import jsonld

A = re.compile(r'<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.I | re.S)
TAGS = re.compile(r"<[^>]+>")
PLZ_PLACE = re.compile(r"\b([1-9]\d{3})\s+([A-ZÄÖÜÉÈ][\wäöüéèàç'.\- ]{1,30}?)(?=[\s,;<|)]|$)")
LABELLED = re.compile(r"(?:Arbeitsort|Arbeitsplatz|Einsatzort|Standort|Lieu de travail|Lieu|Luogo di lavoro)\s*:?\s*([^\n<|]{2,60})", re.I)
MAX_DETAILS = 60


def _text(s: str) -> str:
    s = re.sub(r"<(script|style)\b.*?</\1>", " ", s or "", flags=re.I | re.S)
    return re.sub(r"\s+", " ", htmllib.unescape(TAGS.sub(" ", s))).strip()


def _detail(http: Http, url: str, title: str, name: str, sid: str) -> dict:
    """Ein Inserat lesen: zuerst schema.org-JobPosting, sonst Ort aus dem Text."""
    page = http.get_text(url, robots=True, retries=1) or ""
    ld = jsonld.parse_jobpostings(page, url, name)
    if ld:
        job = ld[0]
        job.update({"source": name, "source_id": sid, "company": name, "url": url})
        job["title"] = job.get("title") or title
        return job
    text = _text(page)
    loc = ""
    m = LABELLED.search(text)
    if m:
        loc = m.group(1).strip()
    m2 = PLZ_PLACE.search(text)
    plz, city = (m2.group(1), m2.group(2).strip()) if m2 else ("", "")
    h1 = re.search(r"<h1[^>]*>(.*?)</h1>", page, re.I | re.S)
    return {"source": name, "source_id": sid, "title": clean_text(title or (h1 and _text(h1.group(1))) or ""),
            "company": name, "url": url, "location": loc or (f"{plz} {city}" if plz else ""),
            "postal_code": plz, "city": city, "description": clean_text(text, 600)}


def refline(http: Http, slug: str, name: str) -> list[dict]:
    """Refline: https://apply.refline.ch/<nr>/positions.html, Inserate mit JSON-LD."""
    base = f"https://apply.refline.ch/{slug}/positions.html"
    page = http.get_text(base, robots=True)
    if not page:
        return []
    seen, out = set(), []
    for href, label in A.findall(page):
        u = urljoin(base, href)
        if not re.search(rf"/{re.escape(slug)}/\w+/pub/\d+/index\.html", u) or u in seen:
            continue
        seen.add(u)
        if len(out) >= MAX_DETAILS:
            break
        out.append(_detail(http, u, _text(label), name, f"refline:{slug}:{u.split('/')[-4]}"))
    return out


def abacus(http: Http, slug: str, name: str) -> list[dict]:
    """Abacus-Stellenportal: https://<firma>.abacuscity.ch/de/jobportal."""
    base = f"https://{slug}/de/jobportal"
    page = http.get_text(base, robots=True)
    if not page:
        return []
    seen, out = set(), []
    for href, label in A.findall(page):
        u = urljoin(base, htmllib.unescape(href))
        m = re.search(r"/job_(\d+_\d+)/", u)
        if not m or m.group(1) in seen:
            continue
        seen.add(m.group(1))
        if len(out) >= MAX_DETAILS:
            break
        out.append(_detail(http, u, _text(label), name, f"abacus:{slug}:{m.group(1)}"))
    return out


def umantis(http: Http, slug: str, name: str) -> list[dict]:
    """Umantis (Haufe): https://<recruitingapp-nnnn>.umantis.com/Jobs/All – Titel und Ort aus der Liste."""
    base = f"https://{slug}.umantis.com/Jobs/All"
    page = http.get_text(base, robots=True)
    if not page:
        return []
    out, seen = [], set()
    # Jede Stelle steht in einer Tabellenzeile oder Kachel; den Text um den Link herum nach Ort durchsuchen
    for m in re.finditer(r'<a\b[^>]*href=["\']([^"\']*/Vacancies/(\d+)/Description/\d+[^"\']*)["\'][^>]*>(.*?)</a>', page, re.I | re.S):
        vid = m.group(2)
        title = _text(m.group(3))
        if vid in seen or not title or len(title) < 3:
            continue
        seen.add(vid)
        around = _text(page[m.end(): m.end() + 1500])
        pm = PLZ_PLACE.search(around)
        lm = LABELLED.search(around)
        out.append({"source": name, "source_id": f"umantis:{slug}:{vid}", "title": clean_text(title), "company": name,
                    "url": urljoin(base, htmllib.unescape(m.group(1))),
                    "location": (lm.group(1).strip() if lm else "") or (f"{pm.group(1)} {pm.group(2)}" if pm else ""),
                    "postal_code": pm.group(1) if pm else "", "city": pm.group(2).strip() if pm else ""})
    if not out:
        log.info("Umantis %s: keine Stellen in der Liste erkannt", slug)
    return out


def softgarden(http: Http, slug: str, name: str) -> list[dict]:
    """softgarden: Karriereseite auf eigener Domain oder <firma>.softgarden.io (slug = Hostname).
    Neue Karriereseiten bieten /jobs.feed.json (schema.org-Datenfeed für Maschinen);
    ältere Stellenbörsen /de/vacancies mit JSON-LD in jedem Inserat."""
    feed = http.get_text(f"https://{slug}/jobs.feed.json", robots=True, retries=1, quiet=True)
    if feed and feed.lstrip().startswith("{"):
        jobs = jsonld.parse_jobpostings(f'<script type="application/ld+json">{feed}</script>', f"https://{slug}/", name)
        for j in jobs:
            j["source"], j["company"] = name, name
            j["source_id"] = f"softgarden:{slug}:{j.get('url')}"
        return jobs
    base = f"https://{slug}/de/vacancies"
    page = http.get_text(base, robots=True, quiet=True)
    if not page:
        return []
    seen, out = set(), []
    for href, label in A.findall(page):
        u = urljoin(base, htmllib.unescape(href))
        m = re.search(r"/job/(\d+)/", u)
        if not m or m.group(1) in seen:
            continue
        seen.add(m.group(1))
        if len(out) >= MAX_DETAILS:
            break
        out.append(_detail(http, u.split("?")[0], _text(label), name, f"softgarden:{slug}:{m.group(1)}"))
    return out


HANDLERS = {"refline": refline, "abacus": abacus, "umantis": umantis, "softgarden": softgarden}
