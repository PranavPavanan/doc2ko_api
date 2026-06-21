from __future__ import annotations

import re

import pandas as pd

from .models import ColumnMapping


_GREETING_RE = re.compile(
    r"^\s*(dear|hi|hello|good\s+morning|good\s+afternoon|good\s+evening)\b",
    flags=re.IGNORECASE,
)
_CLOSING_RE = re.compile(
    r"^\s*(thanks|regards|best\s+regards|sincerely|yours\s+truly)\b",
    flags=re.IGNORECASE,
)
_FORWARD_HEADER_RE = re.compile(
    r"^\s*(from:|sent:|to:|cc:|subject:)\s*",
    flags=re.IGNORECASE,
)
_DISCLAIMER_RE = re.compile(
    r"(this\s+email\s+is\s+confidential|disclaimer)",
    flags=re.IGNORECASE,
)


def _as_text(value: object) -> str:
    if value is None:
        return ""
    text = str(value).replace("_x000D_", " ")
    return "" if text.strip().lower() == "nan" else text


def remove_boilerplate(text: str) -> str:
    lines = text.splitlines()
    kept: list[str] = []
    skip_until = -1

    for idx, raw_line in enumerate(lines):
        if idx <= skip_until:
            continue

        line = raw_line.strip()
        if _GREETING_RE.match(line):
            continue
        if _FORWARD_HEADER_RE.match(line):
            continue
        if _DISCLAIMER_RE.search(line):
            continue
        if _CLOSING_RE.match(line):
            skip_until = idx + 5
            continue

        kept.append(raw_line)

    cleaned = "\n".join(kept)
    cleaned = re.sub(r"\n\s*\n\s*\n+", "\n\n", cleaned)
    return cleaned.strip()


def _clean_field(value: object) -> str:
    text = remove_boilerplate(_as_text(value)).strip()
    text = re.sub(r"(?:\s|\b)(?:na\s+na|na)\s*$", "", text, flags=re.IGNORECASE)
    return text.strip()


def _should_skip_column_in_ticket_text(column: str, mapping: ColumnMapping) -> bool:
    if column in {mapping.correct_ko_text, mapping.wrong_ko_text}:
        return True

    normalized = column.strip().lower().replace("-", " ").replace("_", " ")
    return normalized in {"correct ko text", "wrong ko text", "ko text"}


def build_ticket_text(row: pd.Series, mapping: ColumnMapping, all_columns: list[str]) -> str:
    parts: list[str] = []

    if mapping.fallback_concat:
        for col in all_columns:
            if _should_skip_column_in_ticket_text(col, mapping):
                continue
            value = _clean_field(row.get(col, ""))
            if value:
                parts.append(f"{col}: {value}")
    else:
        ordered_fields = [mapping.short_desc, mapping.long_desc, mapping.resolution]
        for col in ordered_fields:
            if not col:
                continue
            if _should_skip_column_in_ticket_text(col, mapping):
                continue
            value = _clean_field(row.get(col, ""))
            if value:
                parts.append(value)

    if mapping.correct_ko:
        ko_value = _clean_field(row.get(mapping.correct_ko, ""))
        if ko_value:
            parts.append(ko_value)
            parts.append(ko_value)

    final_text = "\n\n".join(parts).strip()
    final_text = re.sub(r"\s+", " ", final_text)
    return final_text.strip()
