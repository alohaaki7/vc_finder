#!/usr/bin/env python3
"""
vc_news.py - new venture firms in the news, mostly ones that never file with the SEC.

Uses treg's free daily news searches only (30 a day). It never makes a paid call: when the free
searches run out it stops until the next day. Firm names are read from headlines by simple rules,
so every row is a hint to check, not a fact. vc_leads.py then checks each firm's website.

Usage:  TREG_TOKEN=... python vc_news.py
"""
from __future__ import annotations

import csv
import hashlib
import os
import re
from datetime import date, datetime, timedelta, timezone

import requests

BASE = os.path.dirname(os.path.abspath(__file__))
OUTPUT = os.path.join(BASE, "VC_NEWS.csv")
FIELDS = ["id", "seen", "published", "firm", "person", "amount", "place", "headline", "url", "site"]
SEARCH_URL = "https://treg.to/call/treg.web.search.news:free"
KEEP_DAYS, MAX_AGE_DAYS = 180, 45

# What to search for, and the place it covers when the search says so
SEARCHES = [
    ("solo GP launches first fund", ""),
    ("leaves venture capital firm to launch own fund", ""),
    ("first-time venture capital fund final close", ""),
    ("new venture capital firm debut fund first close Europe", "Europe"),
    ("new venture capital firm debut fund UK London", "UK"),
    ("new venture capital fund UAE Saudi Arabia first fund", "Gulf"),
    ("new venture capital fund Kazakhstan Uzbekistan Turkey", "Central Asia and Turkey"),
    ("new venture capital firm India debut fund first close", "India"),
    ("new venture capital fund Singapore Southeast Asia debut fund", "Southeast Asia"),
    ("new venture capital fund Africa first close debut", "Africa"),
    ("new venture capital fund Brazil Mexico Latin America debut fund", "Latin America"),
]

VENTURE = re.compile(r"\b(ventures?|vcs?|startups?|start-ups?|founders|seed|solo[- ]gp)\b", re.I)
IS_NEW = re.compile(r"\b(debut|(?:leaves|leaving|left) .{3,60} to (?:launch|start)|maiden|inaugural|first[- ]time|first (?:\w+ ){0,3}(?:fund|clos\w+)|fund i\b|solo[- ]gp|goes solo|solo firm|"
                    r"own (?:venture |vc )?(?:fund|firm)|new (?:venture|vc|solo)\b[\w ]{0,20}(?:firm|fund)|launch\w* .{0,60}(?:fund|firm)|(?:fund|firm).{0,40} launched)", re.I)
LATER_FUND = re.compile(r"\b(?:fund (?:ii|iii|iv|v|vi|[2-9])\b|(?:second|third|fourth|fifth) fund|fund two|fund three)", re.I)
BAD_NEWS = re.compile(r"\b(scraps?|lawsuit|sues?|fraud|charged|bankrupt\w*|wind(?:s|ing)? down|shuts?|private credit|real estate|hedge fund|buyout)\b", re.I)

WORD = r"(?<!\$)[A-Z][\w&’'-]*"
FIRM = re.compile(rf"\b((?:{WORD} ){{1,3}}(?:Ventures|Capital|Partners|VC|Venture Fund))\b")
NAMED = re.compile(rf"\b(?:launch(?:es|ed)|goes solo with|unveils|starts|debuts) (?:new (?:firm|fund) )?({WORD}(?: {WORD}){{0,2}}),")
OLD_JOB_BEFORE = re.compile(r"(?:former|ex-?|leaves?|leaving|left|from|exits?|quits?|departs?|at|via|by|with support from|backed by|and)\s+$", re.I)
OLD_JOB_AFTER = re.compile(r"^(?:[’']s)?\s+(?:partner|principal|investor|associate|veteran|alum|founder|exec\w*|scraps)\b", re.I)
PERSON = re.compile(r"(?:^|[.:]\s|\b(?:partner|GP|CEO|founder|investor|capitalist|[’']s)\s)([A-Z][a-z’'-]+ [A-Z][A-Za-z’'-]+)(?:,[^,]{0,60},)?\s+"
                    r"(?:is\s+)?(?:leaves|leaving|launch\w*|goes solo|targets|raises|closes|starts|sets up)\b")
NOT_A_NAME = {"venture", "new", "the", "first", "solo", "european", "early", "private", "a", "an", "all", "three", "two", "how", "micro",
              "from", "to", "in", "at", "with", "meet", "why", "exclusive", "former", "global", "emerging", "independent", "german", "british", "french", "indian", "italian", "corporate"}
HEADLINE_VERBS = "Launches|Launch|Closes|Raises|Secures|Unveils|Announces|Marks|Leaves|Joins|Targets|Starts|Backs|Debuts"
GENERIC = {"venture", "ventures", "capital", "partners", "vc", "fund", "singapore", "india", "london", "europe", "africa", "asia", "dubai", "uk",
           "saudi", "arabia", "gulf", "turkey", "brazil", "mexico", "american", "asian", "african", "indian", "global"}
AMOUNT = re.compile(r"(?:US\$|\bS\$|A\$|\$|€|£|USD ?|EUR ?|SGD ?|AED ?|Rs\.? ?|₹)\s?\d[\d.,]*\s?(?:million|billion|crore|mn|bn|m|b|k)?\b", re.I)


def clean(text: str) -> str:
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text or "")
    return re.sub(r"\s+", " ", text.replace("*", "").replace("#", "")).strip()


