from __future__ import annotations

import re
from typing import Iterable

from rapidfuzz import fuzz

from .models import ColumnMapping


SYNONYMS: dict[str, list[str]] = {
    "incident_id": [
        "incident id",
        "incident number",
        "incident_id",
        "id",
        "record id",
        "record_id",
        "ticket id",
        "ticket number",
        "ticket_id",
        "number",
        "task id",
        "case id",
        "request id",
        "ritm",
        "inc",
        "reference",
        "ref",
    ],
    "title": [
        "short description",
        "short desc",
        "short_desc",
        "summary",
        "title",
        "subject",
        "brief",
        "issue",
        "problem statement",
        "incident title",
        "inc_desc",
    ],
    "description": [
        "long description",
        "description",
        "long_desc",
        "details",
        "comments",
        "work notes",
        "activity details",
        "notes",
        "body",
        "narrative",
        "inc_text",
    ],
    "application": [
        "application",
        "app",
        "app name",
        "app_name",
        "service",
        "tool",
        "module",
        "product",
        "system",
    ],
    "environment": [
        "environment",
        "env",
        "instance",
        "server",
        "stage",
        "region",
        "system type",
    ],
    "category": [
        "category",
        "type",
        "issue type",
        "sub category",
        "sub-category",
        "classification",
        "ticket type",
    ],
    "status": [
        "status",
        "state",
        "ticket status",
        "resolution status",
    ],
    "assignment_group": [
        "assignment group",
        "assigned group",
        "assigned_group",
        "support group",
        "resolver group",
        "queue",
        "team",
    ],
    "resolution": [
        "resolution",
        "solution",
        "fix",
        "close notes",
        "closing notes",
        "resolution notes",
        "workaround",
    ],
    "correct_ko": [
        "correct ko",
        "correct_ko",
        "correct ko id",
        "correct_ko_id",
        "actual ko",
        "expected ko",
        "final ko",
        "validated ko",
    ],
    "wrong_ko": [
        "wrong ko",
        "wrong_ko",
        "wrong ko (astra proposed)",
        "proposed ko",
        "predicted ko",
        "recommended ko",
        "system ko",
        "wrong ko id",
        "wrong_ko_id",
    ],
    "correct_ko_text": [
        "correct ko text",
        "correct_ko_text",
        "correct ko_text",
        "correct_ko text",
        "correct_ko_text_full",
        "correct_ko details",
        "correct_ko_desc",
    ],
    "wrong_ko_text": [
        "wrong ko text",
        "wrong_ko_text",
        "wrong ko_text",
        "wrong_ko text",
        "ko_text",
    ],
}

ID_VALUE_RE = re.compile(
    r"^(?:[a-z]{2,12}[-_]?\d{2,}|\d{4,}|[a-z]{2,}\d+[a-z0-9\-_]*)$",
    flags=re.IGNORECASE,
)


def _normalize(text: str) -> str:
    value = str(text or "").strip().lower()
    value = re.sub(r"[_\-]+", " ", value)
    value = re.sub(r"\s+", " ", value)
    return value


def _sample_values(samples: list[dict], header: str) -> list[str]:
    values: list[str] = []
    for row in samples:
        value = str(row.get(header, "") or "").strip()
        if value:
            values.append(value)
    return values


def _unique_ratio(values: Iterable[str]) -> float:
    entries = [v for v in values if v]
    if not entries:
        return 0.0
    return len(set(entries)) / len(entries)


def _id_like_ratio(values: Iterable[str]) -> float:
    entries = [v for v in values if v]
    if not entries:
        return 0.0
    matches = sum(1 for value in entries if ID_VALUE_RE.match(value.strip()))
    return matches / len(entries)


def _avg_len(values: Iterable[str]) -> float:
    entries = [v for v in values if v]
    if not entries:
        return 0.0
    return sum(len(v) for v in entries) / len(entries)


def _is_ticket_text_candidate(header: str) -> bool:
    normalized = _normalize(header)
    excluded_tokens = [
        "incident",
        " id",
        "number",
        "status",
        "state",
        "assigned group",
        "assignment group",
        "support group",
        "resolver group",
        "app name",
        "application",
        "correct ko",
        "wrong ko",
        "ko text",
        "kb text",
        "sop text",
    ]
    return not any(token in f" {normalized}" for token in excluded_tokens)


