"""Firmen-Register (data/companies.json): das Gedächtnis des lernenden Crawlers.

Jede Firma, die irgendwo als Arbeitgeber auftaucht (Adzuna, Jooble, Karriereseiten, eigene Liste),
wird hier eingetragen. Die Suche (discover.py) prüft danach, ob die Firma ihre Stellen selbst
öffentlich anbietet (Bewerbungssystem oder Karriereseite). Gefundene Quellen werden jede Nacht
direkt abgeholt; die Links führen dann direkt zur Firma.

Status einer Firma:
  candidate  neu, noch nicht geprüft
  active     mindestens eine eigene Stellenquelle gefunden
  none       geprüft, nichts gefunden (wird nach `retry_days` erneut geprüft)
  skip       kein echter Arbeitgeber (z. B. Stellenportal) – wird nie geprüft
"""
from __future__ import annotations

import datetime as dt
import json
import re
from difflib import SequenceMatcher
from pathlib import Path

from common import ROOT, norm

PATH = ROOT / "data" / "companies.json"

LEGAL = {"ag", "gmbh", "sa", "sarl", "sagl", "ltd", "llc", "inc", "kg", "co", "cie", "se", "plc", "bv", "nv",
         "holding", "group", "gruppe", "groupe", "gruppo", "schweiz", "suisse", "svizzera", "switzerland",
         "ch", "international", "the", "und", "et", "and", "der", "die", "das"}
# Stellenportale, Platzhalter und Personalvermittler ohne eigenes Firmenprofil
NOT_EMPLOYER = re.compile(r"job-?room|jobs?\.ch|jobup|indeed|linkedin|stepstone|monster|jooble|adzuna|careerjet|"
                          r"jobgether|jobgate|jobscout|jobwinner|jobchannel|jobagent|jobcloud|yousty|glassdoor|xing|"
                          r"unbekannt|unknown|anonym|vertraulich|confidential|^n/?a$|^-$|^privat", re.I)


def key_of(name: str) -> str:
    """Vergleichsschlüssel: «Muster Bau AG (Schweiz)» → «muster bau»."""
    t = norm(name or "").replace("&", " ").replace("+", " ")
    t = re.sub(r"\(.*?\)", " ", t)
    tokens = [w for w in re.findall(r"[a-z0-9]+", t) if w not in LEGAL]
    return " ".join(tokens)


GENERIC = {"restaurant", "hotel", "swiss", "schweizer", "garage", "praxis", "stiftung", "verein", "spitex", "bau",
           "immobilien", "transport", "service", "services", "personal", "team", "zentrum", "center", "centre", "gemeinde",
           "stadt", "kanton", "spital", "klinik", "apotheke", "coiffure", "cafe", "bar", "pizzeria", "druckerei", "schreinerei",
           "elektro", "sanitaer", "sanitar", "malerei", "treuhand", "consulting", "solutions", "systems", "technik", "pflege"}


def _umlaut(s: str) -> str:
    return (s or "").lower().replace("ä", "ae").replace("ö", "oe").replace("ü", "ue")


def similar(a: str, b: str) -> float:
    """0..1: wie gut zwei Firmennamen zusammenpassen (Rechtsform, Umlaute und Gross/klein egal)."""
    ka, kb = key_of(a), key_of(b)
    if not ka or not kb:
        return 0.0
    if ka.replace(" ", "") == kb.replace(" ", "") or key_of(_umlaut(a)).replace(" ", "") == key_of(_umlaut(b)).replace(" ", ""):
        return 1.0
    ta, tb = ka.split(), kb.split()
    score = SequenceMatcher(None, ka, kb).ratio()
    if ta[0] == tb[0] and len(ta[0]) >= 4 and ta[0] not in GENERIC:
        score = max(score, 0.8)  # «Zühlke Group» ~ «Zühlke Engineering AG»
    return score


def slug_variants(name: str) -> list[str]:
    """Mögliche Kürzel einer Firma in Bewerbungssystemen: «Muster Bau AG» → musterbau, muster-bau, musterbauag …"""
    out = []
    for src in (_umlaut(name), name):
        raw = norm(src or "").replace("&", " ").replace("+", " ")
        raw = re.sub(r"\(.*?\)", " ", raw)
        words = re.findall(r"[a-z0-9]+", raw)
        core = [w for w in words if w not in LEGAL]
        if not core:
            continue
        out += ["".join(core), "-".join(core)]
        legal = [w for w in words if w in {"ag", "gmbh", "sa"}]
        if legal:
            out.append("".join(core + legal[:1]))
        if len(core) > 1 and len(core[0]) >= 5 and core[0] not in GENERIC:
            out.append(core[0])
    seen, res = set(), []
    for s in out:
        if 3 <= len(s) <= 40 and s not in seen:
            seen.add(s)
            res.append(s)
    return res[:6]


