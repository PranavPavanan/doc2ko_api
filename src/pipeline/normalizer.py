from __future__ import annotations

import re

_WHITESPACE_RE = re.compile(r"\s+")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")

PLACEHOLDERS = {
    "",
    "na",
    "n/a",
    "none",
    "null",
    "-",
    "blank",
    "tbd",
    "nan",
}

GENERIC_TICKET_TEXT = {
    "test",
    "na",
    "inc_text",
    "description",
    "check",
}

ENV_MAP = {
    "production": "Production",
    "prod": "Production",
    "p1": "Production",
    "prd": "Production",
    "qa": "QA",
    "quality assurance": "QA",
    "uat": "UAT",
    "user acceptance": "UAT",
    "dev": "DEV",
    "development": "DEV",
    "d1": "DEV",
    "test": "Test",
    "testing": "Test",
}

PREFERRED_CATEGORY_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b(login|log in|signin|sign in|password|credential)\b", re.I), "Password / Login Issue"),
    (re.compile(r"\b(access|permission|role|entitle|provision|onboard)\b", re.I), "Access Provisioning"),
    (re.compile(r"\b(batch|appworx|scheduler|job\s+failed|monitoring)\b", re.I), "Batch Job Monitoring"),
    (re.compile(r"\b(interface|integration|api\s+failure|edi)\b", re.I), "Interface Failure"),
    (re.compile(r"\b(invoice|billing|bill run)\b", re.I), "Billing / Invoice Issue"),
    (re.compile(r"\b(pricing|price date|pricing date)\b", re.I), "Pricing Issue"),
    (re.compile(r"\b(schedule line|delivery date|delivery)\b", re.I), "Schedule Line / Delivery Issue"),
    (re.compile(r"\b(report|download|extract|export)\b", re.I), "Report / Download Issue"),
    (re.compile(r"\b(vendor|payment|payable|remittance)\b", re.I), "Vendor / Payment Issue"),
    (re.compile(r"\b(leave|pto|balance)\b", re.I), "Leave / PTO Balance Issue"),
    (re.compile(r"\b(performance document|performance doc)\b", re.I), "Performance Document Issue"),
    (re.compile(r"\b(mismatch|out of sync|sync issue|recon)\b", re.I), "Data Mismatch / Sync Issue"),
    (re.compile(r"\b(configuration|config change|setup change)\b", re.I), "Configuration Change"),
    (re.compile(r"\bfolder\s+changes?\b", re.I), "Configuration Change"),
    (re.compile(r"\b(datafix|data fix|prod fix|production fix)\b", re.I), "Production Datafix"),
    (re.compile(r"\b(ppm).*\b(line clearing)\b", re.I), "PPM Line Clearing"),
    (re.compile(r"\b(ppm).*\b(lock removal|unlock)\b", re.I), "PPM Lock Removal"),
    (re.compile(r"\b(appworx).*\b(exception update)\b", re.I), "AppWorx Exception Update"),
    (re.compile(r"\b(concurrent program).*\b(disable|disabled)\b", re.I), "Concurrent Program Disable"),
]

GENERIC_CATEGORY_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b(access request|grant access)\b", re.I), "Access Request"),
    (re.compile(r"\b(deploy|release|go live)\b", re.I), "Deployment / Release"),
    (re.compile(r"\b(performance|slow|latency|timeout)\b", re.I), "Performance Issue"),
    (re.compile(r"\b(service request|request)\b", re.I), "Service Request"),
    (re.compile(r"\b(incident|issue|error|failed|failure|exception|cannot|unable)\b", re.I), "Incident / Issue"),
]

KO_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\-_]{1,39}$")


def normalize_text(value: str) -> str:
    text = str(value or "").replace("_x000D_", " ")
    text = _WHITESPACE_RE.sub(" ", text)
    return text.strip()


def is_placeholder(value: str) -> bool:
    return normalize_text(value).lower() in PLACEHOLDERS


def is_generic_short_text(value: str) -> bool:
    text = normalize_text(value).lower().strip(" .")
    if not text:
        return True
    if text in GENERIC_TICKET_TEXT:
        return True
    return len(text) <= 5 and text.isalpha()


