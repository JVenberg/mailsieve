"""Gmail client and message helpers."""

import base64
import email.utils
import html
import json
import os
import random
import re
import time
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]
SECRETS = Path(__file__).parent.parent / ".secrets"
LOCAL_TOKEN = SECRETS / "token.json"


def login() -> None:
    """Browser OAuth flow with the client in .secrets/credentials.json; writes .secrets/token.json."""
    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_secrets_file(str(SECRETS / "credentials.json"), SCOPES)
    creds = flow.run_local_server(port=0, prompt="consent", access_type="offline")
    LOCAL_TOKEN.write_text(creds.to_json())
    LOCAL_TOKEN.chmod(0o600)


def service():
    """GMAIL_TOKEN (authorized-user JSON, from Secret Manager) in Cloud Run; .secrets/token.json locally."""
    info = json.loads(os.environ["GMAIL_TOKEN"]) if "GMAIL_TOKEN" in os.environ else json.loads(LOCAL_TOKEN.read_text())
    creds = Credentials.from_authorized_user_info(info)
    creds.refresh(Request())
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def _retryable(e: HttpError) -> bool:
    return e.resp.status in (429, 500, 503) or (e.resp.status == 403 and b"ateLimitExceeded" in e.content)


def execute(request):
    for attempt in range(12):
        try:
            return request.execute()
        except HttpError as e:
            if not _retryable(e) or attempt == 11:
                raise
            time.sleep(min(2**attempt, 30) * random.uniform(0.5, 1))


def search(svc, query: str, limit: int | None = None) -> list[str]:
    ids, token = [], None
    while limit is None or len(ids) < limit:
        resp = execute(svc.users().messages().list(userId="me", q=query, maxResults=500, pageToken=token))
        ids += [m["id"] for m in resp.get("messages", [])]
        token = resp.get("nextPageToken")
        if not token:
            break
    return ids[:limit]


def label_ids(svc, names: list[str], hidden: tuple[str, ...] = ()) -> dict[str, str]:
    """Label name -> id, creating missing labels; `hidden` ones stay out of the sidebar and message list."""
    existing = {lb["name"]: lb["id"] for lb in execute(svc.users().labels().list(userId="me"))["labels"]}
    for name in names:
        if name not in existing:
            shown = ("labelHide", "hide") if name in hidden else ("labelShow", "show")
            body = {"name": name, "labelListVisibility": shown[0], "messageListVisibility": shown[1]}
            existing[name] = execute(svc.users().labels().create(userId="me", body=body))["id"]
    return {n: existing[n] for n in names}


def modify(svc, ids: list[str], add: list[str] = (), remove: list[str] = ()) -> None:
    messages = svc.users().messages()
    if len(ids) == 1:  # a tenth of batchModify's quota cost
        body = {"addLabelIds": list(add), "removeLabelIds": list(remove)}
        execute(messages.modify(userId="me", id=ids[0], body=body))
        return
    for i in range(0, len(ids), 1000):
        body = {"ids": ids[i : i + 1000], "addLabelIds": list(add), "removeLabelIds": list(remove)}
        execute(messages.batchModify(userId="me", body=body))


def _decode(data: str) -> str:
    return base64.urlsafe_b64decode(data + "===").decode("utf-8", "replace")


def _parts(payload: dict):
    yield payload
    for p in payload.get("parts", []):
        yield from _parts(p)


STATE_VERSION = 5
UNSUB_LINK = re.compile(
    r"href=[\"'][^\"']*(unsubscribe|opt-?out|email-?preferences|manage-?preferences)"
    r"|>\s*(unsubscribe|opt[ -]?out|manage (your )?(email )?preferences)\b",
    re.IGNORECASE,
)
UNSUB_MAILTO = re.compile(r"mailto:[^\s\"'>]*\?subject=[^\"'>]*unsubscribe", re.IGNORECASE)
JUNK_PLAIN = re.compile(
    r"bodyplain|@import|<!doctype|<html|<table|<div|html (e-?mail )?reader|^[^{}]{0,200}\{[^}]*:[^}]*\}", re.IGNORECASE
)
FILLER = re.compile("[\u00ad\u034f\u200b-\u200f\u2060\ufeff]")
URL = re.compile(r"https?://([^/\s?#)\]>\"']+)[^\s)\]>\"']*", re.IGNORECASE)
CSS = re.compile(
    r"@import\s+url\([^)]*\)[^;]{0,40};?|@media[^{}]{0,200}\{|[.#]?[\w-]+(?:[.#:>*,][\w-]*)*\s*\{\s*[a-z-]+\s*:[^{}]*\}",
    re.IGNORECASE,
)
TAGS = re.compile(r"<!--.*?-->|<(head|style|script)\b.*?</\1>|<!?/?[a-z][^>]*>", re.DOTALL | re.IGNORECASE)
FOOTER = re.compile(
    r"unsubscribe|opt[ -]?out|(manage|update|email) (your )?(email )?preferences"
    r"|(receiv\w+|sent) (you )?this (e-?mail|message|because)",
    re.IGNORECASE,
)
CATEGORIES = {"CATEGORY_PERSONAL", "CATEGORY_SOCIAL", "CATEGORY_PROMOTIONS", "CATEGORY_UPDATES", "CATEGORY_FORUMS"}


