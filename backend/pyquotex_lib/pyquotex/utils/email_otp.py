"""Read the Quotex login PIN automatically from an email inbox over IMAP.

When Quotex forces a fresh login it emails a numeric PIN and the client blocks
waiting for it. On an unattended server there is nobody to type it, so this
module logs into the mailbox that receives the PIN, waits for the message, and
returns the code — wired in as the client's ``on_otp_callback``.

Configuration (env vars take priority; fall back to the ``[otp_email]`` section
of ``settings/config.ini``):

    QX_OTP_ENABLED      "1"/"true" to enable auto-read        (default: off)
    QX_OTP_IMAP_HOST    IMAP server host    e.g. imap.gmail.com
    QX_OTP_IMAP_PORT    IMAP SSL port                         (default: 993)
    QX_OTP_EMAIL        mailbox username (the address the PIN is sent to)
    QX_OTP_PASSWORD     mailbox password / app password
    QX_OTP_FOLDER       mailbox folder to search              (default: INBOX)
    QX_OTP_SENDER       substring that the PIN sender contains (default: quotex)
    QX_OTP_TIMEOUT      seconds to wait for the PIN to arrive (default: 90)
    QX_OTP_POLL         seconds between inbox checks          (default: 5)

Security notes:
  * Do NOT put your real mailbox password in source or share it. Prefer env
    vars on the server, or a locked-down ``config.ini`` that is not committed.
  * For Gmail/Outlook with 2FA you must create an **app password** — normal
    account passwords are rejected for IMAP.
  * Point this at the mailbox that actually receives the Quotex PIN.
"""

from __future__ import annotations

import email
import imaplib
import logging
import os
import re
import time
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime
from datetime import datetime, timedelta, timezone
from typing import Any

from pyquotex.config import config, config_path

logger = logging.getLogger(__name__)

# A standalone run of 4-8 digits; Quotex currently sends a 6-digit PIN.
_CODE_RE = re.compile(r"\b(\d{4,8})\b")
# Words that typically sit next to the code, used to disambiguate when a
# message contains more than one number.
_CONTEXT_WORDS = ("pin", "code", "codigo", "código", "verification", "otp")


def _cfg(key: str, env: str, default: str | None = None) -> str | None:
    """Read a setting from the env first, then ``[otp_email]`` in config.ini."""
    val = os.environ.get(env)
    if val is not None and val.strip() != "":
        return val.strip()
    try:
        if config_path.exists():
            config.read(config_path, encoding="utf-8")
            if config.has_option("otp_email", key):
                raw = config.get("otp_email", key).strip()
                if raw:
                    return raw
    except Exception as exc:  # pragma: no cover - config is best-effort
        logger.debug("otp_email config read failed: %s", exc)
    return default


def is_enabled() -> bool:
    """True when email OTP auto-read is turned on and has credentials."""
    enabled = (_cfg("enabled", "QX_OTP_ENABLED", "0") or "0").lower()
    if enabled not in ("1", "true", "yes", "on"):
        return False
    return bool(
        _cfg("imap_host", "QX_OTP_IMAP_HOST")
        and _cfg("username", "QX_OTP_EMAIL")
        and _cfg("password", "QX_OTP_PASSWORD")
    )


def _decode(value: Any) -> str:
    """Decode a possibly RFC2047-encoded header into plain text."""
    if not value:
        return ""
    try:
        return str(make_header(decode_header(str(value))))
    except Exception:
        return str(value)


def _body_text(msg: email.message.Message) -> str:
    """Extract a text rendering of the message (plain preferred, else HTML)."""
    plain, html = "", ""
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            if part.get("Content-Disposition"):
                continue
            try:
                payload = part.get_payload(decode=True)
                if payload is None:
                    continue
                charset = part.get_content_charset() or "utf-8"
                text = payload.decode(charset, errors="replace")
            except Exception:
                continue
            if ctype == "text/plain":
                plain += text
            elif ctype == "text/html":
                html += text
    else:
        try:
            payload = msg.get_payload(decode=True)
            charset = msg.get_content_charset() or "utf-8"
            text = payload.decode(charset, errors="replace") if payload else ""
        except Exception:
            text = ""
        if msg.get_content_type() == "text/html":
            html = text
        else:
            plain = text
    if plain.strip():
        return plain
    # Strip tags from HTML as a fallback.
    return re.sub(r"<[^>]+>", " ", html)


def _context_distance(lowered: str, start: int, end: int) -> int | None:
    """Char distance from a number to the nearest context word, or None."""
    best: int | None = None
    for w in _CONTEXT_WORDS:
        idx = 0
        while True:
            pos = lowered.find(w, idx)
            if pos == -1:
                break
            # Gap between the word and the number (0 if they overlap/touch).
            if pos + len(w) <= start:
                dist = start - (pos + len(w))
            elif pos >= end:
                dist = pos - end
            else:
                dist = 0
            if best is None or dist < best:
                best = dist
            idx = pos + 1
    return best