class Registry:
    def __init__(self, path: Path = PATH):
        self.path = path
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        self.items: dict[str, dict] = {c["key"]: c for c in data.get("companies", []) if c.get("key")}
        for c in self.items.values():  # nachträglich als Stellenportal erkannt
            if c["status"] != "skip" and NOT_EMPLOYER.search(c.get("name", "")):
                c["status"], c["feeds"] = "skip", []
        self.today = dt.date.today().isoformat()

    # -- Lernen: neue Firmen aufnehmen -------------------------------------
    def learn(self, name: str, via: str, domain: str | None = None, place: str | None = None) -> dict | None:
        name = (name or "").strip()
        k = key_of(name)
        if len(k) < 2:
            return None
        c = self.items.get(k)
        if c is None:
            c = {"key": k, "name": name, "status": "skip" if NOT_EMPLOYER.search(name) else "candidate",
                 "via": via, "first": self.today, "seen": 0, "feeds": []}
            self.items[k] = c
        c["seen"] = c.get("seen", 0) + 1
        if place:  # häufigster Arbeitsort aus den Portalen: Ersatz, wenn ein Inserat keinen Ort nennt
            pl = c.setdefault("places", {})
            pl[place] = pl.get(place, 0) + 1
            if len(pl) > 8:
                pl.pop(min(pl, key=pl.get))
            c["place"] = max(pl, key=pl.get)
        c["last_seen"] = self.today
        if domain and not c.get("domain"):
            c["domain"] = domain
            if c["status"] == "none":  # neue Spur: noch einmal prüfen
                c["status"] = "candidate"
        return c

    # -- Auswahl für die Suche ---------------------------------------------
    def to_probe(self, retry_days: int = 30) -> list[dict]:
        cutoff = (dt.date.today() - dt.timedelta(days=retry_days)).isoformat()
        due = [c for c in self.items.values()
               if c["status"] == "candidate" or (c["status"] == "none" and c.get("checked", "") < cutoff)]
        # Häufig gesehene Arbeitgeber zuerst, neue vor wiederholten Prüfungen
        due.sort(key=lambda c: (c["status"] != "candidate", -c.get("seen", 0), c.get("checked", "")))
        return due

    def active_feeds(self) -> list[tuple[dict, dict]]:
        return [(c, f) for c in self.items.values() if c["status"] == "active" for f in c.get("feeds", [])]

    def add_feed(self, c: dict, feed: dict) -> bool:
        ident = (feed.get("type"), feed.get("slug") or feed.get("sitemap") or feed.get("url"))
        for f in c.setdefault("feeds", []):
            if (f.get("type"), f.get("slug") or f.get("sitemap") or f.get("url")) == ident:
                return False
        feed.setdefault("found", self.today)
        c["feeds"].append(feed)
        c["status"] = "active"
        return True

    def record_feed(self, f: dict, jobs: int, ok: bool):
        """Nach dem nächtlichen Abholen: tote Quellen erkennen und aussortieren."""
        if ok:
            f["fails"] = 0
            f["jobs"] = jobs
            f["last_ok"] = self.today
            if jobs:
                f["last_jobs"] = self.today
        else:
            f["fails"] = f.get("fails", 0) + 1

    def prune(self):
        for c in self.items.values():
            feeds = c.get("feeds", [])
            keep = [f for f in feeds if f.get("fails", 0) < 7]
            if len(keep) != len(feeds):
                c["feeds"] = keep
            if c["status"] == "active" and not keep:
                c["status"] = "none"
                c["checked"] = self.today

    def mark_portal(self, c: dict, why: str):
        c["status"], c["feeds"], c["note"] = "skip", [], why

    def stats(self) -> dict:
        s: dict[str, int] = {}
        for c in self.items.values():
            s[c["status"]] = s.get(c["status"], 0) + 1
        return s

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        items = sorted(self.items.values(), key=lambda c: (c["status"] != "active", c["key"]))
        self.path.write_text(json.dumps({"updated": self.today, "stats": self.stats(), "companies": items},
                                        ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
