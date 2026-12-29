"""Read-only correlation of a dedicated IMAP folder to already-submitted entries.

Mail is untrusted evidence. Even a matching From domain does not authenticate a
sender. This module cannot follow a link, open an attachment, or change lifecycle.
"""
import email
import imaplib
import os
import re
import ssl
from email import policy
from email.utils import parseaddr


def correlate(store, raw, message_key):
    if len(raw) > 250_000:
        return {"matched": False, "reason": "Message exceeds review size limit"}
    message = email.message_from_bytes(raw, policy=policy.default)
    if len(message.get_all("From", [])) != 1:
        return {"matched": False, "reason": "Ambiguous sender"}
    sender = parseaddr(str(message.get("From", "")))[1].lower()
    if "@" not in sender:
        return {"matched": False, "reason": "No sender domain"}
    domain = sender.rsplit("@", 1)[1]
    subject = re.sub(r"[\x00-\x1f\x7f]", " ", str(message.get("Subject", "")))[:300]
    # Read text for matching only. Ignore all HTML, links and attachments.
    texts = []
    for part in message.walk():
        if part.get_content_type() == "text/plain" and part.get_content_disposition() != "attachment":
            try:
                texts.append(part.get_content()[:20_000])
            except (UnicodeError, LookupError):
                continue
    haystack = (subject + " " + " ".join(texts)).casefold()
    matching = []
    for record in store.submitted_mail_targets(domain):
        c = record["candidate"]
        if record["state"] not in {"submitted-unconfirmed", "confirmed", "won", "claim-pending", "expired"}:
            continue
        if not c["sponsor_verified"] or domain != c["sponsor_domain"].lower():
            continue
        title = c["title"].casefold().strip()
        draw = c.get("draw_id")
        if (len(title) >= 8 and title in haystack) or (draw and len(draw) >= 4 and draw.casefold() in haystack):
            # Expiry describes the opportunity, not proof of an entry. A durable
            # submitted timestamp is required even when the state is expired.
            if any(entry["submitted_at"] is not None for entry in store.submissions(record["id"])):
                matching.append(record)
    if len(matching) != 1:
        return {"matched": False, "reason": "No unique submitted opportunity matches this message"}
    kind = "possible-win" if re.search(r"\b(?:won|winner|winning|congratulations|claim your prize)\b", haystack) else "receipt"
    return store.receipt(matching[0]["id"], message_key, domain, kind, subject)


def poll_mailbox(store):
    host = os.getenv("GH_IMAP_HOST")
    folder = os.getenv("GH_IMAP_FOLDER", "")
    if not host:
        return {"enabled": False, "reason": "No dedicated mailbox configured"}
    if not folder or folder.casefold() in {"inbox", "all mail", "[gmail]/all mail"} or re.search(r'[\r\n"\\]', folder):
        raise ValueError("GH_IMAP_FOLDER must name an isolated giveaway folder, never the whole inbox")
    user, password = os.environ["GH_IMAP_USER"], os.environ["GH_IMAP_PASSWORD"]
    with imaplib.IMAP4_SSL(host, int(os.getenv("GH_IMAP_PORT", "993")), timeout=15,
                          ssl_context=ssl.create_default_context()) as client:
        client.login(user, password)
        status, _ = client.select('"' + folder + '"', readonly=True)
        if status != "OK":
            raise ValueError("Dedicated giveaway folder could not be opened read-only")
        validity = client.response("UIDVALIDITY")[1]
        scope = f"{host}/{folder}/{validity!r}"
        status, data = client.uid("search", None, "ALL")
        if status != "OK":
            raise ValueError("Scoped mailbox search failed")
        found = 0
        # Bounded per poll; receipts use mailbox UIDVALIDITY+UID for idempotence.
        for uid in data[0].split()[-100:]:
            status, parts = client.uid("fetch", uid, "(BODY.PEEK[]<0.250001>)")
            if status != "OK":
                continue
            raw = next((part[1] for part in parts if isinstance(part, tuple) and isinstance(part[1], bytes)), None)
            if raw is not None:
                result = correlate(store, raw, scope + "/" + uid.decode("ascii"))
                found += bool(result.get("new"))
        return {"enabled": True, "new_receipts": found}
