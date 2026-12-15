#!/usr/bin/env python3
"""Check your Gmail inbox for replies from leads, update leads.csv and prepare follow-ups.

    python check_replies.py --dry-run      # show what it finds; change nothing
    python check_replies.py                # update leads.csv + save follow-up DRAFTS in Gmail
    python check_replies.py --auto-reply   # send follow-ups automatically (or set AUTO_REPLY=true in .env)
    python check_replies.py --since 2026-12-01

What it does for each new message in your INBOX that matches a lead
(by reply headers to emails we sent, or by the sender's address):
  * ignores auto-responders (out of office, no-reply, vacation replies)
  * bounces            -> status "bounced"
  * "unsubscribe" etc. -> status "unsubscribed"  (never emailed again, no follow-up)
  * "not interested"   -> status "declined"      (no follow-up)
  * anything else      -> status "replied", short summary saved in notes, follow-up
                          drafted from followup_template.txt (draft in Gmail, or sent if auto-reply is on)
Your inbox is opened read-only: messages are never marked as read, moved or deleted.
"""
import argparse
import imaplib
import json
import os
import re
import sys
from datetime import date, datetime, timedelta
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid, parseaddr
from pathlib import Path

from dotenv import load_dotenv

import send_outreach as so
from leads_io import read_leads, write_leads

HERE = Path(__file__).parent
REPLIES_LOG = HERE / "replies_log.json"
FOLLOWUP_TEMPLATE = HERE / "followup_template.txt"
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
HEADER_FIELDS = ("FROM REPLY-TO SUBJECT IN-REPLY-TO REFERENCES MESSAGE-ID AUTO-SUBMITTED PRECEDENCE "
                 "X-AUTOREPLY X-AUTORESPOND X-AUTORESPONDER X-AUTO-RESPONSE-SUPPRESS CONTENT-TYPE")

AUTO_FROM = re.compile(r"^(no[-_.]?reply|do[-_.]?not[-_.]?reply|donotreply|mailer-daemon|postmaster|bounce[sd]?|auto[-_.]?reply|notifications?)\b", re.I)
BOUNCE_FROM = re.compile(r"^(mailer-daemon|postmaster)\b", re.I)
AUTO_SUBJECT = re.compile(
    r"(out of (the )?office|automatic reply|auto[- ]?reply|autoreply|auto[- ]?response|away from (my )?(desk|office)|"
    r"on vacation|vacation (reply|response)|i am currently (away|out)|מחוץ למשרד|תשובה אוטומטית|הודעה אוטומטית)", re.I)
BOUNCE_SUBJECT = re.compile(r"(delivery status notification|undeliver|mail delivery (failed|subsystem)|returned mail|delivery failure|failure notice)", re.I)
UNSUB_RE = re.compile(r"\b(unsubscribe|remove me|take me off|stop (emailing|contacting|sending|messaging)|opt[- ]?out|do not (contact|email)|don'?t (contact|email))\b", re.I)
DECLINE_RE = re.compile(r"\b(not interested|no,? thanks?|no thank you|not a (good )?fit|we('| a)re all set|pass on this|not looking)\b", re.I)
QUOTE_CUT = re.compile(r"\n\s*(On .{0,250}?wrote:|בתאריך .{0,250}?כתב.*|-{2,}\s*Original Message\s*-{2,}|From:\s.+\nSent:|_{5,}|Sent from my )", re.S)


# ---------- helpers ----------

def imap_date(d: date) -> str:
    return f"{d.day:02d}-{MONTHS[d.month - 1]}-{d.year}"


def load_replies_log() -> dict:
    if REPLIES_LOG.exists():
        try:
            data = json.loads(REPLIES_LOG.read_text(encoding="utf-8"))
            data.setdefault("processed", {})
            data.setdefault("followed_up", [])
            return data
        except json.JSONDecodeError:
            sys.exit("replies_log.json is corrupted. Fix or delete it (deleting makes old replies be re-processed).")
    return {"processed": {}, "followed_up": []}


def save_replies_log(data: dict) -> None:
    tmp = REPLIES_LOG.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    tmp.replace(REPLIES_LOG)


def ids_in(value) -> list:
    return re.findall(r"<[^>]+>", str(value or ""))


