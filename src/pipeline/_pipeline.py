"""
_pipeline.py — Phase 1 public entry points.

process_ticket_file(file_path)  → full ingestion pipeline for .xlsx/.xls/.csv
infer_normalization_schema(file_path) → detect columns only, no rows
"""
from __future__ import annotations

import re
from pathlib import Path

import pandas as pd

from .column_detector import build_normalization_schema, detect_columns
from .models import ColumnMapping, Ticket
from .normalizer import (
    build_structured_ticket_text,
    categorize_ticket,
    clean_noise,
    dedupe_sentences,
    is_generic_short_text,
    is_placeholder,
    normalize_environment,
    normalize_text,
    score_normalization_confidence,
    split_ko_values,
    strip_ko_ids,
    strip_sop_content,
    summarize_description,
)
from .reader import read_csv, read_csv_sheet, read_excel, read_excel_sheets


HEADER_LIKE_VALUES = {
    "incident id",
    "incident_id",
    "ticket id",
    "number",
    "short description",
    "title",
    "description",
    "correct_ko",
}


# ---------------------------------------------------------------------------
# Internal helpers (verbatim from KO/__init__.py)
# ---------------------------------------------------------------------------

def _to_clean_str(value: object) -> str:
    if value is None:
        return ""
    text = normalize_text(str(value))
    if text.lower() in {"nan", "none", "null"}:
        return ""
    return text


def _normalized_source_file(file_path: str) -> str:
    return normalize_text(Path(file_path).name)


