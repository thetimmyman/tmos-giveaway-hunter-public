# <img src="src/giveaway_hunter/static/hunters.svg" width="40" height="40" alt=""> TMOS Giveaway Hunter

Private giveaway discovery, ranking, entry preparation and outcome tracking. One
PostgreSQL database coordinates every device. The application never submits a
contest entry, creates an account, accepts consent or solves a CAPTCHA.

## Find a draw worth checking

1. In **Your preferences**, confirm your eligibility details and set prize interests.
   A priority of zero keeps a category out of your picks. Preferences apply locally
   to the results of the approved public queries.
2. Open **Top 5 to check** for the highest-ranked leads in your current search
   and stage. **Closing in 7 days** sorts by deadline. **Daily** shows checked
   calendar-day and rolling 24-hour limits. A repeat opportunity can still be
   waiting for a reset. **All** keeps the full queue including history.
3. Open **Review** and **Compare official rules**. Supply a rules URL and paste
   the terms for an offline preview. Where permitted, **Find rules link** checks
   just the original listing. **Read public rules** is a separate, deliberate read.
   Check the proposed facts against the source before saving. The new facts are
   unverified until you separately confirm the sponsor and official terms.
4. Confirm the free method, region, age, timing, actions, opt-ins and entry limit.
   Use the structured editor for complex conditions. Reserve once before entering
   yourself and reconcile the outcome before trying again.

**Excel** downloads a private, dated snapshot of all stages in the current queue
(up to the latest 1,000 records, before browser filters). Dates are UTC. The
workbook includes personalized scores, assessed values, eligibility results, rule
signals and source URLs. Listing URLs remain text. Only a distinct checked rules
URL can be clickable. The snapshot excludes private profile fields, copied rules,
receipts and submission evidence. Refresh in the app for current timing.

**Mail mentioned** includes both alternative and mail-only methods. With checked
rules, open **Mail-in reference** and select the original instructions for a
plain-text download. Include the full mailing address, wording, card, handwriting,
envelope, shared limits, postmark and receipt dates. The app never fills in a gap
or sends mail.

## Run locally

Python 3.12+, Docker, and uv:

```sh
uv venv -p 3.12
uv pip install -r requirements.lock
uv pip install --no-deps -e .
docker run -d --name gh-dev-pg -e POSTGRES_USER=gh \
  -e POSTGRES_PASSWORD=local-dev-only -e POSTGRES_DB=gh \
  -p 127.0.0.1:15436:5432 postgres:16
export GH_DATABASE_URL=postgresql://gh:local-dev-only@127.0.0.1:15436/gh
export GH_API_TOKEN="$(.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(32))')"
export GH_PROFILE_KEY="$(.venv/bin/python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
export GH_COOKIE_SECURE=0
.venv/bin/giveaway-hunter web
```

Run `.venv/bin/giveaway-hunter worker` in a shell with the same environment.
Open `http://127.0.0.1:8761`. Browser login accepts the private API token. Keep the token and profile key secret.
