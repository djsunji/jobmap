"""Suche nach eigenen Stellenquellen von Firmen (der «lernende» Teil des Crawlers).

Für jede Firma im Register (registry.py) wird geprüft:
  1. Bewerbungssysteme mit öffentlicher Schnittstelle: Personio, Recruitee, SmartRecruiters,
     Greenhouse, Lever – über mögliche Kürzel aus dem Firmennamen.
  2. Die Website der Firma (bekannt oder als <name>.ch erraten und am Seitentitel überprüft):
     Links auf Bewerbungssysteme (inkl. Workday) und Inserate mit schema.org-JobPosting.

Nur öffentliche, für die Weitergabe gedachte Daten; robots.txt wird bei Websites beachtet.
Ein Zeit- und Anfragebudget pro Lauf sorgt dafür, dass die Suche über viele Nächte verteilt wird.
"""
from __future__ import annotations

import re
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin, urlparse

from common import Http, log
from registry import Registry, key_of, similar, slug_variants
from sources import ats, jsonld

ATS_LINKS = [
    (re.compile(r"https?://([a-z0-9][a-z0-9-]{1,60})\.jobs\.personio\.(?:de|com)", re.I), "personio"),
    (re.compile(r"https?://([a-z0-9][a-z0-9-]{1,60})\.recruitee\.com", re.I), "recruitee"),
    (re.compile(r"(?:careers|jobs)\.smartrecruiters\.com/([A-Za-z0-9][A-Za-z0-9_-]{1,60})", re.I), "smartrecruiters"),
    (re.compile(r"(?:boards|job-boards)\.(?:eu\.)?greenhouse\.io/(?:embed/job_board(?:/js)?\?for=)?([a-z0-9][a-z0-9_-]{1,60})", re.I), "greenhouse"),
    (re.compile(r"jobs\.(?:eu\.)?lever\.co/([a-z0-9][a-z0-9_.-]{1,60})", re.I), "lever"),
    (re.compile(r"(?:apply|pub|m|www)\.refline\.ch/(\d{5,7})/", re.I), "refline"),
    (re.compile(r"https?://([a-z0-9-]+\.abacuscity\.ch)", re.I), "abacus"),
    (re.compile(r"https?://(recruitingapp-\d+(?:\.[a-z]{2})?)\.umantis\.com", re.I), "umantis"),
    (re.compile(r"https?://((?!matomo|pcw|static|www)[a-z0-9-]+\.softgarden\.io)", re.I), "softgarden"),
    (re.compile(r"https?://([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([A-Za-z0-9_-]+)"), "workday"),
]
BAD_SLUGS = {"www", "api", "embed", "jobs", "careers", "static", "assets", "js", "css", "app", "login", "wday"}
CAREER_WORDS = re.compile(r"karriere|career|jobs?\b|stellen|offene|emploi|lavor|vacanc|arbeiten-bei|join", re.I)
HREF = re.compile(r'<a\b[^>]*href=["\']([^"\'#]+)["\'][^>]*>(.*?)</a>', re.I | re.S)
TITLE = re.compile(r"<title[^>]*>(.*?)</title>|<meta[^>]+property=[\"']og:site_name[\"'][^>]+content=[\"']([^\"']+)", re.I | re.S)


def _feed_ok(jobs: list[dict]) -> int:
    """Anzahl Stellen, die nach Schweiz aussehen (Ortsangaben); Rest filtert crawl.py später ohnehin."""
    ch = re.compile(r"schweiz|switzerland|suisse|svizzera|\bch\b|zürich|zurich|bern|basel|gen[eè]v|lausanne|luzern|"
                    r"st\.? ?gallen|winterthur|zug\b|lugano|aarau|baden|olten|chur|thun|biel|fribourg|neuch|sion|schaffhausen|"
                    r"solothurn|wil\b|uster|frauenfeld|rapperswil|kreuzlingen", re.I)
    return sum(1 for j in jobs if ch.search(" ".join(str(j.get(k) or "") for k in ("location", "city", "postal_code"))))


