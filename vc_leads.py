#!/usr/bin/env python3
"""
vc_leads.py - every venture firm that files with the SEC, checked for a broken or missing website.

Three free sources feed the list:
  1. ALAMAT_ADV_SIGNALS.csv: venture advisers worldwide, any size, refreshed daily. Each firm's own
     Form ADV gives its web addresses, owners and fund sizes.
  2. ALL_VC_LEADS.csv: new funds from managers with no earlier filing. A solo GP often shows up here
     first, before registering as an adviser.
  3. VC_NEWS.csv: new firms in the news, mostly ones abroad that never file with the SEC (vc_news.py).

New firms are checked first, then the ones checked longest ago. It never contacts anyone.

Usage:  python vc_leads.py [--limit 500] [--no-browser]
Needs pdftotext (poppler-utils). With Playwright installed, pages built in the browser are read too.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import os
import re
import socket
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timezone
from urllib.parse import unquote, urljoin

import requests

import startup_leads as s
import vc_news
from adv_filing import ADDRESS_LABEL, contact_names, fetch_text, read_people, read_websites
from grade_websites import normalize_url

BASE = os.path.dirname(os.path.abspath(__file__))
ADVISERS = os.path.join(BASE, "ALAMAT_ADV_SIGNALS.csv")
FUNDS = os.path.join(BASE, "ALL_VC_LEADS.csv")
OUTPUT = os.path.join(BASE, "VC_LEADS.csv")
FIELDS = ["id", "source", "firm", "city", "state", "country", "registered", "fund_size", "solo_gp", "people", "phone",
          "filing_sites", "website", "website_match", "status", "faults", "email", "sec_filing", "filing_date", "checked_on", "skip", "score", "news"]
VENTURE = {"explicit_venture_exemption", "possible_venture_manager"}
STATUS_ORDER = ["Not working", "Not live yet", "No website found", "Nearly empty", "Has faults", "Check by eye", "Works"]

# ── People ───────────────────────────────────────────────────────────────
BACK_OFFICE = re.compile(r"\b(cco|cfo|coo|compliance|financ\w*|operating|operations|legal|counsel|secretary|treasurer|"
                         r"nominee|controller|administrat\w*|chief$)", re.I)
LEADS = re.compile(r"\b(manag\w*|partner|founder|owner|sole|general|member|principal|ceo|executive|president|shareholder)\b", re.I)


def is_solo(people: list[dict]) -> bool:
    """One person runs the firm. A compliance or finance officer doesn't count as a second partner."""
    if len(people) == 1:
        return True
    if len(people) > 2:
        return False
    leaders = [p for p in people if LEADS.search(p["title"]) or not BACK_OFFICE.search(p["title"].strip())]
    return len(leaders) == 1


def fund_size(text: str) -> int:
    """Gross assets of every private fund in the filing, added up."""
    amounts = re.findall(r"Current gross asset value of the private fund:\s*\$\s*([\d,]+)", text)
    return sum(int(amount.replace(",", "")) for amount in amounts)


# ── Where the firm might live on the web ─────────────────────────────────
TAIL_WORDS = {"management", "manager", "managers", "gp", "advisors", "advisers", "advisor", "adviser", "lp", "llp", "mgmt",
              "operations", "services", "i", "ii", "iii", "iv", "v", "vi", "1", "2", "3", "l", "p"}
KIND_WORDS = {"ventures", "venture", "capital", "partners", "fund", "funds", "vc", "investments", "investment"}
# Lenders and property firms share these names, so only words a venture firm uses count
FOUND_WORDS = re.compile(r"\b(venture\w*|founders|portfolio|startups?)\b", re.I)


def firm_words(name: str) -> list[str]:
    words = s.name_words(name)
    while len(words) > 1 and words[-1] in TAIL_WORDS:
        words.pop()
    return words


def vc_domains(name: str) -> list[str]:
    words = firm_words(name)
    full = "".join(words)
    core = "".join(w for w in words if w not in KIND_WORDS)
    domains = [full + end for end in (".com", ".vc", ".co", ".fund")] if len(full) > 3 else []
    if len(words) > 1:
        domains.append("-".join(words) + ".com")
    if len(core) > 2:
        domains += [core + end for end in (".vc", ".capital", ".ventures", ".fund", ".xyz", "cap.com", "vc.com", "capital.com")]
    return list(dict.fromkeys(domains))