def _sanitize_for_id(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", value).strip("_")
    return cleaned or "unknown"


def _word_count(text: str) -> int:
    return len([token for token in normalize_text(text).split(" ") if token])


def _text_preview(*values: str, max_len: int = 160) -> str:
    text = normalize_text(" ".join(v for v in values if v))
    return text[:max_len]


def _sheet_is_reference(
    sheet_name: str, headers: list[str], samples: list[dict], row_count: int
) -> bool:
    if row_count <= 2:
        return True

    normalized_sheet = sheet_name.lower()
    if any(
        token in normalized_sheet
        for token in ["lookup", "reference", "sop", "ko library", "summary", "pivot"]
    ):
        return True

    mapping = detect_columns(headers, samples)
    has_id = mapping.incident_id is not None
    has_text = mapping.title is not None or mapping.description is not None
    normalized_headers = " ".join(
        str(header).lower().replace("_", " ") for header in headers
    )
    has_ticketish_header = bool(
        re.search(
            r"\b(incident|ticket|task|request|req|ritm|case|number|short description|description|inc text|issue|problem|subject|summary|ko)\b",
            normalized_headers,
        )
    )

    if not has_id and not has_text:
        return True
    if not has_id and not has_ticketish_header:
        return True

    return False


def _is_empty_or_placeholder_row(values: list[str]) -> bool:
    meaningful = [v for v in values if normalize_text(v)]
    if not meaningful:
        return True
    return all(is_placeholder(v) for v in meaningful)


def _is_summary_row(text: str) -> bool:
    lower = normalize_text(text).lower()
    if not lower:
        return False
    if re.match(r"^(grand total|subtotal|total|summary|pivot)(\b|\s*:)", lower):
        return True
    if re.match(r"^count(\b|\s*:)", lower) and len(lower.split()) <= 8:
        return True
    return False


def _looks_header_row(
    raw_incident_id: str, raw_title: str, raw_description: str
) -> bool:
    values = {
        normalize_text(raw_incident_id).lower(),
        normalize_text(raw_title).lower(),
        normalize_text(raw_description).lower(),
    }
    return any(value in HEADER_LIKE_VALUES for value in values if value)


def _is_alternate_text_column(column: str, mapping: ColumnMapping) -> bool:
    if column in {
        mapping.incident_id,
        mapping.title,
        mapping.description,
        mapping.application,
        mapping.environment,
        mapping.category,
        mapping.status,
        mapping.assignment_group,
        mapping.resolution,
        mapping.correct_ko,
        mapping.wrong_ko,
        mapping.correct_ko_text,
        mapping.wrong_ko_text,
    }:
        return False

    normalized = column.lower().replace("_", " ").replace("-", " ")
    excluded = [
        "id", "number", "status", "state", "group", "team",
        "application", "app name", "environment", "category", "ko", "kb", "sop",
    ]
    return not any(token in normalized for token in excluded)


def _fallback_description_from_row(
    row: pd.Series, mapping: ColumnMapping
) -> tuple[str, str]:
    candidates: list[tuple[int, str, str]] = []

    for column, value in row.to_dict().items():
        column_name = str(column)
        if not _is_alternate_text_column(column_name, mapping):
            continue
        text = _to_clean_str(value)
        if not text or is_placeholder(text):
            continue
        candidates.append((len(text), column_name, text))

    if not candidates:
        return "", ""

    _, column_name, text = max(candidates, key=lambda item: item[0])
    return text, column_name


def _normalize_row(
    row: pd.Series,
    row_number: int,
    source_file: str,
    source_sheet: str,
    mapping: ColumnMapping,
) -> tuple[Ticket | None, dict | None]:
    raw_incident_id = (
        _to_clean_str(row.get(mapping.incident_id, "")) if mapping.incident_id else ""
    )
    raw_title = _to_clean_str(row.get(mapping.title, "")) if mapping.title else ""
    raw_description = (
        _to_clean_str(row.get(mapping.description, "")) if mapping.description else ""
    )
    fallback_description_column = ""

    if not raw_description:
        raw_description, fallback_description_column = _fallback_description_from_row(
            row, mapping
        )

    other_values = [_to_clean_str(v) for v in row.to_dict().values()]

    if _looks_header_row(raw_incident_id, raw_title, raw_description):
        return None, {
            "source_sheet": source_sheet,
            "source_row": row_number,
            "reason": "Header row detected: incident_id value matches column name",
            "raw_incident_id": raw_incident_id,
            "raw_text_preview": _text_preview(raw_title, raw_description),
        }

    if _is_empty_or_placeholder_row(other_values):
        reason = "Empty row: all meaningful fields are blank"
        if any(normalize_text(v) for v in other_values):
            reason = "Placeholder row: all fields contain N/A or equivalent"
        return None, {
            "source_sheet": source_sheet,
            "source_row": row_number,
            "reason": reason,
            "raw_incident_id": raw_incident_id,
            "raw_text_preview": _text_preview(raw_title, raw_description),
        }

    if _is_summary_row(" ".join(other_values)):
        return None, {
            "source_sheet": source_sheet,
            "source_row": row_number,
            "reason": "Summary row: appears to be a totals or count row",
            "raw_incident_id": raw_incident_id,
            "raw_text_preview": _text_preview(raw_title, raw_description),
        }

    title = clean_noise(raw_title)
    description_raw = clean_noise(raw_description)

    if not title and description_raw:
        title = summarize_description("", description_raw, max_sentences=1)
    if not description_raw and title:
        description_raw = title

    application = (
        _to_clean_str(row.get(mapping.application, "")) if mapping.application else ""
    )
    environment_raw = (
        _to_clean_str(row.get(mapping.environment, "")) if mapping.environment else ""
    )
    category_raw = (
        _to_clean_str(row.get(mapping.category, "")) if mapping.category else ""
    )
    status = _to_clean_str(row.get(mapping.status, "")) if mapping.status else ""
    assignment_group = (
        _to_clean_str(row.get(mapping.assignment_group, ""))
        if mapping.assignment_group
        else ""
    )
    resolution = (
        _to_clean_str(row.get(mapping.resolution, "")) if mapping.resolution else ""
    )

    if not title and not description_raw and not resolution:
        return None, {
            "source_sheet": source_sheet,
            "source_row": row_number,
            "reason": "Insufficient content: ticket text is too generic",
            "raw_incident_id": raw_incident_id,
            "raw_text_preview": _text_preview(raw_title, raw_description),
        }

    correct_ko_values = split_ko_values(
        _to_clean_str(row.get(mapping.correct_ko, "")) if mapping.correct_ko else ""
    )
    wrong_ko_values = split_ko_values(
        _to_clean_str(row.get(mapping.wrong_ko, "")) if mapping.wrong_ko else ""
    )
    ko_id_set = {k for k in correct_ko_values + wrong_ko_values if k}

    notes: list[str] = []
    if fallback_description_column:
        notes.append("description used alternate text column")

    description_no_ko = strip_ko_ids(description_raw, ko_id_set)
    if description_no_ko != description_raw and description_no_ko:
        notes.append("KO text removed from description before building ticket_text")

    description_no_sop, was_truncated = strip_sop_content(description_no_ko)
    if was_truncated:
        notes.append("description truncated due to embedded SOP content")

    description = dedupe_sentences(description_no_sop)
    resolution = dedupe_sentences(strip_ko_ids(clean_noise(resolution), ko_id_set))
    title = dedupe_sentences(strip_ko_ids(title, ko_id_set))

    context = normalize_text(
        " ".join([title, description, application, environment_raw, category_raw, resolution])
    )

    environment = normalize_environment(environment_raw, context)
    if not environment_raw and environment:
        notes.append("environment inferred from description keyword")

    category = categorize_ticket(category_raw, context)

    incident_id = raw_incident_id
    generated_id = False
    if not incident_id:
        incident_id = f"GEN_{_sanitize_for_id(source_file)}_{_sanitize_for_id(source_sheet)}_row{row_number}"
        generated_id = True
        notes.append("generated incident_id from source file and row number")

    ticket_text = build_structured_ticket_text(
        title=title,
        description=description,
        application=application,
        environment=environment,
        category=category,
        resolution=resolution,
    )
    ticket_text = dedupe_sentences(ticket_text)
    ticket_text = strip_ko_ids(ticket_text, ko_id_set)

    if not ticket_text or is_generic_short_text(ticket_text):
        return None, {
            "source_sheet": source_sheet,
            "source_row": row_number,
            "reason": "Insufficient content: ticket text is too generic",
            "raw_incident_id": raw_incident_id,
            "raw_text_preview": _text_preview(raw_title, raw_description),
        }

    had_inference = (not environment_raw and bool(environment)) or (
        not category_raw and bool(category)
    )
    confidence = score_normalization_confidence(
        incident_id_provided=not generated_id,
        title=title,
        description=description,
        application=application,
        environment=environment,
        category=category,
        ticket_text=ticket_text,
        had_stripping=was_truncated or (description_no_ko != description_raw),
        had_inference=had_inference,
    )

    ticket = Ticket(
        incident_id=incident_id,
        generated_id=generated_id,
        title=title,
        description=description,
        application=application,
        environment=environment,
        category=category,
        status=status,
        assignment_group=assignment_group,
        resolution=resolution,
        correct_ko=", ".join(correct_ko_values),
        wrong_ko=", ".join(wrong_ko_values),
        correct_ko_text="",
        wrong_ko_text="",
        ticket_text=ticket_text,
        source_file=source_file,
        source_sheet=source_sheet,
        source_row=row_number,
        normalization_confidence=confidence,
        normalization_notes=notes,
    )

    return ticket, None


def _process_sheet(
    df: pd.DataFrame,
    source_file: str,
    source_sheet: str,
) -> tuple[list[Ticket], list[dict], ColumnMapping]:
    headers = [str(col) for col in df.columns]
    samples = df.head(5).fillna("").to_dict(orient="records")
    mapping = detect_columns(headers, samples)

    tickets: list[Ticket] = []
    rejected: list[dict] = []

    for idx, row in df.iterrows():
        source_row = idx + 2
        ticket, reject = _normalize_row(
            row=row,
            row_number=source_row,
            source_file=source_file,
            source_sheet=source_sheet,
            mapping=mapping,
        )
        if reject is not None:
            rejected.append(reject)
            continue
        if ticket is not None:
            tickets.append(ticket)

    return tickets, rejected, mapping


def _deduplicate_tickets(
    tickets: list[Ticket],
) -> tuple[list[Ticket], list[dict]]:
    deduped: list[Ticket] = []
    rejected: list[dict] = []
    seen: dict[tuple[str, str], int] = {}

    for ticket in tickets:
        signature = (
            ticket.incident_id.strip().lower(),
            normalize_text(ticket.ticket_text).lower(),
        )
        if signature in seen:
            rejected.append(
                {
                    "source_sheet": ticket.source_sheet,
                    "source_row": ticket.source_row,
                    "reason": f"Duplicate row: same incident_id and text as row {seen[signature]}",
                    "raw_incident_id": ticket.incident_id,
                    "raw_text_preview": _text_preview(ticket.title, ticket.description),
                }
            )
            continue
        seen[signature] = ticket.source_row
        deduped.append(ticket)

    return deduped, rejected


def _compute_stats(
    source_file: str,
    total_rows_read: int,
    sheets_processed: int,
    sheets_skipped: int,
    tickets: list[Ticket],
    rejected_rows: list[dict],
) -> dict:
    clustering_count = sum(1 for t in tickets if t.ticket_text)
    generated_id_count = sum(1 for t in tickets if t.generated_id)
    high = sum(1 for t in tickets if t.normalization_confidence == "high")
    medium = sum(1 for t in tickets if t.normalization_confidence == "medium")
    low = sum(1 for t in tickets if t.normalization_confidence == "low")
    ko_linked_count = sum(1 for t in tickets if t.correct_ko)
    tickets_with_multi_ko = sum(1 for t in tickets if "," in t.correct_ko)

    avg_words = 0
    if tickets:
        avg_words = round(
            sum(_word_count(t.ticket_text) for t in tickets) / len(tickets), 2
        )

    return {
        "source_file": source_file,
        "total_rows_read": total_rows_read,
        "sheets_processed": sheets_processed,
        "sheets_skipped": sheets_skipped,
        "normalized_ticket_count": len(tickets),
        "clustering_input_count": clustering_count,
        "rejected_row_count": len(rejected_rows),
        "generated_id_count": generated_id_count,
        "high_confidence_count": high,
        "medium_confidence_count": medium,
        "low_confidence_count": low,
        "ko_linked_count": ko_linked_count,
        "tickets_with_multi_ko": tickets_with_multi_ko,
        "avg_ticket_text_word_count": avg_words,
    }


def _strip_batch_ko_ids_from_tickets(tickets: list[Ticket]) -> None:
    ko_ids: set[str] = set()
    for ticket in tickets:
        ko_ids.update(split_ko_values(ticket.correct_ko))
        ko_ids.update(split_ko_values(ticket.wrong_ko))

    if not ko_ids:
        return

    for ticket in tickets:
        ticket.title = strip_ko_ids(ticket.title, ko_ids)
        ticket.description = strip_ko_ids(ticket.description, ko_ids)
        ticket.resolution = strip_ko_ids(ticket.resolution, ko_ids)
        ticket.ticket_text = strip_ko_ids(ticket.ticket_text, ko_ids)


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------

def process_ticket_file(file_path: str) -> dict:
    """
    Parse .xlsx / .xls / .csv → clean, deduplicated, normalised Ticket list.

    Returns:
        normalized_tickets  — list[dict]  (Ticket.model_dump())
        clustering_input    — list[dict]  (incident_id + ticket_text only)
        rejected_rows       — list[dict]  (rows skipped + reason)
        stats               — dict
        column_mapping      — dict
        ko_evaluation       — dict  (correct_ko_groups)
    """
    source_file = _normalized_source_file(file_path)
    suffix = Path(file_path).suffix.lower()

    if suffix == ".csv":
        sheet_name, df = read_csv_sheet(file_path)
        sheets: dict[str, pd.DataFrame] = {sheet_name: df}
    elif suffix in {".xlsx", ".xls"}:
        sheets = read_excel_sheets(file_path)
    else:
        raise ValueError("Unsupported file type. Use .xlsx, .xls, or .csv")

    total_rows_read = 0
    sheets_processed = 0
    sheets_skipped = 0
    all_tickets: list[Ticket] = []
    rejected_rows: list[dict] = []
    mapping_by_sheet: dict[str, ColumnMapping] = {}

    for sheet_name, df in sheets.items():
        if df.empty:
            sheets_skipped += 1
            continue

        total_rows_read += len(df)
        headers = [str(col) for col in df.columns]
        samples = df.head(5).fillna("").to_dict(orient="records")

        if _sheet_is_reference(sheet_name, headers, samples, len(df)):
            sheets_skipped += 1
            continue

        tickets, rejected, mapping = _process_sheet(df, source_file, sheet_name)
        all_tickets.extend(tickets)
        rejected_rows.extend(rejected)
        mapping_by_sheet[sheet_name] = mapping
        sheets_processed += 1

    deduped_tickets, dedup_rejects = _deduplicate_tickets(all_tickets)
    rejected_rows.extend(dedup_rejects)
    _strip_batch_ko_ids_from_tickets(deduped_tickets)

    ko_groups: dict[str, list[str]] = {}
    for ticket in deduped_tickets:
        if not ticket.correct_ko:
            continue
        for ko in split_ko_values(ticket.correct_ko):
            ko_groups.setdefault(ko, []).append(ticket.incident_id)

    clustering_input = [
        {"incident_id": t.incident_id, "ticket_text": t.ticket_text}
        for t in deduped_tickets
        if t.ticket_text
    ]

    selected_mapping = (
        mapping_by_sheet[next(iter(mapping_by_sheet))]
        if mapping_by_sheet
        else ColumnMapping()
    )

    stats = _compute_stats(
        source_file=source_file,
        total_rows_read=total_rows_read,
        sheets_processed=sheets_processed,
        sheets_skipped=sheets_skipped,
        tickets=deduped_tickets,
        rejected_rows=rejected_rows,
    )

    return {
        "normalized_tickets": [t.model_dump() for t in deduped_tickets],
        "clustering_input": clustering_input,
        "rejected_rows": rejected_rows,
        "stats": stats,
        "column_mapping": {
            "incident_id": selected_mapping.incident_id,
            "title": selected_mapping.title,
            "description": selected_mapping.description,
            "application": selected_mapping.application,
            "environment": selected_mapping.environment,
            "category": selected_mapping.category,
            "status": selected_mapping.status,
            "assignment_group": selected_mapping.assignment_group,
            "resolution": selected_mapping.resolution,
            "correct_ko": selected_mapping.correct_ko,
            "wrong_ko": selected_mapping.wrong_ko,
            "correct_ko_text": selected_mapping.correct_ko_text,
            "wrong_ko_text": selected_mapping.wrong_ko_text,
        },
        "ko_evaluation": {
            "correct_ko_groups": ko_groups,
        },
    }


def infer_normalization_schema(file_path: str) -> dict:
    """Detect columns only — no row processing."""
    suffix = Path(file_path).suffix.lower()

    if suffix == ".csv":
        raw_df = read_csv(file_path)
    elif suffix in {".xlsx", ".xls"}:
        raw_df = read_excel(file_path)
    else:
        raise ValueError("Unsupported file type. Use .xlsx, .xls, or .csv")

    headers = [str(col) for col in raw_df.columns]
    samples = raw_df.head(5).fillna("").to_dict(orient="records")
    return build_normalization_schema(headers, samples)