def clean_noise(text: str) -> str:
    cleaned = normalize_text(text)
    if not cleaned:
        return ""

    # Remove common note and signature artifacts.
    cleaned = re.sub(r"\b(?:from|sent|to|cc|subject):[^.\n]*", " ", cleaned, flags=re.I)
    cleaned = re.sub(r"\b(?:regards|best regards|thanks|thank you),?\b.*$", " ", cleaned, flags=re.I)
    cleaned = re.sub(r"\b(?:attachment|attached|attachments):?[^.\n]*", " ", cleaned, flags=re.I)
    cleaned = re.sub(r"\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\s+\d{1,2}:\d{2}(?::\d{2})?\b", " ", cleaned)
    cleaned = re.sub(r"\b(work notes?|activity details?)\s*[:|-]", " ", cleaned, flags=re.I)
    cleaned = normalize_text(cleaned)

    return cleaned


def dedupe_sentences(text: str) -> str:
    parts = [normalize_text(p) for p in _SENTENCE_SPLIT_RE.split(text) if normalize_text(p)]
    seen: set[str] = set()
    selected: list[str] = []
    for part in parts:
        key = part.lower()
        if key in seen:
            continue
        seen.add(key)
        selected.append(part)
    return normalize_text(" ".join(selected))


def strip_ko_ids(text: str, ko_ids: set[str]) -> str:
    cleaned = text
    for ko in sorted(ko_ids, key=len, reverse=True):
        if not ko:
            continue
        cleaned = re.sub(re.escape(ko), " ", cleaned, flags=re.I)
    return normalize_text(cleaned)


def strip_sop_content(text: str) -> tuple[str, bool]:
    words = normalize_text(text).split()
    if not words:
        return "", False

    lower = text.lower()
    has_sop_signal = bool(
        re.search(r"\b(?:step\s*\d+|procedure|runbook|kb article|sop|follow below steps)\b", lower)
    )

    if len(words) > 400 and has_sop_signal:
        truncated = " ".join(words[:220]).strip()
        return truncated, True

    return text, False


def split_ko_values(raw_value: str) -> list[str]:
    if not raw_value:
        return []

    pieces = re.split(r"[\n,;|]+", str(raw_value))
    result: list[str] = []
    seen: set[str] = set()

    for piece in pieces:
        candidate = normalize_text(piece)
        if not candidate:
            continue
        if " " in candidate:
            continue
        if not KO_TOKEN_RE.match(candidate):
            continue
        key = candidate.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(candidate)

    return result


def normalize_environment(explicit_environment: str, context: str) -> str:
    explicit = normalize_text(explicit_environment)
    if explicit:
        lower = explicit.lower()
        for token, normalized in ENV_MAP.items():
            if token in lower:
                return normalized
        return explicit

    lower_context = normalize_text(context).lower()
    for token, normalized in ENV_MAP.items():
        if re.search(rf"\b{re.escape(token)}\b", lower_context):
            return normalized
    return ""


def categorize_ticket(explicit_category: str, context: str) -> str:
    explicit = normalize_text(explicit_category)
    if explicit:
        return explicit

    text = normalize_text(context)

    for pattern, category in PREFERRED_CATEGORY_PATTERNS:
        if pattern.search(text):
            return category

    for pattern, category in GENERIC_CATEGORY_PATTERNS:
        if pattern.search(text):
            return category

    return "Incident / Issue"


def summarize_description(title: str, description: str, max_sentences: int = 4) -> str:
    source = normalize_text(description) or normalize_text(title)
    if not source:
        return ""

    pieces = [normalize_text(p) for p in _SENTENCE_SPLIT_RE.split(source)]
    selected: list[str] = []
    seen: set[str] = set()

    for piece in pieces:
        if not piece:
            continue
        key = piece.lower()
        if key in seen:
            continue
        seen.add(key)
        selected.append(piece)
        if len(selected) >= max_sentences:
            break

    return normalize_text(" ".join(selected))


def build_structured_ticket_text(
    title: str,
    description: str,
    application: str,
    environment: str,
    category: str,
    resolution: str,
) -> str:
    parts: list[str] = []

    if title:
        parts.append(f"Title: {title}")
    if description:
        parts.append(f"Description: {description}")
    if application:
        parts.append(f"Application: {application}")
    if environment:
        parts.append(f"Environment: {environment}")
    if category:
        parts.append(f"Category: {category}")
    if resolution:
        parts.append(f"Resolution: {resolution}")

    return normalize_text(" ".join(parts))


def score_normalization_confidence(
    incident_id_provided: bool,
    title: str,
    description: str,
    application: str,
    environment: str,
    category: str,
    ticket_text: str,
    had_stripping: bool,
    had_inference: bool,
) -> str:
    words = len(ticket_text.split())

    if (
        incident_id_provided
        and title
        and description
        and words > 20
        and not had_stripping
        and not had_inference
    ):
        return "high"

    if words < 8 or (not title and not description):
        return "low"

    return "medium"