def match_vc(lead: dict, domain: str, source: str) -> str:
    """'confirmed' when the page names a person or the city, 'name' when a venture page carries the firm's name, else ''."""
    text = s.page_text(source).lower()
    title = " ".join(re.findall(r"<title[^>]*>([^<]*)", source.lower())[:1])
    words = firm_words(lead["firm"])
    full_name = r"\W*".join(map(re.escape, words))
    in_title, named = bool(re.search(full_name, title)), bool(re.search(full_name, text + " " + title))
    surnames = [re.sub(r"[^a-z]", "", person.lower().split()[-1]) for person in lead["people"].split(", ") if person.split()]
    if named and (len(lead["city"]) > 3 and lead["city"].lower() in text
                  or any(len(name) > 3 and re.search(rf"\b{name}\b", text) for name in surnames)):
        return "confirmed"
    stem, ending = domain.split(".", 1)
    exact = "".join(words) in (stem.replace("-", ""), stem + ending)  # evertrue.capital is Evertrue Capital
    venture_page, not_live = FOUND_WORDS.search(f"{title} {text}"), len(text) < 600 and s.NOT_LIVE.search(text)
    if len(words) > 1 and (exact and named or in_title) and (venture_page or not_live):
        return "name"
    if in_title and len(words) > 1 and stem == words[0] + "cap":  # mettlecap.com for Mettle Capital
        return "name"
    # On a .vc address the short name is enough: worldbuild.vc for Worldbuild Ventures.
    # Other endings need the full name. trenches.fund isn't Trenches Capital.
    if ending == "vc" and len(stem) > 4 and re.search(rf"\b{re.escape(stem)}\b", title):
        return "name"
    return ""


# ── What a visitor finds ─────────────────────────────────────────────────
DEAD = re.compile(r"domain registration has expired|website expired|domain isn.t connected|site not found|page not found|"
                  r"this page doesn.t exist|site you were looking for couldn.t be found|account has been suspended|"
                  r"looking to build your own website|default web site page|index of /", re.I)
BUILDER_SOCIAL = re.compile(r"""href=["']https?://(?:www\.)?(?:linkedin\.com/company/(?:wix-com|wix|squarespace|godaddy)|"""
                            r"""(?:facebook|twitter|x|instagram)\.com/(?:wix\w*|squarespace|godaddy))/?["'?]""", re.I)
FAKE_CONTACT = re.compile(r"\w+@(?:example|mysite|yourdomain)\.com|\(?555\)?[\s.-]+555[\s.-]+\d{4}|\b123 main st", re.I)
MAIL_LINK = re.compile(r"""<a\b[^>]*href=["']mailto:([^"'?]+)[^>]*>(.*?)</a>""", re.I | re.S)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


TEMPLATE_HOSTS = {"domain.com", "example.com", "mysite.com", "yourdomain.com", "email.com", "company.com", "website.com"}


def domain_exists(host: str) -> bool:
    """Asks public DNS. Only a clear 'no such domain' counts as missing."""
    try:
        answer = requests.get("https://dns.google/resolve", params={"name": host, "type": "MX"}, timeout=8)
        return answer.json().get("Status") != 3
    except (requests.RequestException, ValueError):
        return True


def wrong_inbox(shown: str, target: str) -> bool:
    """True when a click can't reach the firm. A second address that works is normal, so it isn't a fault."""
    if shown == target:
        return False
    (name, host), (to, to_host) = shown.rsplit("@", 1), target.rsplit("@", 1)
    if host == to_host:
        return name in to  # info@ typed twice: infoinfo@
    return to_host in TEMPLATE_HOSTS or bool(re.fullmatch(r"[\d.]+", to_host)) or not domain_exists(to_host)


