"""
cluster_ko_bridge.py — Phase 3: Cluster → Topic → KO generation

Takes output from:
  - Phase 1: normalized_tickets  (list[dict])
  - Phase 2: anchors + assignments  (from cluster_tickets_anchor_based)

Produces:
  - anchor_topics  (what sub-themes exist per cluster)
  - ko_results     (one KO dict per topic)
  - DOCX files written to output_folder/Ko_documents/docx/
  - Each DOCX includes a "Sources" section below References

Usage (from test_pipeline.py or ko_generator_gui.py):
    from src.cluster_ko_bridge import run_cluster_ko_pipeline
    result = await run_cluster_ko_pipeline(phase1, phase2, llm, output_folder)
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import List

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from src.docx_renderer import create_individual_word_documents

logger_default = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------

class ClusterTopic(BaseModel):
    topic_name: str = Field(..., description="Concise topic name (5-10 words)")
    summary: str = Field(..., description="1-2 sentence summary of this group of tickets")
    ticket_ids: List[str] = Field(..., description="Exact incident IDs of tickets in this topic")


class ClusterTopicList(BaseModel):
    topics: List[ClusterTopic] = Field(..., description="1 to 3 topics for this cluster")


class TicketKO(BaseModel):
    short_description: str = Field(..., description="Brief KO title (10-15 words)")
    long_description: str = Field(..., description="Detailed description, 50-60 words")
    symptoms: str = Field(..., description="Observable signs of the problem")
    causes: str = Field(..., description="Underlying root causes")
    resolution_note: str = Field(..., description="Step-by-step resolution, minimum 400 words")
    AET: int = Field(..., description="Estimated resolution time in minutes")
    resolution_summary: str = Field(..., description="Brief success message for support engineers")
    Relevancy: int = Field(default=80, description="Relevancy score 0-95")
    Clarity: int = Field(default=80, description="Clarity score 0-100")
    Completeness: int = Field(default=80, description="Completeness score 0-100")
    Conciseness: int = Field(default=80, description="Conciseness score 0-100")
    mermaidDiagram: str = Field(
        default="",
        description=(
            "MANDATORY non-empty mermaid flowchart using 'flowchart TD' syntax. "
            "Map every key resolution step as a node. Must never be empty string. "
            "Example: flowchart TD\n  A[Receive Ticket] --> B[Investigate] --> C[Apply Fix] --> D[Verify] --> E[Close]"
        ),
    )
    list_of_referenced_images: List[str] = Field(default=[], description="Referenced image IDs")


class TicketKOList(BaseModel):
    list_ko: List[TicketKO] = Field(..., description="Exactly one KO article for this topic")


# ---------------------------------------------------------------------------
# Mermaid fallback: build a minimal flowchart from numbered steps in text
# ---------------------------------------------------------------------------

def _build_fallback_mermaid(resolution_note: str, topic: str) -> str:
    """
    Extract numbered steps from resolution_note and build a flowchart TD diagram.
    Falls back to a generic 4-node flow when no numbered steps are found.
    """
    import re as _re
    step_re = _re.compile(
        r'^(?:\d+[.\)]|[-*•])\s+(.+)', _re.MULTILINE
    )
    raw_steps = [m.group(1).strip() for m in step_re.finditer(resolution_note)]
    # Truncate each step label to 50 chars and cap at 10 nodes
    steps = [s[:50].replace('"', "'") for s in raw_steps if s][:10]

    if not steps:
        safe_topic = topic[:40].replace('"', "'")
        return (
            f'flowchart TD\n'
            f'    A["Start: {safe_topic}"] --> B["Investigate Issue"]\n'
            f'    B --> C["Apply Resolution"]\n'
            f'    C --> D["Verify & Close"]'
        )

    nodes: list[str] = []
    letters = [chr(65 + i) for i in range(len(steps))]
    for letter, step in zip(letters, steps):
        nodes.append(f'    {letter}["{step}"]')

    edges = " --> ".join(letters)
    return "flowchart TD\n" + "\n".join(nodes) + "\n    " + edges


# ---------------------------------------------------------------------------
# Step 1: Build anchor → tickets map
# ---------------------------------------------------------------------------

def build_anchor_ticket_map(assignments: list, normalized_tickets: list) -> dict[str, list[dict]]:
    """
    Returns {anchor_id: [ticket_dict, ...]} using multi-label assignments.
    A ticket may appear under multiple anchors (intentional by design).
    """
    ticket_lookup = {t["incident_id"]: t for t in normalized_tickets}
    anchor_ticket_map: dict[str, list[dict]] = {}

    for assignment in assignments:
        incident_id = assignment.get("incident_id", "")
        ticket = ticket_lookup.get(incident_id)
        if not ticket:
            continue
        for anchor_id in assignment.get("anchor_ids", []):
            anchor_ticket_map.setdefault(anchor_id, []).append(ticket)

    return anchor_ticket_map


# ---------------------------------------------------------------------------
# Step 2: Dynamic topic count formula
# ---------------------------------------------------------------------------

def calculate_topic_count(ticket_count: int) -> int:
    """
    0-15    → 1 KO
    16-40   → 2 KOs
    41-80   → 3 KOs
    81-200  → 4 KOs
    201-500 → 5 KOs
    500+    → 6 KOs
    """
    if ticket_count <= 0:
        return 0
    if ticket_count <= 15:
        return 1
    if ticket_count <= 40:
        return 2
    if ticket_count <= 80:
        return 3
    if ticket_count <= 200:
        return 4
    if ticket_count <= 500:
        return 5
    return 6


def calculate_cluster_threshold(total_tickets: int) -> int:
    """
    Conservative threshold — keeps clusters of size 3+ alive.
    - Up to 300 tickets  → 3  (no cluster smaller than 3 is ignored)
    - 301 – 600 tickets  → 4
    - 601 – 1000 tickets → 5
    - 1001+              → capped at 6
    """
    if total_tickets <= 300:
        return 3
    if total_tickets <= 600:
        return 4
    if total_tickets <= 1000:
        return 5
    return 6


# ---------------------------------------------------------------------------
# Step 3: Generate topics for one anchor (synchronous LLM call)
# ---------------------------------------------------------------------------

def generate_topics_for_anchor(
    anchor: dict,
    tickets: list[dict],
    llm,
    retries: int = 3,
    base_sleep: float = 2.0,
    logger: logging.Logger | None = None,
) -> list[dict]:
    """
    Calls LLM to group tickets into topics using dynamic topic count formula.
    
    Returns list of:
        {topic_name: str, summary: str, ticket_ids: list[str]}
    
    Falls back to a single synthetic topic on total failure.
    """
    _log = logger or logger_default
    max_topics = calculate_topic_count(len(tickets))
    anchor_id = anchor["anchor_id"]
    anchor_name = anchor.get("name", anchor_id)
    
    _log.info(
        "Anchor %s: %d tickets → max %d topics allowed",
        anchor_id, len(tickets), max_topics
    )

    # Build ticket block — title + first 300 chars of ticket_text
    ticket_block = "\n".join(
        f"[{t['incident_id']}] {(t.get('title') or '').strip()}: "
        f"{(t.get('ticket_text') or '')[:300].replace(chr(10), ' ')}"
        for t in tickets
    )

    system_prompt = (
        "You are a KO (Knowledge Object) analyst reviewing IT support tickets. "
        f"Group the tickets from this cluster into exactly {max_topics} topic(s) if possible, or fewer only if the data truly does not support that many.\n\n"
        "STRICT RULES:\n"
        "- Every ticket_id in the input MUST appear in exactly one topic — no ticket can be left out or duplicated.\n"
        "- topic_name must be concise (5-10 words).\n"
        "- summary must be 1-2 sentences describing what all tickets in this topic share.\n"
        "- ticket_ids must be the exact IDs from the input — do not invent new IDs.\n"
        f"- Target {max_topics} topics. Use fewer only if data is insufficient.\n"
        "- COVERAGE RULE: Topics must collectively cover ALL tickets. Think of it as splitting the full dataset into non-overlapping segments.\n"
        "- DISTINCT RULE: Each topic MUST be distinct — if topic 1 covers tickets about issue type A, topic 2 must cover a different issue type B, topic 3 a different type C, etc.\n"
        "- SPREAD RULE: Distribute tickets as evenly as possible across topics. Avoid one topic having 90% of tickets.\n"
        "- Do NOT group all similar tickets into one topic and create weak leftover topics for the rest.\n"
        "- Distinguish topics by: root cause, affected system, resolution approach, or workflow step — pick the dimension that creates the most meaningful split."
    )

    user_prompt = (
        f"Cluster: {anchor_id} — {anchor_name}\n\n"
        f"Tickets in this cluster ({len(tickets)} total):\n"
        f"{ticket_block}\n\n"
        "Group these tickets into topics and return structured output."
    )

    chain = llm.with_structured_output(ClusterTopicList)

    for attempt in range(1, retries + 1):
        try:
            result = chain.invoke([
                SystemMessage(content=system_prompt),
                HumanMessage(content=user_prompt),
            ])

            raw_topics = result.get("topics", []) if isinstance(result, dict) else result.topics
            topics: list[dict] = []

            for t in raw_topics[:max_topics]:
                if isinstance(t, dict):
                    topic_dict = {
                        "topic_name": t.get("topic_name", "").strip(),
                        "summary": t.get("summary", "").strip(),
                        "ticket_ids": t.get("ticket_ids", []),
                    }
                else:
                    topic_dict = {
                        "topic_name": t.topic_name.strip(),
                        "summary": t.summary.strip(),
                        "ticket_ids": list(t.ticket_ids),
                    }
                
                # Filter out empty or duplicate topics
                if topic_dict["topic_name"] and topic_dict["ticket_ids"]:
                    # Check for duplicate topic names
                    if not any(existing["topic_name"] == topic_dict["topic_name"] for existing in topics):
                        topics.append(topic_dict)

            if topics:
                _log.info(
                    "Anchor %s → %d topic(s) generated (max %d allowed)",
                    anchor_id, len(topics), max_topics
                )
                return topics

        except Exception as exc:
            err_str = str(exc).lower()
            is_rate_limit = any(x in err_str for x in ["429", "rate limit", "too many requests", "throttl"])
            sleep_secs = (base_sleep * (3 ** attempt)) if is_rate_limit else (base_sleep * attempt)
            _log.warning(
                "Topic generation attempt %d/%d failed for anchor %s (sleep=%.1fs): %s",
                attempt, retries, anchor_id, sleep_secs, exc,
            )
            if attempt < retries:
                time.sleep(sleep_secs)

    # Fallback: one topic containing all tickets
    _log.warning("All topic generation attempts failed for anchor %s — using fallback", anchor_id)
    return [{
        "topic_name": anchor_name,
        "summary": f"Tickets related to {anchor_name}.",
        "ticket_ids": [t["incident_id"] for t in tickets],
    }]


# ---------------------------------------------------------------------------
# Step 4: Build Sources section text
# ---------------------------------------------------------------------------

def build_sources_section(tickets: list[dict], source_file: str = "") -> str:
    """
    Returns plain-text Sources section suitable for DOCX injection.
    Format: '<n>. <incident_id>' only.
    """
    lines = []
    if source_file:
        lines.append(f"Source file: {source_file}")
        lines.append("")
    lines.append("The following tickets were referenced to prepare this KO:")
    lines.append("")
    for idx, ticket in enumerate(tickets, start=1):
        incident_id = ticket.get("incident_id", "")
        lines.append(f"{idx}. {incident_id}")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Step 5: Generate KO for one topic (async)
# ---------------------------------------------------------------------------

async def generate_ko_for_topic(
    topic_name: str,
    topic_summary: str,
    tickets: list[dict],
    anchor: dict,
    llm,
    lang: str = "English",
    source_file: str = "",
    retries: int = 3,
    base_sleep: float = 2.0,
    logger: logging.Logger | None = None,
) -> dict | None:
    """
    Calls LLM to produce one KO article for a topic.

    Returns a ko_dict with an extra key:
      sources_text — pre-built Sources section string (injected into DOCX)

    Returns None on failure.
    """
    _log = logger or logger_default
    anchor_id = anchor["anchor_id"]
    anchor_name = anchor.get("name", anchor_id)

    # Build context from ticket texts (up to 600 chars each to stay within token limits)
    ticket_block = "\n\n".join(
        f"[{t['incident_id']}] {(t.get('title') or '').strip()}\n"
        f"{(t.get('ticket_text') or '')[:600].replace(chr(10), ' ')}"
        for t in tickets
    )

    system_prompt = (
        "You are a KO (Knowledge Object) author for an IT service desk. "
        "Generate exactly ONE comprehensive KO article from the provided support tickets. "
        "The resolution_note must be at least 400 words, actionable, and written for L1/L2 support engineers. "
        "Do not copy ticket text verbatim — synthesize it into structured knowledge.\n"
        f"Respond strictly in {lang}."
    )

    user_prompt = (
        f"Topic: {topic_name}\n"
        f"Summary: {topic_summary}\n"
        f"Cluster: {anchor_id} — {anchor_name}\n\n"
        f"Source tickets ({len(tickets)} total):\n"
        f"{ticket_block}\n\n"
        "Generate a single, comprehensive KO article covering all the above tickets."
    )

    chain = llm.with_structured_output(TicketKOList)

    for attempt in range(1, retries + 1):
        try:
            result = await chain.ainvoke([
                SystemMessage(content=system_prompt),
                HumanMessage(content=user_prompt),
            ])

            raw_list = result.get("list_ko", []) if isinstance(result, dict) else result.list_ko
            if not raw_list:
                _log.warning(
                    "Empty KO list from LLM for topic %s (attempt %d)", topic_name, attempt
                )
                await asyncio.sleep(base_sleep)
                continue

            ko_raw = raw_list[0]
            if isinstance(ko_raw, dict):
                ko: dict = dict(ko_raw)
            else:
                ko = {
                    "short_description": ko_raw.short_description,
                    "long_description": ko_raw.long_description,
                    "symptoms": ko_raw.symptoms,
                    "causes": ko_raw.causes,
                    "resolution_summary": ko_raw.resolution_summary,
                    "resolution_note": ko_raw.resolution_note,
                    "AET": ko_raw.AET,
                    "Relevancy": (
                        ko_raw.Relevancy + ko_raw.Clarity
                        + ko_raw.Completeness + ko_raw.Conciseness
                    ) / 4,
                    "mermaidDiagram": ko_raw.mermaidDiagram,
                    "list_of_referenced_images": list(ko_raw.list_of_referenced_images),
                }

            ko["topic"] = topic_name
            ko["sources_text"] = build_sources_section(tickets, source_file=source_file)

            # Guarantee a mermaid diagram is always present
            if not ko.get("mermaidDiagram", "").strip():
                ko["mermaidDiagram"] = _build_fallback_mermaid(
                    ko.get("resolution_note", ""), topic_name
                )
                _log.debug("Fallback mermaid generated for topic: %s", topic_name)

            _log.info("KO generated: %s", topic_name)
            return ko

        except Exception as exc:
            err_str = str(exc).lower()
            is_rate_limit = any(x in err_str for x in ["429", "rate limit", "too many requests", "throttl"])
            sleep_secs = (base_sleep * (3 ** attempt)) if is_rate_limit else (base_sleep * attempt)
            _log.warning(
                "KO generation attempt %d/%d failed for topic '%s' (sleep=%.1fs): %s",
                attempt, retries, topic_name, sleep_secs, exc,
            )
            if attempt < retries:
                await asyncio.sleep(sleep_secs)

    _log.error("KO generation failed for topic '%s' after %d retries", topic_name, retries)
    return None


# ---------------------------------------------------------------------------
# Step 5b: Rare-cluster → Valid-anchor semantic pre-merge
# ---------------------------------------------------------------------------

def _build_rare_merge_prompt(
    ignored_anchors: list[dict],
    valid_anchors: list[dict],
) -> str:
    """Prompt the LLM to map each ignored (sub-threshold) anchor to the most
    semantically similar valid anchor, or return 'none' if no good match exists.

    Keeps the payload small: only anchor_id + name for each side.
    """
    valid_payload = [
        {"anchor_id": a["anchor_id"], "name": a.get("name", "")}
        for a in valid_anchors
    ]
    ignored_payload = [
        {"anchor_id": ig["anchor_id"], "name": ig["name"], "size": ig["size"]}
        for ig in ignored_anchors
    ]
    import json as _json
    return (
        "You are a senior ITSM knowledge analyst.\n"
        "You are given two lists of anchor (cluster) names:\n"
        "  1. VALID anchors — large clusters that will generate KO articles.\n"
        "  2. IGNORED anchors — small clusters that are below the size threshold.\n\n"

        "TASK:\n"
        "For each IGNORED anchor, decide whether it belongs to one of the VALID anchors.\n"
        "MERGE ONLY when BOTH of the following are clearly true:\n"
        "  1. The FAILURE TYPE of the ignored anchor matches the failure type of the valid anchor.\n"
        "     (e.g. both are about data not posting, or both about login access denied)\n"
        "     General topic similarity is NOT sufficient.\n"
        "  2. The BUSINESS PROCESS is the same or a direct sub-process of the valid anchor.\n"
        "     (e.g. ignored 'PO Line Item Not Released' → valid 'Purchase Order Release Failure' ✓)\n"
        "     (e.g. ignored 'Interface Failure' → valid 'Vendor Payment Mismatch' ✗ — different process)\n"
        "If either condition is not clearly met → return null. Do NOT merge on general similarity.\n"
        "When in doubt → null. Under-merging is always safer than over-merging here.\n"
        "Every ignored anchor MUST appear in the output (either mapped or null).\n\n"

        "Return ONLY valid JSON:\n"
        "{\n"
        "  \"mappings\": [\n"
        "    {\"ignored_anchor_id\": \"A007\", \"valid_anchor_id\": \"A002\"},\n"
        "    {\"ignored_anchor_id\": \"A011\", \"valid_anchor_id\": null}\n"
        "  ]\n"
        "}\n\n"
        f"VALID ANCHORS:\n{_json.dumps(valid_payload, ensure_ascii=False)}\n\n"
        f"IGNORED ANCHORS:\n{_json.dumps(ignored_payload, ensure_ascii=False)}"
    )


def _attempt_rare_merge_to_valid(
    ignored_anchors: list[dict],
    valid_anchors: list[dict],
    anchor_map: dict[str, list[dict]],
    llm,
    logger: logging.Logger | None = None,
) -> tuple[dict[str, str], list[dict]]:
    """Try to assign tickets from ignored clusters into valid anchor pools.

    Calls the LLM once to produce a mapping table, then:
    - Adds matched tickets directly to the valid anchor's list in anchor_map
      (in-place mutation — topic generation will pick them up automatically).
    - Returns ignored anchors that had no valid match (still go to rare pool).

    Returns
    -------
    merge_map   : {ignored_anchor_id → valid_anchor_id}  (for logging)
    truly_ignored : ignored anchor dicts with no valid match
    """
    _log = logger or logger_default

    if not ignored_anchors or not valid_anchors:
        return {}, list(ignored_anchors)

    # Chunk to avoid token-limit issues with very large anchor lists.
    # Process up to 40 ignored anchors per LLM call (valid list is always full).
    CHUNK = 40
    merge_map: dict[str, str] = {}
    still_unmatched_ids: set[str] = {ig["anchor_id"] for ig in ignored_anchors}

    ignored_chunks = [
        ignored_anchors[i:i + CHUNK]
        for i in range(0, len(ignored_anchors), CHUNK)
    ]

    for chunk in ignored_chunks:
        try:
            import json as _json
            prompt = _build_rare_merge_prompt(chunk, valid_anchors)
            raw = llm.invoke([HumanMessage(content=prompt)]).content
            import re as _re
            match = _re.search(r"\{[\s\S]*\}", str(raw or ""))
            if not match:
                continue
            data = _json.loads(match.group(0))
            mappings = data.get("mappings", [])

            valid_ids = {a["anchor_id"] for a in valid_anchors}

            for entry in mappings:
                if not isinstance(entry, dict):
                    continue
                ign_id = str(entry.get("ignored_anchor_id", "")).strip()
                val_id = entry.get("valid_anchor_id")
                if not ign_id:
                    continue
                if val_id and str(val_id).strip() in valid_ids:
                    val_id = str(val_id).strip()
                    merge_map[ign_id] = val_id
                    still_unmatched_ids.discard(ign_id)
                    # Inject the ignored cluster's tickets into the valid anchor pool.
                    # Dedup by incident_id to prevent duplicate ticket context.
                    existing_ids_in_valid = {
                        t.get("incident_id", "") for t in anchor_map.get(val_id, [])
                    }
                    for ticket in anchor_map.get(ign_id, []):
                        tid = ticket.get("incident_id", "")
                        if tid and tid not in existing_ids_in_valid:
                            anchor_map.setdefault(val_id, []).append(ticket)
                            existing_ids_in_valid.add(tid)
                    _log.info(
                        "Rare merge: [%s] %s → [%s] (%d tickets injected)",
                        ign_id,
                        next((ig["name"] for ig in ignored_anchors if ig["anchor_id"] == ign_id), ign_id),
                        val_id,
                        len(anchor_map.get(ign_id, [])),
                    )
        except Exception as exc:
            _log.warning("Rare-merge LLM call failed for chunk — skipping: %s", exc)
            continue

    truly_ignored = [ig for ig in ignored_anchors if ig["anchor_id"] in still_unmatched_ids]
    _log.info(
        "Rare pre-merge: %d ignored clusters merged into valid anchors, %d remain for rare pool",
        len(merge_map), len(truly_ignored),
    )
    return merge_map, truly_ignored


# ---------------------------------------------------------------------------
# Step 6: Main pipeline
# ---------------------------------------------------------------------------

async def run_cluster_ko_pipeline(
    phase1_result: dict,
    phase2_result: dict,
    llm,
    output_folder: str,
    lang: str = "English",
    header_image: str = "",
    source_file: str = "",
    logger: logging.Logger | None = None,
    cluster_threshold: int | None = None,
) -> dict:
    """
    Full Phase 3 pipeline.

    Parameters
    ----------
    phase1_result   : return value of process_ticket_file()
    phase2_result   : return value of cluster_tickets_anchor_based()
    llm             : LangChain LLM instance
    output_folder   : folder where Ko_documents/ will be written
    lang            : language for KO generation (default "English")
    header_image    : path to header logo PNG/JPG (optional)
    logger          : logger instance (optional)

    Returns
    -------
    {
        "anchor_topics"          : [{anchor_id, anchor_name, topics: [...]}]
        "ko_results"             : [{topic_name, anchor_id, ko_data, sources}]
        "file_paths"             : [str ...]   # DOCX + JSON paths written
        "stats"                  : {...}
    }
    """
    _log = logger or logger_default

    normalized_tickets: list[dict] = phase1_result.get("normalized_tickets", [])
    anchors: list[dict] = phase2_result.get("anchors", [])
    assignments: list[dict] = phase2_result.get("assignments", [])

    # Get source file name from phase1 stats if not explicitly provided
    if not source_file:
        source_file = phase1_result.get("stats", {}).get("source_file", "")

    if not anchors or not assignments:
        _log.warning("No anchors or assignments available — Phase 3 skipped")
        return {
            "anchor_topics": [],
            "ko_results": [],
            "file_paths": [],
            "stats": {"anchors_processed": 0, "topics_generated": 0,
                      "ko_articles_generated": 0, "docx_files_created": 0},
        }

    # Step 1 — group tickets by anchor
    anchor_map = build_anchor_ticket_map(assignments, normalized_tickets)
    anchor_lookup = {a["anchor_id"]: a for a in anchors}
    
    # Drop anchors that received zero ticket assignments — these are ghost
    # anchors created by the LLM but never matched to any ticket.  They skew
    # the threshold calculation, pollute the ignored-cluster log, and waste
    # an LLM call in the rare-merge step.
    anchors = [a for a in anchors if anchor_map.get(a["anchor_id"])]
    anchor_lookup = {a["anchor_id"]: a for a in anchors}

    # Step 2 — calculate threshold and filter clusters
    total_tickets = len(normalized_tickets)
    if cluster_threshold is not None and cluster_threshold >= 1:
        threshold = cluster_threshold
    else:
        threshold = calculate_cluster_threshold(total_tickets)
    _log.info("Cluster threshold: %d (total tickets: %d)", threshold, total_tickets)

    valid_anchors: list[dict] = []
    ignored_anchors: list[dict] = []

    for anchor in anchors:
        aid = anchor["anchor_id"]
        cluster_size = len(anchor_map.get(aid, []))
        if cluster_size >= threshold:
            valid_anchors.append(anchor)
        else:
            ignored_anchors.append({"anchor_id": aid, "name": anchor.get("name", ""), "size": cluster_size})

    _log.info("Valid clusters: %d | Ignored clusters: %d", len(valid_anchors), len(ignored_anchors))
    for ig in ignored_anchors:
        _log.info("  IGNORED cluster [%s] %s — size %d < threshold %d",
                  ig["anchor_id"], ig["name"], ig["size"], threshold)

    # --- Step 2b: Rare-cluster → Valid-anchor semantic pre-merge ---
    # Before building the rare pool, ask the LLM to check whether each ignored
    # cluster semantically belongs to one of the valid anchors.
    # If yes, inject its tickets directly into that anchor's pool (anchor_map
    # is mutated in-place) so topic generation automatically includes them.
    # This reduces the rare pool and improves existing KO coverage — the ideal
    # outcome is zero rare-pool tickets if all ignored clusters can be merged.
    #
    # This step is skipped when there are no ignored anchors (fast path) or
    # when there are no valid anchors to merge into.
    _rare_pre_merge_map: dict[str, str] = {}
    _truly_ignored: list[dict] = list(ignored_anchors)

    if ignored_anchors and valid_anchors:
        _log.info("Running rare-to-valid semantic pre-merge for %d ignored clusters...", len(ignored_anchors))
        _rare_pre_merge_map, _truly_ignored = _attempt_rare_merge_to_valid(
            ignored_anchors=ignored_anchors,
            valid_anchors=valid_anchors,
            anchor_map=anchor_map,
            llm=llm,
            logger=_log,
        )

    # --- Rare Issues Fallback ---
    # Only tickets that are EXCLUSIVELY in truly-unmerged ignored clusters
    # (not reachable via any valid anchor KO) land in the rare pool.
    _valid_anchor_ticket_ids: set[str] = {
        t["incident_id"]
        for va in valid_anchors
        for t in anchor_map.get(va["anchor_id"], [])
        if t.get("incident_id")
    }
    _rare_ticket_map: dict[str, dict] = {}
    for ig in _truly_ignored:
        for ticket in anchor_map.get(ig["anchor_id"], []):
            tid = ticket.get("incident_id", "")
            if tid and tid not in _valid_anchor_ticket_ids and tid not in _rare_ticket_map:
                _rare_ticket_map[tid] = ticket

    _rare_tickets: list[dict] = list(_rare_ticket_map.values())
    _RARE_MIN_TICKETS = 3
    _RARE_SYNTHETIC_ANCHOR: dict = {
        "anchor_id": "RARE",
        "name": "Rare / Miscellaneous Issues",
        "problem_pattern": "Low-frequency issues not represented in main clusters",
        "resolution_pattern": "Review individually; escalate if the pattern starts recurring",
        "application_context": "Cross-system",
    }
    _log.info(
        "Rare Issues pool: %d unique tickets from %d truly-unmerged sub-threshold clusters",
        len(_rare_tickets), len(_truly_ignored),
    )

    anchor_topics_out: list[dict] = []
    # Each entry: (anchor_dict, resolved_topic_dict_with_tickets_key)
    ko_tasks: list[tuple[dict, dict]] = []

    # Step 2&3 — topic generation (concurrent across anchors, capped at 5 parallel LLM calls)
    # Semaphore of 5: safe for all API providers, prevents rate-limit spikes,
    # and does NOT affect quality — each anchor still gets the exact same prompt/context.
    _TOPIC_SEMAPHORE = asyncio.Semaphore(5)

    async def _generate_topics_for_anchor_async(anchor_id: str, tickets: list[dict]):
        anchor = anchor_lookup.get(anchor_id)
        if not anchor or not tickets:
            return anchor_id, None, tickets, []
        _log.info(
            "Generating topics for anchor %s — %s (%d tickets)",
            anchor_id, anchor.get("name", ""), len(tickets),
        )
        async with _TOPIC_SEMAPHORE:
            # generate_topics_for_anchor is synchronous (uses chain.invoke),
            # so we offload to a thread to avoid blocking the event loop.
            raw_topics = await asyncio.to_thread(
                generate_topics_for_anchor, anchor, tickets, llm, 3, 2.0, _log
            )
        return anchor_id, anchor, tickets, raw_topics

    topic_gen_results = await asyncio.gather(
        *[_generate_topics_for_anchor_async(aid, tkts) for aid, tkts in anchor_map.items()
          if aid in {a["anchor_id"] for a in valid_anchors}],
        return_exceptions=True,
    )

    for result in topic_gen_results:
        if isinstance(result, Exception):
            _log.error("Topic generation task raised an unexpected exception: %s", result)
            continue

        anchor_id, anchor, tickets, raw_topics = result
        if anchor is None or not raw_topics:
            continue

        # Resolve ticket objects per topic; LLM may miss some IDs
        ticket_lookup_local = {t["incident_id"]: t for t in tickets}
        resolved: list[dict] = []
        claimed: set[str] = set()

        for rt in raw_topics:
            topic_tickets = [
                ticket_lookup_local[tid]
                for tid in rt.get("ticket_ids", [])
                if tid in ticket_lookup_local
            ]
            claimed.update(t["incident_id"] for t in topic_tickets)
            resolved.append({
                "topic_name": rt["topic_name"],
                "summary": rt["summary"],
                "ticket_ids": [t["incident_id"] for t in topic_tickets],
                "tickets": topic_tickets,
            })

        # Unclaimed tickets → first topic (safety net)
        unclaimed = [t for t in tickets if t["incident_id"] not in claimed]
        if unclaimed and resolved:
            resolved[0]["tickets"].extend(unclaimed)
            resolved[0]["ticket_ids"].extend(t["incident_id"] for t in unclaimed)
            _log.debug(
                "Anchor %s: %d unclaimed tickets added to first topic", anchor_id, len(unclaimed)
            )

        anchor_topics_out.append({
            "anchor_id": anchor_id,
            "anchor_name": anchor.get("name", ""),
            "topics": [
                {k: v for k, v in t.items() if k != "tickets"}
                for t in resolved
            ],
        })

        for topic in resolved:
            if topic["tickets"]:   # skip empty topics
                ko_tasks.append((anchor, topic))

    # Inject Rare Issues KO task — bypasses per-anchor topic generation because
    # the pooled tickets are intentionally heterogeneous (each came from a different
    # sub-threshold cluster), so a single synthesising KO is the correct output.
    if len(_rare_tickets) >= _RARE_MIN_TICKETS:
        _log.info(
            "Rare Issues KO: pooling %d tickets from %d truly-unmerged sub-threshold clusters into 1 KO",
            len(_rare_tickets), len(_truly_ignored),
        )
        anchor_topics_out.append({
            "anchor_id": "RARE",
            "anchor_name": "Rare / Miscellaneous Issues",
            "topics": [{
                "topic_name": "Rare / Miscellaneous Issues",
                "summary": (
                    f"Collection of {len(_rare_tickets)} low-frequency tickets from "
                    f"{len(_truly_ignored)} sub-threshold clusters. These issues did not "
                    "recur frequently enough to form their own dedicated cluster."
                ),
                "ticket_ids": [t["incident_id"] for t in _rare_tickets],
            }],
        })
        ko_tasks.append((_RARE_SYNTHETIC_ANCHOR, {
            "topic_name": "Rare / Miscellaneous Issues",
            "summary": (
                f"Low-frequency IT support issues collected from {len(_truly_ignored)} "
                "sub-threshold clusters. Each issue appears infrequently but is documented "
                "here to ensure no knowledge is permanently lost."
            ),
            "ticket_ids": [t["incident_id"] for t in _rare_tickets],
            "tickets": _rare_tickets,
        }))
    elif _rare_tickets:
        _log.info(
            "Rare Issues pool has only %d tickets (minimum %d required) — skipping KO",
            len(_rare_tickets), _RARE_MIN_TICKETS,
        )

    # Step 4 — KO generation (concurrent, capped at 12 parallel LLM calls)
    # Semaphore of 12: high enough to be fast, low enough to avoid rate-limit
    # errors on Azure/AWS. Quality is identical — each topic gets its own full prompt.
    _KO_SEMAPHORE = asyncio.Semaphore(12)

    async def _guarded_ko(anchor: dict, topic: dict):
        async with _KO_SEMAPHORE:
            return await generate_ko_for_topic(
                topic_name=topic["topic_name"],
                topic_summary=topic["summary"],
                tickets=topic["tickets"],
                anchor=anchor,
                llm=llm,
                lang=lang,
                source_file=source_file,
                logger=_log,
            )

    _log.info("Launching KO generation for %d topic(s) (max 12 concurrent)...", len(ko_tasks))
    ko_coroutines = [_guarded_ko(task[0], task[1]) for task in ko_tasks]
    raw_results = await asyncio.gather(*ko_coroutines, return_exceptions=True)

    # Step 5 — Assemble DOCX payload
    ko_articles_payload: list[dict] = []
    ko_results_out: list[dict] = []

    for (anchor, topic), ko_data in zip(ko_tasks, raw_results):
        if isinstance(ko_data, Exception):
            _log.error(
                "KO generation raised exception for topic '%s': %s",
                topic["topic_name"], ko_data,
            )
            continue
        if ko_data is None:
            _log.error("KO generation returned None for topic '%s'", topic["topic_name"])
            continue

        sources_text: str = ko_data.get("sources_text", "")

        ko_articles_payload.append({
            "filename": f"{anchor['anchor_id']} — {topic['topic_name']}",
            "KO_Article": [ko_data],
        })

        # Expose clean results (without internal sources_text key)
        ko_results_out.append({
            "topic_name": topic["topic_name"],
            "anchor_id": anchor["anchor_id"],
            "anchor_name": anchor.get("name", ""),
            "ticket_ids": topic["ticket_ids"],
            "ko_data": {k: v for k, v in ko_data.items() if k != "sources_text"},
            "sources": sources_text,
        })

    # Step 6 — Write DOCX files
    file_paths: list[str] = []
    if ko_articles_payload:
        file_paths = await asyncio.to_thread(
            create_individual_word_documents,
            {"KO_Articles": ko_articles_payload},
            output_folder,
            header_image or None,
        )
        _log.info("DOCX files written: %d file(s)", len(file_paths))

    # Execution Summary Log
    _log.info("="* 72)
    _log.info("EXECUTION SUMMARY")
    _log.info("="* 72)
    _log.info("Total Tickets      : %d", total_tickets)
    _log.info("Threshold Used     : %d", threshold)
    _log.info("Total Clusters     : %d", len(anchors))
    _log.info("Valid Clusters     : %d", len(valid_anchors))
    _log.info("Ignored Clusters   : %d", len(ignored_anchors))
    _log.info("Topics Generated   : %d", len(ko_tasks))
    _log.info("KO Articles        : %d", len(ko_results_out))
    _log.info("Rare Issues Pool   : %d tickets → KO %s",
              len(_rare_tickets),
              "generated" if len(_rare_tickets) >= _RARE_MIN_TICKETS else "skipped (too few tickets)")
    if ignored_anchors:
        _log.info("-" * 72)
        _log.info("Ignored Clusters Detail:")
        for ig in ignored_anchors:
            _log.info("  cluster_id: %s, name: %s, size: %d",
                      ig["anchor_id"], ig["name"], ig["size"])
        _log.info("Note: Clusters ignored due to insufficient ticket count (size < %d)", threshold)
    _log.info("="* 72)

    return {
        "anchor_topics": anchor_topics_out,
        "ko_results": ko_results_out,
        "file_paths": file_paths,
        "stats": {
            "anchors_processed": len(anchor_topics_out),
            "topics_generated": len(ko_tasks),
            "ko_articles_generated": len(ko_results_out),
            "docx_files_created": sum(1 for f in file_paths if f.endswith(".docx")),
            "total_tickets": total_tickets,
            "threshold": threshold,
            "total_clusters": len(anchors),
            "valid_clusters": len(valid_anchors),
            "ignored_clusters": len(ignored_anchors),
            "ignored_clusters_detail": ignored_anchors,
            "rare_pre_merged_clusters": len(_rare_pre_merge_map),
            "rare_truly_ignored_clusters": len(_truly_ignored),
            "rare_issues_pool_tickets": len(_rare_tickets),
            "rare_issues_ko_generated": len(_rare_tickets) >= _RARE_MIN_TICKETS,
        },
    }
