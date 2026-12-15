#!/usr/bin/env python3
"""Find public contact emails on company websites and add them to leads.csv.

Usage examples:
    python find_emails.py https://acme.com https://globex.org
    python find_emails.py --input websites.txt          # one URL per line, or a CSV with company_name,website
    python find_emails.py                                # fills in missing emails for rows already in leads.csv
    python find_emails.py --dry-run https://acme.com     # print results, don't touch leads.csv

Only publicly listed addresses are collected, robots.txt is respected, and requests are
rate-limited. Always review leads.csv before sending anything.
"""
import argparse
import csv
import html
import random
import re
import sys
import time
from pathlib import Path
from urllib import robotparser
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from leads_io import FIELDS, LEADS_FILE, read_leads, write_leads

USER_AGENT = "Mozilla/5.0 (compatible; OutreachEmailFinder/1.0)"
TIMEOUT = 15
MAX_PAGES_PER_SITE = 8
MAX_BYTES = 2_000_000

# Link text / URL fragments that suggest a page lists contact details.
CONTACT_HINTS = ("contact", "about", "team", "impressum", "support", "reach", "get-in-touch",
                 "partner", "sponsor", "advertis", "business", "creator", "influencer", "press", "media",
                 "social", "community", "marketing", "brand", "careers-marketing",
                 "צור-קשר", "צור קשר", "אודות", "יצירת קשר", "קשר")
COMMON_PATHS = ("/contact", "/contact-us", "/about", "/about-us", "/partnerships", "/partners", "/community", "/marketing",
                "/creators", "/business", "/press", "/team", "/impressum")

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}")
# "name [at] site [dot] com" style obfuscation
OBFUSCATED_RE = re.compile(
    r"([A-Za-z0-9._%+\-]+)\s*[\[\(\{]\s*at\s*[\]\)\}]\s*([A-Za-z0-9\-]+(?:\s*[\[\(\{]\s*dot\s*[\]\)\}]\s*[A-Za-z0-9\-]+)+)",
    re.IGNORECASE)

BAD_LOCALPARTS = ("noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon",
                  "postmaster", "abuse", "privacy", "dpo", "webmaster", "root", "sentry")
BAD_DOMAINS = ("example.com", "example.org", "example.net", "sentry.io", "wixpress.com",
               "sentry-next.wixpress.com", "domain.com", "email.com", "yourdomain.com", "test.com")
BAD_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js", ".woff", ".woff2")
# Role addresses are preferred for B2B outreach, in this order.
# For short-form video services, social/content/community/marketing inboxes come first, then partnerships.
PREFERRED_LOCALPARTS = ("social", "socialmedia", "content", "community", "marketing", "brand",
                        "partnerships", "partnership", "partners", "sponsorships", "sponsorship",
                        "influencers", "influencer", "creators", "creator",
                        "bizdev", "bd", "business", "collabs", "collab", "hello", "contact", "info",
                        "press", "media", "sales", "office", "team", "hi")


def normalize_url(raw: str) -> str:
    raw = raw.strip()
    if not raw:
        return ""
    if not re.match(r"^https?://", raw, re.I):
        raw = "https://" + raw
    return raw.rstrip("/")


def domain_of(url: str) -> str:
    host = urlparse(url).netloc.lower().split(":")[0]
    return host[4:] if host.startswith("www.") else host


class Fetcher:
    """requests wrapper with robots.txt checks and polite per-request delays."""

    def __init__(self, delay: float):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "en,he;q=0.8"})
        self.delay = delay
        self._robots = {}

    def allowed(self, url: str) -> bool:
        p = urlparse(url)
        base = f"{p.scheme}://{p.netloc}"
        if base not in self._robots:
            rp = robotparser.RobotFileParser()
            try:
                r = self.session.get(base + "/robots.txt", timeout=TIMEOUT)
                if r.status_code == 200:
                    rp.parse(r.text.splitlines())
                else:  # no robots.txt (or unreadable) -> allowed
                    rp.parse([])
            except requests.RequestException:
                rp.parse([])
            self._robots[base] = rp
        return self._robots[base].can_fetch(USER_AGENT, url)

    def get(self, url: str):
        if not self.allowed(url):
            return None
        time.sleep(self.delay + random.uniform(0, self.delay / 2))
        try:
            r = self.session.get(url, timeout=TIMEOUT, stream=True)
            ctype = r.headers.get("Content-Type", "")
            if r.status_code != 200 or "html" not in ctype.lower():
                return None
            content = r.raw.read(MAX_BYTES, decode_content=True)
            r.encoding = r.encoding or r.apparent_encoding or "utf-8"
            return content.decode(r.encoding, errors="replace")
        except (requests.RequestException, LookupError):
            return None


def extract_emails(page_html: str) -> set:
    soup = BeautifulSoup(page_html, "lxml")
    found = set()
    for a in soup.find_all("a", href=True):
        href = html.unescape(a["href"])
        if href.lower().startswith("mailto:"):
            addr = href[7:].split("?")[0]
            found.update(EMAIL_RE.findall(addr))
    text = soup.get_text(" ")
    found.update(EMAIL_RE.findall(text))
    for user, dom in OBFUSCATED_RE.findall(text):
        dom = re.sub(r"\s*[\[\(\{]\s*dot\s*[\]\)\}]\s*", ".", dom, flags=re.I)
        found.add(f"{user}@{dom}")
    return {e.lower().strip(".") for e in found}


def is_usable(email: str) -> bool:
    local, _, dom = email.partition("@")
    if not local or not dom or email.endswith(BAD_SUFFIXES):
        return False
    if any(local.startswith(b) for b in BAD_LOCALPARTS):
        return False
    if dom in BAD_DOMAINS or any(dom.endswith("." + d) for d in BAD_DOMAINS):
        return False
    return True


