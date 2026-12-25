#!/usr/bin/env python3
"""
startup_leads.py - US companies that just raised money, with a check of their website.

Every company that raises private money in the US files a Form D with the SEC. This
script reads the filings of the last few days, drops funds, property and banks, looks
for each company's website and records faults a visitor would see: a page that isn't
live, an almost empty page, template links left in, missing search basics.

Free public data only. It never contacts anyone and it needs no API key.

Usage:  python startup_leads.py [--days 10] [--keep-days 120]
"""
from __future__ import annotations

import argparse
import csv
import html
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

import requests

BASE = os.path.dirname(os.path.abspath(__file__))
OUTPUT = os.path.join(BASE, "STARTUP_LEADS.csv")
FIELDS = ["filed", "company", "industry", "city", "state", "raised", "people", "phone", "website",
          "website_match", "status", "faults", "email", "sec_filing", "accession", "checked_on"]
SEC_AGENT = os.environ.get("VC_FINDER_SEC_USER_AGENT", "").strip() or "Alamat Studio hi@alamatstudio.com"
BROWSER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36"
MIN_RAISED, MAX_RAISED = 300_000, 20_000_000

# Names that belong to funds, property deals and single-purpose vehicles
NOT_A_STARTUP = re.compile(
    r"\b(fund|funds|l\.?p\.?|spv|series|capital|partners|ventures?|investors?|reit|realty|properties|trust|"
    r"opportunit\w+|equity|co-?invest\w*|apartments|multifamily|feeder|offshore|dst|credit|lending|oil|drilling)\b", re.I)
SKIP_INDUSTRIES = {
    "Pooled Investment Fund", "Commercial", "Residential", "Other Real Estate", "Oil and Gas", "Construction",
    "REITS and Finance", "Commercial Banking", "Investment Banking", "Investing",
    "Other Banking and Financial Services", "Insurance",
}
INDUSTRY_NAMES = {"Other Technology": "Technology", "Computers": "Technology", "Telecommunications": "Technology",
                  "Other Health Care": "Health", "Biotechnology": "Health", "Pharmaceuticals": "Health",
                  "Hospitals and Physicians": "Health", "Other Energy": "Energy", "Energy Conservation": "Energy",
                  "Retailing": "Shops and food", "Restaurants": "Shops and food"}
LEGAL_WORDS = re.compile(r"\b(inc|llc|l l c|corp|corporation|co|company|ltd|pbc|incorporated|limited|holdings?|group|the|p b c|plc|l3c)\b")
FOR_SALE = re.compile(r"domain (?:name )?(?:is|may be) for sale|buy this domain|hugedomains|afternic|sedoparking|parkingcrew|"
                      r"forsale\.|/forsale|parked free|related searches|dit domein|this domain is (?:registered|parked)|"
                      r"atom\.com/|dynadot|/lander\b|network solutions|buy now for", re.I)
LOGIN_PAGE = re.compile(r"wp-login|cloudflareaccess|/login\b|/signin\b", re.I)
NOT_LIVE = re.compile(r"under construction|coming soon|launching soon|site is being built|website is ready to go|welcome to nginx|"
                      r"page cannot be displayed|domain isn.t connected|site not found|future home of", re.I)
TEMPLATE_LINK = re.compile(r"""href=["'](?:mailto:[^"']*@(?:mysite|example|yourdomain|domain)\.com|"""
                           r"""https?://(?:www\.)?(?:twitter|x|facebook|instagram|linkedin|youtube)\.com/?)["']""", re.I)
BUILDER_BADGE = re.compile(r"lovable-badge|made with softr|webflow-badge|emergent-badge", re.I)

STATUS_ORDER = ["Not live yet", "Nearly empty", "Has faults", "Check by eye", "Works", "No website found"]


# ── SEC filings ──────────────────────────────────────────────────────────
_sec_lock, _sec_last = threading.Lock(), [0.0]


def sec_get(url: str) -> str:
    """One SEC page as text, or '' when it doesn't exist. Stays under the SEC's 10 requests a second."""
    for attempt in range(3):
        with _sec_lock:
            wait = _sec_last[0] + 0.125 - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            _sec_last[0] = time.monotonic()
        try:
            response = requests.get(url, headers={"User-Agent": SEC_AGENT}, timeout=25)
            if response.status_code == 200:
                return response.text
            if response.status_code == 404:
                return ""
        except requests.RequestException:
            pass
        time.sleep(1 + attempt)
    return ""


def index_rows(text: str) -> list[dict]:
    """New Form D filings (not amendments) in one SEC daily index."""
    rows = []
    for line in text.splitlines():
        match = re.match(r"D\s{3,}(.+?)\s{2,}(\d+)\s+(\d{8})\s+edgar/data/\d+/(\S+)\.txt", line)
        if match:
            rows.append({"company": match[1], "cik": match[2], "accession": match[4],
                         "filed": f"{match[3][:4]}-{match[3][4:6]}-{match[3][6:]}"})
    return rows