def auto_kind(hdr, from_addr: str) -> str:
    """Return 'bounce', 'auto' or '' (genuine) judging by headers only."""
    local = from_addr.split("@")[0]
    subject = str(hdr.get("Subject", ""))
    ctype = str(hdr.get("Content-Type", "")).lower()
    if BOUNCE_FROM.match(local) or "multipart/report" in ctype or BOUNCE_SUBJECT.search(subject):
        return "bounce"
    auto_sub = str(hdr.get("Auto-Submitted", "no")).strip().lower()
    if auto_sub not in ("", "no"):
        return "auto"
    if str(hdr.get("Precedence", "")).strip().lower() in ("bulk", "junk", "auto_reply", "list"):
        return "auto"
    if any(hdr.get(h) for h in ("X-Autoreply", "X-Autorespond", "X-Autoresponder", "X-Auto-Response-Suppress")):
        return "auto"
    if AUTO_FROM.match(local) or AUTO_SUBJECT.search(subject):
        return "auto"
    return ""


def body_text(msg) -> str:
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    try:
        text = part.get_content()
    except (LookupError, UnicodeDecodeError):
        text = part.get_payload(decode=True).decode("utf-8", errors="replace")
    if part.get_content_type() == "text/html":
        from bs4 import BeautifulSoup
        text = BeautifulSoup(text, "lxml").get_text("\n")
    return text


def clean_reply(text: str) -> str:
    """Only what the person wrote: drop quoted lines and the quoted original."""
    text = "\n" + text.replace("\r\n", "\n")
    text = QUOTE_CUT.split(text)[0]
    lines = [l for l in text.split("\n") if not l.lstrip().startswith(">")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def summarize(text: str, limit: int = 300) -> str:
    flat = re.sub(r"\s+", " ", text).strip()
    return flat if len(flat) <= limit else flat[:limit].rsplit(" ", 1)[0] + "..."


def intent(text: str) -> str:
    head = text[:500]
    if UNSUB_RE.search(head):
        return "unsubscribed"
    if DECLINE_RE.search(head):
        return "declined"
    return "replied"


def first_name(display: str, addr: str) -> str:
    name = re.sub(r"[\"'<>()]", "", display or "").strip().split(" ")[0] if display else ""
    if name and name.isalpha() and name.lower() not in ("info", "hello", "contact", "team", "support", "sales", "admin", "marketing"):
        return name.capitalize() if name.islower() else name
    return "there"


# ---------- IMAP ----------

def connect(cfg: dict):
    imap = imaplib.IMAP4_SSL(os.getenv("IMAP_HOST", "imap.gmail.com"))
    try:
        imap.login(cfg["address"], cfg["password"])
    except imaplib.IMAP4.error:
        sys.exit("Gmail rejected the login. Check GMAIL_ADDRESS / GMAIL_APP_PASSWORD, and that IMAP is enabled in Gmail settings.")
    return imap


def find_drafts_folder(imap) -> str:
    typ, data = imap.list()
    for raw in data or []:
        line = raw.decode(errors="replace") if isinstance(raw, bytes) else str(raw)
        if "\\Drafts" in line:
            m = re.search(r'"([^"]+)"\s*$', line) or re.search(r"\s(\S+)\s*$", line)
            if m:
                return m.group(1)
    return "[Gmail]/Drafts"


def fetch_headers(imap, uids: list) -> dict:
    out = {}
    for i in range(0, len(uids), 100):
        chunk = ",".join(uids[i:i + 100])
        typ, data = imap.uid("FETCH", chunk, f"(UID BODY.PEEK[HEADER.FIELDS ({HEADER_FIELDS})])")
        if typ != "OK":
            continue
        for item in data:
            if isinstance(item, tuple):
                m = re.search(rb"UID (\d+)", item[0])
                if m:
                    out[m.group(1).decode()] = message_from_bytes(item[1], policy=policy.default)
    return out


def fetch_full(imap, uid: str):
    typ, data = imap.uid("FETCH", uid, "(BODY.PEEK[])")
    for item in data or []:
        if isinstance(item, tuple):
            return message_from_bytes(item[1], policy=policy.default)
    return None


# ---------- follow-up ----------

def load_followup_template() -> tuple:
    text = FOLLOWUP_TEMPLATE.read_text(encoding="utf-8")
    m = re.match(r"\s*Subject:[ \t]*(.+?)\r?\n[ \t]*\r?\n(.*)", text, re.S)
    if not m:
        sys.exit("followup_template.txt must start with 'Subject: ...', a blank line, then the body.")
    return m.group(1).strip(), m.group(2).strip()


def build_followup(cfg: dict, lead: dict, reply_hdr, to_addr: str, display: str) -> EmailMessage:
    orig_subject = re.sub(r"^(re|fwd?):\s*", "", str(reply_hdr.get("Subject", "")), flags=re.I).strip() or "our conversation"
    values = {"first_name": first_name(display, to_addr), "company_name": lead["company_name"] or "your team",
              "sender_name": cfg["sender_name"], "original_subject": orig_subject}
    subj_t, body_t = load_followup_template()
    msg = EmailMessage()
    msg["From"] = formataddr((cfg["sender_name"], cfg["address"]))
    msg["To"] = to_addr
    msg["Subject"] = so.fill(subj_t, values)
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=cfg["address"].split("@")[-1])
    mid = str(reply_hdr.get("Message-ID", "")).strip()
    if mid:
        msg["In-Reply-To"] = mid
        msg["References"] = (str(reply_hdr.get("References", "")).strip() + " " + mid).strip()
    footer = "\n\n--\n" + "\n".join(x for x in (cfg["address_footer"], cfg["unsub_text"]) if x)
    msg.set_content(so.fill(body_t, values) + footer)
    return msg