def rank(email: str, site_domain: str) -> tuple:
    local, _, dom = email.partition("@")
    same_domain = dom == site_domain or dom.endswith("." + site_domain)
    try:
        pref = PREFERRED_LOCALPARTS.index(local)
    except ValueError:
        pref = len(PREFERRED_LOCALPARTS)
    return (0 if same_domain else 1, pref, email)


def find_contact_links(page_html: str, base_url: str) -> list:
    soup = BeautifulSoup(page_html, "lxml")
    site = domain_of(base_url)
    links = []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        full = urljoin(base_url + "/", href).split("#")[0]
        if domain_of(full) != site or not full.startswith("http"):
            continue
        hay = (a.get_text(" ") + " " + full).lower()
        if any(h in hay for h in CONTACT_HINTS) and full not in links:
            links.append(full)
    return links


def company_name_from(page_html: str, url: str) -> str:
    soup = BeautifulSoup(page_html, "lxml")
    og = soup.find("meta", property="og:site_name")
    if og and og.get("content", "").strip():
        return og["content"].strip()
    if soup.title and soup.title.string:
        title = re.split(r"\s[|\-–—:]\s", soup.title.string.strip())[0].strip()
        if 1 < len(title) <= 60:
            return title
    return domain_of(url).split(".")[0].replace("-", " ").title()


def scrape_site(url: str, fetcher: Fetcher) -> dict:
    """Return {'company_name', 'emails': [ranked], 'pages': n}."""
    site = domain_of(url)
    home = fetcher.get(url)
    result = {"company_name": "", "emails": [], "pages": 0}
    if home is None:
        return result
    result["company_name"] = company_name_from(home, url)

    emails = set(extract_emails(home))
    queue = find_contact_links(home, url)
    for path in COMMON_PATHS:
        cand = url + path
        if cand not in queue:
            queue.append(cand)

    visited = {url}
    pages = 1
    for link in queue:
        if pages >= MAX_PAGES_PER_SITE:
            break
        if link in visited:
            continue
        visited.add(link)
        page = fetcher.get(link)
        if page is None:
            continue
        pages += 1
        emails |= extract_emails(page)
        if emails and pages >= 3 and any(e.endswith("@" + site) for e in emails):
            break  # already found an on-domain address on a contact-type page

    result["pages"] = pages
    result["emails"] = sorted((e for e in emails if is_usable(e)), key=lambda e: rank(e, site))
    return result


# ---------- input helpers ----------

def read_input_file(path: str) -> list:
    """Return [(company_name, website)] from a text file (URL per line) or CSV with a 'website' column."""
    p = Path(path)
    text = p.read_text(encoding="utf-8-sig")
    if p.suffix.lower() == ".csv":
        return [((r.get("company_name") or "").strip(), (r.get("website") or "").strip())
                for r in csv.DictReader(text.splitlines()) if (r.get("website") or "").strip()]
    return [("", line.strip()) for line in text.splitlines() if line.strip() and not line.startswith("#")]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("websites", nargs="*", help="company website URLs")
    ap.add_argument("--input", "-i", help="text file (URL per line) or CSV with a 'website' column")
    ap.add_argument("--tag", help='label stored in notes for new leads, e.g. "roblox-studio", "game-studio", "gaming-brand", "tech-brand"')
    ap.add_argument("--delay", type=float, default=1.5, help="seconds between requests (default 1.5)")
    ap.add_argument("--dry-run", action="store_true", help="print findings without writing leads.csv")
    args = ap.parse_args()

    targets = [("", w) for w in args.websites]
    if args.input:
        targets += read_input_file(args.input)

    leads = read_leads()
    if not targets:  # default: fill in rows that have a website but no email
        targets = [(r["company_name"], r["website"]) for r in leads if r["website"] and not r["email"]]
        if not targets:
            print("Nothing to do: give website URLs, --input FILE, or add rows with a website and empty email.")
            return 0

    fetcher = Fetcher(args.delay)
    by_domain = {domain_of(normalize_url(r["website"])): r for r in leads if r["website"]}
    known_emails = {r["email"].lower() for r in leads if r["email"]}
    added = updated = missing = 0

    for name, raw in targets:
        url = normalize_url(raw)
        if not url:
            continue
        dom = domain_of(url)
        print(f"- {dom} ...", end=" ", flush=True)
        res = scrape_site(url, fetcher)
        if not res["emails"]:
            print("no public email found" if res["pages"] else "could not fetch (or blocked by robots.txt)")
            missing += 1
            continue
        best, others = res["emails"][0], res["emails"][1:]
        print(f"{best}" + (f"  (+{len(others)} more)" if others else ""))
        if args.dry_run:
            continue
        if best.lower() in known_emails:
            continue
        parts = ([f"[{args.tag}]"] if args.tag else []) + (["Other emails: " + ", ".join(others[:5])] if others else [])
        note = " ".join(parts)
        row = by_domain.get(dom)
        if row is not None:
            if not row["email"]:
                row["email"] = best
                if note:
                    row["notes"] = f'{row["notes"]} | {note}' if row["notes"] else note
                updated += 1
                known_emails.add(best.lower())
        else:
            row = {"company_name": name or res["company_name"], "website": url, "email": best,
                   "status": "pending", "last_contacted": "", "notes": note}
            leads.append(row)
            by_domain[dom] = row
            known_emails.add(best.lower())
            added += 1

    if not args.dry_run:
        write_leads(leads)
        print(f"\nDone: {added} added, {updated} updated, {missing} with no email. Saved to {LEADS_FILE.name}.")
        print("Review leads.csv (remove anyone you shouldn't contact) before running send_outreach.py.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