def parse_form_d(xml: str) -> dict:
    def values(tag):
        return [html.unescape(value.strip()) for value in re.findall(rf"<{tag}>([^<]*)</{tag}>", xml)]

    def first(tag):
        return (values(tag) or [""])[0]
    try:
        raised = float(first("totalAmountSold") or 0)
    except ValueError:
        raised = 0.0
    people = [f"{a} {b}".strip() for a, b in zip(values("firstName"), values("lastName"))]
    people = [p for p in people if not re.match(r"(n/?a|none|-+)\b", p, re.I) and not re.search(r"\b(llc|inc|lp)\b", p, re.I)]
    return {"company": first("entityName"), "industry": first("industryGroupType"), "city": first("city").title(),
            "state": first("stateOrCountry"), "phone": first("issuerPhoneNumber"), "raised": raised,
            "people": list(dict.fromkeys(people))[:4]}


def is_startup(filing: dict) -> bool:
    return (filing["industry"] not in SKIP_INDUSTRIES and bool(re.fullmatch(r"[A-Z]{2}", filing["state"] or ""))
            and MIN_RAISED <= filing["raised"] <= MAX_RAISED and not NOT_A_STARTUP.search(filing["company"]))


# ── The company's website ────────────────────────────────────────────────
def name_words(company: str) -> list[str]:
    text = re.sub(r"\(.*?\)", " ", company.lower()).replace("&", " and ")
    text = LEGAL_WORDS.sub(" ", re.sub(r"[,.'’]", " ", text))
    return re.findall(r"[a-z0-9]+", text)


def candidate_domains(company: str) -> list[str]:
    words = name_words(company)
    full = "".join(words)
    if len(full) < 4:
        return []
    domains = [full + end for end in (".com", ".ai", ".io", ".co", ".health", ".bio", ".app", ".tech", ".us", ".net")]
    if len(words) == 1:
        domains += [start + full + ".com" for start in ("get", "try", "use", "join")] + [full + "inc.com"]
    else:
        domains.append("-".join(words) + ".com")
    return domains


def page_text(source: str) -> str:
    source = re.sub(r"<(script|style|noscript|svg)\b.*?</\1>", " ", source, flags=re.S | re.I)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", source))).strip()


def match_level(filing: dict, domain: str, source: str) -> str:
    """'confirmed' when the page names a person or the city from the filing, 'name' on a distinctive name, else ''."""
    text = page_text(source).lower()
    words = name_words(filing["company"])
    surnames = [re.sub(r"[^a-z]", "", person.lower().split()[-1]) for person in filing["people"] if person.split()]
    named = re.search(r"\W*".join(map(re.escape, words)), text) if words else None
    if named and (filing["city"].lower() in text or any(len(s) > 3 and re.search(rf"\b{s}\b", text) for s in surnames)):
        return "confirmed"
    distinctive = len(words) > 1 or len("".join(words)) > 8
    exact = domain.split(".")[0].replace("-", "") == "".join(words)
    if distinctive and exact and (named or (len(text) < 600 and NOT_LIVE.search(text))):
        return "name"
    return ""


def web_get(url: str, timeout: int = 9):
    try:
        with requests.get(url, headers={"User-Agent": BROWSER_AGENT, "Accept": "text/html"}, timeout=timeout, stream=True) as response:
            body = response.raw.read(600_000, decode_content=True)
            return response.status_code, response.url, body.decode(response.encoding or "utf-8", "ignore")
    except (requests.RequestException, OSError, LookupError, ValueError):
        return None


def host_of(url: str) -> str:
    return re.sub(r"^www\.", "", re.sub(r"^https?://([^/:]+).*", r"\1", url, flags=re.S)).lower()


def find_website(filing: dict):
    """The first guessed address that belongs to the company, as (status, address, page, match), or None."""
    for domain in candidate_domains(filing["company"]):
        page = web_get("https://" + domain)
        if not page or page[0] >= 400 or FOR_SALE.search(page[1] + " " + page[2][:80_000]) or LOGIN_PAGE.search(page[1]):
            continue
        level = match_level(filing, domain, page[2])
        # An address that forwards elsewhere needs proof that it's the same company
        if level == "confirmed" or (level == "name" and host_of(page[1]) == domain):
            return (*page, level)
    return None


