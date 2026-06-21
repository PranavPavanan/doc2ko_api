import json
import math
import re
import time
from typing import Dict, List, Any, Set, Tuple, Optional

try:
    from langchain_core.messages import HumanMessage
except ImportError:
    from langchain.schema import HumanMessage


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

ANCHOR_ID_PATTERN = r"^A\d{3}$"
LIST_RESPONSE_KEYS = {"anchors", "new_anchors", "assignments", "final_anchors"}

# Regex that matches placeholder / invalid anchor names produced by the LLM.
# Any anchor whose name matches this pattern is discarded before it enters
# the registry — it signals the LLM failed to classify the ticket properly.
_PLACEHOLDER_NAME_RE = re.compile(
    r"^\s*("
    r"new(:\s*\d+)?"           # NEW, NEW:1, NEW: 2 …
    r"|misc(ellaneous)?"        # Misc, Miscellaneous
    r"|other"
    r"|unknown"
    r"|general"                 # bare "General" without context
    r"|placeholder"
    r"|tbd"
    r"|n/?a"
    r"|unclassified"
    r"|undefined"
    r"|uncategorized"
    r")\s*$",
    re.IGNORECASE,
)

# Anchor names that are catch-all by suffix (e.g. "SAP Issue", "Payment Error").
# A valid anchor must include a specific failure type beyond these banned suffixes.
_CATCHALL_SUFFIX_RE = re.compile(
    r"\s+(issue|error|problem|incident|bug|ticket|case|request)s?\s*$",
    re.IGNORECASE,
)


def _is_placeholder_anchor_name(name: str) -> bool:
    """Return True when *name* is an invalid/placeholder label the LLM emitted.

    We also reject completely empty names and names shorter than 4 chars
    (they cannot possibly describe a business domain meaningfully).
    Also rejects names that are only a catch-all suffix (e.g. 'SAP Issue',
    'Payment Error') without a qualifying failure-type qualifier beyond it.
    """
    if not name or len(name.strip()) < 4:
        return True
    if bool(_PLACEHOLDER_NAME_RE.match(name.strip())):
        return True
    # Reject names whose ENTIRE value is "<anything> Issue/Error/Problem".
    # A valid anchor must include a specific failure type (Not Posting,
    # Duplicate Entry, Sync Failure, etc.) not just a catch-all suffix.
    if bool(_CATCHALL_SUFFIX_RE.search(name.strip())):
        stripped = _CATCHALL_SUFFIX_RE.sub("", name.strip()).strip()
        # Allow it only when the prefix itself already encodes a failure type
        # (heuristic: contains at least one verb-like word such as
        # Not/Missing/Failed/Duplicate/Mismatch/Stuck/Rejected).
        _FAILURE_VERB_RE = re.compile(
            r"\b(not|missing|fail(ed|ure)?|duplicate|mismatch|stuck|rejected|"
            r"blocked|incorrect|invalid|corrupt|lost|wrong|unauthorized|denied|"
            r"broken|timeout|crash|hang|overflow|exceeded|expired|locked)\b",
            re.IGNORECASE,
        )
        if stripped and not _FAILURE_VERB_RE.search(stripped):
            return True
    return False


