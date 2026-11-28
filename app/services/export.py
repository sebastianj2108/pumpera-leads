"""Lead exports. Provider-restricted (Google Places) content is excluded unless an
admin has explicitly enabled it after reviewing the provider's terms."""
from __future__ import annotations

import csv
import io

from openpyxl import Workbook

from ..settings_store import STAGE_LABELS, WEBSITE_STATUS_LABELS, category_label

PERMITTED = [
    ("id", "Lead ID"), ("place_id", "Google Place ID"), ("category", "Category"), ("website_url", "Website"),
    ("website_status", "Website status"), ("website_confidence", "Website status confidence"),
    ("website_score", "Website quality score"), ("opportunity_score", "Opportunity score"), ("priority", "Priority"),
    ("email", "Public email (official website)"), ("distance_miles", "Distance mi (approx., straight-line)"),
    ("assigned_name", "Assigned rep"), ("stage", "Sales stage"), ("package", "Package"), ("deal_value", "Deal value"),
    ("next_follow_up", "Next follow-up"), ("last_contact_at", "Last contact"), ("manual_name", "Name (entered manually)"),
    ("manual_phone", "Phone (entered manually)"), ("maps_link", "Google Maps link"),
]
PROVIDER = [("name", "Name (Google)"), ("phone", "Phone (Google)"), ("address", "Address (Google)"), ("city", "City (Google)"),
            ("state", "State (Google)"), ("zip", "ZIP (Google)"), ("rating", "Google rating"), ("reviews", "Google reviews")]


def columns(include_provider: bool):
    return PERMITTED + (PROVIDER if include_provider else [])


def _value(row: dict, key: str):
    if key == "maps_link":
        return f"https://www.google.com/maps/place/?q=place_id:{row['place_id']}" if row.get("place_id") else ""
    v = row.get(key)
    if key == "category":
        return category_label(v)
    if key == "stage":
        return STAGE_LABELS.get(v, v)
    if key == "website_status":
        return WEBSITE_STATUS_LABELS.get(v, v)
    if v is None:
        return ""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@"):
        return "'" + v              # neutralize spreadsheet formula injection
    return v


def to_csv(rows, include_provider: bool) -> str:
    cols = columns(include_provider)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([c[1] for c in cols])
    for r in rows:
        w.writerow([_value(dict(r), c[0]) for c in cols])
    return buf.getvalue()


def to_xlsx(rows, include_provider: bool) -> bytes:
    cols = columns(include_provider)
    wb = Workbook()
    ws = wb.active
    ws.title = "Leads"
    ws.append([c[1] for c in cols])
    for r in rows:
        ws.append([_value(dict(r), c[0]) for c in cols])
    ws.freeze_panes = "A2"
    for i, (_k, label) in enumerate(cols, start=1):
        ws.column_dimensions[ws.cell(1, i).column_letter].width = max(12, min(40, len(label) + 4))
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