def contact_faults(source: str) -> list[str]:
    """Ways a visitor would fail to reach the firm. These make the best opening line."""
    text, faults = s.page_text(source), []
    fake = FAKE_CONTACT.search(text)
    if fake:
        faults.append(f"Made-up contact details from the template are showing (“{fake[0]}”)")
    if BUILDER_SOCIAL.search(source):
        faults.append("Social icons open the website builder’s own pages")
    for target, label in MAIL_LINK.findall(source):
        shown, target = EMAIL.search(s.page_text(label)), unquote(target).strip()
        if shown and "@" in target and wrong_inbox(shown[0].lower().strip("."), target.lower()):
            faults.append(f"The email link shows {shown[0]} but writes to {target}")
            break
    if re.search(r"\[email\s*protected\]", text) and "cfemail" not in source and "email-protection" not in source:
        faults.append("The page shows “[email protected]” instead of an address")
    if re.search(r"(?:©|copyright)[^.\n]{0,25}(?:coming soon|your business|company name)", text, re.I):
        faults.append("The copyright line still has the template’s text")
    return faults


def judge(status: int, source: str, contact_page: str = "") -> tuple[str, list[str]]:
    text = s.page_text(source)
    if s.FOR_SALE.search(source[:80_000]) and len(text) < 1500:
        return "Not working", ["The address is for sale or parked"]
    if len(text.split()) < 200 and DEAD.search(text):
        return "Not working", [f"The page says “{DEAD.search(text)[0]}”"]
    if status in (401, 403, 405, 406, 429, 503):
        return "Check by eye", ["The site blocks scripts"]
    if status >= 400:
        return "Not working", [f"The address returns an error ({status})"]
    verdict, faults = s.judge_page(status, source)
    if verdict == "Check by eye":
        return verdict, faults
    broken = list(dict.fromkeys(contact_faults(source) + contact_faults(contact_page)))
    return ("Has faults" if broken and verdict == "Works" else verdict), broken + faults


def resolves(url: str) -> bool:
    host = s.host_of(url)
    for name in (host, "www." + host):
        try:
            socket.getaddrinfo(name, 443)
            return True
        except OSError:
            continue
    return False


def open_site(url: str):
    """(status, address, page). Tries plain http as well, since some old sites have no certificate."""
    root = re.sub(r"^(https?://[^/]+).*", r"\1", url)
    page = visit(url)
    if (page is None or page[0] in (404, 410)) and root != url.rstrip("/"):
        return visit(root) or page  # an old inner page moved, the site itself may be fine
    return page


def visit(url: str):
    page = None
    for address in dict.fromkeys([url, re.sub(r"^http://", "https://", url), re.sub(r"^https://", "http://", url)]):
        for _ in range(2):
            page = s.web_get(address, timeout=15)
            if page and page[0] < 500:
                return page
            if page is None:
                break
    return page


def contact_page(address: str, source: str) -> str:
    links = re.findall(r"""href=["']([^"'#]*contact[^"'#]*)["']""", source, re.I)
    for link in links[:3]:
        if link.startswith(("mailto:", "tel:")):
            continue
        full = urljoin(address, link)
        if s.host_of(full) == s.host_of(address):
            page = s.web_get(full)
            return page[2] if page and page[0] < 400 else ""
    return ""


def best_email(source: str, address: str) -> str:
    host = ".".join(s.host_of(address).split(".")[-2:])
    found = [e.lower().strip(".") for e in EMAIL.findall(source)]
    return next((e for e in found if e.endswith("@" + host) and not FAKE_CONTACT.search(e)), "")


def find_other_site(lead: dict, skip: set[str]):
    for domain in vc_domains(lead["firm"]):
        if domain in skip:
            continue
        page = s.web_get("https://" + domain)
        if not page or page[0] >= 400 or s.LOGIN_PAGE.search(page[1]) or s.FOR_SALE.search(page[1] + " " + page[2][:80_000]):
            continue
        level = match_vc(lead, domain, page[2])
        if level == "confirmed" or level == "name" and s.host_of(page[1]) == domain:
            return (*page, level)
    return None


