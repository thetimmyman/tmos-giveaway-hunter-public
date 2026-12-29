import argparse
import json
import os
from pathlib import Path

import httpx


def main():
    parser = argparse.ArgumentParser(description="TMOS Giveaway Hunter")
    sub = parser.add_subparsers(dest="command", required=True)
    web = sub.add_parser("web")
    web.add_argument("--host", default="127.0.0.1")
    web.add_argument("--port", type=int, default=8761)
    sub.add_parser("worker")
    sub.add_parser("migrate")
    sub.add_parser("health")
    ingest = sub.add_parser("ingest")
    ingest.add_argument("url")
    ingest.add_argument("--text-file", help="Operator-copied rules, for sources that prohibit automatic access")
    sub.add_parser("schema")
    handoff = sub.add_parser("handoff")
    handoff.add_argument("id")
    handoff.add_argument("--browser-dir", default="~/.local/state/giveaway-hunter/browser")
    args = parser.parse_args()
    if args.command == "web":
        import uvicorn
        from .app import create_app
        uvicorn.run(create_app(), host=args.host, port=args.port, access_log=False)
    elif args.command in {"worker", "migrate", "health"}:
        from .store import Store
        store = Store(os.environ["GH_DATABASE_URL"], os.environ["GH_PROFILE_KEY"])
        if args.command == "worker":
            from .worker import run
            run(store)
        elif args.command == "migrate":
            store.migrate()
        elif not store.health()["worker_healthy"]:
            raise SystemExit("Worker heartbeat is stale")
        else:
            print("healthy")
    else:
        with httpx.Client(base_url=os.getenv("GH_URL", "http://127.0.0.1:8761"), timeout=60,
                          headers={"Authorization": "Bearer " + os.environ["GH_API_TOKEN"],
                                   "X-Actor": "giveaway-hunter-cli"}) as client:
            if args.command == "ingest":
                payload = {"url": args.url}
                if args.text_file:
                    payload["text"] = Path(args.text_file).read_text()[:250_000]
                response = client.post("/api/v1/candidates", json=payload)
            elif args.command == "handoff":
                record_response = client.get(f"/api/v1/candidates/{args.id}")
                record_response.raise_for_status()
                record = record_response.json()
                if record["state"] != "prepared":
                    raise SystemExit("A new browser handoff requires a fresh prepared entry. "
                                     "Reconcile any pending or ambiguous attempt first.")
                response = client.get(f"/api/v1/candidates/{args.id}/review")
            else:
                response = client.get("/api/v1/schema")
            if response.is_error:
                raise SystemExit(response.text)
            if args.command == "handoff":
                from .handoff import open_review
                def reserve():
                    result = client.post(f"/api/v1/candidates/{args.id}/transition", json={
                        "state": "awaiting-human", "version": record["version"]})
                    result.raise_for_status()
                # The HTTP client already captured these values; the driver must not inherit them.
                consumed = {key: os.environ.pop(key) for key in ("GH_API_TOKEN", "GH_URL") if key in os.environ}
                try:
                    open_review(response.json(), args.browser_dir, reserve=reserve)
                finally:
                    os.environ.update(consumed)
            else:
                print(json.dumps(response.json(), indent=2))


if __name__ == "__main__":
    main()