def judge_page(status: int, source: str) -> tuple[str, list[str]]:
    """What a visitor would find. Only facts a script can see; design still needs a person."""
    text = page_text(source)
    words = len(text.split())
    if re.search(r"just a moment|verify you are human|checking your browser", source[:4000], re.I):
        return "Check by eye", ["The site blocks scripts"]
    if words < 120 and NOT_LIVE.search(text):
        return "Not live yet", [f"The page says “{NOT_LIVE.search(text)[0]}”"]
    runs_in_browser = re.search(r"""id=["'](?:root|app|__next|___gatsby)["']""", source) or "framerusercontent" in source
    if words < 60:
        if runs_in_browser:
            return "Check by eye", ["The page is built in the browser, so a script can’t read it"]
        return "Nearly empty", [f"Only {words} words on the homepage"]
    faults = []
    if TEMPLATE_LINK.search(source):
        faults.append("A link still points to the template’s address or a social network’s front page")
    if BUILDER_BADGE.search(source):
        faults.append("The website builder’s badge is showing")
    if not re.search(r"<meta[^>]+name=[\"']?viewport", source, re.I):
        faults.append("May not have a phone layout")
    years = [int(year) for notice in re.findall(r"(?:©|&copy;|copyright)([^<]{0,60})", source, re.I)
             for year in re.findall(r"20\d\d", notice)]
    if years and max(years) <= date.today().year - 3:
        faults.append(f"The footer says {max(years)}")
    if "lorem ipsum" in text.lower():
        faults.append("Placeholder text (“lorem ipsum”) is in the page")
    search = []
    if not re.search(r"<meta[^>]+name=[\"']?description[\"']?[^>]+content=[\"'][^\"']{20,}|<meta[^>]+content=[\"'][^\"']{20,}[\"'][^>]+name=[\"']?description", source, re.I):
        search.append("search description")
    if not re.search(r"<h1\b", source, re.I) and not runs_in_browser:
        search.append("main heading")
    if len(search) == 2 or (search and faults):
        faults.append("Missing for Google: " + " and ".join(search))
    return ("Has faults" if faults else "Works"), faults


def check_website(filing: dict) -> dict:
    page = find_website(filing)
    if not page:
        return {"website": "", "website_match": "", "status": "No website found", "faults": "", "email": ""}
    status, faults = judge_page(page[0], page[2])
    emails = [e.lower() for e in re.findall(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", page[2])]
    email = next((e for e in emails if e.split("@")[1] == host_of(page[1])), "")
    return {"website": page[1], "website_match": page[3], "status": status, "faults": "; ".join(faults), "email": email}


# ── Run ──────────────────────────────────────────────────────────────────
def read_rows(path: str = OUTPUT) -> list[dict]:
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def write_rows(rows: list[dict], path: str = OUTPUT) -> None:
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def research(filing: dict) -> dict:
    industry = INDUSTRY_NAMES.get(filing["industry"], filing["industry"] or "Other")
    return {**filing, **check_website(filing), "industry": industry, "raised": str(int(filing["raised"])), "people": ", ".join(filing["people"]),
            "checked_on": datetime.now(timezone.utc).date().isoformat(),
            "sec_filing": f"https://www.sec.gov/Archives/edgar/data/{filing['cik']}/{filing['accession'].replace('-', '')}/xslFormDX01/primary_doc.xml"}


def collect(days: int, known: set[str], today: date) -> list[dict]:
    found = {}
    for back in range(days):
        day = today - timedelta(days=back)
        if day.weekday() > 4:
            continue
        text = sec_get(f"https://www.sec.gov/Archives/edgar/daily-index/{day.year}/QTR{(day.month - 1) // 3 + 1}/form.{day:%Y%m%d}.idx")
        for row in index_rows(text):
            if row["accession"] not in known and not NOT_A_STARTUP.search(row["company"]):
                found[row["accession"]] = row
    print(f"{len(found)} new filings to read")

    def details(row):
        xml = sec_get(f"https://www.sec.gov/Archives/edgar/data/{row['cik']}/{row['accession'].replace('-', '')}/primary_doc.xml")
        filing = {**row, **parse_form_d(xml)} if xml else None
        return filing if filing and is_startup(filing) else None
    with ThreadPoolExecutor(8) as pool:
        return [filing for filing in pool.map(details, found.values()) if filing]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    parser.add_argument("--days", type=int, default=10)
    parser.add_argument("--keep-days", type=int, default=120)
    args = parser.parse_args()
    today = datetime.now(timezone.utc).date()
    old = read_rows()
    filings = collect(args.days, {row["accession"] for row in old}, today)
    companies = {row["company"].lower() for row in old}
    fresh = {f["company"].lower(): f for f in filings if f["company"].lower() not in companies}
    print(f"{len(fresh)} companies to check")
    with ThreadPoolExecutor(24) as pool:
        new = list(pool.map(research, fresh.values()))
    cutoff = (today - timedelta(days=args.keep_days)).isoformat()
    rows = [row for row in old + new if row["filed"] >= cutoff]
    rows.sort(key=lambda row: (row["filed"], row["company"]), reverse=True)
    write_rows(rows)
    counts = {status: sum(row["status"] == status for row in new) for status in STATUS_ORDER}
    print("Added", len(new), counts)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
