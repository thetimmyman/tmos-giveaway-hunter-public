"""Private JSON API and browser review surface. No contest submission endpoint."""
import hmac
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import ody_search
from .extraction import NVIDIA_FEED_URL, classify_nvidia_entry, extract_candidate
from .ingestion import FetchError, fetch_page, parse_feed, parse_feed_entries, public_url
from .models import Candidate
from .prizes import PRIZE_CATEGORIES
from .rules import rule_signals
from .store import Conflict, Missing, Store
from .workbook import MIME as XLSX_MIME, export_queue


class Intake(BaseModel):
    url: str | None = None
    candidate: dict | None = None
    text: str | None = Field(default=None, max_length=250_000)


class Edit(BaseModel):
    candidate: dict
    version: int


class RulesPreview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(gt=0, strict=True)
    url: str = Field(max_length=4096)
    text: str | None = Field(default=None, min_length=1, max_length=250_000)
    read_public: bool = Field(default=False, strict=True)
    listing: bool = Field(default=False, strict=True)


def _propose_rules(record, url, text):
    """A limited patch, not a replacement candidate or a write capability."""
    current = Candidate.model_validate(record["candidate"])
    found = extract_candidate(url, text)
    if not found.rules_text.strip():
        raise HTTPException(422, "No visible rules text. Paste the official terms instead.")
    observations = found.model_dump(mode="json")
    changes = {name: observations[name] for name in (
        "rules_text", "rules_verified", "sponsor_verified", "prefill_allowed",
        "deadline", "countries", "minimum_age", "regions", "excluded_regions",
        "entry_limit", "entry_frequency", "entry_timezone", "limit_scope",
    )}
    changes["rules_url"] = url
    changes["source_urls"] = list(dict.fromkeys([*current.source_urls, current.url, url]))
    for name in ("required_actions", "costs", "personal_fields", "extraction_notes"):
        changes[name] = list(dict.fromkeys([*getattr(current, name), *observations[name]]))
    for name in ("sponsor", "sponsor_domain", "prize_description", "msrp"):
        if observations[name] not in (None, ""):
            changes[name] = observations[name]
    if current.category == "unknown" and found.category != "unknown":
        changes["category"] = found.category
    for name in ("purchase_required", "gambling"):
        if observations[name]:
            changes[name] = True
    return {"id": record["id"], "version": record["version"], "changes": changes,
            "rule_signals": rule_signals(found.rules_text)}


class Move(BaseModel):
    state: str
    version: int
    evidence: str = Field(default="", max_length=2000)
    confirmed: bool = False
    minutes: float = Field(default=0, ge=0, le=1440, allow_inf_nan=False)


class Version(BaseModel):
    version: int


class ProfileEdit(BaseModel):
    profile: dict
    version: int | None = Field(default=None, gt=0, strict=True)