def check(lead: dict) -> dict:
    """The firm's website and what is wrong with it."""
    result = {"website": "", "website_match": "", "status": "No website found", "faults": "", "email": ""}
    listed = [normalize_url(site) for site in lead["filing_sites"].split() if site]
    first_bad = None
    for url in listed[:3]:
        page = open_site(url)
        if page is None:
            verdict = ("Check by eye", ["The site didn’t answer a script"]) if resolves(url) else ("Not working", ["The address doesn’t exist any more"])
            page = (0, url, "")
        else:
            verdict = judge(page[0], page[2], contact_page(page[1], page[2]) if page[0] < 400 else "")
        found = {"website": url if page[0] >= 400 or not page[0] else page[1], "website_match": "filing", "status": verdict[0],
                 "faults": "; ".join(verdict[1]), "email": best_email(page[2], page[1])}
        if verdict[0] != "Not working":
            return {**result, **found}
        first_bad = first_bad or found
    # Nothing listed works. The firm may have moved, so look before calling it broken.
    other = find_other_site(lead, {s.host_of(url) for url in listed})
    if other:
        verdict, faults = judge(other[0], other[2], contact_page(other[1], other[2]))
        if first_bad:
            faults = faults + [f"The SEC filing still lists {s.host_of(first_bad['website'])}, which doesn’t work"]
        return {"website": other[1], "website_match": other[3], "status": verdict, "faults": "; ".join(faults),
                "email": best_email(other[2], other[1])}
    return first_bad or result


# ── Pages that only appear in a browser ──────────────────────────────────
async def render(rows: list[dict], tabs: int = 6) -> None:
    """Open the pages a script can't read in a real browser and judge what appears."""
    todo = [r for r in rows if r["website"] and r["status"] in ("Check by eye", "Nearly empty")]
    if not todo:
        return
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        print("Playwright isn't installed, so", len(todo), "pages are left for a person")
        return
    changed, gate = 0, asyncio.Semaphore(tabs)

    async def look(browser, row: dict) -> None:
        nonlocal changed
        async with gate:
            if not browser.is_connected():
                return
            page = await browser.new_page(user_agent=s.BROWSER_AGENT, viewport={"width": 1440, "height": 900})
            try:
                answer = await page.goto(row["website"], wait_until="domcontentloaded", timeout=20_000)
                await page.wait_for_timeout(5_000)
                source = await page.content()
                words = len((await page.evaluate("document.body?.innerText || ''")).split())
                verdict, faults = judge_rendered(answer.status if answer else 200, source, words)
                if verdict:
                    changed += verdict != row["status"]
                    row.update(status=verdict, faults="; ".join(faults), email=row["email"] or best_email(source, row["website"]))
            except Exception as error:  # one odd page never stops the run
                print("couldn't open", row["website"], type(error).__name__)
            finally:
                await page.close()

    async with async_playwright() as p:
        browser = await p.chromium.launch(executable_path=os.environ.get("CHROMIUM_PATH") or None)
        await asyncio.gather(*(look(browser, row) for row in todo), return_exceptions=True)
        await browser.close()
    print(f"Opened {len(todo)} pages in a browser, {changed} verdicts changed")


def judge_rendered(status: int, source: str, words: int) -> tuple[str, list[str]]:
    """The verdict on a page after the browser has built it, or '' when a bot check got in the way."""
    if status in (401, 403, 429, 502, 503) or re.search(r"verify you are human|security verification|just a moment", source[:20_000], re.I):
        return "", []
    built = re.sub(r"""id=["'](?:root|app|__next|___gatsby)["']|framerusercontent""", "", source)
    verdict, faults = judge(status, built)
    if verdict == "Nearly empty":
        return ("Works", []) if words >= 60 else (verdict, [f"Only {words} words on the homepage"])
    return verdict, faults


# ── Sources ──────────────────────────────────────────────────────────────
def adviser_rows(path: str = ADVISERS) -> list[dict]:
    rows = []
    for r in s.read_rows(path):
        if r["vc_signal_strength"] in VENTURE:
            rows.append({"id": r["crd_number"], "source": "Adviser filing", "firm": r["business_name"], "city": r["city"].title(),
                         "state": r["state"], "country": r["country"] or "United States", "registered": r["registration_date"],
                         "phone": r["phone"], "sec_filing": r["iapd_url"], "filing_date": r["last_adv_filing_date"],
                         "feed_site": r["reported_website"]})
    return rows


FUND_WORDS = re.compile(r",?\s*\b(fund|l\.?\s?p\.?|llc|series|feeder|spv|parallel|offshore|onshore|qp|a|b)\b.*$|\s+[IVX\d]+(?:-[A-Z])?$", re.I)


