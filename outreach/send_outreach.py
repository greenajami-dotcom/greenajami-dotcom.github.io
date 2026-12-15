#!/usr/bin/env python3
"""Send the initial outreach email to every lead whose status is "pending".

    python send_outreach.py --dry-run          # preview what would be sent, send nothing
    python send_outreach.py --test-to me@x.com # send ONE rendered email to yourself to check formatting
    python send_outreach.py                    # real run (respects daily limit + random delays)
    python send_outreach.py --limit 5          # send at most 5 this run

    python send_outreach.py --template email_template_sponsor.txt   # use a different template

Edit the message in email_template.txt (default; offers a sample short for THEIR page). Placeholders: {company_name} {sender_name} {website} {email}.
Safe to stop (Ctrl+C) and re-run at any time: progress is saved after every email.
"""
import argparse
import json
import os
import random
import re
import smtplib
import ssl
import sys
import time
from datetime import date, datetime
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from pathlib import Path

from dotenv import load_dotenv

from leads_io import read_leads, write_leads

HERE = Path(__file__).parent
DEFAULT_TEMPLATE = HERE / "email_template.txt"
TEMPLATE_FILE = DEFAULT_TEMPLATE
SENT_LOG = HERE / "sent_log.json"
EMAIL_OK = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")
RESERVED_DOMAINS = ("example.com", "example.org", "example.net", "localhost", "invalid", "test")


# ---------- config ----------

def load_config(need_credentials: bool) -> dict:
    load_dotenv(HERE / ".env")
    cfg = {
        "address": os.getenv("GMAIL_ADDRESS", "").strip(),
        "password": os.getenv("GMAIL_APP_PASSWORD", "").replace(" ", ""),
        "sender_name": os.getenv("SENDER_NAME", "").strip(),
        "host": os.getenv("SMTP_HOST", "smtp.gmail.com"),
        "port": int(os.getenv("SMTP_PORT", "587")),
        "daily_limit": int(os.getenv("DAILY_LIMIT", "40")),
        "min_delay": float(os.getenv("MIN_DELAY_MINUTES", "2")),
        "max_delay": float(os.getenv("MAX_DELAY_MINUTES", "5")),
        "address_footer": os.getenv("PHYSICAL_ADDRESS", "").strip(),
        "unsub_text": os.getenv("UNSUBSCRIBE_TEXT", "").strip(),
    }
    if cfg["min_delay"] > cfg["max_delay"]:
        cfg["min_delay"], cfg["max_delay"] = cfg["max_delay"], cfg["min_delay"]
    problems = []
    if need_credentials:
        if not cfg["address"] or "you@gmail.com" in cfg["address"]:
            problems.append("GMAIL_ADDRESS")
        if not cfg["password"] or cfg["password"].startswith("xxxx"):
            problems.append("GMAIL_APP_PASSWORD")
        if not cfg["sender_name"] or cfg["sender_name"] == "Your Name":
            problems.append("SENDER_NAME")
        if not cfg["address_footer"] or cfg["address_footer"].startswith("Your Company"):
            problems.append("PHYSICAL_ADDRESS (required in the email footer for CAN-SPAM)")
    if problems:
        sys.exit("Missing/unchanged values in .env: " + ", ".join(problems) + "\n(copy .env.example to .env and fill it in)")
    return cfg


# ---------- template ----------

def load_template() -> tuple:
    text = TEMPLATE_FILE.read_text(encoding="utf-8")
    m = re.match(r"\s*Subject:[ \t]*(.+?)\r?\n[ \t]*\r?\n(.*)", text, re.S)
    if not m:
        sys.exit("email_template.txt must start with a 'Subject: ...' line, then a blank line, then the body.")
    return m.group(1).strip(), m.group(2).strip()


def fill(text: str, values: dict) -> str:
    def repl(m):
        key = m.group(1)
        if key not in values:
            sys.exit(f"Unknown placeholder {{{key}}} in email_template.txt. Allowed: " + ", ".join("{%s}" % k for k in values))
        return values[key]
    return re.sub(r"\{(\w+)\}", repl, text)