def save_draft(imap, folder: str, msg: EmailMessage) -> bool:
    typ, _ = imap.append(f'"{folder}"', "\\Draft", imaplib.Time2Internaldate(datetime.now().astimezone()), msg.as_bytes())
    return typ == "OK"


# ---------- main ----------

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="report only; change nothing, save no drafts, send nothing")
    ap.add_argument("--auto-reply", action="store_true", help="send follow-ups automatically instead of saving drafts")
    ap.add_argument("--since", help="only look at mail from this date (YYYY-MM-DD); default: first email we sent")
    args = ap.parse_args()

    load_dotenv(HERE / ".env")
    cfg = so.load_config(need_credentials=True)
    auto = args.auto_reply or os.getenv("AUTO_REPLY", "false").strip().lower() in ("1", "true", "yes", "on")

    leads = read_leads()
    contacted = [r for r in leads if r["status"].strip().lower() in ("sent", "replied") and r["email"].strip()]
    if not contacted:
        print("No leads with status 'sent' yet, nothing to check.")
        return 0
    by_email = {r["email"].strip().lower(): r for r in contacted}
    sent_ids = {e["message_id"].strip(): e["email"].lower() for e in so.load_log() if e.get("message_id")}

    if args.since:
        since = date.fromisoformat(args.since)
    else:
        dates = [r["last_contacted"] for r in contacted if re.match(r"\d{4}-\d{2}-\d{2}$", r["last_contacted"])]
        since = date.fromisoformat(min(dates)) if dates else date.today() - timedelta(days=30)
    since -= timedelta(days=1)

    log = load_replies_log()
    imap = connect(cfg)
    results = []   # (lead_email, status, summary, reply_hdr, from_addr, display)
    try:
        imap.select("INBOX", readonly=True)
        typ, data = imap.uid("SEARCH", None, "SINCE", imap_date(since))
        uids = data[0].decode().split() if typ == "OK" and data and data[0] else []
        print(f"Inbox messages since {since}: {len(uids)}  | tracking {len(by_email)} leads | mode: {'AUTO-SEND' if auto else 'drafts'}"
              f"{' | DRY RUN' if args.dry_run else ''}")
        headers = fetch_headers(imap, uids)

        candidates = []
        for uid, hdr in headers.items():
            key = str(hdr.get("Message-ID", "")).strip() or f"uid:{uid}"
            if key in log["processed"]:
                continue
            display, from_addr = parseaddr(str(hdr.get("From", "")))
            from_addr = from_addr.lower()
            if from_addr == cfg["address"].lower():
                continue
            kind = auto_kind(hdr, from_addr)
            refs = ids_in(hdr.get("In-Reply-To")) + ids_in(hdr.get("References"))
            matched = next((sent_ids[r] for r in refs if r in sent_ids), None) or (from_addr if from_addr in by_email else None)
            if kind == "bounce":
                candidates.append((uid, key, "bounce", None, from_addr, display))
            elif matched and matched in by_email:
                if kind == "auto":
                    print(f"  ignored auto-responder from {from_addr}")
                    log["processed"][key] = "auto"
                else:
                    candidates.append((uid, key, "reply", matched, from_addr, display))

        imap_drafts = None
        for uid, key, kind, matched, from_addr, display in candidates:
            msg = fetch_full(imap, uid)
            if msg is None:
                continue
            if kind == "bounce":
                text = body_text(msg)
                hit = next((e for e in by_email if e in text.lower()), None) or \
                      next((sent_ids[i] for i in ids_in(text) if i in sent_ids), None)
                if hit:
                    print(f"  BOUNCE for {hit}")
                    results.append((hit, "bounced", "Email bounced (address not deliverable)", msg, from_addr, display))
                log["processed"][key] = "bounce"
                continue
            text = clean_reply(body_text(msg))
            if AUTO_SUBJECT.search(text[:200]):   # auto-responder that hid its headers
                print(f"  ignored auto-responder from {from_addr}")
                log["processed"][key] = "auto"
                continue
            status = intent(text)
            summary = summarize(text) or "(empty reply)"
            print(f"  {status.upper():12} {matched}: {summary[:100]}")
            results.append((matched, status, summary, msg, from_addr, display))
            log["processed"][key] = status

        if args.dry_run:
            print(f"\nDry run: {len(results)} lead update(s) found; nothing changed.")
            return 0

        # --- apply updates to leads.csv (re-read in case it was edited) ---
        leads = read_leads()
        rows = {r["email"].strip().lower(): r for r in leads}
        today = date.today().isoformat()
        followups = []
        for email, status, summary, msg, from_addr, display in results:
            row = rows.get(email)
            if not row:
                continue
            if row["status"].strip().lower() != "unsubscribed":   # opt-outs are final
                row["status"] = status
            tag = {"replied": "Reply", "declined": "Declined", "unsubscribed": "UNSUBSCRIBE", "bounced": "Bounce"}[status]
            row["notes"] = (row["notes"] + " | " if row["notes"] else "") + f"[{today}] {tag}: {summary}"
            if status == "replied" and email not in log["followed_up"]:
                followups.append((row, msg, from_addr, display))
        write_leads(leads)

        # --- follow-ups: draft or auto-send (one per lead) ---
        if followups:
            remaining = cfg["daily_limit"] - so.sent_today(so.load_log())
            for row, msg, from_addr, display in followups:
                email = row["email"].strip().lower()
                reply_to = parseaddr(str(msg.get("Reply-To", "")))[1] or from_addr
                fu = build_followup(cfg, row, msg, reply_to, display)
                if auto:
                    if remaining <= 0:
                        print(f"  daily limit reached; follow-up to {reply_to} NOT sent (re-run tomorrow)")
                        continue
                    so.send_message(cfg, fu)
                    so.append_log({"date": today, "time": datetime.now().isoformat(timespec="seconds"), "email": reply_to,
                                   "message_id": fu["Message-ID"], "subject": fu["Subject"], "type": "followup"})
                    remaining -= 1
                    outcome = "follow-up SENT"
                else:
                    if imap_drafts is None:
                        imap_drafts = find_drafts_folder(imap)
                    if not save_draft(imap, imap_drafts, fu):
                        print(f"  could not save draft for {reply_to}; will retry next run")
                        continue
                    outcome = "follow-up draft saved in Gmail Drafts"
                log["followed_up"].append(email)
                row["notes"] += f" | {outcome} {today}"
                print(f"  {reply_to}: {outcome}")
            write_leads(leads)
    finally:
        if not args.dry_run:   # a dry run must leave no trace
            save_replies_log(log)
        try:
            imap.logout()
        except Exception:
            pass
    print(f"\nDone. {len(results)} update(s) applied to leads.csv.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
