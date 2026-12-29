"""Optional low-noise ntfy delivery. Incoming-message links never enter alerts."""
import os
from datetime import timedelta
from urllib.parse import urlsplit

import httpx

from .store import utcnow


def deliver(store, post=None):
    target = os.getenv("GH_NTFY_URL", "")
    if not target:
        return {"enabled": False}
    parsed = urlsplit(target)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or not parsed.path.strip("/"):
        raise ValueError("GH_NTFY_URL must name the configured ntfy topic")
    post = post or httpx.post
    public = os.getenv("GH_PUBLIC_URL", "")
    delivered = 0
    with store.connect() as db:
        if not db.execute("SELECT pg_try_advisory_xact_lock(749106402) locked").fetchone()["locked"]:
            return {"enabled": True, "busy": True}
        state = db.execute("SELECT * FROM gh_notifications WHERE id=1 FOR UPDATE").fetchone()
        events = db.execute("SELECT * FROM gh_events WHERE seq>%s ORDER BY seq LIMIT 500", (state["last_seq"],)).fetchall()
        for event in events:
            detail = event["detail"]
            urgent = event["kind"] == "state.changed" and detail.get("to") in {"won", "claim-pending"}
            possible = event["kind"] == "receipt.needs-review" and detail.get("kind") == "possible-win"
            if urgent or possible:
                record = store.get(event["candidate_id"])
                candidate = record["candidate"]
                sponsor = candidate["sponsor"] or "Sponsor not recorded"
                domain = candidate["sponsor_domain"] or "domain not recorded"
                verification = "operator-verified domain" if candidate["sponsor_verified"] else "domain needs verification"
                message = ("Operator-verified giveaway outcome needs attention." if urgent else
                           "Possible win message matched a submitted giveaway. Sender is unverified; "
                           "check the original sponsor before opening links or sharing information.")
                message += f" Sponsor: {sponsor[:100]} — {domain[:200]} ({verification})."
                headers = {"Title": "Giveaway Hunter: " + ("claim review" if urgent else "unverified possible win"),
                           "Priority": "high" if urgent else "default"}
                # Only configured application links; never links from an email.
                if public.startswith("https://"):
                    headers["Click"] = public
                response = post(target, content=message.encode(), headers=headers, timeout=10, follow_redirects=False)
                if not 200 <= response.status_code < 300:
                    raise ValueError("ntfy did not accept notification")
                delivered += 1
            db.execute("UPDATE gh_notifications SET last_seq=%s WHERE id=1", (event["seq"],))
        if not state["last_digest"] or utcnow() - state["last_digest"] >= timedelta(days=1):
            metrics = store.metrics()
            count = metrics["states"].get("shortlisted", 0)
            if count:
                headers = {"Title": "Giveaway Hunter daily digest", "Priority": "low"}
                if public.startswith("https://"):
                    headers["Click"] = public
                response = post(target, content=f"{count} shortlisted opportunities are ready for review.".encode(),
                                headers=headers, timeout=10, follow_redirects=False)
                if not 200 <= response.status_code < 300:
                    raise ValueError("ntfy did not accept digest")
                delivered += 1
            db.execute("UPDATE gh_notifications SET last_digest=now() WHERE id=1")
    return {"enabled": True, "delivered": delivered}