def published_on(raw: str, today: date) -> date | None:
    raw = (raw or "").strip()
    ago = re.match(r"(\d+) (hour|day|week)s? ago", raw)
    if ago:
        return today - timedelta(days=int(ago[1]) * {"hour": 0, "day": 1, "week": 7}[ago[2]])
    for text, pattern in ((raw[:10], "%Y-%m-%d"), (raw, "%b %d, %Y")):
        try:
            return datetime.strptime(text, pattern).date()
        except ValueError:
            continue
    return None


def tidy_firm(name: str) -> str:
    name = re.sub(r"^.*[’']s |^.*-based |^.*\bSeries [A-F] ", "", name)
    name = re.sub(rf"^.*\b(?:{HEADLINE_VERBS}) ", "", name)  # "Bajela Launches Evertrue Capital"
    words = name.split()
    while words and words[0].lower().strip("’'") in NOT_A_NAME:
        words.pop(0)
    return "" if all(word.lower() in GENERIC for word in words) else " ".join(words)


def firm_in(title: str, snippet: str) -> str:
    """The new firm a story is about, leaving out the firm somebody is leaving."""
    good, old_jobs = [], set()
    for text in (title, snippet):
        for match in FIRM.finditer(text):
            name = tidy_firm(match[1])
            if OLD_JOB_BEFORE.search(text[:match.start(1)]) or OLD_JOB_AFTER.search(text[match.end(1):]):
                old_jobs.add(name)
            elif len(name.split()) > 1:
                good.append(name)
        named = NAMED.search(text)
        if named:
            good.append(tidy_firm(named[1]))
    return next((name for name in good if name and name not in old_jobs), "")


def own_site(firm: str, snippet: str) -> str:
    """Articles often link the firm's name to its website."""
    core = re.sub(r"[^a-z0-9]", "", firm.lower().split()[0]) if firm else ""
    for url in re.findall(r"\]\((https?://[^)\s]+)\)", snippet or ""):
        host = re.sub(r"^www\.", "", url.split("/")[2].lower())
        if len(core) > 3 and re.sub(r"[^a-z0-9]", "", host).startswith(core) and url.rstrip("/").count("/") == 2:
            return url
    return ""


def read_story(result: dict, place: str, today: date) -> dict | None:
    """One news result as a lead, or None when it isn't about a new venture firm."""
    title, snippet = clean(result.get("title", "")), clean(result.get("snippet", ""))
    text = f"{title}. {snippet}"
    when = published_on(result.get("date", ""), today)
    if not when or not 0 <= (today - when).days <= MAX_AGE_DAYS or not VENTURE.search(text) or not IS_NEW.search(text):
        return None
    if LATER_FUND.search(title) or BAD_NEWS.search(text):
        return None
    person = next((m[1] for part in (title, snippet) if (m := PERSON.search(part)) and not re.search(r"(Ventures|Capital|Partners|VC)$", m[1])), "")
    firm = firm_in(title, snippet)
    if not firm and person and re.search(r"\bown (?:\w+ )?(?:fund|firm)\b", text, re.I):
        firm = f"{person}’s new fund"  # announced before it has a name
    if not firm:
        return None
    amount = AMOUNT.search(title) or AMOUNT.search(snippet)
    return {"id": "N" + hashlib.sha1(key_of(firm).encode()).hexdigest()[:10], "seen": today.isoformat(), "published": when.isoformat(), "firm": firm,
            "person": person, "amount": amount[0].strip() if amount else "", "place": place, "headline": title[:200],
            "url": result.get("url", ""), "site": own_site(firm, result.get("snippet", ""))}


def key_of(firm: str) -> str:
    words = re.findall(r"[a-z0-9]+", firm.lower())
    core = [w for w in words if w not in {"ventures", "venture", "capital", "partners", "fund", "vc", "management", "llc", "lp"}]
    return "".join(core or words)


def search(query: str, token: str) -> list[dict] | None:
    """Results of one free search, or None when the free searches are used up or refused."""
    try:
        response = requests.post(SEARCH_URL, headers={"X-Treg-Token": token}, json={"q": query, "limit": 10}, timeout=90)
    except requests.RequestException as error:
        print("search failed:", type(error).__name__)
        return []
    if response.status_code in (401, 402, 403, 429):
        print("free search refused:", response.status_code)
        return None
    if response.status_code != 200:
        print("search failed:", response.status_code)
        return []
    try:
        return (response.json().get("output") or {}).get("results") or []
    except ValueError:
        return []


def read_rows(path: str = OUTPUT) -> list[dict]:
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def merge(old: list[dict], new: list[dict], today: date) -> list[dict]:
    rows = {row["id"]: row for row in old if row["seen"] >= (today - timedelta(days=KEEP_DAYS)).isoformat()}
    for row in new:
        known = rows.setdefault(row["id"], row)
        for field in ("person", "amount", "site", "place"):  # a second story often fills a gap
            known[field] = known[field] or row[field]
    return sorted(rows.values(), key=lambda row: (row["published"], row["id"]), reverse=True)


def main() -> int:
    token, today = os.environ.get("TREG_TOKEN", "").strip(), datetime.now(timezone.utc).date()
    if not token:
        print("TREG_TOKEN is not set, so no news search ran.")
        return 0
    old, found = read_rows(), []
    for query, place in SEARCHES:
        results = search(f"{query} {today:%B %Y}", token)
        if results is None:
            break
        stories = [story for result in results if (story := read_story(result, place, today))]
        found += stories
        print(f"{len(results):2} results, {len(stories):2} new firms: {query}")
    rows = merge(old, found, today)
    with open(OUTPUT, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    print(f"{len(rows) - len(old)} firms added, {len(rows)} kept")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