def new_fund_rows(path: str = FUNDS) -> list[dict]:
    """First funds from managers with no earlier filing, named by one person: solo GPs who may not have registered yet."""
    rows = []
    for r in s.read_rows(path):
        people = [p for p in r.get("all_contacts", "").split(";") if p.strip()]
        if r.get("manager_status_code") != "likely_new" or r.get("fund_stage") != "Fund I" or len(people) != 1:
            continue
        name = re.sub(r"\s*\(.*", "", people[0]).strip()
        if re.search(r"\b(llc|inc|lp|gp|ltd|capital|ventures|n/a)\b", name, re.I) or len(name.split()) < 2:
            continue
        rows.append({"id": "D" + r["crd"], "source": "First fund filing", "firm": FUND_WORDS.sub("", r["name"]).strip(" ,") or r["name"],
                     "city": r["city"].title(), "state": r["state"], "country": r["country"], "registered": r["filing_date"],
                     "phone": r["phone"], "sec_filing": r["filing_url"], "filing_date": r["filing_date"], "people": name,
                     "solo_gp": "yes", "fund_size": str(dollars(r["amount_sold"]) or dollars(r["fund_size"]) or ""), "filing_sites": ""})
    return rows


def news_rows(others: list[dict], path: str = vc_news.OUTPUT) -> list[dict]:
    """Firms from the news that aren't on the list already. The name comes from a headline, so it needs a check."""
    known = {vc_news.key_of(" ".join(firm_words(r["firm"]))) for r in others}
    rows = []
    for r in vc_news.read_rows(path):
        if vc_news.key_of(r["firm"]) in known:
            continue
        rows.append({"id": r["id"], "source": "News", "firm": r["firm"], "city": "", "state": "", "country": r["place"], "registered": r["published"],
                     "phone": "", "sec_filing": r["url"], "filing_date": r["published"], "people": r["person"], "news": r["headline"],
                     "solo_gp": "yes" if re.search(r"\bsolo\b", r["headline"], re.I) else "", "filing_sites": r["site"],
                     "fund_size": str(news_dollars(r["amount"]) or "")})
    return rows


def news_dollars(amount: str) -> int:
    """US dollars only. Other currencies stay in the headline, since guessing a rate would make up a number."""
    if not re.match(r"(US)?\$|USD", amount or ""):
        return 0
    return dollars(re.sub(r"(?<=\d)\s?(?:million|mn|m)\b", "M", re.sub(r"(?<=\d)\s?(?:billion|bn|b)\b", "B", re.sub(r"USD ?", "$", amount), flags=re.I), flags=re.I))


def dollars(text: str) -> int:
    match = re.search(r"\$([\d.,]+)\s*([KMB]?)", text or "")
    return int(float(match[1].replace(",", "")) * {"": 1, "K": 1e3, "M": 1e6, "B": 1e9}[match[2]]) if match else 0


def read_adviser(lead: dict, old: dict | None) -> dict:
    """Add the owners, web addresses and fund size from the firm's own filing. Reads it again only when it changed."""
    if old and old.get("filing_date") == lead["filing_date"] and old.get("people"):
        return {**lead, **{k: old[k] for k in ("filing_sites", "people", "solo_gp", "fund_size")}}
    details = {"filing_sites": "", "people": "", "solo_gp": "", "fund_size": ""}
    try:
        text = fetch_text(lead["id"], s.SEC_AGENT)
        if ADDRESS_LABEL not in text and "FORM ADV" not in text:
            raise ValueError("not a Form ADV")
        sites, _ = read_websites(text)
        people = read_people(text)
        names = contact_names(people)
        details = {"filing_sites": " ".join(sites[:3]), "people": ", ".join(names),
                   "solo_gp": "yes" if names and is_solo([p for p in people if p["name"] in names]) else "", "fund_size": str(fund_size(text) or "")}
    except Exception as error:  # a firm without a readable PDF keeps what the daily feed says
        print("filing unreadable:", lead["id"], str(error)[:60])
        from adv_filing import is_social_address
        if lead["feed_site"] and not is_social_address(lead["feed_site"]):
            details["filing_sites"] = lead["feed_site"].split()[0]
    return {**lead, **details}


FAULT_POINTS = {"Not working": 40, "Not live yet": 35, "No website found": 25, "Nearly empty": 15, "Has faults": 10}
CLEAR_FAULTS = re.compile(r"made-up contact|social icons|email link shows|instead of an address|copyright line", re.I)