def _bodies(msg: dict) -> tuple[str, str]:
    """First text/plain and text/html parts."""
    plain = html_ = ""
    for p in _parts(msg["payload"]):
        data = p.get("body", {}).get("data")
        if data and p.get("mimeType") == "text/plain" and not plain:
            plain = _decode(data)
        elif data and p.get("mimeType") == "text/html" and not html_:
            html_ = _decode(data)
    return plain, html_


def _html_text(html_: str) -> str:
    return html.unescape(TAGS.sub(" ", html_))


def _tidy(text: str) -> str:
    return re.sub(r"\s+", " ", FILLER.sub("", CSS.sub(" ", html.unescape(text)))).strip()


def _shrink_urls(text: str) -> str:
    """Each link becomes its host, shown once per email."""
    seen = set()

    def host(m: re.Match) -> str:
        name = m[1].lower()
        if name in seen:
            return ""
        seen.add(name)
        return f"[{m[1]}]"

    return re.sub(r"\s+", " ", re.sub(r"<\s*>|\(\s*\)|\[\s*\]", "", URL.sub(host, text))).strip()


def body_text(msg: dict) -> str:
    """Plain text body, taken from the HTML when the text/plain part is missing or junk. URLs shrink to their host."""
    plain, html_ = _bodies(msg)
    raw = re.sub(r"\s+", " ", FILLER.sub("", plain)).strip()
    if len(raw) < 30 or JUNK_PLAIN.search(raw[:300]):
        plain = _html_text(html_ or plain)
    return _shrink_urls(_tidy(plain))


def footer_text(text: str, body_chars: int) -> str:
    """The unsubscribe or why-you-got-this wording that falls after the body cut."""
    m = FOOTER.search(text, body_chars)
    return text[max(body_chars, m.start() - 150) : m.end() + 150] if m else ""


def unsubscribe_via(msg: dict) -> str:
    """gmail: one-click List-Unsubscribe (Gmail's button, instant); email: a mailto address to write to;
    link: a web page to visit; none."""
    headers = {h["name"].lower(): h["value"] for h in msg["payload"].get("headers", [])}
    header = headers.get("list-unsubscribe", "")
    if "list-unsubscribe-post" in headers and "<http" in header:
        return "gmail"
    if "<mailto:" in header:
        return "email"
    if "<http" in header:
        return "link"
    plain, html_ = _bodies(msg)
    if UNSUB_MAILTO.search(html_ + plain):
        return "email"
    if UNSUB_LINK.search(html_) or "unsubscribe" in plain.lower():
        return "link"
    return "none"


def sender(msg: dict) -> str:
    headers = {h["name"].lower(): h["value"] for h in msg["payload"].get("headers", [])}
    return email.utils.parseaddr(headers.get("from", ""))[1].lower()


def facts(msg: dict) -> dict:
    """Things code can tell for certain, used by rule conditions but never asked of Jev."""
    return {"unsubscribe": unsubscribe_via(msg)}


def summarize(msg: dict, body_chars: int) -> dict:
    """The small state Jev sees: envelope hints plus the start of the body as plain text.

    Bump STATE_VERSION when this changes so cached answers about the old state are re-asked.
    """
    headers = {h["name"].lower(): h["value"] for h in msg["payload"].get("headers", [])}
    attachments = [p["filename"] for p in _parts(msg["payload"]) if p.get("filename")]
    body = body_text(msg)
    category = next((c for c in msg.get("labelIds", []) if c in CATEGORIES), "")
    return {
        "from": headers.get("from", ""),
        "to": headers.get("to", ""),
        "subject": headers.get("subject", ""),
        "gmail_category": category.removeprefix("CATEGORY_").lower(),
        "bulk_mail": bool(headers.get("list-unsubscribe") or headers.get("list-id")),
        "mailing_list": headers.get("list-id", ""),
        "attachments": attachments,
        "body": body[:body_chars],
        "footer": footer_text(body, body_chars),
    }
