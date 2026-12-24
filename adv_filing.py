"""Read one firm's current Form ADV from the SEC's public site (free, no key).

The daily adviser feed shows only the first web address a firm lists, which is
often its LinkedIn page. The filing itself lists every address, and Schedules A
and B name the owners and executives, so this answers two questions the feed
cannot: does the firm really have no website, and who do we write to?
"""

from __future__ import annotations

import re
import subprocess
import tempfile
from pathlib import Path

import requests

from grade_websites import is_social

PDF_URL = "https://reports.adviserinfo.sec.gov/reports/ADV/{crd}/PDF/{crd}.pdf"
ADDRESS_LABEL = "Address of Website/Account on Publicly Available Social Media Platform:"
OTHER_SOCIAL = re.compile(
    r"(medium\.com|substack\.com|threads\.|bsky\.app|vimeo\.com|spotify\.com|discord\.|t\.me|"
    r"telegram|tiktok\.com|reddit\.com|angel\.co|angellist\.com|crunchbase\.com|podcasts\.apple\.com|"
    r"pinterest\.|glassdoor\.|wechat|weixin|bloomberg\.com/profile|soundcloud\.com|warpcast|farcaster|mirror\.xyz)",
    re.IGNORECASE,
)
# "CITRIN, THEODORE, SARNER      I      MANAGER AND MEMBER    03/2022"
PERSON_ROW = re.compile(r"^\s{0,3}([A-Za-z][^\s].*?,\s?.*?)\s{2,}I\s{2,}(.*?)\s+(\d{2}/\d{4})\b")
SMALL_WORDS = {"II", "III", "IV", "JR", "SR"}


def is_social_address(url: str) -> bool:
    host = url.split("://", 1)[-1].split("/", 1)[0]
    return "@" in host or is_social(url) or bool(OTHER_SOCIAL.search(url))  # "www.twitter@name" is a handle


def read_websites(text: str) -> tuple[list[str], list[str]]:
    """Return (own sites, social profiles) in filing order."""
    sites: list[str] = []
    social: list[str] = []
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if ADDRESS_LABEL not in line:
            continue
        value = line.split(ADDRESS_LABEL, 1)[1].strip()
        if not value:  # a long address wraps onto the next line
            value = next((item.strip() for item in lines[index + 1:index + 4] if item.strip()), "")
        value = value.split(" ")[0].rstrip(",;")
        if "." not in value or value.startswith("SECTION"):
            continue
        target = social if is_social_address(value) else sites
        if value not in target:
            target.append(value)
    return sites, social


def _name(raw: str) -> str:
    """SEC order is Last, First, Middle. Return First Last."""
    parts = [part.strip() for part in raw.split(",") if part.strip()]
    if len(parts) < 2:
        return ""

    def case(word: str) -> str:
        if word.upper().strip(".") in SMALL_WORDS:
            return word.upper()
        if word != word.upper():
            return word
        word = "-".join("'".join(bit.capitalize() for bit in piece.split("'")) for piece in word.split("-"))
        return re.sub(r"^Mc([a-z])", lambda match: "Mc" + match.group(1).upper(), word)

    return " ".join(case(word) for word in f"{parts[1]} {parts[0]}".split())


def read_people(text: str) -> list[dict]:
    """Individuals named on Schedule A, then Schedule B, with their stated title."""
    people: list[dict] = []
    start = text.find("Direct Owners and Executive Officers")
    if start < 0:
        return people
    for line in text[start:].splitlines():
        if "Schedule D - Miscellaneous" in line:
            break
        match = PERSON_ROW.match(line)
        if not match:
            continue
        name = _name(match.group(1))
        title = re.sub(r"\s{2,}", " · ", match.group(2).strip().strip(",")).title()
        if name and not any(person["name"] == name for person in people):
            people.append({"name": name, "title": title, "since": match.group(3)})
    return people


def contact_names(people: list[dict], limit: int = 4) -> list[str]:
    """The people to write to: named individuals, without trustees and trusts."""
    names = []
    for person in people:
        label = f"{person['name']} {person['title']}".lower()
        if len(person["name"].split()) > 4 or re.search(r"\b(trust|trustee|estate|exempt|llc)\b", label.replace(" llc ·", "")):
            continue
        names.append(person["name"])
    return names[:limit]


def fetch_text(crd: str, user_agent: str, timeout: int = 60) -> str:
    response = requests.get(PDF_URL.format(crd=int(crd)), headers={"User-Agent": user_agent}, timeout=timeout)
    response.raise_for_status()
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "adv.pdf"
        path.write_bytes(response.content)
        done = subprocess.run(["pdftotext", "-layout", str(path), "-"], capture_output=True, timeout=120, check=True)
    return done.stdout.decode("utf-8", "replace")


def read_filing(crd: str, user_agent: str) -> dict:
    text = fetch_text(crd, user_agent)
    if ADDRESS_LABEL not in text and "FORM ADV" not in text:
        raise ValueError("not a Form ADV")
    sites, social = read_websites(text)
    return {"crd": str(crd), "sites": sites, "social": social, "people": read_people(text)}