def _score_with_samples(field: str, header: str, samples: list[dict]) -> float:
    values = _sample_values(samples, header)
    if not values:
        return 0.0

    avg_len = _avg_len(values)
    uniq = _unique_ratio(values)
    id_ratio = _id_like_ratio(values)

    if field == "incident_id":
        return (id_ratio * 0.7) + (uniq * 0.3)
    if field == "title":
        if avg_len == 0:
            return 0.0
        # Titles are usually concise but not ID-like.
        len_score = 1.0 if 8 <= avg_len <= 200 else 0.3
        return (len_score * 0.7) + ((1.0 - id_ratio) * 0.3)
    if field == "description":
        # Descriptions tend to be longer than titles.
        return 1.0 if avg_len >= 40 else max(0.0, avg_len / 40.0)

    return 0.5


def detect_columns(headers: list[str], samples: list[dict]) -> ColumnMapping:
    """Detect canonical columns using header synonyms and sample-value heuristics."""

    mapping = ColumnMapping()
    normalized_headers = {h: _normalize(h) for h in headers}
    assigned_headers: set[str] = set()

    for field, options in SYNONYMS.items():
        norm_options = [_normalize(opt) for opt in options]

        for header, normalized in normalized_headers.items():
            if header in assigned_headers:
                continue
            if normalized in norm_options:
                setattr(mapping, field, header)
                assigned_headers.add(header)
                break

        if getattr(mapping, field) is not None:
            continue

        best_header = None
        best_score = -1.0
        for header, normalized in normalized_headers.items():
            if header in assigned_headers:
                continue
            name_score = max(fuzz.ratio(normalized, candidate) for candidate in norm_options)
            if samples:
                sample_score = _score_with_samples(field, header, samples) * 100.0
                score = (name_score * 0.75) + (sample_score * 0.25)
            else:
                score = name_score
            if score > best_score:
                best_score = score
                best_header = header

        if best_header is not None and best_score >= 77:
            setattr(mapping, field, best_header)
            assigned_headers.add(best_header)

    if mapping.description is None:
        best_text_header = None
        best_text_len = 0.0
        for header in headers:
            if header in assigned_headers or not _is_ticket_text_candidate(header):
                continue
            avg_length = _avg_len(_sample_values(samples, header))
            if avg_length > best_text_len:
                best_text_len = avg_length
                best_text_header = header

        if best_text_header is not None and best_text_len >= 30:
            mapping.description = best_text_header
            assigned_headers.add(best_text_header)

    if mapping.title is None and mapping.description is None:
        mapping.fallback_concat = True

    return mapping


def build_normalization_schema(headers: list[str], samples: list[dict]) -> dict:
    """Build canonical mapping + metadata used to normalize ticket datasets."""
    mapping = detect_columns(headers, samples)

    selected = {
        v
        for v in [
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
        ]
        if v
    }

    ignore_columns = [h for h in headers if h not in selected]

    multi_value_columns: list[dict] = []
    for header in headers:
        values = [str(row.get(header, "") or "") for row in samples]
        sample_text = " \n ".join(values).lower()
        contains: list[str] = []

        if not sample_text.strip():
            continue
        if "wrong ko" in sample_text and "text" in sample_text:
            contains.append("wrong_ko_text")
        if "correct_ko_text" in sample_text or (
            "correct ko" in sample_text and "text" in sample_text
        ):
            contains.append("correct_ko_text")
        if "incident" in sample_text or "error" in sample_text or "issue" in sample_text:
            contains.append("incident_text")

        if len(contains) >= 2:
            multi_value_columns.append({"column": header, "contains": sorted(set(contains))})

    mapped_count = len(selected)
    if mapped_count >= 8:
        confidence = "high"
    elif mapped_count >= 5:
        confidence = "medium"
    else:
        confidence = "low"

    notes = "Mapped canonical fields from detected headers."
    if multi_value_columns:
        notes = (
            "Some source columns contain multiple information blocks; "
            "see multi_value_columns."
        )

    return {
        "column_mapping": {
            "incident_id": mapping.incident_id,
            "title": mapping.title,
            "description": mapping.description,
            "application": mapping.application,
            "environment": mapping.environment,
            "category": mapping.category,
            "status": mapping.status,
            "assignment_group": mapping.assignment_group,
            "resolution": mapping.resolution,
            "correct_ko": mapping.correct_ko,
            "wrong_ko": mapping.wrong_ko,
            "correct_ko_text": mapping.correct_ko_text,
            "wrong_ko_text": mapping.wrong_ko_text,
        },
        "ignore_columns": ignore_columns,
        "multi_value_columns": multi_value_columns,
        "confidence": confidence,
        "notes": notes,
    }