def _extract_code(text: str) -> str | None:
    """Pull the most likely PIN out of a block of text.

    Scores each run of digits: a 6-digit value (Quotex's PIN length) and
    closeness to a word like "PIN"/"code"/"código" both raise the score, with
    nearer matches preferred. A number that is neither 6 digits nor within a
    short window of a context word is rejected, so stray numbers (order ids,
    years) are not mistaken for the code.
    """
    if not text:
        return None
    lowered = text.lower()
    candidates = list(_CODE_RE.finditer(text))
    if not candidates:
        return None
    best: tuple[float, str] | None = None  # (score, code)
    for m in candidates:
        code = m.group(1)
        score = 0.0
        if len(code) == 6:
            score += 2.0
        dist = _context_distance(lowered, m.start(), m.end())
        if dist is not None and dist <= 40:
            # 3 points for context, minus up to ~2 for distance (nearer wins).
            score += 3.0 - min(dist, 40) / 20.0
        if score <= 0.0:
            continue  # neither 6 digits nor near a PIN/code word — ignore
        if best is None or score > best[0]:
            best = (score, code)
    return best[1] if best else None


def _search_once(
        imap: imaplib.IMAP4_SSL,
        folder: str,
        sender: str,
        not_before: datetime,
) -> str | None:
    """One pass over recent unseen mail; returns a code or None."""
    imap.select(folder)
    since = (not_before - timedelta(days=1)).strftime("%d-%b-%Y")
    # Unseen messages since ~now; sender filter narrows it but we still verify
    # the timestamp so we never return a stale code from an earlier login.
    typ, data = imap.search(None, "UNSEEN", "SINCE", since)
    if typ != "OK" or not data or not data[0]:
        return None
    ids = data[0].split()
    for msg_id in reversed(ids):  # newest first
        typ, raw = imap.fetch(msg_id, "(RFC822)")
        if typ != "OK" or not raw or not raw[0]:
            continue
        msg = email.message_from_bytes(raw[0][1])
        frm = _decode(msg.get("From")).lower()
        subj = _decode(msg.get("Subject"))
        # Timestamp gate: ignore anything that predates this login request.
        try:
            sent = parsedate_to_datetime(msg.get("Date"))
            if sent is not None:
                if sent.tzinfo is None:
                    sent = sent.replace(tzinfo=timezone.utc)
                if sent < not_before - timedelta(minutes=2):
                    continue
        except Exception:
            pass
        if sender and sender.lower() not in frm:
            # Not from the expected sender; skip unless subject hints a code.
            if not any(w in subj.lower() for w in _CONTEXT_WORDS):
                continue
        code = _extract_code(subj) or _extract_code(_body_text(msg))
        if code:
            # Mark seen so a later login does not re-read the same message.
            try:
                imap.store(msg_id, "+FLAGS", "\\Seen")
            except Exception:
                pass
            logger.info("OTP read from email (sender=%s, subject=%r)", frm, subj)
            return code
    return None


def fetch_otp_from_email() -> str | None:
    """Poll the configured mailbox until the Quotex PIN arrives.

    Returns the code as a string, or None if disabled, misconfigured, or the
    PIN does not show up before the timeout. Callers should fall back to a
    manual prompt when this returns None. Blocking — run it in a thread.
    """
    if not is_enabled():
        return None

    host = _cfg("imap_host", "QX_OTP_IMAP_HOST")
    port = int(_cfg("imap_port", "QX_OTP_IMAP_PORT", "993") or "993")
    user = _cfg("username", "QX_OTP_EMAIL")
    password = _cfg("password", "QX_OTP_PASSWORD")
    folder = _cfg("folder", "QX_OTP_FOLDER", "INBOX") or "INBOX"
    sender = _cfg("sender", "QX_OTP_SENDER", "quotex") or "quotex"
    timeout = float(_cfg("timeout", "QX_OTP_TIMEOUT", "90") or "90")
    poll = float(_cfg("poll", "QX_OTP_POLL", "5") or "5")

    not_before = datetime.now(timezone.utc)
    deadline = time.monotonic() + timeout
    imap: imaplib.IMAP4_SSL | None = None
    try:
        imap = imaplib.IMAP4_SSL(host, port)
        imap.login(user, password)
        while time.monotonic() < deadline:
            try:
                code = _search_once(imap, folder, sender, not_before)
            except Exception as exc:
                logger.warning("OTP email search error: %s", exc)
                code = None
            if code:
                return code
            time.sleep(poll)
        logger.warning(
            "No Quotex PIN email found within %.0fs; falling back to manual.",
            timeout,
        )
        return None
    except imaplib.IMAP4.error as exc:
        logger.error("IMAP login/search failed: %s", exc)
        return None
    except Exception as exc:
        logger.error("Email OTP reader failed: %s", exc)
        return None
    finally:
        if imap is not None:
            try:
                imap.logout()
            except Exception:
                pass
