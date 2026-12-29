"""Read back the authenticated download as an XLSX package, without a desktop app."""

from datetime import UTC, datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
from zipfile import ZipFile

from defusedxml import ElementTree
from fastapi.testclient import TestClient

from giveaway_hunter.app import create_app
from giveaway_hunter.models import Candidate, Profile
from giveaway_hunter.ranking import rank
from giveaway_hunter.screening import assess

TOKEN = "synthetic-workbook-token-at-least-32-characters"
PATH = "/api/v1/opportunities.xlsx"
NOW = datetime(2030, 1, 5, 17, tzinfo=UTC)


def record(**fields):
    c = Candidate(url="https://example.org/draw", observed_at=NOW, **fields)
    profile = Profile(country="US", region="NJ", age=23, verified=True, fields={"name": "PRIVATE"})
    return {"candidate": c.model_dump(mode="json"), "ranking": rank(c, profile, now=NOW),
            "state": "discovered", "assessment": assess(c, profile, NOW), "events": ["PRIVATE"]}


def download(rows):
    store = SimpleNamespace(migrate=lambda: None, list_candidates=lambda: rows)
    with TestClient(create_app(store, TOKEN)) as client:
        assert client.get(PATH).status_code == 401
        response = client.get(PATH, headers={"Authorization": "Bearer " + TOKEN})
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert response.headers["content-disposition"] == 'attachment; filename="giveaway-hunter.xlsx"'
    assert response.headers["content-type"].endswith("spreadsheetml.sheet")
    with ZipFile(BytesIO(response.content)) as book:
        assert book.testzip() is None
        assert not any(b"PRIVATE" in book.read(path) for path in book.namelist())
        cells = ElementTree.fromstring(book.read("xl/worksheets/sheet1.xml"))
        assert not cells.findall(".//{*}f")
        assert cells.find(".//{*}pane").get("topLeftCell") == "C6"
        strings = [node.findtext("{*}t") for node in
                   ElementTree.fromstring(book.read("xl/sharedStrings.xml"))]

        def value(cell):
            v = cell.findtext("{*}v")
            return strings[int(v)] if cell.get("t") == "s" else float(v)

        lines = [[value(cell) for cell in row] for row in cells.findall(".//{*}row") if int(row.get("r")) >= 5]
        return cells, [dict(zip(lines[0], row, strict=True)) for row in lines[1:]]


def test_export_keeps_dates_and_scores_numeric_and_unknowns_explicit():
    checked = record(title="Example drawing", sponsor="Example Studio", sponsor_domain="example.org",
                     sponsor_verified=True, rules_url="https://example.org/rules", rules_verified=True,
                     rules_text="PRIVATE text. No purchase necessary. Automated entries prohibited.",
                     countries=["US"], minimum_age=21, msrp=900, useful_value=0,
                     entry_limit=1, entry_frequency="calendar-day", entry_timezone="America/New_York",
                     deadline=NOW + timedelta(days=1))
    checked.update(next_review_at=NOW + timedelta(hours=2), state="confirmed")
    listing = record(title="=1+2", sponsor="+example", entry_limit=None, extraction_notes=["PRIVATE"])
    sheet, (first, second) = download([checked, listing])
    assert sheet.find(".//{*}autoFilter").get("ref").endswith("7")
    assert first["Priority / 100"] == checked["ranking"]["score"]
    assert first["Closes (UTC)"] > 40000 and first["Within 7 days"] == "Yes"
    assert 40000 < first["Next review (UTC)"] < first["Closes (UTC)"]
    assert first["Rule evidence"] == "Checked" and first["Period"] == "Calendar day"
    assert first["Personal value"] == 0 and first["Retail value"] == 900
    assert first["Automated entry"] == "prohibited"
    assert second["Opportunity"] == "=1+2" and second["Sponsor"] == "+example"
    assert second["Rule evidence"] == "Listing only"
    for key in ("Personal value", "Retail value", "Period", "Closes (UTC)", "Limit", "Minimum age"):
        assert second[key] == "Unknown"
    assert not sheet.findall(".//{*}hyperlink[@location]")
    assert all(link.get("ref").endswith("6") for link in sheet.findall(".//{*}hyperlink"))


def test_empty_export_has_headers_and_no_placeholder_giveaway():
    sheet, rows = download([])
    assert not rows and sheet.find(".//{*}autoFilter") is None