def _filter_placeholder_anchors(
    anchors: List[Dict[str, str]],
    assignments: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, str]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Remove anchors with placeholder names from the registry.

    Returns
    -------
    (clean_anchors, clean_assignments, newly_unassigned)
        clean_anchors       : anchors with valid business names
        clean_assignments   : assignments updated to drop placeholder anchor refs
        newly_unassigned    : tickets that lost ALL anchor refs due to removal
    """
    removed_ids: Set[str] = {
        a["anchor_id"] for a in anchors
        if _is_placeholder_anchor_name(a.get("name", ""))
    }
    if not removed_ids:
        return anchors, assignments, []

    clean_anchors = [a for a in anchors if a["anchor_id"] not in removed_ids]
    valid_ids = {a["anchor_id"] for a in clean_anchors}

    clean_assignments: List[Dict[str, Any]] = []
    newly_unassigned: List[Dict[str, Any]] = []

    for asn in assignments:
        filtered_ids = [
            aid for aid in _extract_assignment_anchor_ids(asn)
            if aid in valid_ids
        ]
        if filtered_ids:
            clean_assignments.append({**asn, "anchor_ids": filtered_ids})
        else:
            newly_unassigned.append({
                "incident_id": str(asn.get("incident_id", "")).strip(),
                "needs_review": True,
                "reason": "All assigned anchors were placeholder/invalid names",
            })

    return clean_anchors, clean_assignments, newly_unassigned


# ---------------------------------------------------------------------------
# Basic utilities
# ---------------------------------------------------------------------------

def _chunks(items: List[Dict[str, Any]], size: int) -> List[List[Dict[str, Any]]]:
    return [items[i:i + size] for i in range(0, len(items), size)]


def _extract_json(text: str) -> Dict[str, Any]:
    text = str(text or "").strip()
    match = re.search(r"\{[\s\S]*\}", text)
    if not match:
        raise ValueError("No JSON object found in LLM response")
    return json.loads(match.group(0))


def _invoke_json(llm, prompt: str, retries: int = 3, base_sleep: int = 2) -> Dict[str, Any]:
    last_err = None

    for attempt in range(retries):
        try:
            raw = llm.invoke([HumanMessage(content=prompt)]).content
            return _extract_json(raw)
        except Exception as exc:
            last_err = exc
            if attempt < retries - 1:
                time.sleep(base_sleep * (2 ** attempt))

    raise RuntimeError(f"LLM clustering failed after {retries} attempts: {last_err}")


def _ticket_id(ticket: Dict[str, Any]) -> str:
    return str(ticket.get("incident_id", "")).strip() or str(ticket.get("id", "")).strip()


def _ticket_view(tickets: List[Dict[str, Any]], max_chars: int = 700) -> List[Dict[str, str]]:
    view = []

    for t in tickets:
        tid = _ticket_id(t)
        txt = str(t.get("ticket_text", "")).strip().replace("\n", " ")
        entry: Dict[str, str] = {"incident_id": tid, "ticket_text": txt[:max_chars]}

        assignment_group = str(t.get("assignment_group", "")).strip()
        if assignment_group:
            entry["assignment_group"] = assignment_group

        category = str(t.get("category", "")).strip()
        if category:
            entry["problem_statement"] = category

        view.append(entry)

    return view


def _dedupe_preserve_order(items: List[str]) -> List[str]:
    seen: Set[str] = set()
    out: List[str] = []

    for item in items:
        item = str(item).strip()
        if item and item not in seen:
            seen.add(item)
            out.append(item)

    return out


def _dedupe_input_tickets(tickets: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen: Set[str] = set()
    out: List[Dict[str, Any]] = []

    for t in tickets:
        tid = _ticket_id(t)
        if not tid:
            continue

        if tid not in seen:
            seen.add(tid)
            out.append(t)

    return out


def _validate_anchor_id_format(anchor_id: str) -> bool:
    return bool(re.match(ANCHOR_ID_PATTERN, str(anchor_id or "").strip()))


def _validate_all_anchor_ids(anchors: List[Dict[str, str]]) -> Tuple[bool, List[str]]:
    invalid = []

    for a in anchors:
        aid = str(a.get("anchor_id", "")).strip()
        if not _validate_anchor_id_format(aid):
            invalid.append(aid)

    return len(invalid) == 0, invalid


def _extract_assignment_anchor_ids(assignment: Dict[str, Any]) -> List[str]:
    if isinstance(assignment.get("anchor_ids"), list):
        return [str(x).strip() for x in assignment["anchor_ids"] if str(x).strip()]

    if assignment.get("anchor_id"):
        return [str(assignment["anchor_id"]).strip()]

    return []


# ---------------------------------------------------------------------------
# LLM response normalization
# ---------------------------------------------------------------------------

def _validate_and_normalize_llm_response(
    response: Dict[str, Any],
    expected_keys: List[str],
    context: str,
) -> Dict[str, Any]:
    normalized: Dict[str, Any] = {}

    for key in expected_keys:
        default_value = [] if key in LIST_RESPONSE_KEYS else {}
        normalized[key] = response.get(key, default_value)

    for key in LIST_RESPONSE_KEYS:
        if key in normalized and not isinstance(normalized[key], list):
            normalized[key] = []

    if "merge_map" in normalized and not isinstance(normalized["merge_map"], dict):
        normalized["merge_map"] = {}

    for list_key in ["anchors", "new_anchors", "final_anchors"]:
        if list_key in normalized:
            normalized[list_key] = [
                item for item in normalized[list_key]
                if isinstance(item, dict)
            ]

    if "assignments" in normalized:
        clean_assignments = []

        for asn in normalized["assignments"]:
            if not isinstance(asn, dict):
                continue

            if "anchor_id" in asn and "anchor_ids" not in asn:
                asn["anchor_ids"] = [asn["anchor_id"]]

            if not isinstance(asn.get("anchor_ids"), list):
                asn["anchor_ids"] = []

            if isinstance(asn.get("rationale"), str):
                asn["rationale"] = [asn["rationale"]]

            if not isinstance(asn.get("rationale"), list):
                asn["rationale"] = []

            clean_assignments.append(asn)

        normalized["assignments"] = clean_assignments

    return normalized


# ---------------------------------------------------------------------------
# Cluster threshold
# ---------------------------------------------------------------------------

def calculate_cluster_threshold(total_tickets: int) -> int:
    """Minimum cluster size to be retained. Clusters below this are dropped.

    Kept deliberately low (3) so that valid small clusters of 3-5 tickets
    are never discarded. Use a mild dynamic cap for very large datasets.
    """
    return max(3, min(5, int(total_tickets / 100)))


# ---------------------------------------------------------------------------
# Anchor cap calculation
# ---------------------------------------------------------------------------

def _calculate_total_anchor_cap(
    total_tickets: int,
    batch_size: int = 25,
    first_batch_code_limit: int = 20,
    growth_factor: int = 7,
    hard_cap: int = 1000,
) -> int:
    """Compute maximum total anchors allowed across all batches.

    New formula uses exponent 0.60 (was 0.75) and growth_factor 7 (was 30).
    Target density:
      100 tickets  → ~34 cap   (was 135)
      543 tickets  → ~62 cap   (was 361)
      1000 tickets → ~85 cap   (was 573)
      3000 tickets → ~157 cap  (was 1000-capped)
    """
    total_batches = math.ceil(total_tickets / batch_size)

    if total_batches <= 1:
        return first_batch_code_limit

    return min(
        hard_cap,
        first_batch_code_limit + math.ceil(growth_factor * (total_batches ** 0.60))
    )


def _allowed_new_anchors_for_batch(
    batch_number: int,
    current_anchor_count: int,
    total_anchor_cap: int,
    initial_new_anchor_limit: int = 15,
    decay_power: float = 0.50,
    min_late_batch_anchors: int = 2,
) -> int:
    """Per-batch new-anchor budget with faster decay.

    decay_power 0.50 (was 0.35) means later batches get fewer new anchors,
    strongly biasing the taxonomy toward reuse of early-established anchors.
    Sample budget with initial=15, power=0.50:
      Batch 2  → 11  Batch 5  → 7  Batch 10 → 5  Batch 22 → 4
    """
    remaining_capacity = total_anchor_cap - current_anchor_count

    if remaining_capacity <= 0:
        return 0

    if batch_number <= 1:
        return min(20, remaining_capacity)

    raw_allowed = math.ceil(initial_new_anchor_limit / (batch_number ** decay_power))

    return min(
        remaining_capacity,
        max(min_late_batch_anchors, raw_allowed)
    )


# ---------------------------------------------------------------------------
# Prompt builders
# ---------------------------------------------------------------------------

def _build_first_batch_prompt(tickets: List[Dict[str, Any]], max_anchors: int) -> str:
    payload = json.dumps(_ticket_view(tickets), ensure_ascii=False)

    return (
        "You are a senior ITSM incident management analyst.\n"
        "Your task: cluster tickets into anchors based on ROOT CAUSE and FAILURE TYPE.\n\n"

        "=== ANCHOR NAMING — MANDATORY ===\n"
        "Each anchor name MUST include:\n"
        "  1. Business Process (e.g., Goods Receipt, Vendor Payment, User Access)\n"
        "  2. Failure Type    (e.g., Not Posting, Sync Failure, Duplicate Entry, Mismatch)\n"
        "VALID   : 'Vendor Payment Duplicate Posting', 'Goods Receipt Not Posting'\n"
        "INVALID : 'Payment Issue', 'GR Error', 'Incident', 'SAP Problem'\n"
        "BANNED words as standalone or suffix: Issue, Error, Problem, Incident, General\n\n"

        "=== MATCHING RULES ===\n"
        "Assign a ticket to an anchor when BOTH of the following hold:\n"
        "  - FAILURE TYPE matches (mandatory — this is the primary criterion)\n"
        "  - ROOT CAUSE is similar (not required to be identical)\n"
        "Resolution similarity is NOT required for assignment.\n"
        "Allow reasonable grouping within the same failure category.\n"
        "If neither failure type nor root cause aligns → set anchor_ids=[], needs_review=true.\n"
        "DO NOT assign a ticket solely because it is in the same application.\n\n"

        "=== ANCHOR CREATION RULES ===\n"
        f"Create at most {max_anchors} anchors total.\n"
        "Create a NEW anchor when:\n"
        "  - The failure type is different from all existing anchors\n"
        "  - No existing anchor can honestly represent this root cause\n"
        "DO NOT create an anchor that would only ever match 1-2 tickets.\n"
        "DO NOT merge different failure types into one anchor.\n"
        "DO NOT create catch-all anchors.\n\n"

        "=== UNASSIGNED HANDLING ===\n"
        "needs_review=true is only for tickets that:\n"
        "  - Have truly unclear or insufficient information\n"
        "  - Have a failure type that does not align with ANY anchor\n"
        "Prefer assigning to the best-matching anchor over leaving unassigned.\n\n"

        "Return ONLY valid JSON with this exact schema:\n"
        "{\n"
        "  \"anchors\": [\n"
        "    {\n"
        "      \"temp_anchor_id\": \"TEMP:1\",\n"
        "      \"name\": \"<Business Process> <Failure Type>\",\n"
        "      \"problem_pattern\": \"...\",\n"
        "      \"resolution_pattern\": \"...\",\n"
        "      \"application_context\": \"...\"\n"
        "    }\n"
        "  ],\n"
        "  \"assignments\": [\n"
        "    {\n"
        "      \"incident_id\": \"...\",\n"
        "      \"anchor_ids\": [\"TEMP:1\"],\n"
        "      \"rationale\": [\"TEMP:1: root cause and failure type match because ...\"],\n"
        "      \"needs_review\": false,\n"
        "      \"reason\": \"\"\n"
        "    }\n"
        "  ]\n"
        "}\n\n"
        f"Tickets:\n{payload}"
    )


def _build_next_batch_prompt(
    anchors: List[Dict[str, str]],
    tickets: List[Dict[str, Any]],
    total_anchor_cap: int,
    allowed_new_anchors: int,
) -> str:
    anchor_payload = json.dumps(anchors, ensure_ascii=False)
    ticket_payload = json.dumps(_ticket_view(tickets), ensure_ascii=False)

    return (
        "You are a senior ITSM incident management analyst.\n"
        "Assign each new ticket to existing anchors, or create new ones only when justified.\n\n"

        "=== MATCHING RULES ===\n"
        "Assign to an existing anchor when BOTH of the following hold:\n"
        "  - FAILURE TYPE matches (mandatory — this is the primary criterion)\n"
        "  - ROOT CAUSE is similar (not required to be identical)\n"
        "Resolution similarity is NOT required for assignment.\n"
        "Allow reasonable grouping within the same failure category.\n"
        "If neither failure type nor root cause aligns with any anchor → set anchor_ids=[], needs_review=true.\n\n"

        "=== NEW ANCHOR RULES ===\n"
        f"You may create at most {allowed_new_anchors} new anchors (total cap: {total_anchor_cap}).\n"
        "Create a new anchor ONLY when:\n"
        "  - The failure type is genuinely different from ALL existing anchors\n"
        "  - No existing anchor can honestly cover this root cause\n"
        "New anchor names MUST follow: <Business Process> <Failure Type>\n"
        "BANNED: names ending in Issue / Error / Problem / Incident\n"
        "If no new anchor is warranted and no existing anchor matches → needs_review=true.\n\n"

        "=== UNASSIGNED HANDLING ===\n"
        "needs_review=true is only for tickets that:\n"
        "  - Have truly unclear or insufficient information\n"
        "  - Have a failure type that does not align with ANY existing anchor\n"
        "  - Have an exhausted anchor budget AND no existing anchor is a reasonable fit\n"
        "Prefer assigning to the best-matching anchor over leaving unassigned.\n\n"

        "Return ONLY valid JSON with this exact schema:\n"
        "{\n"
        "  \"new_anchors\": [\n"
        "    {\n"
        "      \"name\": \"<Business Process> <Failure Type>\",\n"
        "      \"problem_pattern\": \"...\",\n"
        "      \"resolution_pattern\": \"...\",\n"
        "      \"application_context\": \"...\"\n"
        "    }\n"
        "  ],\n"
        "  \"assignments\": [\n"
        "    {\n"
        "      \"incident_id\": \"...\",\n"
        "      \"anchor_ids\": [\"A001\", \"NEW:1\"],\n"
        "      \"rationale\": [\"A001: root cause + failure type match because ...\"],\n"
        "      \"needs_review\": false,\n"
        "      \"reason\": \"\"\n"
        "    }\n"
        "  ]\n"
        "}\n\n"
        f"Existing Anchors:\n{anchor_payload}\n\n"
        f"New Tickets:\n{ticket_payload}"
    )


def _build_rare_merge_prompt(
    rare_ticket: Dict[str, Any],
    candidate_anchors: List[Dict[str, str]],
) -> str:
    """Prompt to decide whether a RARE ticket can be merged into an existing anchor.

    Merging is STRICT: only allowed when both failure type AND business process
    clearly match. If unsure, the LLM must return null (no merge).
    """
    ticket_payload = json.dumps(_ticket_view([rare_ticket]), ensure_ascii=False)
    anchor_payload = json.dumps(
        [
            {
                "anchor_id": a["anchor_id"],
                "name": a.get("name", ""),
                "problem_pattern": a.get("problem_pattern", ""),
            }
            for a in candidate_anchors
        ],
        ensure_ascii=False,
    )

    return (
        "You are a senior ITSM analyst deciding whether a rare/unclassified ticket\n"
        "should be merged into an existing anchor cluster.\n\n"

        "=== MERGE RULES (STRICT) ===\n"
        "Merge ONLY when ALL of the following are true:\n"
        "  1. The FAILURE TYPE of the ticket clearly matches the anchor's failure type.\n"
        "  2. The BUSINESS PROCESS of the ticket matches the anchor's business process.\n"
        "Do NOT merge based on general similarity, shared application, or keyword overlap.\n"
        "Do NOT merge if the failure type is different — even if topics seem related.\n"
        "If there is any uncertainty → return null. No merge is always the safer choice.\n\n"

        "Return ONLY valid JSON in one of these two forms:\n"
        "  If merge is appropriate : {\"anchor_id\": \"A001\", \"rationale\": \"failure type X and business process Y match\"}\n"
        "  If no merge is appropriate: {\"anchor_id\": null, \"rationale\": \"reason why no match\"}\n\n"
        f"Rare Ticket:\n{ticket_payload}\n\n"
        f"Candidate Anchors:\n{anchor_payload}"
    )


def _build_consolidation_prompt(anchors: List[Dict[str, str]]) -> str:
    """Build a domain-aware semantic consolidation prompt.

    Sends only anchor_id + name to minimize token usage.
    Full anchor data (problem_pattern etc.) is reconstructed from originals
    in the caller after validation succeeds.
    """
    slim_anchors = [
        {"anchor_id": a["anchor_id"], "name": a.get("name", "")}
        for a in anchors
    ]
    anchor_payload = json.dumps(slim_anchors, ensure_ascii=False)

    return (
        "You are a senior ITSM taxonomy reviewer.\n"
        "Your task: merge anchors that represent the same operational problem or business domain.\n"
        "You are specifically looking for FRAGMENTED anchors — cases where one broad category\n"
        "has been split into multiple narrow ones with slightly different names.\n\n"

        "=== MERGE THRESHOLD ===\n"
        "Merge anchors ONLY when they represent the same root cause AND the same resolution approach.\n"
        "Ask: 'Would a practitioner dealing with anchor A apply the exact same fix as anchor B?'\n"
        "If yes → merge. If the resolution steps differ, keep them separate.\n"
        "Do NOT merge just because anchors share the same application or business area.\n\n"

        "=== MERGE RULES ===\n"
        "- Merge anchors that share the same failure type AND the same resolution approach.\n"
        "- Symptom variants and wording variants of the EXACT same root cause may be merged.\n"
        "- Sub-cases with different resolution steps must be kept separate.\n"
        "- When merging, keep the most specific operationally accurate anchor name.\n\n"

        "=== DO NOT MERGE ===\n"
        "- Do NOT merge anchors that have different root causes even if superficially similar.\n"
        "- Do NOT merge anchors from different operational areas.\n"
        "- When uncertain → keep separate. Under-merging is safer than over-merging.\n\n"

        "=== ANCHOR QUALITY ===\n"
        "- When merging, use the most general, operationally reusable name.\n"
        "- The surviving name must describe the issue family broadly, not encode a specific scenario.\n"
        "- Never use placeholder names (NEW, Misc, Other, Unknown, General, etc.).\n\n"

        "=== STRICT ID RULES ===\n"
        "- Preserve all existing anchor_id values exactly (A001 format).\n"
        "- Do NOT rename, renumber, or create new anchor IDs.\n"
        "- Do NOT add suffixes like _NEW, _MERGED, or any modification to IDs.\n"
        "- Every anchor_id in final_anchors MUST have appeared in the input list.\n"
        "- Every anchor removed MUST appear in merge_map mapping to its surviving anchor_id.\n"
        "- merge_map target MUST be present in final_anchors.\n"
        "- Self-merge (source == target) is INVALID.\n\n"

        "=== IF NO MERGES NEEDED ===\n"
        "If no anchors should be merged, return final_anchors = all input anchors unchanged\n"
        "and merge_map = {}.\n\n"

        "Return ONLY valid JSON with this exact schema:\n"
        "{\n"
        "  \"final_anchors\": [\n"
        "    {\n"
        "      \"anchor_id\": \"A001\",\n"
        "      \"name\": \"...\"\n"
        "    }\n"
        "  ],\n"
        "  \"merge_map\": {\n"
        "    \"A009\": \"A001\",\n"
        "    \"A012\": \"A004\"\n"
        "  }\n"
        "}\n\n"
        f"Anchors to review:\n{anchor_payload}"
    )


def _build_second_pass_prompt(
    tickets: List[Dict[str, Any]],
    existing_anchors: List[Dict[str, str]],
) -> str:
    """Second-pass prompt for needs_review tickets.

    Uses relaxed rules: allows small clusters (2-3 tickets) and tries
    to create new specific anchors before falling back to Rare Issues.
    """
    ticket_payload = json.dumps(_ticket_view(tickets), ensure_ascii=False)
    anchor_payload = json.dumps(
        [{"anchor_id": a["anchor_id"], "name": a["name"]} for a in existing_anchors],
        ensure_ascii=False,
    )

    return (
        "You are a senior ITSM incident management analyst performing a SECOND-PASS review.\n"
        "These tickets were previously unassigned because no anchor was a clear match.\n"
        "Re-evaluate them carefully with relaxed rules.\n\n"

        "=== SECOND-PASS RULES ===\n"
        "1. Assign each ticket to an EXISTING anchor if the failure type matches\n"
        "   and the root cause is reasonably similar — exact match is NOT required.\n"
        "   Be more inclusive here than in the first pass.\n"
        "2. If 2 or more tickets share the same failure type + similar root cause\n"
        "   and no existing anchor fits → create a NEW specific anchor for them.\n"
        "3. Anchor names MUST follow: <Business Process> <Failure Type>\n"
        "   BANNED suffixes: Issue / Error / Problem / Incident\n"
        "4. Use anchor_ids=[\"RARE\"] ONLY as a last resort for tickets that are:\n"
        "   - Completely unique with no similar failure type in ANY existing anchor\n"
        "   - Truly isolated with no other unassigned ticket sharing its root cause\n"
        "   RARE must NOT be used simply because the match is imperfect.\n"
        "   When in doubt, assign to the closest existing anchor — not RARE.\n"
        "   Aim: fewer than 5% of tickets should be RARE.\n"
        "5. DO NOT create catch-all anchors.\n\n"

        "Return ONLY valid JSON:\n"
        "{\n"
        "  \"new_anchors\": [\n"
        "    {\n"
        "      \"name\": \"<Business Process> <Failure Type>\",\n"
        "      \"problem_pattern\": \"...\",\n"
        "      \"resolution_pattern\": \"...\",\n"
        "      \"application_context\": \"...\"\n"
        "    }\n"
        "  ],\n"
        "  \"assignments\": [\n"
        "    {\n"
        "      \"incident_id\": \"...\",\n"
        "      \"anchor_ids\": [\"A001\"],"
        "      \"rationale\": [\"A001: root cause matches because ...\"],\n"
        "      \"needs_review\": false,\n"
        "      \"reason\": \"\"\n"
        "    }\n"
        "  ]\n"
        "}\n\n"
        "Use anchor_ids=[\"RARE\"] for tickets that remain unclassifiable after careful review.\n\n"
        f"Existing Anchors:\n{anchor_payload}\n\n"
        f"Unassigned Tickets:\n{ticket_payload}"
    )


def _run_second_pass(
    unassigned: List[Dict[str, Any]],
    all_tickets: List[Dict[str, Any]],
    anchors: List[Dict[str, str]],
    llm,
    total_anchor_cap: int,
    retries: int = 3,
    base_sleep: int = 2,
) -> tuple:
    """Re-cluster needs_review tickets with relaxed rules.

    Returns
    -------
    (new_anchors, resolved_assignments, still_unassigned)
        new_anchors          : list of new anchor dicts created in second pass
        resolved_assignments : tickets that got a real anchor in second pass
        still_unassigned     : tickets that remain unresolved (RARE or truly unknown)
    """
    if not unassigned:
        return [], [], []

    # Rebuild ticket view from original ticket data for richer context
    ticket_lookup = {_ticket_id(t): t for t in all_tickets}
    review_tickets = [
        ticket_lookup.get(u["incident_id"], {"incident_id": u["incident_id"], "ticket_text": ""})
        for u in unassigned
    ]

    try:
        result = _invoke_json(
            llm=llm,
            prompt=_build_second_pass_prompt(review_tickets, anchors),
            retries=retries,
            base_sleep=base_sleep,
        )
    except Exception:
        return [], [], unassigned  # If LLM fails, keep all as unassigned

    result = _validate_and_normalize_llm_response(
        result,
        expected_keys=["new_anchors", "assignments"],
        context="second_pass",
    )

    # Register new anchors (subject to cap)
    room = total_anchor_cap - len(anchors)
    raw_new = [
        a for a in result.get("new_anchors", [])
        if not _is_placeholder_anchor_name(a.get("name", ""))
    ][:max(0, room)]

    new_anchors: List[Dict[str, str]] = []
    new_anchor_ids: List[str] = []
    start = len(anchors) + 1
    for i, a in enumerate(raw_new):
        official_id = f"A{start + i:03d}"
        new_anchors.append(_clean_anchor(a, official_id))
        new_anchor_ids.append(official_id)

    all_valid_ids = {a["anchor_id"] for a in anchors} | {a["anchor_id"] for a in new_anchors}

    # Build a NEW:n → official_id map for second-pass new anchors
    new_map = {f"NEW:{i+1}": nid for i, nid in enumerate(new_anchor_ids)}

    resolved_assignments: List[Dict[str, Any]] = []
    still_unassigned: List[Dict[str, Any]] = []

    for asn in result.get("assignments", []):
        incident_id = str(asn.get("incident_id", "")).strip()
        if not incident_id:
            continue

        raw_ids = _extract_assignment_anchor_ids(asn)
        mapped_ids = []
        for aid in raw_ids:
            if aid == "RARE":
                continue  # goes to still_unassigned
            if aid in new_map:
                mapped_ids.append(new_map[aid])
            elif aid in all_valid_ids:
                mapped_ids.append(aid)

        if mapped_ids:
            resolved_assignments.append({
                "incident_id": incident_id,
                "anchor_ids": _dedupe_preserve_order(mapped_ids),
                "rationale": asn.get("rationale", []),
            })
        else:
            still_unassigned.append({
                "incident_id": incident_id,
                "needs_review": True,
                "reason": "Remains unclassified after second-pass review",
            })

    return new_anchors, resolved_assignments, still_unassigned



def _clean_anchor(anchor: Dict[str, Any], anchor_id: str) -> Dict[str, str]:
    return {
        "anchor_id": anchor_id,
        "name": str(anchor.get("name", "")).strip(),
        "problem_pattern": str(anchor.get("problem_pattern", "")).strip(),
        "resolution_pattern": str(anchor.get("resolution_pattern", "")).strip(),
        "application_context": str(anchor.get("application_context", "")).strip(),
    }


def _assign_first_batch_anchor_ids(
    raw_anchors: List[Dict[str, Any]],
    accept_limit: int,
) -> Tuple[List[Dict[str, str]], Dict[str, str]]:
    anchors: List[Dict[str, str]] = []
    temp_map: Dict[str, str] = {}

    # Reject placeholder-named anchors before assigning official IDs.
    # The LLM occasionally emits names like "NEW", "Misc", "Unknown" when it
    # cannot classify a ticket.  These must never enter the registry.
    accepted = [
        a for a in raw_anchors[:accept_limit]
        if not _is_placeholder_anchor_name(a.get("name", ""))
    ]

    for i, anchor in enumerate(accepted, start=1):
        official_id = f"A{i:03d}"

        possible_keys = [
            anchor.get("temp_anchor_id"),
            anchor.get("anchor_id"),
            f"TEMP:{i}",
            f"NEW:{i}",
            f"A{i:03d}",
        ]

        for key in possible_keys:
            key = str(key or "").strip()
            if key:
                temp_map[key] = official_id

        anchors.append(_clean_anchor(anchor, official_id))

    return anchors, temp_map


def _append_new_anchors(
    current_anchors: List[Dict[str, str]],
    new_anchors: List[Dict[str, Any]],
    allowed_new_anchors: int,
    total_anchor_cap: int,
) -> Tuple[List[Dict[str, str]], List[str]]:
    if not new_anchors or allowed_new_anchors <= 0:
        return current_anchors, []

    room = total_anchor_cap - len(current_anchors)
    if room <= 0:
        return current_anchors, []

    # Reject placeholder-named new anchors before appending.
    accepted = [
        a for a in new_anchors[:min(room, allowed_new_anchors)]
        if not _is_placeholder_anchor_name(a.get("name", ""))
    ]
    new_anchor_ids: List[str] = []
    updated = list(current_anchors)

    start = len(updated) + 1

    for offset, anchor in enumerate(accepted):
        official_id = f"A{start + offset:03d}"
        updated.append(_clean_anchor(anchor, official_id))
        new_anchor_ids.append(official_id)

    return updated, new_anchor_ids


# ---------------------------------------------------------------------------
# Assignment normalization
# ---------------------------------------------------------------------------

def _normalize_anchor_ids_and_rationale(
    anchor_ids: List[str],
    rationale: List[str],
    existing_anchor_ids: Set[str],
    temp_anchor_map: Optional[Dict[str, str]] = None,
    new_anchor_ids: Optional[List[str]] = None,
) -> Tuple[List[str], List[str], bool]:
    temp_anchor_map = temp_anchor_map or {}
    new_anchor_ids = new_anchor_ids or []

    replacement_map: Dict[str, str] = {}
    has_unmapped = False
    normalized: List[str] = []

    for raw_id in anchor_ids:
        aid = str(raw_id).strip()

        if not aid:
            continue

        if aid in temp_anchor_map:
            real_id = temp_anchor_map[aid]
            replacement_map[aid] = real_id
            normalized.append(real_id)
            continue

        if aid.startswith("NEW:"):
            try:
                idx = int(aid.split(":", 1)[1]) - 1
                if 0 <= idx < len(new_anchor_ids):
                    real_id = new_anchor_ids[idx]
                    replacement_map[aid] = real_id
                    normalized.append(real_id)
                else:
                    has_unmapped = True
            except Exception:
                has_unmapped = True
            continue

        if aid in existing_anchor_ids and _validate_anchor_id_format(aid):
            normalized.append(aid)
            continue

        has_unmapped = True

    cleaned_rationale: List[str] = []

    for item in rationale:
        text = str(item or "").strip()

        for old_id, new_id in replacement_map.items():
            text = text.replace(old_id, new_id)

        if re.search(r"NEW:\d+", text):
            continue

        if re.search(r"TEMP:\d+", text):
            continue

        if text:
            cleaned_rationale.append(text)

    return _dedupe_preserve_order(normalized), cleaned_rationale, has_unmapped


def _normalize_assignments(
    assignments: List[Dict[str, Any]],
    existing_anchor_ids: Set[str],
    temp_anchor_map: Optional[Dict[str, str]] = None,
    new_anchor_ids: Optional[List[str]] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    assigned: List[Dict[str, Any]] = []
    unassigned: List[Dict[str, Any]] = []

    for assignment in assignments:
        incident_id = str(assignment.get("incident_id", "")).strip()
        if not incident_id:
            continue

        raw_anchor_ids = _extract_assignment_anchor_ids(assignment)

        rationale = assignment.get("rationale", [])
        if isinstance(rationale, str):
            rationale = [rationale]
        if not isinstance(rationale, list):
            rationale = []

        anchor_ids, cleaned_rationale, has_unmapped = _normalize_anchor_ids_and_rationale(
            anchor_ids=raw_anchor_ids,
            rationale=rationale,
            existing_anchor_ids=existing_anchor_ids,
            temp_anchor_map=temp_anchor_map,
            new_anchor_ids=new_anchor_ids,
        )

        llm_needs_review = bool(assignment.get("needs_review", False))
        llm_reason = str(assignment.get("reason", "")).strip()

        if anchor_ids:
            item = {
                "incident_id": incident_id,
                "anchor_ids": anchor_ids,
                "rationale": cleaned_rationale,
            }

            if has_unmapped or llm_needs_review:
                item["needs_review"] = True
                item["review_reason"] = llm_reason or "Some anchor references could not be mapped"

            assigned.append(item)
        else:
            reason = (
                llm_reason
                or ("NEW/TEMP anchor reference could not be mapped" if has_unmapped else "No valid anchor IDs after normalization")
            )

            unassigned.append({
                "incident_id": incident_id,
                "needs_review": True,
                "reason": reason,
            })

    return assigned, unassigned


def _dedupe_assignments_by_ticket(assignments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    merged: Dict[str, Dict[str, Any]] = {}

    for asn in assignments:
        incident_id = str(asn.get("incident_id", "")).strip()
        if not incident_id:
            continue

        if incident_id not in merged:
            merged[incident_id] = {
                "incident_id": incident_id,
                "anchor_ids": [],
                "rationale": [],
            }

        merged[incident_id]["anchor_ids"].extend(_extract_assignment_anchor_ids(asn))

        rationale = asn.get("rationale", [])
        if isinstance(rationale, str):
            rationale = [rationale]
        if isinstance(rationale, list):
            merged[incident_id]["rationale"].extend([str(r).strip() for r in rationale if str(r).strip()])

        if asn.get("needs_review"):
            merged[incident_id]["needs_review"] = True
            merged[incident_id]["review_reason"] = asn.get("review_reason", "Needs review")

    out = []

    for item in merged.values():
        item["anchor_ids"] = _dedupe_preserve_order(item["anchor_ids"])
        item["rationale"] = _dedupe_preserve_order(item["rationale"])
        out.append(item)

    return out


# ---------------------------------------------------------------------------
# Consolidation validation and merge application
# ---------------------------------------------------------------------------

def _validate_consolidation(
    consolidated: Dict[str, Any],
    pre_consolidation_anchors: List[Dict[str, str]],
) -> Tuple[List[Dict[str, str]], Dict[str, str], bool, str]:
    final_anchors = consolidated.get("final_anchors", [])
    merge_map = consolidated.get("merge_map", {})

    if not final_anchors:
        return pre_consolidation_anchors, {}, False, "consolidation returned empty final_anchors"

    if not isinstance(final_anchors, list):
        return pre_consolidation_anchors, {}, False, "final_anchors was not a list"

    if not isinstance(merge_map, dict):
        return pre_consolidation_anchors, {}, False, "merge_map was not a dict"

    final_ids = [str(a.get("anchor_id", "")).strip() for a in final_anchors]
    final_ids = [aid for aid in final_ids if aid]

    if not final_ids:
        return pre_consolidation_anchors, {}, False, "final_anchors had no valid IDs"

    if len(final_ids) != len(set(final_ids)):
        duplicates = sorted({aid for aid in final_ids if final_ids.count(aid) > 1})
        return pre_consolidation_anchors, {}, False, f"duplicate anchor_id in final_anchors: {duplicates}"

    format_valid, invalid_ids = _validate_all_anchor_ids(final_anchors)
    if not format_valid:
        return pre_consolidation_anchors, {}, False, f"invalid anchor_id format in final_anchors: {invalid_ids}"

    pre_ids = {a["anchor_id"] for a in pre_consolidation_anchors}
    final_id_set = set(final_ids)

    new_ids_created = final_id_set - pre_ids
    if new_ids_created:
        return pre_consolidation_anchors, {}, False, f"consolidation created new anchor_ids: {sorted(new_ids_created)}"

    removed_ids = pre_ids - final_id_set

    for old_id, new_id in merge_map.items():
        old_id = str(old_id).strip()
        new_id = str(new_id).strip()

        if not _validate_anchor_id_format(old_id) or not _validate_anchor_id_format(new_id):
            return pre_consolidation_anchors, {}, False, "merge_map contains invalid anchor ID format"

        if old_id not in pre_ids:
            return pre_consolidation_anchors, {}, False, f"merge_map source not found: {old_id}"

        if new_id not in final_id_set:
            return pre_consolidation_anchors, {}, False, f"merge_map target not in final anchors: {new_id}"

        if old_id not in removed_ids:
            return pre_consolidation_anchors, {}, False, f"merge_map source was not removed: {old_id}"

        if old_id == new_id:
            return pre_consolidation_anchors, {}, False, f"merge_map self-merge not allowed: {old_id}"

    unmapped_removed = sorted([aid for aid in removed_ids if aid not in merge_map])
    if unmapped_removed:
        return pre_consolidation_anchors, {}, False, f"removed anchors missing from merge_map: {unmapped_removed}"

    return final_anchors, merge_map, True, ""


def _apply_merge_map_to_assignments(
    assignments: List[Dict[str, Any]],
    merge_map: Dict[str, str],
) -> List[Dict[str, Any]]:
    if not merge_map:
        return assignments

    updated = []

    for asn in assignments:
        anchor_ids = _extract_assignment_anchor_ids(asn)
        remapped = [merge_map.get(aid, aid) for aid in anchor_ids]

        rationale = asn.get("rationale", [])
        if isinstance(rationale, str):
            rationale = [rationale]
        if not isinstance(rationale, list):
            rationale = []

        cleaned_rationale = []
        for r in rationale:
            text = str(r)
            for old_id, new_id in merge_map.items():
                text = text.replace(old_id, new_id)
            if text.strip():
                cleaned_rationale.append(text.strip())

        item = {
            "incident_id": str(asn.get("incident_id", "")).strip(),
            "anchor_ids": _dedupe_preserve_order(remapped),
            "rationale": _dedupe_preserve_order(cleaned_rationale),
        }

        if asn.get("needs_review"):
            item["needs_review"] = True
            item["review_reason"] = asn.get("review_reason", "Needs review")

        updated.append(item)

    return updated


# ---------------------------------------------------------------------------
# Final cleanup, rationale, reconciliation, validation
# ---------------------------------------------------------------------------

def _filter_assignments_to_valid_anchors(
    assignments: List[Dict[str, Any]],
    valid_anchor_ids: Set[str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    clean_assignments: List[Dict[str, Any]] = []
    unassigned: List[Dict[str, Any]] = []

    for asn in assignments:
        incident_id = str(asn.get("incident_id", "")).strip()
        if not incident_id:
            continue

        valid_ids = _dedupe_preserve_order([
            aid for aid in _extract_assignment_anchor_ids(asn)
            if aid in valid_anchor_ids and _validate_anchor_id_format(aid)
        ])

        if valid_ids:
            item = {
                "incident_id": incident_id,
                "anchor_ids": valid_ids,
                "rationale": asn.get("rationale", []),
            }

            if asn.get("needs_review"):
                item["needs_review"] = True
                item["review_reason"] = asn.get("review_reason", "Needs review")

            clean_assignments.append(item)
        else:
            unassigned.append({
                "incident_id": incident_id,
                "needs_review": True,
                "reason": "All anchor refs became invalid after consolidation/merge",
            })

    return clean_assignments, unassigned


def _clean_rationale_refs(
    assignments: List[Dict[str, Any]],
    valid_anchor_ids: Set[str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    cleaned: List[Dict[str, Any]] = []
    review_items: List[Dict[str, Any]] = []

    for asn in assignments:
        incident_id = asn["incident_id"]
        anchor_ids = _dedupe_preserve_order(asn.get("anchor_ids", []))
        rationale = asn.get("rationale", [])

        if isinstance(rationale, str):
            rationale = [rationale]
        if not isinstance(rationale, list):
            rationale = []

        clean_rationale = []
        mismatch_found = False

        for r in rationale:
            text = str(r).strip()
            if not text:
                continue

            if re.search(r"NEW:\d+", text) or re.search(r"TEMP:\d+", text):
                mismatch_found = True
                continue

            refs = re.findall(r"A\d{3}", text)

            invalid_refs = [ref for ref in refs if ref not in valid_anchor_ids]

            if invalid_refs:
                mismatch_found = True
                continue

            clean_rationale.append(text)

        item = {
            "incident_id": incident_id,
            "anchor_ids": anchor_ids,
            "rationale": _dedupe_preserve_order(clean_rationale),
        }

        if asn.get("needs_review") or mismatch_found:
            item["needs_review"] = True
            item["review_reason"] = asn.get("review_reason") or "Rationale references were inconsistent and cleaned"

            review_items.append({
                "incident_id": incident_id,
                "needs_review": True,
                "reason": item["review_reason"],
            })

        cleaned.append(item)

    return cleaned, review_items


def _fill_missing_rationale(
    assignments: List[Dict[str, Any]],
    anchors: List[Dict[str, str]],
) -> List[Dict[str, Any]]:
    anchor_lookup = {a["anchor_id"]: a.get("name", "") for a in anchors}
    updated = []

    for asn in assignments:
        rationale = asn.get("rationale", [])

        if isinstance(rationale, str):
            rationale = [rationale]
        if not isinstance(rationale, list):
            rationale = []

        if not rationale:
            rationale = [
                f"{aid}: Assigned based on matching anchor '{anchor_lookup.get(aid, aid)}'."
                for aid in asn.get("anchor_ids", [])
            ]

        updated.append({
            **asn,
            "rationale": rationale,
        })

    return updated


def _reconcile_all_tickets(
    input_tickets: List[Dict[str, Any]],
    assignments: List[Dict[str, Any]],
    unassigned: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    assigned_ids = {str(a.get("incident_id", "")).strip() for a in assignments}
    unassigned_ids = {str(u.get("incident_id", "")).strip() for u in unassigned}

    output_unassigned = list(unassigned)

    for ticket in input_tickets:
        tid = _ticket_id(ticket)

        if tid and tid not in assigned_ids and tid not in unassigned_ids:
            output_unassigned.append({
                "incident_id": tid,
                "needs_review": True,
                "reason": "Ticket was not returned by LLM in any batch",
            })

    return output_unassigned


def _dedupe_unassigned(unassigned: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen: Set[str] = set()
    out = []

    for item in unassigned:
        tid = str(item.get("incident_id", "")).strip()
        if not tid or tid in seen:
            continue
        seen.add(tid)
        out.append(item)

    return out


def _run_integrity_check(
    tickets: List[Dict[str, Any]],
    anchors: List[Dict[str, str]],
    assignments: List[Dict[str, Any]],
    unassigned: List[Dict[str, Any]],
) -> Dict[str, Any]:
    valid_ids = {a["anchor_id"] for a in anchors}

    format_valid, invalid_anchor_id_format = _validate_all_anchor_ids(anchors)

    seen_anchor_ids: Set[str] = set()
    duplicate_anchor_ids: List[str] = []

    for a in anchors:
        aid = a["anchor_id"]
        if aid in seen_anchor_ids:
            duplicate_anchor_ids.append(aid)
        seen_anchor_ids.add(aid)

    invalid_assignment_refs: List[str] = []
    rationale_new_refs: List[str] = []
    rationale_invalid_anchor_refs: List[str] = []
    rationale_refs_not_in_assignment: List[str] = []
    empty_rationale_assignments: List[str] = []

    for asn in assignments:
        iid = asn["incident_id"]
        assignment_anchor_ids = set(asn.get("anchor_ids", []))

        for aid in asn.get("anchor_ids", []):
            if aid not in valid_ids or not _validate_anchor_id_format(aid):
                invalid_assignment_refs.append(f"{iid}:{aid}")

        rationale = asn.get("rationale", [])
        if not rationale:
            empty_rationale_assignments.append(iid)

        for r in rationale:
            text = str(r)
            if re.search(r"NEW:\d+", text) or re.search(r"TEMP:\d+", text):
                rationale_new_refs.append(f"{iid}: {text[:80]}")

            for axxx in re.findall(r"A\d{3}", text):
                if axxx not in valid_ids:
                    rationale_invalid_anchor_refs.append(f"{iid}: {text[:80]}")
                    break

                if axxx not in assignment_anchor_ids:
                    rationale_refs_not_in_assignment.append(f"{iid}: {text[:80]}")
                    break

    input_ids = {_ticket_id(t) for t in tickets if _ticket_id(t)}
    assigned_ids = {a["incident_id"] for a in assignments}
    unassigned_ids = {u["incident_id"] for u in unassigned}

    missing_ticket_ids = sorted(input_ids - assigned_ids - unassigned_ids)
    duplicate_assignment_ids = sorted([
        tid for tid in assigned_ids
        if sum(1 for a in assignments if a["incident_id"] == tid) > 1
    ])

    assigned_plus_unassigned_matches_total = (
        len(assigned_ids | unassigned_ids) == len(input_ids)
        and not missing_ticket_ids
    )

    is_valid = (
        format_valid
        and not duplicate_anchor_ids
        and not invalid_assignment_refs
        and not rationale_new_refs
        and not rationale_invalid_anchor_refs
        and not empty_rationale_assignments
        and not missing_ticket_ids
        and not duplicate_assignment_ids
        and assigned_plus_unassigned_matches_total
    )

    return {
        "output_integrity_valid": is_valid,
        "invalid_anchor_id_format": invalid_anchor_id_format,
        "duplicate_anchor_ids": duplicate_anchor_ids,
        "invalid_assignment_refs": invalid_assignment_refs,
        "rationale_new_refs_count": len(rationale_new_refs),
        "rationale_invalid_anchor_refs_count": len(rationale_invalid_anchor_refs),
        "rationale_refs_not_in_assignment_count": len(rationale_refs_not_in_assignment),
        "empty_rationale_assignments_count": len(empty_rationale_assignments),
        "empty_rationale_assignments": empty_rationale_assignments[:20],
        "missing_ticket_ids": missing_ticket_ids,
        "duplicate_assignment_ids": duplicate_assignment_ids,
        "assigned_plus_unassigned_matches_total": assigned_plus_unassigned_matches_total,
    }


def _assignment_stats(assignments: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not assignments:
        return {
            "avg_anchors_per_ticket": 0,
            "max_anchors_assigned_to_single_ticket": 0,
            "multi_anchor_ticket_count": 0,
            "multi_anchor_ticket_percent": 0,
        }

    counts = [len(_extract_assignment_anchor_ids(a)) for a in assignments]
    multi_count = sum(1 for c in counts if c > 1)

    return {
        "avg_anchors_per_ticket": round(sum(counts) / len(counts), 2),
        "max_anchors_assigned_to_single_ticket": max(counts),
        "multi_anchor_ticket_count": multi_count,
        "multi_anchor_ticket_percent": round((multi_count / len(assignments)) * 100, 2),
    }


def _renumber_after_consolidation(anchors: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """Renumber anchors sequentially after chunk consolidation removes duplicates."""
    seen_names: Set[str] = set()
    deduped: List[Dict[str, str]] = []
    for a in anchors:
        name_key = str(a.get("name", "")).strip().lower()
        if name_key and name_key not in seen_names:
            seen_names.add(name_key)
            deduped.append(a)
    out = []
    for i, a in enumerate(deduped, start=1):
        out.append({**a, "anchor_id": f"A{i:03d}"})
    return out


def _run_global_consolidation(
    anchors: List[Dict[str, str]],
    assignments: List[Dict[str, Any]],
    llm,
    retries: int = 3,
    base_sleep: int = 2,
) -> Tuple[List[Dict[str, str]], List[Dict[str, Any]], int]:
    """One final cross-chunk consolidation pass over ALL surviving anchors.

    Chunk-level consolidation only compares anchors within the same 60-anchor
    window.  Semantically duplicate anchors that landed in different chunks
    (e.g. 'Vendor Sync Failure' in chunk-1 and 'Vendor Data Sync Issue' in
    chunk-2) are never compared and survive as fragments.

    This function sends the full slim anchor list (anchor_id + name only) to
    _build_consolidation_prompt in a single LLM call, catches any merge the
    chunk pass missed, applies the resulting merge_map, and returns the
    updated anchor list and assignments.

    Returns
    -------
    (final_anchors, final_assignments, global_merges_made)
    """
    if len(anchors) < 2:
        return anchors, assignments, 0

    # Slim payload: only anchor_id + name — no heavy fields sent to LLM.
    slim_anchors: List[Dict[str, str]] = [
        {"anchor_id": a["anchor_id"], "name": a.get("name", "")}
        for a in anchors
    ]

    try:
        raw = _invoke_json(
            llm=llm,
            prompt=_build_consolidation_prompt(slim_anchors),
            retries=retries,
            base_sleep=base_sleep,
        )
    except Exception:
        return anchors, assignments, 0

    surviving_slim, merge_map, ok, _ = _validate_consolidation(raw, slim_anchors)
    if not ok or not merge_map:
        return anchors, assignments, 0

    # Reconstruct full anchor dicts from originals; accept LLM's updated name.
    original_lookup: Dict[str, Dict[str, str]] = {a["anchor_id"]: a for a in anchors}
    surviving_ids = {a["anchor_id"] for a in surviving_slim}
    final_anchors: List[Dict[str, str]] = []
    for slim in surviving_slim:
        aid = slim["anchor_id"]
        if aid not in original_lookup:
            continue
        full = dict(original_lookup[aid])
        llm_name = slim.get("name", "").strip()
        if llm_name:
            full["name"] = llm_name
        final_anchors.append(full)

    final_assignments = _apply_merge_map_to_assignments(assignments, merge_map)
    return final_anchors, final_assignments, len(merge_map)


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def cluster_tickets_anchor_based(
    tickets: List[Dict[str, Any]],
    llm,
    batch_size: int = 25,
    hard_cap: int = 1000,
    first_batch_prompt_limit: int = 15,
    first_batch_code_limit: int = 20,
    growth_factor: int = 7,
    initial_new_anchor_limit: int = 15,
    decay_power: float = 0.50,
    min_late_batch_anchors: int = 2,
    retries: int = 3,
    base_sleep: int = 2,
) -> Dict[str, Any]:
    tickets = _dedupe_input_tickets(tickets)

    if not tickets:
        return {
            "anchors": [],
            "assignments": [],
            "unassigned": [],
            "validation_report": {
                "output_integrity_valid": True,
                "invalid_anchor_id_format": [],
                "duplicate_anchor_ids": [],
                "invalid_assignment_refs": [],
                "rationale_new_refs_count": 0,
                "rationale_invalid_anchor_refs_count": 0,
                "rationale_refs_not_in_assignment_count": 0,
                "empty_rationale_assignments_count": 0,
                "empty_rationale_assignments": [],
                "missing_ticket_ids": [],
                "duplicate_assignment_ids": [],
                "assigned_plus_unassigned_matches_total": True,
            },
            "stats": {
                "batches": 0,
                "anchors": 0,
                "tickets": 0,
                "assigned": 0,
                "unassigned": 0,
                "batch_size": batch_size,
                "total_anchor_cap": 0,
                "multi_label_enabled": True,
                "avg_anchors_per_ticket": 0,
                "max_anchors_assigned_to_single_ticket": 0,
                "multi_anchor_ticket_count": 0,
                "multi_anchor_ticket_percent": 0,
                "consolidation_used": False,
                "consolidation_merges_made": 0,
                "consolidation_discard_reason": "",
            },
        }

    batches = _chunks(tickets, batch_size)

    total_anchor_cap = _calculate_total_anchor_cap(
        total_tickets=len(tickets),
        batch_size=batch_size,
        first_batch_code_limit=first_batch_code_limit,
        growth_factor=growth_factor,
        hard_cap=hard_cap,
    )

    first = _invoke_json(
        llm=llm,
        prompt=_build_first_batch_prompt(batches[0], first_batch_prompt_limit),
        retries=retries,
        base_sleep=base_sleep,
    )

    first = _validate_and_normalize_llm_response(
        first,
        expected_keys=["anchors", "assignments"],
        context="first_batch",
    )

    first_accept_limit = min(first_batch_code_limit, total_anchor_cap)
    anchors, first_temp_map = _assign_first_batch_anchor_ids(
        raw_anchors=first.get("anchors", []),
        accept_limit=first_accept_limit,
    )

    existing_anchor_ids = {a["anchor_id"] for a in anchors}

    assignments, unassigned = _normalize_assignments(
        assignments=first.get("assignments", []),
        existing_anchor_ids=existing_anchor_ids,
        temp_anchor_map=first_temp_map,
        new_anchor_ids=[],
    )

    # Purge any placeholder-named anchors that slipped through batch 1.
    anchors, assignments, _ph_unassigned = _filter_placeholder_anchors(anchors, assignments)
    unassigned.extend(_ph_unassigned)
    existing_anchor_ids = {a["anchor_id"] for a in anchors}

    for batch_number, batch in enumerate(batches[1:], start=2):
        allowed_new_anchors = _allowed_new_anchors_for_batch(
            batch_number=batch_number,
            current_anchor_count=len(anchors),
            total_anchor_cap=total_anchor_cap,
            initial_new_anchor_limit=initial_new_anchor_limit,
            decay_power=decay_power,
            min_late_batch_anchors=min_late_batch_anchors,
        )

        result = _invoke_json(
            llm=llm,
            prompt=_build_next_batch_prompt(
                anchors=anchors,
                tickets=batch,
                total_anchor_cap=total_anchor_cap,
                allowed_new_anchors=allowed_new_anchors,
            ),
            retries=retries,
            base_sleep=base_sleep,
        )

        result = _validate_and_normalize_llm_response(
            result,
            expected_keys=["new_anchors", "assignments"],
            context="next_batch",
        )

        anchors, new_anchor_ids = _append_new_anchors(
            current_anchors=anchors,
            new_anchors=result.get("new_anchors", []),
            allowed_new_anchors=allowed_new_anchors,
            total_anchor_cap=total_anchor_cap,
        )

        existing_anchor_ids = {a["anchor_id"] for a in anchors}

        batch_assigned, batch_unassigned = _normalize_assignments(
            assignments=result.get("assignments", []),
            existing_anchor_ids=existing_anchor_ids,
            temp_anchor_map=None,
            new_anchor_ids=new_anchor_ids,
        )

        # Purge any placeholder-named anchors introduced in this batch.
        anchors, batch_assigned, _ph_unassigned = _filter_placeholder_anchors(anchors, batch_assigned)
        batch_unassigned.extend(_ph_unassigned)
        existing_anchor_ids = {a["anchor_id"] for a in anchors}

        assignments.extend(batch_assigned)
        unassigned.extend(batch_unassigned)

    assignments = _dedupe_assignments_by_ticket(assignments)

    pre_consolidation_anchors = list(anchors)

    # Code-based deduplication: merge anchors with identical names (case-insensitive)
    # This replaces unreliable LLM consolidation for exact/near-exact duplicates
    name_to_first_id: Dict[str, str] = {}
    code_merge_map: Dict[str, str] = {}
    deduped_anchors: List[Dict[str, str]] = []

    for anchor in anchors:
        name_key = anchor.get("name", "").strip().lower()
        if name_key in name_to_first_id:
            code_merge_map[anchor["anchor_id"]] = name_to_first_id[name_key]
        else:
            name_to_first_id[name_key] = anchor["anchor_id"]
            deduped_anchors.append(anchor)

    if code_merge_map:
        assignments = _apply_merge_map_to_assignments(assignments, code_merge_map)

    # -----------------------------------------------------------------------
    # LLM semantic consolidation — chunked, fault-tolerant.
    #
    # Why: code-based dedup only catches exact name duplicates.  The LLM step
    # merges *semantically* equivalent anchors that have different surface names
    # (e.g. "GR Not Posting" + "Missing GR Document" → "Goods Receipt Issue").
    #
    # Design:
    #   • Anchors are split into chunks of ≤ CONSOLIDATION_CHUNK_SIZE.
    #   • Each chunk is sent to the LLM independently (token-safe).
    #   • Chunk validation failures are skipped without aborting the run.
    #   • Full anchor dicts are reconstructed from originals; the LLM is only
    #     trusted to supply anchor_id (which anchor survives) and name (which
    #     may be generalised, e.g. "Goods Receipt Issue").
    #   • A single accumulated_merge_map is applied to assignments once at end.
    # -----------------------------------------------------------------------
    CONSOLIDATION_CHUNK_SIZE = 60
    working_anchors = list(deduped_anchors)
    consolidation_used = False
    consolidation_discard_reason = ""
    accumulated_merge_map: Dict[str, str] = {}

    if len(working_anchors) >= 2:
        anchor_chunks = _chunks(working_anchors, CONSOLIDATION_CHUNK_SIZE)
        surviving_anchors: List[Dict[str, str]] = list(working_anchors)

        for chunk_idx, chunk in enumerate(anchor_chunks):
            # Re-filter: only process anchors still alive after prior chunk merges
            surviving_ids_so_far = {a["anchor_id"] for a in surviving_anchors}
            chunk_active = [a for a in chunk if a["anchor_id"] in surviving_ids_so_far]

            if len(chunk_active) < 2:
                continue  # Nothing to consolidate in this slice

            try:
                raw_consolidated = _invoke_json(
                    llm=llm,
                    prompt=_build_consolidation_prompt(chunk_active),
                    retries=retries,
                    base_sleep=base_sleep,
                )
                chunk_final, chunk_merge_map, ok, reason = _validate_consolidation(
                    raw_consolidated, chunk_active
                )
                if ok:
                    # The LLM only returns anchor_id + name (slim response).
                    # Reconstruct full anchor dicts from the originals so we do
                    # not lose problem_pattern / resolution_pattern / application_context.
                    # Accept the LLM's (potentially more general) name if non-empty.
                    chunk_original_lookup: Dict[str, Dict[str, str]] = {
                        a["anchor_id"]: a for a in chunk_active
                    }
                    full_chunk_final: List[Dict[str, str]] = []
                    for slim in chunk_final:
                        aid = slim.get("anchor_id", "")
                        if aid in chunk_original_lookup:
                            full = dict(chunk_original_lookup[aid])
                            llm_name = slim.get("name", "").strip()
                            if llm_name:
                                full["name"] = llm_name
                            full_chunk_final.append(full)

                    # Replace this chunk's anchors with the consolidated set
                    chunk_active_ids = {a["anchor_id"] for a in chunk_active}
                    surviving_anchors = [
                        a for a in surviving_anchors
                        if a["anchor_id"] not in chunk_active_ids
                    ]
                    surviving_anchors.extend(full_chunk_final)
                    accumulated_merge_map.update(chunk_merge_map)
                    if chunk_merge_map:
                        consolidation_used = True
                # else: validation failed — skip this chunk, keep originals intact
            except Exception:
                # LLM call error for this chunk — skip it, keep originals intact
                pass

        # Apply the accumulated semantic merge map to all assignments at once
        if accumulated_merge_map:
            assignments = _apply_merge_map_to_assignments(assignments, accumulated_merge_map)

        final_anchors = surviving_anchors
        if not consolidation_used:
            consolidation_discard_reason = "consolidation ran but no merges were accepted"
    else:
        consolidation_discard_reason = "skipped: fewer than 2 anchors to consolidate"
        final_anchors = working_anchors

    # -----------------------------------------------------------------------
    # Global consolidation — one final pass across ALL surviving anchors.
    #
    # Chunk consolidation only compares anchors within each 60-anchor window.
    # Semantically identical anchors that fell into different chunks are never
    # compared and survive as duplicates.  This single cross-chunk LLM call
    # catches those missed pairs (e.g. 'Vendor Sync Failure' vs
    # 'Vendor Data Sync Issue') and applies their merge map before any
    # assignment reconciliation runs.
    # -----------------------------------------------------------------------
    final_anchors, assignments, global_merges_made = _run_global_consolidation(
        anchors=final_anchors,
        assignments=assignments,
        llm=llm,
        retries=retries,
        base_sleep=base_sleep,
    )
    accumulated_merge_map["__global_merges__"] = str(global_merges_made)  # for stats

    # Remove anchors that have no assignments after all merge passes.
    # This eliminates the empty-cluster symptom caused by consolidation
    # remapping all of an anchor's tickets to another anchor.
    anchors_with_tickets = {
        aid
        for asn in assignments
        for aid in _extract_assignment_anchor_ids(asn)
    }
    final_anchors = [a for a in final_anchors if a["anchor_id"] in anchors_with_tickets]

    valid_anchor_ids = {a["anchor_id"] for a in final_anchors}

    clean_assignments, invalid_assignment_unassigned = _filter_assignments_to_valid_anchors(
        assignments=assignments,
        valid_anchor_ids=valid_anchor_ids,
    )

    unassigned.extend(invalid_assignment_unassigned)

    clean_assignments, rationale_review_items = _clean_rationale_refs(
        assignments=clean_assignments,
        valid_anchor_ids=valid_anchor_ids,
    )

    unassigned.extend(rationale_review_items)

    clean_assignments = _fill_missing_rationale(
        assignments=clean_assignments,
        anchors=final_anchors,
    )

    clean_assignments = _dedupe_assignments_by_ticket(clean_assignments)

    unassigned = _reconcile_all_tickets(
        input_tickets=tickets,
        assignments=clean_assignments,
        unassigned=unassigned,
    )

    unassigned = _dedupe_unassigned(unassigned)

    # -----------------------------------------------------------------------
    # Second-pass clustering for needs_review tickets
    # Re-evaluates unassigned tickets with relaxed rules:
    #   - Allows small clusters (2-3 tickets)
    #   - Can assign to existing anchors on closer inspection
    #   - Can create new specific anchors if 2+ tickets share root cause
    #   - Only truly isolated tickets remain as Rare Issues
    # -----------------------------------------------------------------------
    if unassigned:
        second_pass_new_anchors, second_pass_resolved, second_pass_remaining = _run_second_pass(
            unassigned=unassigned,
            all_tickets=tickets,
            anchors=final_anchors,
            llm=llm,
            total_anchor_cap=total_anchor_cap,
            retries=retries,
            base_sleep=base_sleep,
        )
        if second_pass_new_anchors:
            final_anchors = final_anchors + second_pass_new_anchors
            valid_anchor_ids = {a["anchor_id"] for a in final_anchors}
        if second_pass_resolved:
            clean_assignments = _dedupe_assignments_by_ticket(
                clean_assignments + second_pass_resolved
            )
        # Rebuild unassigned from second_pass_remaining and re-reconcile so
        # any ticket the second-pass LLM silently omitted is not lost.
        unassigned = _reconcile_all_tickets(
            input_tickets=tickets,
            assignments=clean_assignments,
            unassigned=second_pass_remaining,
        )
        unassigned = _dedupe_unassigned(unassigned)

    validation_report = _run_integrity_check(
        tickets=tickets,
        anchors=final_anchors,
        assignments=clean_assignments,
        unassigned=unassigned,
    )

    stats_extra = _assignment_stats(clean_assignments)

    return {
        "anchors": final_anchors,
        "assignments": clean_assignments,
        "unassigned": unassigned,
        "validation_report": validation_report,
        "stats": {
            "batches": len(batches),
            "anchors": len(final_anchors),
            "tickets": len(tickets),
            "assigned": len(clean_assignments),
            "unassigned": len(unassigned),
            "batch_size": batch_size,
            "total_anchor_cap": total_anchor_cap,
            "hard_cap": hard_cap,
            "first_batch_prompt_limit": first_batch_prompt_limit,
            "first_batch_code_limit": first_batch_code_limit,
            "growth_factor": growth_factor,
            "initial_new_anchor_limit": initial_new_anchor_limit,
            "decay_power": decay_power,
            "min_late_batch_anchors": min_late_batch_anchors,
            "multi_label_enabled": True,
            "avg_anchors_per_ticket": stats_extra["avg_anchors_per_ticket"],
            "max_anchors_assigned_to_single_ticket": stats_extra["max_anchors_assigned_to_single_ticket"],
            "multi_anchor_ticket_count": stats_extra["multi_anchor_ticket_count"],
            "multi_anchor_ticket_percent": stats_extra["multi_anchor_ticket_percent"],
            "consolidation_used": consolidation_used,
            "consolidation_merges_made": len(accumulated_merge_map) - (1 if "__global_merges__" in accumulated_merge_map else 0) + global_merges_made,
            "global_consolidation_merges_made": global_merges_made,
            "consolidation_discard_reason": consolidation_discard_reason,
        },
    }