def build_message(cfg: dict, lead: dict, to_addr: str = None) -> EmailMessage:
    subject_t, body_t = load_template()
    values = {
        "company_name": lead["company_name"].strip() or "there",
        "sender_name": cfg["sender_name"] or "Your Name",
        "website": lead["website"],
        "email": lead["email"],
    }
    body = fill(body_t, values)
    footer = "\n\n--\n" + "\n".join(x for x in (cfg["address_footer"], cfg["unsub_text"]) if x)
    msg = EmailMessage()
    msg["From"] = formataddr((cfg["sender_name"], cfg["address"])) if cfg["address"] else "you@example.com"
    msg["To"] = to_addr or lead["email"]
    msg["Subject"] = fill(subject_t, values)
    msg["Date"] = formatdate(localtime=True)
    domain = cfg["address"].split("@")[-1] if "@" in cfg["address"] else "localhost"
    msg["Message-ID"] = make_msgid(domain=domain)
    msg["Reply-To"] = cfg["address"] or "you@example.com"
    if cfg["address"]:
        msg["List-Unsubscribe"] = f"<mailto:{cfg['address']}?subject=unsubscribe>"
    msg.set_content(body + footer)
    return msg


# ---------- sending ----------

def send_message(cfg: dict, msg: EmailMessage) -> None:
    ctx = ssl.create_default_context()
    if cfg["port"] == 465:
        server = smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=60, context=ctx)
    else:
        server = smtplib.SMTP(cfg["host"], cfg["port"], timeout=60)
    with server as s:
        if cfg["port"] != 465:
            s.starttls(context=ctx)
        s.login(cfg["address"], cfg["password"])
        s.send_message(msg)


# ---------- daily-limit log ----------