def score(row: dict, today: date) -> int:
    """How good a lead this is: a clear website problem, new money, a size that can pay, and someone to write to.

    0 means it fails one of the musts (a fault, a named person, a way to reach them), whatever else is true.
    """
    points = FAULT_POINTS.get(row["status"], 0)
    # A news story names the firm and often its people, so those rows need no phone number or email
    reachable = row.get("source") == "News" or row["people"] and (row["email"] or row["phone"])
    if not points or not reachable or row.get("skip"):
        return 0
    if CLEAR_FAULTS.search(row["faults"]):
        points = 60  # a fault that costs them messages makes the best opening line
    try:
        age = (today - date.fromisoformat(row["registered"])).days
    except ValueError:
        age = 9999
    points += 25 if age <= 100 else 18 if age <= 370 else 6 if age <= 1100 else 0
    size = int(row["fund_size"] or 0)
    points += 20 if 5e6 <= size <= 3e8 else 10 if 1e6 <= size < 5e6 or 3e8 < size <= 1e9 else 0
    return points + (10 if row["email"] else 0) + (5 if row["solo_gp"] == "yes" else 0)


def shell_amounts(rows: list[dict]) -> set[str]:
    """Exact amounts that four or more firms report. Unrelated firms never share one; copied filings do."""
    counts = Counter(r["fund_size"] for r in rows if r["fund_size"] and int(r["fund_size"]) % 1_000_000)
    return {amount for amount, count in counts.items() if count >= 4}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    parser.add_argument("--limit", type=int, default=500, help="firms to check in this run")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    today = datetime.now(timezone.utc).date().isoformat()
    old = {r["id"]: r for r in s.read_rows(OUTPUT)}
    advisers = adviser_rows()
    if not advisers:
        raise SystemExit("No venture advisers in the adviser list. The existing leads are kept.")
    filed = advisers + new_fund_rows()
    universe = {r["id"]: r for r in filed + news_rows(filed)}
    # New firms first (newest first), then the ones checked longest ago
    fresh = sorted((r for i, r in universe.items() if i not in old), key=lambda r: r["registered"], reverse=True)
    stale = sorted((r for i, r in universe.items() if i in old), key=lambda r: old[r["id"]]["checked_on"])
    todo = [*fresh, *(r for r in stale if old[r["id"]]["checked_on"] < today)][:args.limit]
    print(f"{len(universe)} venture firms and first funds, {len(fresh)} new, checking {len(todo)}")

    def work(lead: dict) -> dict:
        if lead["source"] == "Adviser filing":
            lead = read_adviser(lead, old.get(lead["id"]))
        return {**lead, **check(lead), "checked_on": today}

    done, rows = [], {i: r for i, r in old.items() if i in universe}

    def save() -> list[dict]:
        rows.update({r["id"]: r for r in done})
        people = {r["people"].split(", ")[0].lower() for r in rows.values() if r["source"] == "Adviser filing" and r["people"]}
        shells = shell_amounts(list(rows.values()))
        keep = [{**r, "skip": "copied filing" if r["fund_size"] in shells else
                 "registered since" if r["source"] == "First fund filing" and r["people"].lower() in people else ""} for r in rows.values()]
        for r in keep:
            r["score"] = score(r, date.fromisoformat(today))
        keep.sort(key=lambda r: (r["registered"], r["id"]), reverse=True)
        temp = OUTPUT + ".tmp"
        with open(temp, "w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(keep)
        os.replace(temp, OUTPUT)
        return keep

    with ThreadPoolExecutor(10) as pool:
        for count, job in enumerate(as_completed([pool.submit(work, lead) for lead in todo]), 1):
            try:
                done.append(job.result())
            except Exception as error:
                print("skipped one firm:", str(error)[:80])
            if count % 100 == 0:
                save()
                print(count, "checked", flush=True)
    save()
    if not args.no_browser:
        asyncio.run(render(done))
    kept = save()
    print("This run:", dict(Counter(r["status"] for r in done)))
    shown = [r for r in kept if not r["skip"]]
    print(len(shown), "firms kept,", sum(r["solo_gp"] == "yes" for r in shown), "solo GPs")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