class Source(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["rss", "ody-search"] = "rss"
    provider: str | None = None
    query_set_sha256: str | None = None
    url: str
    name: str = "Approved feed"
    approved: bool = False
    policy_notes: str = Field(default="", max_length=2000)


def poll_source(store, sid, trigger="manual"):
    source = store.source_poll_start(sid, trigger=trigger)
    poll_id = source["_poll_id"]
    try:
        if source.get("kind", "rss") == "ody-search":
            # The complete metadata batch is validated before its single Store
            # transaction. Search permission never authorizes result-page reads.
            batch = ody_search.discovery_results(source)
            outcomes = store.ingest_search_metadata(batch["candidates"], sid, poll_id)
            result = {"kind": "ody-search", "source_id": sid,
                      "examined": batch["examined"], "skipped": batch["skipped"],
                      **{key: batch[key] for key in
                         ("provider", "query_set_version", "query_set_sha256")},
                      **{key: sum(outcome.get(key, 0) for outcome in outcomes) for key in
                         ("created", "duplicate_held", "ambiguous", "skipped_cap")}}
        else:
            page = fetch_page(source["url"], allowed_origin=source["url"])
            if source["url"] == NVIDIA_FEED_URL:
                # This publisher's mixed feed permits personal RSS reading, not
                # article crawling. Classify metadata before admitting candidates.
                count = examined = 0
                skipped = {}
                now = datetime.now(timezone.utc)
                for entry in parse_feed_entries(page.text, page.url):
                    examined += 1
                    decision = classify_nvidia_entry(entry, now=now)
                    if decision.candidate is None:
                        skipped[decision.reason] = skipped.get(decision.reason, 0) + 1
                        continue
                    store.heartbeat({"stage": "polling-source", "source": sid, "progress": count})
                    store.ingest(decision.candidate, actor="approved-feed", poll=(sid, poll_id))
                    count += 1
                    if count >= 20:
                        break
                result = {"discovered": count, "source_id": sid, "examined": examined, "skipped": skipped}
            else:
                urls = parse_feed(page.text, page.url)[:20]
                count = 0
                for url in urls:
                    store.heartbeat({"stage": "polling-source", "source": sid, "progress": count})
                    store.source_poll_current(sid, poll_id)
                    # Feed permission does not authorize copying arbitrary third-party
                    # landing pages. Fetch only this approved source's own origin.
                    from urllib.parse import urlsplit
                    if urlsplit(url).netloc != urlsplit(source["url"]).netloc:
                        store.ingest(Candidate(url=url, title="Linked giveaway — review source manually",
                                              source_urls=[source["url"]]), actor="approved-feed",
                                     poll=(sid, poll_id))
                    else:
                        landing = fetch_page(url, allowed_origin=source["url"])
                        candidate = extract_candidate(landing.url, landing.text)
                        candidate.source_urls = sorted(set(candidate.source_urls + [source["url"]]))
                        store.ingest(candidate, actor="approved-feed", poll=(sid, poll_id))
                    count += 1
                result = {"discovered": count, "source_id": sid}
    except Exception as e:
        try:
            store.source_poll_end(sid, poll_id, error_type=(e.code if isinstance(e, ody_search.SearchError)
                                                         else type(e).__name__))
        except Exception as recording_error:
            raise e from recording_error
        raise
    store.source_poll_end(sid, poll_id, result=result)
    return result


def create_app(store=None, token=None, fetcher=fetch_page):
    token = token if token is not None else os.getenv("GH_API_TOKEN", "")
    if len(token) < 32:
        raise RuntimeError("GH_API_TOKEN must contain at least 32 characters")
    store = store or Store(os.environ["GH_DATABASE_URL"], os.environ["GH_PROFILE_KEY"])

    @asynccontextmanager
    async def lifespan(app):
        store.migrate()
        yield

    app = FastAPI(title="TMOS Giveaway Hunter", lifespan=lifespan, docs_url=None, redoc_url=None,
                  openapi_url=None)
    app.state.store = store

    @app.middleware("http")
    async def security(request: Request, call_next):
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
                return JSONResponse({"detail": "JSON requests are required"}, status_code=415)
            origin = request.headers.get("origin")
            if origin:
                from urllib.parse import urlsplit
                if urlsplit(origin).netloc != request.headers.get("host"):
                    return JSONResponse({"detail": "Cross-origin changes are refused"}, status_code=403)
            size = request.headers.get("content-length", "0")
            if not size.isdigit() or int(size) > 1_000_000:
                return JSONResponse({"detail": "Request too large"}, status_code=413)
            body = bytearray()
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > 1_000_000:
                    return JSONResponse({"detail": "Request too large"}, status_code=413)
            request._body = bytes(body)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; "
            "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        return response

    def auth(request: Request):
        supplied = request.headers.get("authorization", "")
        value = supplied[7:] if supplied.startswith("Bearer ") else request.cookies.get("gh_session", "")
        if not hmac.compare_digest(value.encode(), token.encode()):
            raise HTTPException(401, "Sign in to Giveaway Hunter")
        return request.headers.get("x-actor", "operator")[:100]

    @app.exception_handler(Conflict)
    async def conflict(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(Missing)
    async def missing(request, exc):
        return JSONResponse({"detail": "Opportunity or source not found"}, status_code=404)

    @app.exception_handler(FetchError)
    async def fetch_error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=422)

    @app.exception_handler(ValidationError)
    async def invalid(request, exc):
        # Pydantic's default errors include input values, including profile PII.
        return JSONResponse({"detail": [{"loc": list(e["loc"]), "msg": e["msg"]}
                                        for e in exc.errors()]}, status_code=422)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        return JSONResponse({"detail": [{"loc": list(e["loc"]), "msg": e["msg"]}
                                        for e in exc.errors()]}, status_code=422)

    @app.get("/healthz")
    def health():
        store.health()
        return {"ok": True}

    @app.post("/session")
    def login(data: dict, response: Response):
        if not hmac.compare_digest(str(data.get("token", "")).encode(), token.encode()):
            raise HTTPException(401, "Invalid access token")
        response.set_cookie("gh_session", token, httponly=True, samesite="strict", max_age=8 * 3600,
                            secure=os.getenv("GH_COOKIE_SECURE", "1") != "0")
        return {"ok": True}

    @app.delete("/session")
    def logout(response: Response):
        response.delete_cookie("gh_session")
        return {"ok": True}

    @app.get("/api/v1/overview")
    def overview(actor=Depends(auth)):
        return {"candidates": store.list_candidates(), "profile": store.public_profile(),
                "sources": store.sources(), "metrics": store.metrics(), "health": store.health(),
                "receipts": store.receipts(), "policy": "Operator completes every contest submission."}

    @app.get("/api/v1/opportunities.xlsx")
    def workbook(actor=Depends(auth)):
        return Response(export_queue(store.list_candidates()), media_type=XLSX_MIME,
                        headers={"Content-Disposition": 'attachment; filename="giveaway-hunter.xlsx"'})

    @app.post("/api/v1/candidates")
    def intake(data: Intake, actor=Depends(auth)):
        if data.candidate is not None:
            c = Candidate.model_validate(data.candidate)
        elif data.url:
            if data.text is not None:
                # Operator-provided text allows intake where automated access is prohibited.
                c = extract_candidate(data.url, data.text)
            else:
                page = fetcher(public_url(data.url))
                c = extract_candidate(page.url, page.text)
        else:
            raise HTTPException(422, "Supply a URL or a structured candidate")
        return store.ingest(c, actor)

    @app.get("/api/v1/candidates/{cid}")
    def detail(cid: str, actor=Depends(auth)):
        return store.get(cid) | {"events": store.events(cid), "submissions": store.submissions(cid)}

    @app.post("/api/v1/candidates/{cid}/rules-preview")
    def preview(cid: str, data: RulesPreview, actor=Depends(auth)):
        record = store.get(cid)
        if record["version"] != data.version or record["state"] not in {"discovered", "shortlisted"}:
            raise Conflict("Reopen a current discovered or shortlisted opportunity before reviewing rules.")
        url = public_url(data.url)
        if data.listing and (not data.read_public or url != public_url(record["candidate"]["url"])):
            raise HTTPException(422, "Inspect only the original listing for this opportunity.")
        if data.read_public:
            if data.text is not None:
                raise HTTPException(422, "Choose a public read or pasted text.")
            page = fetcher(url, allowed_origin=url)
            if len(page.text) > 250_000:
                raise HTTPException(422, "Page is too long. Paste only the official rules.")
            if data.listing:
                found = extract_candidate(page.url, page.text)
                link = public_url(found.rules_url) if found.rules_url else None
                return {"id": record["id"], "version": record["version"], "suggested_rules_url": link}
            return _propose_rules(record, page.url, page.text)
        if not data.text or not data.text.strip():
            raise HTTPException(422, "Paste terms or explicitly request a public read.")
        return _propose_rules(record, url, data.text)

    @app.patch("/api/v1/candidates/{cid}")
    def edit(cid: str, data: Edit, actor=Depends(auth)):
        return store.update(cid, data.candidate, data.version, actor)

    @app.post("/api/v1/candidates/{cid}/transition")
    def move(cid: str, data: Move, actor=Depends(auth)):
        return store.transition(cid, data.state, data.version, data.evidence, data.confirmed, actor, data.minutes)

    @app.post("/api/v1/candidates/{cid}/prepare")
    def prepare(cid: str, data: Version, actor=Depends(auth)):
        return store.prepare(cid, data.version, actor)

    @app.get("/api/v1/candidates/{cid}/review")
    def review(cid: str, actor=Depends(auth)):
        return store.review(cid)

    @app.get("/api/v1/profile")
    def profile(actor=Depends(auth)):
        return store.public_profile()

    @app.put("/api/v1/profile")
    def profile_edit(data: ProfileEdit, actor=Depends(auth)):
        return store.save_profile(data.profile, actor, version=data.version)

    @app.get("/api/v1/schema")
    def schema(actor=Depends(auth)):
        from .models import Profile
        from .store import TRANSITIONS
        return {"candidate": Candidate.model_json_schema(), "profile": Profile.model_json_schema(),
                "prize_categories": PRIZE_CATEGORIES,
                "transitions": {k: sorted(v) for k, v in TRANSITIONS.items()}}

    @app.post("/api/v1/sources")
    def source_add(data: Source, actor=Depends(auth)):
        url = public_url(data.url) if data.kind == "rss" else data.url
        return store.add_source(url, data.name, data.approved, actor, data.policy_notes,
                                kind=data.kind, provider=data.provider, query_set_sha256=data.query_set_sha256)

    @app.post("/api/v1/sources/{sid}/approval")
    def source_reapprove(sid: str, data: Source, actor=Depends(auth)):
        url = public_url(data.url) if data.kind == "rss" else data.url
        return store.reapprove_source(sid, url, data.name, data.approved, actor, data.policy_notes,
                                      kind=data.kind, provider=data.provider,
                                      query_set_sha256=data.query_set_sha256)

    @app.put("/api/v1/sources/{sid}/enabled")
    def source_enabled(sid: str, data: dict, actor=Depends(auth)):
        if not isinstance(data.get("enabled"), bool):
            raise HTTPException(422, "enabled must be true or false")
        return store.set_source_enabled(sid, data["enabled"], actor)

    @app.post("/api/v1/sources/{sid}/poll")
    def source_poll(sid: str, actor=Depends(auth)):
        return poll_source(store, sid)

    @app.get("/api/v1/events")
    def events(actor=Depends(auth)):
        return store.events()

    @app.get("/api/v1/receipts")
    def receipts(actor=Depends(auth)):
        return store.receipts()

    static = Path(__file__).parent / "static"
    app.mount("/static", StaticFiles(directory=static), name="static")

    @app.get("/")
    def index():
        return FileResponse(static / "index.html")

    return app