def _page_name(http: Http, url: str) -> str | None:
    """Firmenname aus dem Seitentitel der Stellenseite («Jobs bei Muster AG», «Muster AG jobs»)."""
    t = http.get_text(url, retries=0, quiet=True)
    m = TITLE.search(t or "")
    if not m:
        return None
    title = " ".join(filter(None, m.groups()))
    title = re.sub(r"(?i)\b(jobs?|stellen(angebote)?|karriere|careers?|offene|bei|at|chez|presso|aktuelle|current|openings|"
                   r"positions|postes|vacancies)\b|[|–—:\-]", " ", title)
    return re.sub(r"\s+", " ", title).strip() or None


def probe_ats(http: Http, ats_name: str, slug: str, company: str) -> dict | None:
    """Prüft ein Kürzel in einem Bewerbungssystem. Gibt eine Quelle zurück, wenn sie zur Firma passt."""
    feed_name = None
    if ats_name == "greenhouse":
        info = http.get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}", retries=0, quiet=True)
        if not info:
            return None
        feed_name = info.get("name")
    elif ats_name == "lever":
        r = http.get(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json", "limit": 1}, retries=0, quiet=True)
        if r is None:
            return None
        feed_name = _page_name(http, f"https://jobs.lever.co/{slug}")
    elif ats_name == "smartrecruiters":
        d = http.get_json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings", params={"limit": 1}, retries=0, quiet=True)
        if not d or not d.get("totalFound"):
            return None
        feed_name = ((d.get("content") or [{}])[0].get("company") or {}).get("name")
    elif ats_name == "recruitee":
        d = http.get_json(f"https://{slug}.recruitee.com/api/offers/", retries=0, quiet=True)
        if d is None:
            return None
        offers = d.get("offers") or []
        feed_name = offers[0].get("company_name") if offers else None
    elif ats_name == "personio":
        t = http.get_text(f"https://{slug}.jobs.personio.de/xml", retries=0, quiet=True)
        if not t or "<workzag-jobs" not in t:
            return None
        feed_name = _page_name(http, f"https://{slug}.jobs.personio.de/")
    else:
        return None
    # Name aus der Quelle muss passen; ohne Namen müssen Schweizer Stellen vorhanden sein
    if feed_name and similar(feed_name, company) < 0.72:
        return None
    jobs = ats.HANDLERS[ats_name](http, slug, company)
    n_ch = _feed_ok(jobs)
    if n_ch == 0:
        return None  # keine Stellen in der Schweiz (oder Namensvetterin im Ausland); nach retry_days neu prüfen
    return {"type": ats_name, "slug": slug, "jobs": n_ch}


def scan_site(http: Http, domain: str, company: str, max_pages: int = 4, workday: bool = False) -> list[dict]:
    """Website einer Firma lesen: Links auf Bewerbungssysteme und JobPosting-Inserate finden."""
    home = f"https://{domain}/"
    html = http.get_text(home, robots=True, retries=0, quiet=True)
    if not html:
        return []
    pages, seen = [(home, html)], {home}
    links = []
    for href, text in HREF.findall(html):
        u = urljoin(home, href.strip())
        if CAREER_WORDS.search(href) or CAREER_WORDS.search(re.sub(r"<[^>]+>", " ", text)):
            links.append(u)
    for u in links:
        if len(pages) >= max_pages:
            break
        if u in seen:
            continue
        seen.add(u)
        host = urlparse(u).netloc.lower()
        if host.endswith(domain) or host == "":
            t = http.get_text(u, robots=True, retries=0, quiet=True)
            if t:
                pages.append((u, t))
        else:
            pages.append((u, ""))  # externer Link: nur die Adresse selbst auswerten
    feeds, found = [], set()
    # softgarden-Karriereseite auf eigener Domain (z. B. jobs.firma.ch): am Datenfeed /jobs.feed.json erkennen
    for url, text in pages:
        if text and re.search(r"pcw-(?:cdn|api)\.softgarden\.de", text):
            r = http.get(url, retries=0, quiet=True)
            host = urlparse(r.url if r is not None else url).netloc.lower()
            f = http.get_text(f"https://{host}/jobs.feed.json", retries=0, quiet=True)
            if host and f and f.lstrip().startswith("{") and ("softgarden", host) not in found:
                found.add(("softgarden", host))
                feeds.append({"type": "softgarden", "slug": host})
    for url, text in pages:
        blob = url + " " + text
        for rx, kind in ATS_LINKS:
            if kind == "workday" and not workday:
                continue  # Workday sperrt automatische Abfragen (HTTP 429) – nicht umgehen
            for m in rx.finditer(blob):
                if kind == "workday":
                    slug = f"{m.group(1).lower()}|{m.group(2).lower()}|{m.group(3)}"
                else:
                    slug = m.group(1).lower() if kind != "smartrecruiters" else m.group(1)
                    if slug.lower() in BAD_SLUGS:
                        continue
                if (kind, slug) not in found:
                    found.add((kind, slug))
                    feeds.append({"type": kind, "slug": slug})
        if text and jsonld.parse_jobpostings(text, url, company):
            path = urlparse(url).path.strip("/").split("/")[0]
            sitemap = f"https://{domain}/sitemap.xml"
            feeds.append({"type": "site", "url": url, "sitemap": sitemap,
                          "include": f"/{re.escape(path)}/" if path else None})
    return feeds


def guess_domain(http: Http, company: str) -> str | None:
    """<name>.ch ausprobieren und am Seitentitel prüfen, ob die Website wirklich zur Firma gehört."""
    k = key_of(company)
    if not k:
        return None
    tried = []
    for s in slug_variants(company)[:3]:
        for host in (f"{s}.ch", f"www.{s}.ch"):
            if host in tried:
                continue
            tried.append(host)
            r = http.get(f"https://{host}/", retries=0, quiet=True)
            if r is None or not r.text:
                continue
            m = TITLE.search(r.text[:20000])
            title = " ".join(filter(None, m.groups())) if m else ""
            first = k.split()[0]
            if similar(title, company) >= 0.6 or (len(first) >= 4 and first in key_of(title)):
                final = urlparse(r.url).netloc.lower() or host
                return final
            break  # Domain existiert, gehört aber offenbar jemand anderem
    return None


KINDS = ("personio", "recruitee", "smartrecruiters", "greenhouse", "lever")


def _probe_kind(http: Http, kind: str, slugs: list[str], company: str) -> dict | None:
    for slug in slugs:
        feed = probe_ats(http, kind, slug, company)
        if feed:
            return feed
    return None


def run(http: Http, reg: Registry, minutes: float = 15, max_companies: int = 400, retry_days: int = 30,
        guess_domains: bool = True, api_delay: float = 0.5, workday: bool = False, only: dict | None = None) -> dict:
    """Prüft Firmen aus dem Register, bis Zeit- oder Mengenbudget aufgebraucht ist.
    Die fünf Bewerbungssysteme werden pro Firma gleichzeitig abgefragt (je eigener, höflicher Client)."""
    t_end = time.time() + minutes * 60
    clients = {k: Http(http.ua, api_delay) for k in KINDS}
    done = found = 0
    with ThreadPoolExecutor(max_workers=len(KINDS)) as pool:
        for c in ([only] if only else reg.to_probe(retry_days)[:max_companies]):
            if time.time() > t_end:
                break
            done += 1
            name, new = c["name"], 0
            try:
                slugs = slug_variants(name)
                futures = [pool.submit(_probe_kind, clients[k], k, slugs, name) for k in KINDS]
                for fu in futures:
                    feed = fu.result()
                    if feed and reg.add_feed(c, feed):
                        new += 1
                domain = c.get("domain")
                if not domain and guess_domains and not new:
                    domain = guess_domain(http, name)
                    if domain:
                        c["domain"] = domain
                if domain:
                    for feed in scan_site(http, domain, name, workday=workday):
                        if reg.add_feed(c, feed):
                            new += 1
            except Exception as e:  # eine Firma darf den Lauf nicht stoppen
                log.warning("Suche bei %s fehlgeschlagen: %s", name, e)
            c["checked"] = reg.today
            if new:
                found += 1
                log.info("Neue Quelle: %s → %s", name, ", ".join(f"{f['type']}:{f.get('slug') or f.get('url')}" for f in c["feeds"]))
            elif c["status"] == "candidate":
                c["status"] = "none"
    log.info("Firmensuche: %s Firmen geprüft, %s mit eigener Quelle gefunden. Register: %s", done, found, reg.stats())
    return {"checked": done, "found": found}


IFRAME = re.compile(r'<(?:iframe|script)\b[^>]*src=["\']([^"\']+)["\']', re.I)


def survey(http: Http, reg: Registry, n: int = 150, minutes: float = 25) -> None:
    """Bestandesaufnahme: Welche Bewerbungssysteme nutzen Schweizer Firmen auf ihren Karriereseiten?
    Liest Websites (bekannt oder erraten) und zählt fremde Adressen in Karriere-Links und eingebetteten Fenstern."""
    from collections import Counter, defaultdict
    t_end = time.time() + minutes * 60
    hosts, examples, seen = Counter(), defaultdict(list), 0
    pool = sorted(reg.items.values(), key=lambda c: (not c.get("domain"), -c.get("seen", 0)))
    for c in pool:
        if seen >= n or time.time() > t_end:
            break
        if c["status"] == "skip":
            continue
        domain = c.get("domain") or guess_domain(http, c["name"])
        if not domain:
            continue
        seen += 1
        home = f"https://{domain}/"
        html = http.get_text(home, robots=True, retries=0, quiet=True) or ""
        urls = [urljoin(home, h) for h, t in HREF.findall(html) if CAREER_WORDS.search(h) or CAREER_WORDS.search(t)]
        pages = [html]
        for u in [u for u in urls if urlparse(u).netloc.lower().endswith(domain)][:2]:
            pages.append(http.get_text(u, robots=True, retries=0, quiet=True) or "")
        found = set()
        for p in pages:
            cand = [urljoin(home, h) for h, t in HREF.findall(p) if CAREER_WORDS.search(h) or CAREER_WORDS.search(t)]
            cand += [urljoin(home, s) for s in IFRAME.findall(p)]
            for u in cand:
                host = urlparse(u).netloc.lower()
                if not host or host.endswith(domain) or any(x in host for x in ("google", "facebook", "linkedin", "youtube",
                        "instagram", "twitter", "x.com", "cookiebot", "usercentrics", "cloudflare", "jquery", "gstatic",
                        "hotjar", "onetrust", "vimeo", "maps", "fonts", "cdn", "tiktok", "xing", "kununu", "jobs.ch", "jobup")):
                    continue
                base = re.sub(r"^(www\d*|[a-z]*\d+[a-z0-9-]*)\.", "", host)  # recruitingapp-1234.umantis.com → umantis.com
                base = ".".join(base.split(".")[-2:]) if not base.endswith((".co.uk",)) else base
                found.add(base)
                if len(examples[base]) < 3:
                    examples[base].append(f"{c['name']}: {u[:140]}")
        for b in found:
            hosts[b] += 1
    log.info("Bestandesaufnahme: %s Websites gelesen", seen)
    for b, k in hosts.most_common(45):
        log.info("%4d  %s   z. B. %s", k, b, " | ".join(examples[b]))
