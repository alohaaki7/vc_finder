#!/usr/bin/env python3
"""
Unified VC/PE Lead Generation Pipeline
Crawls SEC EDGAR Form D filings for:
- Fresh original fund filings
- Fund I and Fund II signals
- recent or not-yet-occurred first-sale dates
- recently formed issuers
- Venture Capital Fund metadata
"""

import os
import re
import csv
import sys
import time
import json
import socket
import ssl
import random
import urllib.parse
import urllib.request
import argparse
from datetime import datetime, timedelta
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed

# Keep whois import safe
try:
    import whois
    HAS_WHOIS = True
except ImportError:
    HAS_WHOIS = False

try:
    from bs4 import BeautifulSoup
    HAS_BS4 = True
except ImportError:
    HAS_BS4 = False

# Global configuration
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json, text/html, */*"
}

# The SEC asks automated clients to identify themselves with a monitored contact.
SEC_USER_AGENT = (
    os.environ.get("VC_FINDER_SEC_USER_AGENT", "").strip()
    or "LeadFinderTeam contact@emergingvcscout.com"
)
EFTS_URL = "https://efts.sec.gov/LATEST/search-index"
# EFTS stops paging at 10,000 results; one day of Form D filings is far below that.
EFTS_MAX_RESULTS = 10000


def requests_get(url, params=None, headers=None, timeout=10):
    """Request helper with default headers and simple retries."""
    h = headers or HEADERS
    for attempt in range(2):
        try:
            import requests
            r = requests.get(url, params=params, headers=h, timeout=timeout)
            return r
        except Exception:
            time.sleep(1)
    return None


# 1. SEC EDGAR Form D Scraper & XML Parser
def search_form_d_filings(days, logger=print):
    """Search SEC EDGAR EFTS for every Form D filing in the last `days` days.

    Each day is queried separately: a single query for a month returns more
    filings than the pages we can read, and the oldest days were silently dropped.
    """
    today = datetime.now()
    start = today - timedelta(days=days)
    logger(f"Searching SEC EDGAR for Form D filings from {start:%Y-%m-%d} to {today:%Y-%m-%d}...")

    headers = {"User-Agent": SEC_USER_AGENT, "Accept": "application/json"}
    filings = []
    seen_ids = set()
    day = start
    while day <= today:
        day_str = day.strftime("%Y-%m-%d")
        start_from = 0
        size = 100
        while start_from < EFTS_MAX_RESULTS:
            params = {
                "q": "",
                "dateRange": "custom",
                "startdt": day_str,
                "enddt": day_str,
                "forms": "D",
                "from": start_from,
                "size": size,
            }
            data = None
            for attempt in range(3):
                try:
                    time.sleep(0.2)  # Rate limiting compliance
                    r = requests.get(EFTS_URL, params=params, headers=headers, timeout=20)
                    if r.status_code == 200:
                        data = r.json()
                        break
                    logger(f"    ⚠️ EFTS search returned {r.status_code}. Retrying in 1.5s...")
                except Exception as e:
                    logger(f"    ⚠️ EFTS search exception: {e}. Retrying in 1.5s...")
                time.sleep(1.5)
            else:
                logger(f"    ❌ EFTS search failed for {day_str} after 3 attempts.")
                break

            hits = data.get("hits", {}).get("hits", [])
            total = data.get("hits", {}).get("total", {}).get("value", 0)
            for hit in hits:
                _id = hit.get("_id", "")
                if _id in seen_ids:
                    continue
                seen_ids.add(_id)
                src = hit.get("_source", {})
                if ":" in _id:
                    adsh, xml_filename = _id.split(":", 1)
                else:
                    adsh = src.get("adsh", "")
                    xml_filename = "primary_doc.xml"
                ciks = src.get("ciks", [])
                display_name = src.get("display_names", [""])[0] if src.get("display_names") else src.get("entity", "")
                display_name = re.sub(r"\s*\(CIK\s*\d+\)\s*$", "", display_name).strip()
                filings.append({
                    "name": display_name,
                    "cik": ciks[0] if ciks else "",
                    "adsh": adsh,
                    "xml_filename": xml_filename,
                    "filing_date": src.get("file_date", ""),
                    "form_type": src.get("form", ""),  # D or D/A
                    "biz_locations": src.get("biz_locations", []),
                })
            start_from += size
            if not hits or start_from >= total:
                break
        day += timedelta(days=1)

    logger(f"  → Found {len(filings)} raw Form D filings in the range.")
    return filings


def fetch_form_d_xml(cik, adsh, xml_filename, logger=print):
    """Fetch the Form D XML file content from SEC EDGAR Archives."""
    if not cik or not adsh or not xml_filename:
        return None
        
    cik_numeric = str(int(cik))
    adsh_no_dashes = adsh.replace("-", "")
    url = f"https://www.sec.gov/Archives/edgar/data/{cik_numeric}/{adsh_no_dashes}/{xml_filename}"
    
    headers = {
        "User-Agent": SEC_USER_AGENT,
        "Accept": "application/xml"
    }
    
    try:
        # Respect SEC limit: 10 requests per second
        time.sleep(0.15)
        r = requests.get(url, headers=headers, timeout=10)
        if r.status_code == 200:
            return r.text
        else:
            # Fallback
            fallback_url = f"https://www.sec.gov/Archives/edgar/data/{cik_numeric}/{adsh_no_dashes}/primary_doc.xml"
            time.sleep(0.15)
            r = requests.get(fallback_url, headers=headers, timeout=10)
            if r.status_code == 200:
                return r.text
    except Exception as e:
        logger(f"Error fetching XML for CIK {cik}: {e}")
        
    return None


def parse_form_d_xml(xml_text):
    """Parse Form D XML and extract key metadata fields."""
    info = {
        "phone": "N/A",
        "date_of_first_sale": "Yet to Occur",
        "offering_amount": 0,
        "amount_sold": 0,
        "industry_group": "Unknown",
        "investment_fund_type": "Unknown",
        "related_people": [],
        "street": "",
        "city": "",
        "state": "",
        "country": "United States",
        "zip": "",
        "year_inc": "N/A"
    }
    
    if not xml_text:
        return info
        
    try:
        # Phone
        phone_match = re.search(r"<issuerPhoneNumber>([^<]+)</issuerPhoneNumber>", xml_text)
        if phone_match:
            info["phone"] = phone_match.group(1).strip()
            
        # Year of incorporation
        year_match = re.search(r"<yearOfInc>.*?<value>(\d{4})</value>.*?</yearOfInc>", xml_text, re.DOTALL)
        if year_match:
            info["year_inc"] = year_match.group(1)
            
        # Date of First Sale
        sale_block = re.search(r"<dateOfFirstSale>(.*?)</dateOfFirstSale>", xml_text, re.DOTALL)
        if sale_block:
            block_content = sale_block.group(1)
            val_match = re.search(r"<value>([^<]+)</value>", block_content)
            if val_match:
                info["date_of_first_sale"] = val_match.group(1).strip()
            elif "yetToOccur" in block_content:
                info["date_of_first_sale"] = "Yet to Occur"
                
        # Offering amounts
        amount_match = re.search(r"<totalOfferingAmount>(\d+)</totalOfferingAmount>", xml_text)
        if amount_match:
            info["offering_amount"] = int(amount_match.group(1))
        elif "<totalOfferingAmount" in xml_text and 'indefinite="true"' in xml_text:
            info["offering_amount"] = "Indefinite"
            
        sold_match = re.search(r"<totalAmountSold>(\d+)</totalAmountSold>", xml_text)
        if sold_match:
            info["amount_sold"] = int(sold_match.group(1))
            
        # Industry Group
        ind_group = re.search(r"<industryGroupType>([^<]+)</industryGroupType>", xml_text)
        if ind_group:
            info["industry_group"] = ind_group.group(1).strip()
            
        fund_type = re.search(r"<investmentFundType>([^<]+)</investmentFundType>", xml_text)
        if fund_type:
            info["investment_fund_type"] = fund_type.group(1).strip()
            
        # Related Persons
        person_blocks = re.findall(r"<relatedPersonInfo>(.*?)</relatedPersonInfo>", xml_text, re.DOTALL)
        for p_block in person_blocks:
            first_match = re.search(r"<firstName>([^<]+)</firstName>", p_block)
            middle_match = re.search(r"<middleName>([^<]+)</middleName>", p_block)
            last_match = re.search(r"<lastName>([^<]+)</lastName>", p_block)
            rel_matches = re.findall(r"<relationship>([^<]+)</relationship>", p_block)
            
            if first_match and last_match:
                first = first_match.group(1).strip()
                middle = middle_match.group(1).strip() if middle_match else ""
                last = last_match.group(1).strip()
                name = " ".join(part for part in [first, middle, last] if part)
                if first == "-":
                    name = last
                role = ", ".join(rel_matches) if rel_matches else "Related Person"
                info["related_people"].append(f"{name} ({role})")
                
        # Signature Block Fallback
        if not info["related_people"]:
            sig_blocks = re.findall(r"<signature>(.*?)</signature>", xml_text, re.DOTALL)
            for s_block in sig_blocks:
                name_match = re.search(r"<nameOfSigner>([^<]+)</nameOfSigner>", s_block)
                title_match = re.search(r"<signatureTitle>([^<]+)</signatureTitle>", s_block)
                if name_match:
                    name = name_match.group(1).strip()
                    title = title_match.group(1).strip() if title_match else "Signer"
                    info["related_people"].append(f"{name} ({title})")
                    
        # Issuer Address
        addr_block = re.search(r"<issuerAddress>(.*?)</issuerAddress>", xml_text, re.DOTALL)
        if addr_block:
            block = addr_block.group(1)
            s1 = re.search(r"<street1>([^<]+)</street1>", block)
            c = re.search(r"<city>([^<]+)</city>", block)
            st = re.search(r"<stateOrCountry>([^<]+)</stateOrCountry>", block)
            z = re.search(r"<zipCode>([^<]+)</zipCode>", block)
            
            if s1: info["street"] = s1.group(1).strip()
            if c: info["city"] = c.group(1).strip()
            if st: info["state"] = st.group(1).strip()
            if z: info["zip"] = z.group(1).strip()
            
    except Exception:
        pass
        
    return info


def check_related_people_roles(related_people):
    """Check if any of the related people list matches GP/partner/manager roles."""
    keywords = ["partner", "manager", "managing member", "general partner", "managing director", "founder", "gp"]
    for p in related_people:
        p_low = p.lower()
        if any(k in p_low for k in keywords):
            return True
    return False


HISTORY_START_DATE = "2001-01-01"
FUND_VEHICLE_PATTERN = re.compile(
    r"\b(a\s+series\s+of|series\s+of|series\s+[a-z]?\d+[a-z]?|special\s+purpose\s+vehicle|spv\s*\d*|syndicate|"
    r"co[-\s]?invest(?:ment)?\s+vehicle|joint\s+venture|feeder|blocker|blocked|parallel)\b"
    # "Fund LLC - Series I", "Growth-A", "Fund 2027-Q": classes and sub-vehicles of one fund
    r"|-\s*series\b|\b[a-z]+-[a-z]\d?,?\s+(?:l\.?\s?p\.?|llc)\b|\b20\d{2}-[a-z]\b",
    re.IGNORECASE
)
# Pooled fund types that are never venture capital.
NON_VC_FUND_TYPES = {"hedge fund"}
# Vague SEC industry groups that some venture funds pick; review rather than exclude.
AMBIGUOUS_INDUSTRIES = {"pooled investment fund", "investing", "other", "other technology"}
ENTITY_IDENTITY_PATTERN = re.compile(
    r"\b(llc|l\.l\.c\.?|lp|l\.p\.?|ltd|limited|inc|corp|company|management|manager|trust\w*|"
    r"advisers?|advisors?|partners?|capital|ventures?|fund|gp|group|holdings?)\b",
    re.IGNORECASE
)
MANAGER_STOP_WORDS = {
    "a", "adviser", "advisers", "advisor", "advisors", "and", "capital",
    "co", "company", "corp", "corporation", "fund", "funds", "general",
    "gp", "group", "holding", "holdings", "i", "ii", "iii", "iv", "inc",
    "investment", "investments", "limited", "llc", "lp", "ltd", "management",
    "manager", "managers", "member", "one", "partner", "partners", "the",
    "two", "venture", "ventures"
}


def extract_series_manager_name(firm_name):
    """Return the parent manager named by an SEC ``series of`` issuer label."""
    match = re.search(
        r"(?:a\s+)?series\s+of\s+(.+?)(?:,?\s+(?:l\.?p\.?|l\.?l\.?c\.?|inc\.?|ltd\.?)\s*$|$)",
        str(firm_name or ""),
        flags=re.IGNORECASE,
    )
    return match.group(1).strip(" ,\"") if match else ""


# Platforms that file each emerging manager's own fund as a series of one shared LP.
# The platform's entities and staff sign every filing, so its name says nothing about
# who runs the fund; that manager is listed on the Form D as a promoter.
PLATFORM_FUND_SERIES_PATTERN = re.compile(
    r"^\s*(?P<fund>.+?),?\s+a\s+series\s+of\s+(?P<platform>decile\s+start\s+fund)\b",
    re.IGNORECASE,
)
PLATFORM_LABELS = {"decile start fund": "VC Lab (Decile Start Fund)"}
PLATFORM_STAFF_PATTERN = re.compile(r"\bdecile\b|\bressi\b|^long\s+pham$", re.IGNORECASE)


def split_related_people(value):
    """Return `Name (Role)` entries from a parsed list or a saved `; `-joined string."""
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return [item.strip() for item in str(value or "").split(";") if item.strip()]


def platform_hosted_fund(issuer_name, related_people=()):
    """Describe a manager's own fund hosted on a platform series, or return None.

    "Snowball VC, a Series of Decile Start Fund, LP" is Snowball VC's own first fund;
    the people listed as promoter are its GPs.
    """
    match = PLATFORM_FUND_SERIES_PATTERN.match(str(issuer_name or ""))
    if not match:
        return None
    fund_label = match.group("fund").strip(" ,\"")
    promoters, others = [], []
    for entry in split_related_people(related_people):
        name = extract_related_name(entry)
        if not name or PLATFORM_STAFF_PATTERN.search(name):
            continue
        role = entry[len(name):] if entry.startswith(name) else entry
        (promoters if "promoter" in role.lower() else others).append(entry)
    # People before the LLCs some GPs list as promoter alongside themselves
    gp_people = sorted(promoters or others, key=lambda entry: is_entity_identity(extract_related_name(entry)))
    return {
        "fund_label": fund_label,
        "firm_name": clean_firm_name(fund_label) or fund_label,
        "platform": PLATFORM_LABELS.get(re.sub(r"\s+", " ", match.group("platform").lower()), match.group("platform")),
        "gp_people": gp_people,
        "gp_names": [extract_related_name(entry) for entry in gp_people],
    }


def platform_identity_matched(row):
    """True when a saved verdict was decided by the platform's own name, entities or staff."""
    matched = " ".join(str(row.get(key) or "") for key in ("manager_matched_identity", "manager_history_name"))
    return bool(PLATFORM_STAFF_PATTERN.search(matched)) or not str(row.get("manager_matched_identity") or "").strip()


def assess_platform_fund(platform, fund_stage, history):
    """Manager verdict for a fund hosted on a platform series."""
    gps = ", ".join(platform["gp_names"]) or "not named on the filing"
    base = {
        "manager_history_count": history.get("count", 0),
        "manager_first_filing_date": history.get("first_filing_date", ""),
        "manager_history_name": history.get("filing_name", ""),
        "manager_history_url": history.get("filing_url", ""),
        "manager_matched_identity": history.get("matched_identity", ""),
    }
    if history.get("found"):
        return {**base, "manager_status_code": "existing_manager", "manager_status": "Existing manager",
                "manager_novelty_score": 5, "manager_confidence": "High",
                "manager_history_reason": history.get("reason", "")}
    if fund_stage in {"Fund II", "Later Fund"}:
        return {**base, "manager_status_code": "existing_manager", "manager_status": "Existing manager",
                "manager_novelty_score": 10, "manager_confidence": "Medium",
                "manager_history_reason": f"{fund_stage} in the fund name indicates an earlier fund."}
    reason = (
        f"Own fund hosted on {platform['platform']}, so the platform's other filings are not "
        f"this manager's history. GP listed on the filing: {gps}."
    )
    if history.get("checked"):
        reason += f" No earlier Form D matched the fund or GP name back to {HISTORY_START_DATE[:4]}."
        confidence = "High"
    else:
        reason += " The GP's own SEC history check is incomplete and runs again next refresh."
        confidence = "Medium"
    return {**base, "manager_status_code": "likely_new", "manager_status": "Likely new firm",
            "manager_novelty_score": 85, "manager_confidence": confidence,
            "manager_history_reason": reason}


def clean_firm_name(firm_name):
    """Return the best operating-manager name while preserving the raw issuer elsewhere."""
    clean_name = extract_series_manager_name(firm_name) or str(firm_name or "")
    clean_name = re.sub(
        r",?\s*fund\s*(I+|[0-9]+|one|two).*$",
        "",
        clean_name,
        flags=re.IGNORECASE
    )
    clean_name = re.sub(r",?\s*L\.?P\.?\s*$", "", clean_name, flags=re.IGNORECASE)
    clean_name = re.sub(r",?\s*LLC\s*$", "", clean_name, flags=re.IGNORECASE)
    clean_name = re.sub(r",?\s*Inc\.?\s*$", "", clean_name, flags=re.IGNORECASE)
    return clean_name.strip(" ,\"")


def extract_related_name(value):
    """Return the name portion of a stored `Name (Role)` related-person value."""
    name = re.sub(r"\s+\([^()]*\)\s*$", "", str(value or "")).strip()
    name = re.sub(r"^(?:n/?a|not\s+applicable)\s+", "", name, flags=re.IGNORECASE)
    name = re.sub(r"\s+(?:n/?a|not\s+applicable)$", "", name, flags=re.IGNORECASE)
    return name.strip(" ,-")


def normalize_identity(value):
    text = str(value or "").lower().replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def normalize_phone(value):
    digits = re.sub(r"\D", "", str(value or ""))
    return digits[-10:] if len(digits) >= 10 else digits


def manager_brand_tokens(value):
    return [
        token for token in normalize_identity(value).split()
        if token not in MANAGER_STOP_WORDS and not re.fullmatch(r"[0-9]+", token)
    ]


def is_entity_identity(value):
    return bool(ENTITY_IDENTITY_PATTERN.search(str(value or "")))


def is_useful_manager_name(value):
    normalized = normalize_identity(value)
    if len(normalized) < 4 or normalized in {"n a", "na", "unknown", "fund gp"}:
        return False
    brand_tokens = manager_brand_tokens(value)
    if brand_tokens:
        return any(len(token) >= 3 for token in brand_tokens)
    return bool(re.search(r"\d{3,}", normalized))


def canonical_person_name(value):
    if is_entity_identity(value):
        return ""
    tokens = normalize_identity(value).split()
    if len(tokens) < 2:
        return ""
    return f"{tokens[0]} {tokens[-1]}"


def names_share_manager_identity(current_name, prior_name):
    """Conservatively compare manager/issuer names after structural words are removed."""
    current = normalize_identity(current_name)
    prior = normalize_identity(prior_name)
    if not current or not prior:
        return False
    if len(current) >= 5 and (current in prior or prior in current):
        return True

    current_tokens = set(manager_brand_tokens(current_name))
    prior_tokens = set(manager_brand_tokens(prior_name))
    shared = current_tokens & prior_tokens
    if len(shared) >= 2:
        return True
    if len(shared) == 1:
        token = next(iter(shared))
        return len(token) >= 6 and (current_tokens <= prior_tokens or prior_tokens <= current_tokens)
    return False


def build_manager_search_identities(firm_name, clean_name, xml_info, skip_contacts=None):
    """Build a small, ordered set of strong-to-weak identities for SEC history search.

    `skip_contacts` holds normalized phones and addresses shared by many filings
    (fund administrators, law firms); matching on those says nothing about the manager.
    """
    skip_contacts = skip_contacts or set()
    identities = []
    seen = set()

    def add(kind, value):
        value = str(value or "").strip()
        key = (kind, normalize_identity(value))
        if not value or not key[1] or key in seen:
            return
        seen.add(key)
        identities.append({"kind": kind, "value": value})

    if is_useful_manager_name(clean_name):
        add("manager_name", clean_name)

    series_match = re.search(
        r"(?:a\s+)?series\s+of\s+(.+?)(?:,?\s+(?:l\.?p\.?|llc)\b|$)",
        str(firm_name or ""),
        re.IGNORECASE
    )
    if series_match and is_useful_manager_name(series_match.group(1)):
        add("manager_entity", series_match.group(1))

    entity_names = []
    person_names = []
    for related in xml_info.get("related_people", []):
        name = extract_related_name(related)
        if not is_useful_manager_name(name):
            continue
        if is_entity_identity(name):
            entity_names.append(name)
        elif canonical_person_name(name):
            person_names.append(name)

    for name in entity_names[:3]:
        add("manager_entity", name)
    for name in person_names[:2]:
        add("person", name)

    phone = str(xml_info.get("phone", "") or "").strip()
    if len(normalize_phone(phone)) >= 10 and normalize_phone(phone) not in skip_contacts:
        add("phone", phone)

    street = str(xml_info.get("street", "") or "").strip()
    zip_code = str(xml_info.get("zip", "") or "").strip()
    if street and zip_code and normalize_identity(f"{street} {zip_code}") not in skip_contacts:
        add("address", f"{street} {zip_code}")

    return identities[:8]


def search_prior_form_d_filings(query, before_date, logger=print):
    """Search full-text EDGAR for Form D filings older than a candidate filing."""
    filing_date = parse_sec_date(before_date)
    if not filing_date:
        return [], False

    end_date = (filing_date - timedelta(days=1)).strftime("%Y-%m-%d")
    if end_date < HISTORY_START_DATE:
        return [], True

    safe_query = re.sub(r"[\"\r\n]+", " ", str(query or "")).strip()
    if not safe_query:
        return [], True

    params = {
        "q": f'"{safe_query}"',
        "dateRange": "custom",
        "startdt": HISTORY_START_DATE,
        "enddt": end_date,
        "forms": "D",
        "from": 0,
        "size": 100,
    }
    headers = {
        "User-Agent": SEC_USER_AGENT,
        "Accept": "application/json"
    }

    for attempt in range(3):
        try:
            time.sleep(0.2)
            response = requests.get(
                "https://efts.sec.gov/LATEST/search-index",
                params=params,
                headers=headers,
                timeout=20
            )
            if response.status_code == 200:
                return response.json().get("hits", {}).get("hits", []), True
        except Exception:
            pass
        if attempt < 2:
            time.sleep(1.0)

    logger(f"    Manager history search failed for: {safe_query}")
    return [], False


def history_hit_to_filing(hit):
    src = hit.get("_source", {})
    hit_id = hit.get("_id", "")
    if ":" in hit_id:
        adsh_from_id, xml_filename = hit_id.split(":", 1)
    else:
        adsh_from_id, xml_filename = "", "primary_doc.xml"
    ciks = src.get("ciks", [])
    display_names = src.get("display_names", [])
    return {
        "name": re.sub(
            r"\s*\(CIK\s*\d+\)\s*$",
            "",
            display_names[0] if display_names else "",
            flags=re.IGNORECASE
        ).strip(),
        "cik": ciks[0] if ciks else "",
        "adsh": src.get("adsh", "") or adsh_from_id,
        "xml_filename": xml_filename or "primary_doc.xml",
        "filing_date": src.get("file_date", ""),
        "form_type": src.get("form", src.get("file_type", "")),
    }


def is_historical_fund(xml_info):
    industry = str(xml_info.get("industry_group", "")).lower()
    fund_type = str(xml_info.get("investment_fund_type", "")).lower()
    return "pooled investment fund" in industry or "fund" in fund_type


def history_identity_matches(identity, prior_filing, prior_info):
    kind = identity["kind"]
    value = identity["value"]
    prior_related = [extract_related_name(p) for p in prior_info.get("related_people", [])]

    if kind in {"manager_name", "manager_entity"}:
        prior_names = [prior_filing.get("name", "")] + prior_related
        return any(names_share_manager_identity(value, name) for name in prior_names)
    if kind == "person":
        person = canonical_person_name(value)
        return bool(person) and any(canonical_person_name(name) == person for name in prior_related)
    if kind == "phone":
        return normalize_phone(value) == normalize_phone(prior_info.get("phone", ""))
    if kind == "address":
        current = normalize_identity(value)
        prior = normalize_identity(f"{prior_info.get('street', '')} {prior_info.get('zip', '')}")
        return bool(current and prior and current == prior)
    return False


def history_filing_url(filing):
    try:
        cik = str(int(filing["cik"]))
    except (ValueError, TypeError, KeyError):
        return ""
    adsh = str(filing.get("adsh", ""))
    if not adsh:
        return ""
    return f"https://www.sec.gov/Archives/edgar/data/{cik}/{adsh.replace('-', '')}/{adsh}-index.htm"


def find_manager_history(filing, clean_name, xml_info, cache=None, logger=print, skip_contacts=None):
    """Find strong or supporting evidence that a manager raised an older fund."""
    cache = cache if cache is not None else {}
    identities = build_manager_search_identities(filing.get("name", ""), clean_name, xml_info, skip_contacts)
    result = {
        "checked": False,
        "found": False,
        "weak_match": False,
        "count": 0,
        "queries_checked": 0,
        "queries_total": len(identities),
        "reason": "No usable manager identities were available for history search.",
        "first_filing_date": "",
        "filing_name": "",
        "filing_url": "",
        "matched_identity": "",
        "matched_kind": "",
    }
    if not identities:
        return result

    strong_matches = []
    weak_matches = []
    all_queries_completed = True

    for identity in identities:
        cache_key = (
            identity["kind"],
            normalize_identity(identity["value"]),
            str(filing.get("filing_date", ""))[:10]
        )
        if cache_key in cache:
            hits, search_ok = cache[cache_key]
        else:
            hits, search_ok = search_prior_form_d_filings(
                identity["value"],
                filing.get("filing_date", ""),
                logger=logger
            )
            cache[cache_key] = (hits, search_ok)

        if not search_ok:
            all_queries_completed = False
            continue
        result["queries_checked"] += 1

        historical_filings = [history_hit_to_filing(hit) for hit in hits]
        historical_filings = [
            item for item in historical_filings
            if item.get("adsh") and item.get("adsh") != filing.get("adsh")
        ]
        historical_filings.sort(
            key=lambda item: (
                0 if item.get("form_type") == "D" else 1,
                item.get("filing_date", "")
            )
        )

        unique_filings = []
        seen_ciks = set()
        for prior in historical_filings:
            history_key = prior.get("cik") or prior.get("adsh")
            if history_key in seen_ciks:
                continue
            seen_ciks.add(history_key)
            unique_filings.append(prior)
            if len(unique_filings) >= 4:
                break

        for prior in unique_filings:
            prior_xml = fetch_form_d_xml(
                prior.get("cik", ""),
                prior.get("adsh", ""),
                prior.get("xml_filename", "primary_doc.xml"),
                logger=logger
            )
            if not prior_xml:
                all_queries_completed = False
                continue
            prior_info = parse_form_d_xml(prior_xml)
            if not is_historical_fund(prior_info):
                continue
            if not history_identity_matches(identity, prior, prior_info):
                continue

            match = {
                "filing": prior,
                "identity": identity,
            }
            if identity["kind"] in {"manager_name", "manager_entity", "person"}:
                strong_matches.append(match)
            else:
                weak_matches.append(match)

        if strong_matches:
            break

    matches = strong_matches or weak_matches
    if matches:
        matches.sort(key=lambda match: match["filing"].get("filing_date", "9999-99-99"))
        first = matches[0]
        unique_history = {
            match["filing"].get("cik") or match["filing"].get("adsh")
            for match in matches
        }
        prior = first["filing"]
        identity = first["identity"]
        result.update({
            "checked": all_queries_completed or bool(strong_matches),
            "found": bool(strong_matches),
            "weak_match": not bool(strong_matches),
            "count": len(unique_history),
            "first_filing_date": prior.get("filing_date", ""),
            "filing_name": prior.get("name", ""),
            "filing_url": history_filing_url(prior),
            "matched_identity": identity["value"],
            "matched_kind": identity["kind"],
        })
        if strong_matches:
            result["reason"] = (
                f"Prior fund filing matched {identity['kind'].replace('_', ' ')} "
                f"'{identity['value']}': {prior.get('name', 'older fund')} "
                f"({prior.get('filing_date', 'date unavailable')})."
            )
        else:
            result["reason"] = (
                f"Only a shared {identity['kind']} matched an older fund filing; "
                "manager identity still needs review."
            )
        return result

    result["checked"] = all_queries_completed and result["queries_checked"] == len(identities)
    if result["checked"]:
        result["reason"] = (
            f"No earlier Form D fund filing matched {len(identities)} manager identities "
            f"searched back to {HISTORY_START_DATE[:4]}."
        )
    else:
        result["reason"] = "Manager history search was incomplete; keep this lead in review."
    return result


def shares_manager_brand(current_name, prior_name):
    """True when a prior filing carries the current fund's distinctive brand word."""
    current = {t for t in manager_brand_tokens(clean_firm_name(current_name)) if len(t) >= 3}
    prior = {t for t in manager_brand_tokens(prior_name) if len(t) >= 3}
    if current & prior:
        return True
    # Names made only of short or generic words ("U.S. Venture Partners") compare whole
    current_text = normalize_identity(clean_firm_name(current_name))
    prior_text = normalize_identity(prior_name)
    if current_text and len(current_text) >= 4 and current_text in prior_text:
        return True
    current_first = (current_text.split() or [""])[0]
    prior_first = (prior_text.split() or [""])[0]
    shorter = min(current_first, prior_first, key=len)
    return len(shorter) >= 3 and (current_first.startswith(prior_first) or prior_first.startswith(current_first))


def is_founder_spinout(firm_name, history):
    """A person on the new fund appeared on an older fund with a different brand.

    That is what a partner leaving another firm, or an angel who ran SPVs under
    another name, looks like when starting a first fund. It is not the same
    manager raising again.
    """
    return bool(
        history.get("found")
        and history.get("matched_kind") == "person"
        and not shares_manager_brand(firm_name, history.get("filing_name", ""))
    )


def assess_manager_novelty(filing, xml_info, fund_stage, history):
    """Turn SEC history evidence into the product-facing manager verdict."""
    firm_name = filing.get("name", "")
    formed_recently = False
    try:
        formed_recently = int(xml_info.get("year_inc")) >= datetime.now().year - 1
    except (TypeError, ValueError):
        pass

    # Unnumbered names are too often a known manager's new vehicle (e.g. "CBT1, LLC"),
    # so only a fund named as a first fund counts as a partner starting their own firm.
    spinout = fund_stage == "Fund I" and is_founder_spinout(firm_name, history)
    founder_history = history
    if spinout:
        history = {**history, "found": False, "checked": True, "weak_match": False}

    if history.get("found"):
        code = "existing_manager"
        status = "Existing manager"
        score = 5
        confidence = "High"
        reason = history["reason"]
    elif fund_stage == "Fund II":
        code = "existing_manager"
        status = "Existing manager"
        score = 10
        confidence = "High" if history.get("checked") else "Medium"
        reason = history["reason"] if history.get("weak_match") else (
            "Fund II indicates a prior fund even when no matching older SEC filing is available."
        )
    elif fund_stage == "Later Fund":
        code = "existing_manager"
        status = "Existing manager"
        score = 5
        confidence = "Medium"
        reason = "A third or later fund in the issuer name indicates an established manager."
    elif non_vc_reason(xml_info.get("industry_group"), xml_info.get("investment_fund_type")):
        code = "not_vc"
        status = "Not a VC fund"
        score = 0
        confidence = "High"
        reason = non_vc_reason(xml_info.get("industry_group"), xml_info.get("investment_fund_type"))
    elif FUND_VEHICLE_PATTERN.search(firm_name):
        code = "needs_review"
        status = "Needs review"
        score = 25
        confidence = "High"
        reason = "Series/SPV structure is not treated as a standalone new VC firm."
    elif not history.get("checked") or history.get("weak_match"):
        code = "needs_review"
        status = "Needs review"
        score = 40
        confidence = "Low"
        reason = history["reason"]
    elif str(xml_info.get("investment_fund_type") or "").strip().lower() == "private equity fund":
        code = "needs_review"
        status = "Needs review"
        score = 45
        confidence = "Low"
        reason = "SEC fund type is Private Equity Fund; confirm it invests in startups."
    elif str(xml_info.get("industry_group") or "").strip().lower() in AMBIGUOUS_INDUSTRIES - {"pooled investment fund"}:
        code = "needs_review"
        status = "Needs review"
        score = 45
        confidence = "Low"
        reason = (
            f"SEC industry is {xml_info.get('industry_group')}, not a pooled venture fund; "
            "confirm it is a VC firm."
        )
    elif fund_stage == "Fund I":
        code = "likely_new"
        status = "Likely new firm"
        score = 95 if formed_recently else 85
        confidence = "High" if formed_recently else "Medium"
        reason = history["reason"]
    elif formed_recently:
        code = "likely_new"
        status = "Likely new firm"
        score = 75
        confidence = "Medium"
        reason = history["reason"]
    else:
        code = "needs_review"
        status = "Needs review"
        score = 50
        confidence = "Low"
        reason = "No prior manager match, but the filing lacks a strong Fund I or recent-formation signal."

    if spinout:
        note = (
            f"{founder_history.get('matched_identity', 'A founder')} appears on an older, differently "
            f"named fund filing ({founder_history.get('filing_name', 'older fund')}, "
            f"{founder_history.get('first_filing_date', 'date unavailable')}): likely a partner "
            "starting their own firm."
        )
        if code == "likely_new":
            status = "Likely new firm, experienced founder"
            score -= 10
            confidence = "Medium"
            reason = note
        else:
            reason = f"{reason} {note}"

    return {
        "manager_status_code": code,
        "manager_status": status,
        "manager_novelty_score": score,
        "manager_confidence": confidence,
        "manager_history_count": history.get("count", 0),
        "manager_history_reason": reason,
        "manager_first_filing_date": history.get("first_filing_date", ""),
        "manager_history_name": history.get("filing_name", ""),
        "manager_history_url": history.get("filing_url", ""),
        "manager_matched_identity": history.get("matched_identity", ""),
    }


FUND_I_PATTERN = re.compile(r"\bfund\s*(i|1|one)\b", re.IGNORECASE)
FUND_II_PATTERN = re.compile(r"\bfund\s*(ii|2|two)\b", re.IGNORECASE)
FOLLOW_ON_FUND_PATTERN = re.compile(
    r"\bfund\s*(iii|iv|v|vi|vii|viii|ix|x|3|4|5|6|7|8|9|10)\b",
    re.IGNORECASE
)


LEGAL_SUFFIX_PATTERN = re.compile(
    r"[\s,]+(?:l\.?\s?p\.?|l\.?\s?l\.?\s?c\.?|ltd\.?|inc\.?|co\.?)$",
    re.IGNORECASE
)
TRAILING_SEQUENCE_PATTERN = re.compile(
    r"(?:^|[\s-])(i{1,3}|iv|v|vi{0,3}|ix|[1-9])$",
    re.IGNORECASE
)
ROMAN_NUMERALS = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7, "viii": 8, "ix": 9}
# Standalone roman numerals of three or more anywhere in the name, with an optional
# share-class suffix: "Bessemer Venture Partners XIII", "Lux Ventures VIII-A", "X-F".
LATER_ROMAN_PATTERN = re.compile(
    r"(?<![a-z0-9])(x{1,3}(?:ix|iv|v?i{0,3})|ix|iv|v|vi{1,3}|iii)(?:-[a-z0-9]{1,3})?(?![a-z0-9])",
    re.IGNORECASE,
)


# A small fund number in the middle of a name, before a legal suffix or vehicle word:
# "Greenoaks 7 Parallel LP", "01 Advisors 04, L.P." ("Route 9 Ventures" is a brand).
MID_NAME_NUMBER_PATTERN = re.compile(
    r"(?<=\s)0?([2-9]|1\d)(?=\s*(?:,|-|\(|$|(?:parallel|feeder|offshore|fund|l\.?\s?p\.?|llc|ltd)\b))",
    re.IGNORECASE,
)


def roman_value(token):
    values = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100}
    total = 0
    token = token.lower()
    for index, char in enumerate(token):
        value = values[char]
        if index + 1 < len(token) and values[token[index + 1]] > value:
            total -= value
        else:
            total += value
    return total


def trailing_fund_number(firm_name):
    """Read a sequence number from names like "Noar Ventures II, LP" or "Prometheus-II"."""
    name = str(firm_name or "").strip()
    while True:
        stripped = LEGAL_SUFFIX_PATTERN.sub("", name).strip(" ,")
        if stripped == name:
            break
        name = stripped
    if FUND_VEHICLE_PATTERN.search(name):
        return None
    match = TRAILING_SEQUENCE_PATTERN.search(name)
    if not match or len(name.split()) < 2 and "-" not in name:
        return None
    token = match.group(1).lower()
    return int(token) if token.isdigit() else ROMAN_NUMERALS[token]


def classify_fund_stage(firm_name):
    """Classify the fund stage from the issuer/fund name."""
    if FUND_II_PATTERN.search(firm_name):
        return "Fund II"
    if FUND_I_PATTERN.search(firm_name):
        return "Fund I"
    if FOLLOW_ON_FUND_PATTERN.search(firm_name):
        return "Later Fund"
    # Long numerals such as "CXXXIII" mark a platform's numbered deal series
    if any(re.fullmatch(r"[clxvi]{4,}", token, re.IGNORECASE) and roman_value(token) >= 3
           for token in re.findall(r"[A-Za-z]+", firm_name)[1:]):
        return "Later Fund"
    for match in LATER_ROMAN_PATTERN.finditer(firm_name):
        # A numeral that opens the name is a brand ("VI Capital"), and a lone "V"
        # is often an initial, so it only counts at the end of the name
        if match.start() == 0:
            continue
        if match.group(1).lower() == "v" and trailing_fund_number(firm_name) != 5:
            continue
        if roman_value(match.group(1)) >= 3:
            return "Later Fund"
    mid_number = MID_NAME_NUMBER_PATTERN.search(firm_name)
    if mid_number and re.search(r"\b(series|spv|class|tranche|no\.?)\s*$", firm_name[:mid_number.start()], re.IGNORECASE):
        mid_number = None  # "Series 4" numbers a deal vehicle, not a fund
    if mid_number and not FUND_II_PATTERN.search(firm_name):
        return "Fund II" if int(mid_number.group(1)) == 2 else "Later Fund"
    number = trailing_fund_number(firm_name)
    if number == 1:
        return "Fund I"
    if number == 2:
        return "Fund II"
    if number and number > 2:
        return "Later Fund"
    return "Emerging Fund"


def non_vc_reason(industry_group, fund_type):
    """Explain why SEC metadata rules out a venture fund, or return an empty string."""
    industry = str(industry_group or "").strip().lower()
    kind = str(fund_type or "").strip().lower()
    if industry and industry not in AMBIGUOUS_INDUSTRIES:
        return f"SEC industry is {industry_group}, not a pooled venture fund."
    if kind in NON_VC_FUND_TYPES:
        return f"SEC fund type is {fund_type}, not venture capital."
    return ""


def split_saved_issues(value):
    """Split the saved "industry - fund type" column back into its SEC parts."""
    industry, _, fund_type = str(value or "").partition(" - ")
    return industry.strip(), fund_type.strip()


def reassess_platform_lead(row, platform):
    """Point a saved platform-series row at the fund's own name and GP.

    A verdict that came from the GP's own history is kept; one that came from the
    platform's shared name or staff is replaced.
    """
    fund_stage = classify_fund_stage(platform["fund_label"])
    row["fund_stage"] = fund_stage
    row["firm_name"] = platform["firm_name"]
    if platform["gp_people"]:
        row["contact_name"] = platform["gp_names"][0]
        row["contact_title"] = "General Partner (promoter on Form D)"
    industry, fund_type = split_saved_issues(row.get("issues"))
    saved_reason = str(row.get("manager_history_reason") or "")
    reason = non_vc_reason(industry, fund_type)
    if reason:
        row.update({"manager_status_code": "not_vc", "manager_status": "Not a VC fund",
                    "manager_novelty_score": 0, "manager_confidence": "High",
                    "manager_history_reason": reason})
    elif saved_reason.startswith("Own fund hosted on") or saved_reason.startswith(f"{fund_stage} in the fund name"):
        pass  # already assessed under the platform rules
    elif row.get("manager_status_code") == "existing_manager" and not platform_identity_matched(row):
        pass  # the fund's own name or GP raised an earlier fund
    else:
        row.update(assess_platform_fund(platform, fund_stage, {"found": False, "checked": False}))
    row["signal_type"] = row.get("manager_status", "")
    return row


def reassess_saved_lead(row):
    """Re-apply name and SEC-category rules to a saved row without new SEC requests.

    Saved rows keep their original verdict unless these rules show the filing is a
    follow-on fund, a deal vehicle, or not a venture fund at all.
    """
    name = str(row.get("name") or row.get("firm_name") or "")
    code = row.get("manager_status_code") or "not_checked"
    platform = platform_hosted_fund(name, row.get("all_contacts"))
    if platform:
        return reassess_platform_lead(row, platform)
    fund_stage = classify_fund_stage(name)
    row["fund_stage"] = fund_stage
    industry, fund_type = split_saved_issues(row.get("issues"))
    if code == "likely_new" and str(row.get("manager_status") or "").endswith("experienced founder"):
        history = {
            "found": True, "matched_kind": "person",
            "filing_name": row.get("manager_history_name", ""),
            "matched_identity": row.get("manager_matched_identity", ""),
        }
        if not (fund_stage == "Fund I" and is_founder_spinout(name, history)):
            row.update({
                "manager_status_code": "existing_manager",
                "manager_status": "Existing manager",
                "signal_type": "Existing manager",
                "manager_novelty_score": 5,
                "manager_confidence": "High",
                "manager_history_reason": (
                    f"Prior fund filing matched person '{history['matched_identity']}': "
                    f"{history['filing_name']} ({row.get('manager_first_filing_date', '')})."
                ),
            })
            return row
    if code == "existing_manager":
        reason = str(row.get("manager_history_reason") or "")
        history = {
            "found": reason.startswith("Prior fund filing matched person"),
            "matched_kind": "person",
            "checked": True,
            "reason": reason,
            "count": row.get("manager_history_count", 0),
            "filing_name": row.get("manager_history_name", ""),
            "filing_url": row.get("manager_history_url", ""),
            "first_filing_date": row.get("manager_first_filing_date", ""),
            "matched_identity": row.get("manager_matched_identity", ""),
        }
        if fund_stage == "Fund I" and is_founder_spinout(name, history):
            info = {"year_inc": row.get("year_inc"), "industry_group": industry, "investment_fund_type": fund_type}
            row.update(assess_manager_novelty({"name": name}, info, fund_stage, history))
            row["signal_type"] = row["manager_status"]
        return row

    override = None
    reason = non_vc_reason(industry, fund_type)
    if reason:
        override = ("not_vc", "Not a VC fund", 0, "High", reason)
    elif code != "likely_new":
        return row
    elif fund_stage in {"Fund II", "Later Fund"}:
        override = (
            "existing_manager", "Existing manager", 10, "Medium",
            f"{fund_stage} in the issuer name indicates an earlier fund."
        )
    elif FUND_VEHICLE_PATTERN.search(name):
        override = (
            "needs_review", "Needs review", 25, "High",
            "Series/SPV/joint-venture structure is not treated as a standalone new VC firm."
        )
    elif fund_type.lower() == "private equity fund":
        override = (
            "needs_review", "Needs review", 45, "Low",
            "SEC fund type is Private Equity Fund; confirm it invests in startups."
        )
    elif industry.lower() in AMBIGUOUS_INDUSTRIES - {"pooled investment fund"}:
        override = (
            "needs_review", "Needs review", 45, "Low",
            f"SEC industry is {industry}, not a pooled venture fund; confirm it is a VC firm."
        )

    if override:
        (row["manager_status_code"], row["manager_status"], row["manager_novelty_score"],
         row["manager_confidence"], row["manager_history_reason"]) = override
        row["signal_type"] = row["manager_status"]
    return row


def parse_sec_date(value):
    """Parse SEC YYYY-MM-DD strings. Returns None for missing/not-yet dates."""
    if not value or str(value).lower().startswith("yet"):
        return None
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d")
    except Exception:
        return None


def is_recent_date(value, days):
    """Return True when a date string is within the requested freshness window."""
    parsed = parse_sec_date(value)
    if not parsed:
        return False
    return parsed >= datetime.now() - timedelta(days=days)


def is_not_yet_first_sale(value):
    return str(value or "").strip().lower().startswith("yet")


def amount_passes_minimum(amount, min_size):
    """Respect the user's minimum size filter when the filing has a numeric amount."""
    if not min_size:
        return True
    if isinstance(amount, (int, float)):
        return amount >= min_size
    return True


def looks_like_vc_fund(firm_name, xml_info):
    text = " ".join([
        firm_name,
        xml_info.get("industry_group", ""),
        xml_info.get("investment_fund_type", "")
    ]).lower()
    return (
        "venture capital fund" in text or
        any(term in text for term in ["venture", "ventures", "seed fund", "vc fund"])
    )


def looks_like_pe_fund(firm_name, xml_info):
    text = " ".join([
        firm_name,
        xml_info.get("industry_group", ""),
        xml_info.get("investment_fund_type", "")
    ]).lower()
    return "private equity" in text or "buyout" in text or "growth equity" in text


def calculate_freshness_score(f, xml_info, fund_stage, days):
    """Score only novelty/newness signals, separate from VC fit."""
    score = 0
    reasons = []

    if f["form_type"] == "D":
        score += 4
        reasons.append("original Form D")
    else:
        score -= 3
        reasons.append("amendment")

    filing_date = parse_sec_date(f.get("filing_date", ""))
    if filing_date:
        age_days = (datetime.now() - filing_date).days
        if age_days <= 7:
            score += 3
            reasons.append("filed this week")
        elif age_days <= 30:
            score += 2
            reasons.append("filed this month")
        elif age_days <= days:
            score += 1
            reasons.append(f"filed within {days} days")

    if is_not_yet_first_sale(xml_info["date_of_first_sale"]):
        score += 4
        reasons.append("first sale not yet occurred")
    elif is_recent_date(xml_info["date_of_first_sale"], days):
        score += 3
        reasons.append("recent first sale")

    try:
        year_inc = int(xml_info["year_inc"])
        current_year = datetime.now().year
        if year_inc == current_year:
            score += 2
            reasons.append(f"issuer formed {year_inc}")
        elif year_inc == current_year - 1:
            score += 1
            reasons.append(f"issuer formed {year_inc}")
    except Exception:
        pass

    if fund_stage == "Fund I":
        score += 4
        reasons.append("Fund I")
    elif fund_stage == "Fund II":
        score += 2
        reasons.append("Fund II")
    elif fund_stage == "Later Fund":
        score -= 5
        reasons.append("later fund")

    return score, "; ".join(reasons)


def lead_matches_target(f, xml_info, fund_stage, lead_type, min_size, days):
    """Keep only leads that are truly fresh fund/firm signals."""
    if not amount_passes_minimum(xml_info["offering_amount"], min_size):
        return False

    is_original = f["form_type"] == "D"
    has_fresh_sale = is_not_yet_first_sale(xml_info["date_of_first_sale"]) or is_recent_date(xml_info["date_of_first_sale"], days)
    formed_recently = False
    try:
        formed_recently = int(xml_info["year_inc"]) >= datetime.now().year - 1
    except Exception:
        pass

    # Newness gate: a lead should be an original filing with a current first-sale,
    # recent issuer formation, or a clearly early fund stage.
    if not is_original:
        return False
    if not (has_fresh_sale or formed_recently or fund_stage in ["Fund I", "Fund II"]):
        return False
    if fund_stage == "Later Fund":
        return False

    if lead_type == "fund2" and fund_stage != "Fund II":
        return False
    if lead_type in ["vc", "fund2"] and not looks_like_vc_fund(f["name"], xml_info):
        return False
    if lead_type == "pe" and not looks_like_pe_fund(f["name"], xml_info):
        return False

    return True


def calculate_vc_score(f, xml_info, domain_found):
    """Calculate Likely VC Score (-7 to +13)."""
    score = 0
    name = f["name"].lower()
    
    # 1. Name keywords
    if re.search(r"\bfund\s*(i|ii|1|2|one|two)\b", name):
        score += 3
        
    if any(term in name for term in ["venture", "ventures", "seed"]):
        score += 3
        
    # 2. Original filing
    if f["form_type"] == "D":
        score += 2
        
    # 3. Filed in last 30 days
    try:
        f_date = datetime.strptime(f["filing_date"], "%Y-%m-%d")
        if (datetime.now() - f_date).days <= 30:
            score += 2
    except Exception:
        pass
        
    # 4. Offering amount is $1M - $100M
    off_amt = xml_info["offering_amount"]
    if isinstance(off_amt, (int, float)):
        if 1_000_000 <= off_amt <= 100_000_000:
            score += 2
            
    # 5. Related GP/partner/manager
    if check_related_people_roles(xml_info["related_people"]):
        score += 2
        
    # 6. Industry penalties
    industry_grp = xml_info["industry_group"].lower()
    fund_type = xml_info["investment_fund_type"].lower()
    
    is_fund = "pooled investment fund" in industry_grp or "pooled investment fund" in fund_type
    
    bad_industry = False
    for term in ["real estate", "oil", "gas", "energy", "biotech", "biotechnology", "hedge fund", "credit", "debt", "private equity"]:
        if term in industry_grp or term in fund_type or term in name:
            bad_industry = True
            break
            
    if bad_industry or not is_fund:
        score -= 4
        
    # 7. No website found (Disabled to prioritize fast Form D scouting)
    # if not domain_found:
    #     score -= 3
        
    return score


# 2. DuckDuckGo Search-based Domain Discovery
def generate_guess_domains(firm_name):
    """Fall back domains in case search fails."""
    clean = re.sub(r"[^a-zA-Z0-9\s]", "", firm_name).strip()
    words = clean.lower().split()
    if not words:
        return []
    domains = ["".join(words) + ".com"]
    if len(words) > 1:
        domains.append("-".join(words) + ".com")
    stop = {"ventures", "venture", "capital", "partners", "fund", "group", "management"}
    core = [w for w in words if w not in stop]
    if core and core != words:
        domains.append("".join(core) + ".com")
        domains.append("".join(core) + ".vc")
        domains.append("".join(core) + ".io")
    domains.append("".join(words) + ".vc")
    return list(dict.fromkeys(domains))


def search_domain_via_ddg(firm_name, logger=print):
    """Use DuckDuckGo search to locate the VC/PE firm domain."""
    query = f'"{firm_name}" venture capital website'
    url = f"https://html.duckduckgo.com/html/?q={urllib.parse.quote_plus(query)}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }

    try:
        # Respectful rate limit
        time.sleep(random.uniform(1.0, 2.0))
        r = requests_get(url, headers=headers, timeout=10)
        if not r or r.status_code != 200:
            return None

        if HAS_BS4:
            soup = BeautifulSoup(r.text, 'html.parser')
            links = soup.find_all('a', class_='result__url')
            for link in links:
                href = link.get('href', '').strip()
                if "duckduckgo.com/y.js" in href:
                    continue
                parsed = urllib.parse.urlparse(href)
                domain = parsed.netloc or href.split('/')[0]
                domain = domain.replace('www.', '').lower().strip()

                bad_domains = [
                    'sec.gov', 'linkedin.com', 'crunchbase.com', 'pitchbook.com',
                    'twitter.com', 'facebook.com', 'youtube.com', 'google.com',
                    'wikipedia.org', 'cbinsights.com', 'insider.com', 'techcrunch.com',
                    'f6s.com', 'zoominfo.com', 'apollo.io', 'pitchbook.com', 'ycombinator.com',
                    'adviserinfo.sec.gov', 'crd.finra.org', 'sec.report'
                ]
                if domain and not any(bad in domain for bad in bad_domains):
                    return domain
        else:
            links = re.findall(r'href="([^"]+)" class="result__url"', r.text)
            for href in links:
                parsed = urllib.parse.urlparse(href)
                domain = parsed.netloc or href.split('/')[0]
                domain = domain.replace('www.', '').lower().strip()
                bad_domains = ['sec.gov', 'linkedin.com', 'crunchbase.com', 'pitchbook.com', 'twitter.com']
                if domain and not any(bad in domain for bad in bad_domains):
                    return domain
    except Exception as e:
        logger(f"DDG Search error for {firm_name}: {e}")

    return None


def discover_domain(firm_name, logger=print):
    """Finds the domain by search, falls back to guesses (Disabled for speed/reliability)."""
    return None


def verify_domain_match(firm_name, domain, html):
    """
    Verifies that the discovered website domain/html actually belongs to the firm name.
    This prevents false positives (e.g. DDG returning standard.com for Standard Capital Ventures).
    """
    if not html:
        return False
        
    # Clean the firm name: remove punctuation and legal suffixes
    clean_firm = firm_name.lower()
    clean_firm = re.sub(r"\b(llc|lp|l\.p\.|inc|incorporated|corp|corporation|co|company)\b", "", clean_firm)
    clean_firm = re.sub(r"\s+", " ", clean_firm).strip()
    
    domain_lower = domain.lower().replace("www.", "")
    domain_name = domain_lower.split(".")[0]
    
    # Clean the HTML content (remove tags) to get plain text
    text_content = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).strip()
    
    # Core words from the firm name (longer than 2 letters)
    words = [w.strip() for w in re.split(r"[^a-zA-Z0-9]", clean_firm) if len(w.strip()) > 2]
    
    if not words:
        return True # Fallback if name is very short
        
    # Case 1: High confidence domain name match
    # E.g. firm "Bloom Venture Partners" -> domain "bloomvp" or "bloomventures"
    if len(words) >= 2:
        # Check if first word is in domain, and at least one other core word is in the domain name
        if words[0] in domain_name and any(w in domain_name for w in words[1:]):
            return True
            
    # Case 2: Website text contains the core phrase
    # E.g. "bloom venture" or "standard capital" or "bcf venture"
    if len(words) >= 2:
        phrase = f"{words[0]} {words[1]}"
        if phrase in text_content:
            return True
            
    # Case 3: Domain name matches the first word, and website text mentions the first two words
    if words[0] in domain_name:
        match_count = sum(1 for w in words if w in text_content)
        if match_count >= 2:
            return True
            
    # Fallback for single word firms
    if len(words) == 1 and words[0] in domain_name and words[0] in text_content:
        return True
        
    # If it's a parked domain, let's keep it if the domain itself contains the core name
    if "parked" in html or "domain for sale" in html or "buy this domain" in html:
        if words[0] in domain_name:
            return True
            
    return False


# 3. Website Quality Analyzer
def analyze_website_quality(domain, firm_name=None):
    """Fetches homepage and detects platform, verifying domain owner."""
    result = {"platform": "Custom", "score": 50, "issues": [], "page_size_kb": 0}
    if not domain:
        return {"platform": "No website", "score": 0, "issues": ["No website"], "page_size_kb": 0}

    has_ssl = False
    html = ""
    try:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE

        # Try HTTPS first
        try:
            url = f"https://{domain}"
            req = urllib.request.Request(url, headers={"User-Agent": HEADERS["User-Agent"]})
            with urllib.request.urlopen(req, timeout=5, context=ctx) as r:
                html = r.read(150000).decode('utf-8', errors='ignore').lower()
                has_ssl = True
                result["page_size_kb"] = len(html) // 1024
        except Exception:
            url = f"http://{domain}"
            req = urllib.request.Request(url, headers={"User-Agent": HEADERS["User-Agent"]})
            with urllib.request.urlopen(req, timeout=5) as r:
                html = r.read(150000).decode('utf-8', errors='ignore').lower()
                result["page_size_kb"] = len(html) // 1024

        if not html:
            return {"platform": "No website", "score": 0, "issues": [], "page_size_kb": 0}

        # Verify domain match to ensure high findings quality
        if firm_name and not verify_domain_match(firm_name, domain, html):
            return {"platform": "No website", "score": 0, "issues": [], "page_size_kb": 0}

        parked_phrases = ['domain for sale', 'buy this domain', 'parked', 'coming soon',
                          'under construction', 'is available', 'register domain', 'hosting provider']
        for p in parked_phrases:
            if p in html:
                return {"platform": "Parked Domain", "score": 0, "issues": [], "page_size_kb": result["page_size_kb"]}

        # Detect platform
        platforms = {
            "squarespace": "Squarespace",
            "wix.com": "Wix",
            "wixstatic": "Wix",
            "wp-content": "WordPress",
            "wordpress": "WordPress",
            "webflow": "Webflow",
            "website-files.com": "Webflow",
            "framer": "Framer",
            "cargo.site": "Cargo",
            "hubspot": "HubSpot",
            "godaddy": "GoDaddy",
            "weebly": "Weebly",
            "carrd.co": "Carrd",
            "notion.site": "Notion",
            "super.so": "Notion",
        }
        for keyword, name in platforms.items():
            if keyword in html:
                result["platform"] = name
                break
        result["score"] = 0
        result["issues"] = []
    except Exception:
        result["platform"] = "No website"
        result["score"] = 0
        result["issues"] = []

    return result


# 4. Email Scraping & WHOIS
def scrape_emails_from_site(domain):
    """Scrape website pages for email addresses."""
    emails = set()
    if not domain:
        return emails

    pages = [
        f"https://{domain}",
        f"https://{domain}/contact",
        f"https://{domain}/about",
    ]
    for url in pages:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": HEADERS["User-Agent"]})
            with urllib.request.urlopen(req, timeout=4) as r:
                text = r.read(100000).decode('utf-8', errors='ignore')
                found = re.findall(r'[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}', text)
                for email in found:
                    email_low = email.lower().strip()
                    if not any(x in email_low for x in [
                        'sentry', 'wixpress', 'googleapis', 'cloudflare', 'schema.org', 'w3.org',
                        'gravatar', 'wordpress', 'squarespace', 'webflow', '.png', '.jpg', '.svg', '.gif',
                        'example.com', 'noreply', 'no-reply', 'spam', 'protection', 'abuse', 'postmaster'
                    ]):
                        emails.add(email_low)
                if emails:
                    break
        except Exception:
            continue
    return emails


def get_whois_emails(domain):
    """Retrieve non-private registration email from WHOIS."""
    if not HAS_WHOIS or not domain:
        return set()
    emails = set()
    try:
        w = whois.whois(domain)
        if w:
            for field in ['emails', 'registrant_email', 'admin_email', 'tech_email']:
                val = getattr(w, field, None)
                if val:
                    val_list = val if isinstance(val, list) else [val]
                    for e in val_list:
                        if e and '@' in str(e):
                            email_low = str(e).lower().strip()
                            if not any(x in email_low for x in [
                                'privacy', 'proxy', 'redacted', 'abuse', 'whoisguard',
                                'godaddy', 'namecheap', 'cloudflare', 'domainsbyproxy'
                            ]):
                                emails.add(email_low)
    except Exception:
        pass
    return emails


# 5. LinkedIn Search Link Generator
def get_linkedin_urls(firm_name):
    """Constructs LinkedIn company search URL and team search URL targeting decision-makers."""
    company_url = ""
    team_url = ""
    if firm_name:
        q = urllib.parse.quote_plus(firm_name)
        company_url = f"https://www.linkedin.com/search/results/companies/?keywords={q}"
        team_url = f"https://www.linkedin.com/search/results/people/?keywords={q}+AND+(%22general+partner%22+OR+%22managing+director%22+OR+%22founder%22+OR+%22partner%22)"
    return company_url, team_url# Lead Enricher and Execution Engine
# Rows re-checked per run: never checked, incomplete searches, or blocked by a shared contact.
RECHECK_LIMIT = 150
# A phone or address on this many saved filings belongs to an administrator or law firm.
SHARED_CONTACT_MIN_FILINGS = 5
# Non-VC filings are remembered this long so they are not downloaded again.
SEEN_FILINGS_DAYS = 400


def needs_recheck(row):
    """True when a saved row's manager check never finished or relied on a shared contact."""
    reason = str(row.get("manager_history_reason") or "")
    return (
        (row.get("manager_status_code") or "not_checked") == "not_checked"
        or "incomplete" in reason
        or reason.startswith("Only a shared")
    )


def saved_contact_keys(row):
    """Normalized phone and street+zip of a saved row, in the form history search uses."""
    keys = []
    phone = normalize_phone(row.get("phone"))
    if len(phone) >= 10:
        keys.append(phone)
    address = str(row.get("address") or "")
    parts = [part.strip() for part in address.split(",")]
    zip_match = re.search(r"(\d{5})(?:-\d{4})?\s*$", address)
    if parts and parts[0] and zip_match:
        keys.append(normalize_identity(f"{parts[0]} {zip_match.group(1)}"))
    return keys


def shared_contacts(rows):
    counts = {}
    for row in rows:
        for key in saved_contact_keys(row):
            counts[key] = counts.get(key, 0) + 1
    return {key for key, count in counts.items() if count >= SHARED_CONTACT_MIN_FILINGS}


def filing_from_saved_row(row):
    return {
        "name": row.get("name") or row.get("firm_name", ""),
        "cik": row.get("crd", ""),
        "adsh": row.get("sec_number", ""),
        "xml_filename": "primary_doc.xml",
        "filing_date": row.get("filing_date", ""),
        "form_type": "D",
        "recheck": True,
    }


def seen_filings_path(output_file):
    return os.path.join(os.path.dirname(os.path.abspath(output_file)), "SEC_SEEN_FILINGS.json")


def load_seen_filings(path):
    """Accession numbers already downloaded and found not to be VC leads."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_seen_filings(path, seen):
    cutoff = (datetime.now() - timedelta(days=SEEN_FILINGS_DAYS)).strftime("%Y-%m-%d")
    kept = {adsh: filed for adsh, filed in seen.items() if (filed or "9999") >= cutoff}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(dict(sorted(kept.items())), f, indent=0)


def load_saved_leads(output_file):
    """Read the master CSV, applying the current verdict rules and dropping non-VC rows."""
    saved = {}
    if not os.path.exists(output_file):
        return saved
    try:
        with open(output_file, "r", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                if not row.get("crd"):  # CRD contains CIK here
                    continue
                row["is_new_since_last_run"] = "no"
                row["first_seen_at"] = row.get("first_seen_at") or row.get("filing_date") or ""
                row["last_seen_at"] = row.get("last_seen_at") or row.get("filing_date") or ""
                row["manager_status_code"] = row.get("manager_status_code") or "not_checked"
                row["manager_status"] = row.get("manager_status") or "Not checked"
                row["manager_novelty_score"] = row.get("manager_novelty_score") or "0"
                row["manager_confidence"] = row.get("manager_confidence") or "Unknown"
                row["manager_history_reason"] = row.get("manager_history_reason") or "Run the pipeline again to check SEC manager history."
                if reassess_saved_lead(row)["manager_status_code"] == "not_vc":
                    continue
                saved[row["crd"]] = row
    except Exception:
        pass
    return saved


def run_pipeline(days=30, lead_type="vc", min_size=0, output_file="ALL_VC_LEADS.csv", logger=print):
    """Executes the lead finder pipeline using SEC EDGAR Form D search and scoring."""
    run_started_at = datetime.now().isoformat(timespec="seconds")
    logger(f"🚀 Starting Form D Lead Pipeline | Days: {days} | Target: {lead_type.upper()}")
    
    all_leads_dict = load_saved_leads(output_file)
    saved_rows = list(all_leads_dict.values())
    skip_contacts = shared_contacts(saved_rows)
    seen_path = seen_filings_path(output_file)
    seen_filings = load_seen_filings(seen_path)
    checked_adsh = {row.get("sec_number") for row in saved_rows if not needs_recheck(row)}

    # 1. Search EFTS for every Form D filing in the range
    raw_filings = search_form_d_filings(days, logger=logger)

    # 2. Only new original filings need downloading; everything else was checked before.
    # Every filing's fund type is read from its XML instead of guessing from its name.
    candidates = []
    queued = set()
    for f in raw_filings:
        adsh = f.get("adsh")
        if f.get("form_type") != "D" or not adsh or adsh in queued:
            continue
        if adsh in checked_adsh or adsh in seen_filings:
            continue
        queued.add(adsh)
        candidates.append(f)
    new_count = len(candidates)

    # 3. Re-check saved rows whose manager check never finished, newest first
    recheck_rows = sorted(
        (row for row in saved_rows if needs_recheck(row) and row.get("sec_number") not in queued),
        key=lambda row: row.get("filing_date", ""),
        reverse=True,
    )[:RECHECK_LIMIT]
    candidates.extend(filing_from_saved_row(row) for row in recheck_rows)

    logger(
        f"🔍 {new_count} new filings to read, {len(recheck_rows)} saved leads to re-check, "
        f"{len(skip_contacts)} shared admin contacts ignored. Fetching Form D details..."
    )

    enriched_leads = []
    history_cache = {}
    target_count = len(candidates)

    for done, c in enumerate(candidates, 1):
        cik = c["cik"]
        adsh = c["adsh"]
        xml_file = c["xml_filename"]
        firm_name = c["name"]
        
        logger(f"  [{done}/{target_count}] Processing: {firm_name} (CIK: {cik})...")
        
        try:
            xml_text = fetch_form_d_xml(cik, adsh, xml_file, logger=logger)
            if not xml_text:
                logger(f"    ⚠️ Could not retrieve XML filing.")
                continue
                
            xml_info = parse_form_d_xml(xml_text)
            
            # Format clean firm name
            clean_name = clean_firm_name(firm_name)
            platform = platform_hosted_fund(firm_name, xml_info["related_people"])
            if platform:
                clean_name = platform["firm_name"]

            fund_stage = classify_fund_stage(platform["fund_label"] if platform else firm_name)

            # Saved leads already passed the freshness gate when they were found
            if not c.get("recheck") and not lead_matches_target(c, xml_info, fund_stage, lead_type, min_size, days):
                logger(f"    ↳ Skipped: not a fresh {lead_type.upper()} target.")
                seen_filings[adsh] = c.get("filing_date", "")
                continue

            non_vc = non_vc_reason(xml_info.get("industry_group"), xml_info.get("investment_fund_type"))
            if non_vc:
                logger(f"    ↳ Dropped: {non_vc}")
                seen_filings[adsh] = c.get("filing_date", "")
                continue

            if platform:
                # Search only the fund's own name and GPs: the platform's name, staff,
                # phone and address are on every fund it hosts.
                history = find_manager_history(
                    {**c, "name": platform["fund_label"]},
                    clean_name,
                    {**xml_info, "related_people": platform["gp_people"], "phone": "", "street": ""},
                    cache=history_cache,
                    logger=logger,
                    skip_contacts=skip_contacts,
                )
                manager_assessment = assess_platform_fund(platform, fund_stage, history)
            else:
                history = find_manager_history(
                    c,
                    clean_name,
                    xml_info,
                    cache=history_cache,
                    logger=logger,
                    skip_contacts=skip_contacts,
                )
                manager_assessment = assess_manager_novelty(c, xml_info, fund_stage, history)
            logger(
                f"    ↳ Manager check: {manager_assessment['manager_status']} "
                f"({manager_assessment['manager_confidence']} confidence)"
            )
            
            # Resolve domain only for candidate leads to keep it fast
            domain = discover_domain(clean_name, logger=logger) or ""
            domain_found = bool(domain)
            
            # Calculate fit + freshness scores. Freshness is the primary product signal.
            freshness_score, freshness_reason = calculate_freshness_score(c, xml_info, fund_stage, days)
            score = calculate_vc_score(c, xml_info, domain_found) + freshness_score
            
            # Format amounts nicely
            offering_amt = xml_info["offering_amount"]
            if isinstance(offering_amt, (int, float)):
                if offering_amt >= 1_000_000_000:
                    off_amt_str = f"${offering_amt/1_000_000_000:.1f}B"
                elif offering_amt >= 1_000_000:
                    off_amt_str = f"${offering_amt/1_000_000:.0f}M"
                else:
                    off_amt_str = f"${offering_amt:,}"
            else:
                off_amt_str = str(offering_amt)
                
            amt_sold = xml_info["amount_sold"]
            if isinstance(amt_sold, (int, float)):
                if amt_sold >= 1_000_000:
                    amt_sold_str = f"${amt_sold/1_000_000:.0f}M"
                else:
                    amt_sold_str = f"${amt_sold:,}"
            else:
                amt_sold_str = str(amt_sold)
                
            # Parse contact name/title from related persons
            contact_name = "View Team on SEC/LinkedIn"
            contact_title = "General Partner"
            if platform and platform["gp_people"]:
                contact_name = platform["gp_names"][0]
                contact_title = "General Partner (promoter on Form D)"
            elif xml_info["related_people"]:
                first_person = xml_info["related_people"][0]
                if " (" in first_person:
                    contact_name, contact_title = first_person.split(" (", 1)
                    contact_title = contact_title.rstrip(")")
                else:
                    contact_name = first_person

            lead = {
                "checked": "",
                "signal_type": manager_assessment["manager_status"],
                "firm_name": clean_name,
                "name": firm_name,
                "contact_name": contact_name,
                "contact_title": contact_title,
                **manager_assessment,
                "phone": xml_info["phone"],
                "primary_email": "",
                "domain": domain,
                "address": f"{xml_info['street']}, {xml_info['city']}, {xml_info['state']} {xml_info['zip']}".strip(" ,"),
                "fund_size": off_amt_str,
                "amount_sold": amt_sold_str,
                "year_inc": xml_info["year_inc"],
                "date_of_first_sale": xml_info["date_of_first_sale"],
                "fund_stage": fund_stage,
                "filer_status": "first_filer" if c["form_type"] == "D" else "new_filer",
                "total_filings": "1",
                "platform": "Has website" if domain_found else "No website",
                "site_score": score,  # for dashboard backwards compatibility
                "vc_score": score,
                "freshness_score": freshness_score,
                "freshness_reason": freshness_reason,
                "issues": f"{xml_info['industry_group']} - {xml_info['investment_fund_type']}",
                "linkedin_company": "",
                "linkedin_person": "",
                "all_contacts": "; ".join(xml_info["related_people"]),
                "filing_date": c["filing_date"],
                "crd": cik,  # mapped to CRD for server/frontend integration
                "sec_number": adsh, # mapped to SEC number for server/frontend integration
                "filing_url": f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{adsh.replace('-', '')}/{adsh}-index.htm",
                "city": xml_info["city"],
                "state": xml_info["state"],
                "country": xml_info["country"]
            }
            
            enriched_leads.append(lead)
            logger(
                f"    → Fresh signal! {manager_assessment['manager_status']} | "
                f"Freshness: {freshness_score} | Location: {lead['city']}, {lead['state']}"
            )
            
        except Exception as ex:
            logger(f"    ❌ Error processing lead: {ex}")
            
    scanned_adsh = {f.get("adsh") for f in raw_filings}
    for row in all_leads_dict.values():
        if row.get("sec_number") in scanned_adsh:
            row["last_seen_at"] = run_started_at

    # Merge new leads
    merged_count = 0
    for lead in enriched_leads:
        cik = lead["crd"]
        existing = all_leads_dict.get(cik)

        if not existing:
            merged_count += 1
            lead["first_seen_at"] = run_started_at
            lead["last_seen_at"] = run_started_at
            lead["is_new_since_last_run"] = "yes"
        else:
            lead["checked"] = existing.get("checked", lead.get("checked", ""))
            lead["first_seen_at"] = existing.get("first_seen_at") or existing.get("last_seen_at") or existing.get("filing_date") or run_started_at
            lead["last_seen_at"] = run_started_at
            lead["is_new_since_last_run"] = "no"

        all_leads_dict[cik] = lead
        
    # Put validated likely-new managers first, then latest-run and freshness signals.
    final_list = list(all_leads_dict.values())
    def get_score_val(x):
        try:
            return int(x.get("vc_score") or x.get("site_score") or 0)
        except (ValueError, TypeError):
            return 0
    def get_sort_val(x):
        manager_priority = {
            "likely_new": 3,
            "needs_review": 2,
            "not_checked": 1,
            "existing_manager": 0,
        }.get(str(x.get("manager_status_code", "")), 1)
        is_new = 1 if str(x.get("is_new_since_last_run", "")).lower() == "yes" else 0
        try:
            manager_novelty = int(x.get("manager_novelty_score") or 0)
        except (ValueError, TypeError):
            manager_novelty = 0
        try:
            freshness = int(x.get("freshness_score") or 0)
        except (ValueError, TypeError):
            freshness = 0
        return (
            manager_priority,
            is_new,
            manager_novelty,
            freshness,
            get_score_val(x),
            x.get("filing_date", "")
        )
    final_list.sort(key=get_sort_val, reverse=True)
    
    # Save CSV
    fieldnames = [
        "checked", "signal_type", "firm_name", "name", "contact_name", "contact_title",
        "is_new_since_last_run", "first_seen_at", "last_seen_at",
        "manager_status_code", "manager_status", "manager_novelty_score", "manager_confidence",
        "manager_history_count", "manager_history_reason", "manager_first_filing_date",
        "manager_history_name", "manager_history_url", "manager_matched_identity",
        "phone", "primary_email", "domain", "address", "fund_size",
        "amount_sold", "year_inc", "date_of_first_sale", "fund_stage", "filer_status",
        "total_filings", "platform", "site_score", "vc_score", "freshness_score",
        "freshness_reason", "issues",
        "linkedin_company", "linkedin_person", "all_contacts",
        "filing_date", "crd", "sec_number", "filing_url", "city", "state", "country"
    ]
    
    with open(output_file, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        w.writeheader()
        for lead in final_list:
            w.writerow(lead)
            
    save_seen_filings(seen_path, seen_filings)
    logger(f"✅ Pipeline Completed! Saved {len(final_list)} unique leads (Added {merged_count} new filings in this run) to {output_file}")
    return len(final_list)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="SEC EDGAR Form D VC Lead Pipeline")
    parser.add_argument("--type", type=str, choices=["vc", "pe", "fund2"], default="vc", help="Target firm type")
    parser.add_argument("--output", type=str, default="ALL_VC_LEADS.csv", help="Master output CSV file")
    parser.add_argument("--days", type=int, default=30, help="Days range")
    parser.add_argument("--min-size", type=int, default=0, help="Minimum offering amount")
    args = parser.parse_args()

    run_pipeline(days=args.days, lead_type=args.type, min_size=args.min_size, output_file=args.output)