def load_log() -> list:
    if SENT_LOG.exists():
        try:
            return json.loads(SENT_LOG.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            sys.exit("sent_log.json is corrupted. Fix or delete it (deleting resets today's counter, so be careful).")
    return []


def sent_today(log: list) -> int:
    today = date.today().isoformat()
    return sum(1 for e in log if e.get("date") == today)


def append_log(entry: dict) -> None:
    log = load_log()
    log.append(entry)
    tmp = SENT_LOG.with_suffix(".tmp")
    tmp.write_text(json.dumps(log, indent=1), encoding="utf-8")
    tmp.replace(SENT_LOG)


# ---------- leads ----------

def eligible_leads(leads: list, logged: set = frozenset()) -> tuple:
    """Return (to_send, skipped_reasons). `logged` = emails already in sent_log.json (safety net)."""
    contacted = {r["email"].strip().lower() for r in leads if r["status"].strip().lower() not in ("", "pending")} | set(logged)
    seen, out, skipped = set(), [], []
    for r in leads:
        if r["status"].strip().lower() != "pending":
            continue
        email = r["email"].strip()
        low = email.lower()
        if not email:
            skipped.append((r["company_name"], "no email"))
        elif not EMAIL_OK.match(email):
            skipped.append((email, "invalid email"))
        elif low.split("@")[1] in RESERVED_DOMAINS or low.split("@")[1].split(".")[-1] in ("test", "invalid", "localhost"):
            skipped.append((email, "placeholder domain"))
        elif low in contacted or low in seen:
            skipped.append((email, "already contacted / duplicate"))
        else:
            seen.add(low)
            out.append(r)
    return out, skipped


def update_lead(email: str, **fields) -> bool:
    """Re-read the CSV (you may have edited it meanwhile), update the pending row for this email, save."""
    leads = read_leads()
    for r in leads:
        if r["email"].strip().lower() == email.lower() and r["status"].strip().lower() == "pending":
            r.update(fields)
            write_leads(leads)
            return True
    return False


def still_pending(email: str) -> bool:
    return any(r["email"].strip().lower() == email.lower() and r["status"].strip().lower() == "pending"
               for r in read_leads())


def fmt_wait(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    return f"{m}m {s:02d}s"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="show what would be sent; send nothing")
    ap.add_argument("--test-to", metavar="ADDRESS", help="send one rendered email to this address; leads.csv untouched")
    ap.add_argument("--template", help="template file to use (default: email_template.txt)")
    ap.add_argument("--limit", type=int, help="max emails this run (the daily limit still applies)")
    args = ap.parse_args()

    global TEMPLATE_FILE
    if args.template:
        TEMPLATE_FILE = Path(args.template)
        if not TEMPLATE_FILE.exists():
            sys.exit(f"Template not found: {args.template}")
    cfg = load_config(need_credentials=not args.dry_run)
    leads = read_leads()
    log = load_log()
    to_send, skipped = eligible_leads(leads, {e["email"].lower() for e in log})

    if args.test_to:
        if not EMAIL_OK.match(args.test_to):
            sys.exit("--test-to needs a valid email address")
        sample = to_send[0] if to_send else {"company_name": "Sample Studio", "website": "https://example.com", "email": args.test_to}
        msg = build_message(cfg, sample, to_addr=args.test_to)
        send_message(cfg, msg)
        print(f"Test email (rendered for '{sample['company_name']}') sent to {args.test_to}. leads.csv not changed.")
        return 0

    remaining = max(0, cfg["daily_limit"] - sent_today(log))
    n = min(remaining, len(to_send), args.limit if args.limit is not None else len(to_send))

    print(f"Pending & eligible: {len(to_send)} | sent today: {sent_today(log)}/{cfg['daily_limit']} | this run: {n}")
    for who, why in skipped:
        print(f"  skipped {who}: {why}")
    if n == 0:
        print("Nothing to send." if to_send == [] else "Daily limit reached. Run again tomorrow.")
        return 0

    if args.dry_run:
        for i, lead in enumerate(to_send[:n]):
            msg = build_message(cfg, lead)
            if i < 2:
                print(f"\n=== To: {lead['email']} ===\nSubject: {msg['Subject']}\n\n{msg.get_content()}")
            else:
                print(f"would send to {lead['email']}  ({lead['company_name']})")
        print(f"\nDry run: nothing sent. A real run would take about {fmt_wait(n * (cfg['min_delay'] + cfg['max_delay']) / 2 * 60)} for {n} emails.")
        return 0

    sent = errors = 0
    try:
        for i, lead in enumerate(to_send[:n]):
            email = lead["email"].strip()
            if not still_pending(email):  # you edited the CSV while we were waiting
                print(f"[{i+1}/{n}] {email}: no longer pending, skipping")
                continue
            msg = build_message(cfg, lead)
            try:
                send_message(cfg, msg)
            except smtplib.SMTPAuthenticationError:
                print("Gmail rejected the login. Check GMAIL_ADDRESS / GMAIL_APP_PASSWORD (must be an App Password). Stopping.")
                return 1
            except smtplib.SMTPRecipientsRefused:
                print(f"[{i+1}/{n}] {email}: address refused -> marked failed")
                update_lead(email, status="failed", notes=(lead["notes"] + " | " if lead["notes"] else "") + "address refused by server")
                continue
            except (smtplib.SMTPException, OSError) as e:
                errors += 1
                print(f"[{i+1}/{n}] {email}: send error ({e}); leaving as pending")
                if errors >= 3:
                    print("3 errors in a row, stopping. Check your connection / Gmail limits and re-run later.")
                    return 1
                continue
            errors = 0
            today = date.today().isoformat()
            append_log({"date": today, "time": datetime.now().isoformat(timespec="seconds"),
                        "email": email, "message_id": msg["Message-ID"], "subject": msg["Subject"]})
            update_lead(email, status="sent", last_contacted=today)
            sent += 1
            print(f"[{i+1}/{n}] sent to {email}")
            if i < n - 1:
                wait = random.uniform(cfg["min_delay"], cfg["max_delay"]) * 60
                print(f"    waiting {fmt_wait(wait)} before the next one (Ctrl+C to stop; safe to re-run)")
                time.sleep(wait)
    except KeyboardInterrupt:
        print("\nStopped by user. Progress is saved.")
    print(f"Done. Sent {sent} this run; {sent_today(load_log())}/{cfg['daily_limit']} today.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
