"""An in-memory snapshot of the review queue, with no handoff or profile data."""

from datetime import UTC, datetime
from io import BytesIO
from textwrap import wrap

from xlsxwriter import Workbook


MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_PERIOD = {"single": "Entire draw", "calendar-day": "Calendar day",
           "rolling-24h": "Rolling 24 hours", "weekly": "Week"}
_EVIDENCE = {"rules-checked": "Checked", "rules-linked": "Linked, unchecked",
             "listing": "Listing only", "text-only": "Text only, unchecked"}
_COLUMNS = (
    ("Opportunity", 42), ("Priority / 100", 18), ("Rule evidence", 25), ("Closes (UTC)", 25),
    ("Within 7 days", 20), ("Limit", 12), ("Period", 22), ("Applies to", 17),
    ("Reset zone", 26), ("Stage", 24), ("Eligibility", 18), ("Review", 22),
    ("Sponsor", 28), ("Sponsor checked", 22), ("Prize", 45), ("Category", 19),
    ("Retail value", 17), ("Personal value", 20), ("Currency", 15), ("Minutes", 14),
    ("Opens (UTC)", 25), ("Countries", 22), ("Minimum age", 19),
    ("Allowed regions", 26), ("Excluded regions", 26), ("Purchase", 26), ("Route", 31),
    ("Marketing opt-in", 23), ("Automated entry", 23), ("Third-party entry", 24),
    ("Odds evidence", 20), ("Rules URL", 48), ("Listing URL", 48), ("Observed (UTC)", 25),
    ("Next review (UTC)", 25),
)


def _utc(stamp):
    if stamp:
        parsed = stamp if isinstance(stamp, datetime) else datetime.fromisoformat(stamp)
        return parsed.astimezone(UTC).replace(tzinfo=None)


def _values(record):
    c, a, r = record["candidate"], record["assessment"], record["ranking"]
    hints = a["rule_signals"]
    limit = c["entry_limit"]
    return (
        c["title"], r["score"], _EVIDENCE[r["evidence"]], _utc(c["deadline"]),
        ("Yes" if r["closing_soon"] else "No") if c["deadline"] else None, limit,
        _PERIOD[c["entry_frequency"]] if limit else None, c["limit_scope"] if limit else None,
        c["entry_timezone"] if limit and c["entry_frequency"] == "calendar-day" else "—",
        record["state"], a["eligibility"], "On hold" if r["held_reason"] else
        "Checks pending" if a["blocked"] else "Checks passed",
        c["sponsor"], "Yes" if c["sponsor_verified"] else "No", c["prize_description"],
        r["category"], c["msrp"], c["useful_value"], c["currency"], c["effort_minutes"],
        _utc(hints["start"]), ", ".join(c["countries"]), c["minimum_age"],
        ", ".join(c["regions"]) or "None recorded", ", ".join(c["excluded_regions"]) or "None recorded",
        "required" if c["purchase_required"] else hints["purchase"], hints["route"], hints["marketing"],
        hints["automation"], hints["third_party"], r["odds"]["tier"],
        c["rules_url"], c["url"], _utc(c["observed_at"]), _utc(record.get("next_review_at")) or "—",
    )


def export_queue(records: list[dict]) -> bytes:
    """Export the same bounded, sorted read as the dashboard. All imported text is literal."""
    output = BytesIO()
    with Workbook(output, {"in_memory": True, "strings_to_formulas": False, "strings_to_urls": False}) as book:
        sheet = book.add_worksheet("Opportunities")
        sheet.hide_gridlines(2)
        sheet.set_landscape()
        sheet.set_margins(0.25, 0.25, 0.25, 0.25)
        sheet.repeat_rows(0, 4)
        sheet.fit_to_pages(1, 0)
        # Print a compact priority list. Full source details remain available by scrolling.
        sheet.print_area(0, 0, len(records) + 4, 7)
        sheet.freeze_panes(5, 2)

        def style(**custom):
            return book.add_format({"font_name": "Helvetica Neue", "font_size": 10, "valign": "vcenter",
                                    "font_color": "#233B50", **custom})

        title = style(font_size=14, bold=True, bottom=1, bottom_color="#B5CCD8")
        heading = style(bold=True, align="center", bg_color="#F2F2F2")
        info = style(italic=True)
        text = style(text_wrap=True)
        right = style(align="right", indent=1, num_format="#,##0")
        number = style(align="right", indent=1, num_format="#,##0.00")
        date = style(align="right", indent=1, num_format="yyyy-mm-dd hh:mm:ss")
        missing = style(align="right", indent=1, font_color="#536976")
        flag = style(align="center")
        link = style(underline=True, font_color="#336B87", text_wrap=True)
        sheet.set_column(0, 0, 2)
        sheet.set_row(1, 21)
        sheet.write_string(1, 1, "Giveaway Hunter review queue", title)
        sheet.write_string(2, 1, sheet.name, info)
        sheet.write_string(2, 2, datetime.now(UTC).strftime("Snapshot %Y-%m-%d %H:%M UTC. Verify rules before entry."), info)
        sheet.set_row(4, 14)
        for col, (label, width) in enumerate(_COLUMNS, 1):
            if col > 1:
                sheet.write_blank(1, col, None, title)
            sheet.set_column(col, col, width)
            sheet.write_string(4, col, label, heading)
        if records:
            sheet.autofilter(4, 1, len(records) + 4, len(_COLUMNS))
        for row, record in enumerate(records, 5):
            lines = 1
            for col, ((name, width), value) in enumerate(zip(_COLUMNS, _values(record), strict=True), 1):
                if isinstance(value, datetime):
                    sheet.write_datetime(row, col, value, date)
                elif isinstance(value, (float, int)):
                    fmt = number if name in {"Priority / 100", "Retail value", "Personal value"} or value % 1 else right
                    sheet.write_number(row, col, value, fmt)
                else:
                    value = value or "Unknown"
                    lines = max(lines, sum(max(1, len(wrap(line, int(width * 0.85)))) for line in value.splitlines()))
                    # Keep entry destinations and unchecked URLs inert. Only the
                    # separately checked rules page may be an active link.
                    if (name == "Rules URL" and record["ranking"]["evidence"] == "rules-checked"
                            and value != record["candidate"]["url"] and len(value) <= 2079
                            and value.startswith(("https://", "http://"))):
                        sheet.write_url(row, col, value, link, value)
                    elif value == "Unknown" and name in {
                        "Closes (UTC)", "Opens (UTC)", "Limit", "Retail value", "Personal value", "Minimum age",
                    }:
                        sheet.write_string(row, col, value, missing)
                    else:
                        sheet.write_string(row, col, value, flag if name in {"Within 7 days", "Sponsor checked"} else text)
            sheet.set_row(row, min(406, 14 * lines))
        if records:
            sheet.conditional_format(5, 5, len(records) + 4, 5, {
                "type": "cell", "criteria": "==", "value": '"Yes"',
                "format": style(bold=True, font_color="#854B12", bg_color="#FFF0DB"),
            })
    return output.getvalue()
