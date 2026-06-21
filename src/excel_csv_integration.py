"""
Excel/CSV Ticket Processing Integration

Routes to one of two pipelines based on excel_csv_settings from the GUI:
  - incident_to_ko  : 1 incident -> 1 KO  (no clustering)
  - cluster_to_ko   : cluster incidents -> 1 KO per cluster topic (existing flow)

If excel_csv_settings is None or disabled the cluster pipeline is used as the
safe default so existing behaviour is fully preserved.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
from typing import List

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from src.docx_renderer import create_individual_word_documents


# ---------------------------------------------------------------------------
# Threshold helpers
# ---------------------------------------------------------------------------

def _resolve_threshold(excel_csv_settings: dict | None, total_tickets: int) -> int:
    """
    Return the cluster-size threshold to apply.

    - excel_csv_settings is None / disabled  -> dynamic formula (backward compat)
    - threshold_mode == 'dynamic'            -> dynamic formula
    - threshold_mode == 'custom'             -> user integer (validated >= 1)
    """
    if not excel_csv_settings or not excel_csv_settings.get("enabled"):
        return _dynamic_threshold(total_tickets)

    mode = excel_csv_settings.get("threshold_mode", "dynamic")
    if mode == "custom":
        raw = excel_csv_settings.get("custom_threshold")
        if isinstance(raw, int) and raw >= 1:
            return raw
        # Invalid custom value — fall back to dynamic and warn (caller logs)
    return _dynamic_threshold(total_tickets)


def _dynamic_threshold(total_tickets: int) -> int:
    return min(
        100,
        max(
            3,
            round(3 + 7.6 * (max(0, math.log10(total_tickets / 200)) ** 0.5)),
        ),
    )


# ---------------------------------------------------------------------------
# Pydantic model for direct incident -> KO
# ---------------------------------------------------------------------------

class DirectIncidentKO(BaseModel):
    short_description: str = Field(..., description="Brief KO title (10-15 words)")
    long_description: str = Field(..., description="Detailed description, 50-60 words")
    symptoms: str = Field(..., description="Observable signs of the problem")
    causes: str = Field(..., description="Underlying root causes")
    resolution_note: str = Field(..., description="Step-by-step resolution, minimum 400 words")
    AET: int = Field(..., description="Estimated resolution time in minutes")
    resolution_summary: str = Field(..., description="Brief success message for support engineers")
    Relevancy: int = Field(default=80)
    Clarity: int = Field(default=80)
    Completeness: int = Field(default=80)
    Conciseness: int = Field(default=80)
    mermaidDiagram: str = Field(
        default="",
        description=(
            "MANDATORY non-empty mermaid flowchart using 'flowchart TD' syntax. "
            "Must never be empty string."
        ),
    )
    list_of_referenced_images: List[str] = Field(default=[])


class DirectIncidentKOList(BaseModel):
    list_ko: List[DirectIncidentKO] = Field(..., description="Exactly one KO for this incident")


# ---------------------------------------------------------------------------
# Mermaid fallback (mirrors cluster_ko_bridge)
# ---------------------------------------------------------------------------

def _build_fallback_mermaid(resolution_note: str, topic: str) -> str:
    import re as _re
    steps = [
        m.group(1).strip()[:50].replace('"', "'")
        for m in _re.finditer(r'^(?:\d+[.\)]|[-*\u2022])\s+(.+)', resolution_note, _re.MULTILINE)
        if m.group(1).strip()
    ][:10]
    if not steps:
        safe = topic[:40].replace('"', "'")
        return (
            f'flowchart TD\n'
            f'    A["Start: {safe}"] --> B["Investigate Issue"]\n'
            f'    B --> C["Apply Resolution"]\n'
            f'    C --> D["Verify & Close"]'
        )
    letters = [chr(65 + i) for i in range(len(steps))]
    nodes = "\n".join(f'    {l}["{s}"]' for l, s in zip(letters, steps))
    return "flowchart TD\n" + nodes + "\n    " + " --> ".join(letters)


# ---------------------------------------------------------------------------
# Pipeline 1 — Direct: 1 incident -> 1 KO
# ---------------------------------------------------------------------------

async def _run_direct_incident_pipeline(
    normalized_tickets: list[dict],
    llm,
    output_folder: str,
    lang: str,
    header_image: str,
    source_file: str,
    logger: logging.Logger,
) -> list[str]:
    """
    Processes every incident independently — no clustering, no threshold.
    Each incident produces exactly 1 KO article.
    Preserves existing batching/concurrency via asyncio.gather + semaphore.
    """
    logger.info("[INFO] Excel/CSV processing mode: incident_to_ko")
    logger.info("[INFO] Clustering skipped for direct incident pipeline")
    logger.info("Processing %d incidents directly (1 incident -> 1 KO each)", len(normalized_tickets))

    _KO_SEMAPHORE = asyncio.Semaphore(25)

    system_prompt = (
        "You are a KO (Knowledge Object) author for an IT service desk. "
        "Generate exactly ONE comprehensive KO article from the provided support ticket. "
        "The resolution_note must be at least 400 words, actionable, and written for L1/L2 support engineers. "
        f"Respond strictly in {lang}."
    )

    async def _generate_one(ticket: dict) -> dict | None:
        incident_id = ticket.get("incident_id", "unknown")
        title = (ticket.get("title") or "").strip()
        ticket_text = (ticket.get("ticket_text") or "")[:800].replace("\n", " ")

        user_prompt = (
            f"Incident ID: {incident_id}\n"
            f"Title: {title}\n\n"
            f"Ticket content:\n{ticket_text}\n\n"
            "Generate a single, comprehensive KO article for this incident."
        )

        chain = llm.with_structured_output(DirectIncidentKOList)
        for attempt in range(1, 6):  # 5 attempts
            try:
                async with _KO_SEMAPHORE:
                    result = await chain.ainvoke([
                        SystemMessage(content=system_prompt),
                        HumanMessage(content=user_prompt),
                    ])
                raw_list = result.get("list_ko", []) if isinstance(result, dict) else result.list_ko
                if not raw_list:
                    continue
                ko_raw = raw_list[0]
                ko = ko_raw if isinstance(ko_raw, dict) else {
                    "short_description": ko_raw.short_description,
                    "long_description": ko_raw.long_description,
                    "symptoms": ko_raw.symptoms,
                    "causes": ko_raw.causes,
                    "resolution_summary": ko_raw.resolution_summary,
                    "resolution_note": ko_raw.resolution_note,
                    "AET": ko_raw.AET,
                    "Relevancy": (ko_raw.Relevancy + ko_raw.Clarity + ko_raw.Completeness + ko_raw.Conciseness) / 4,
                    "mermaidDiagram": ko_raw.mermaidDiagram,
                    "list_of_referenced_images": list(ko_raw.list_of_referenced_images),
                }
                ko["topic"] = title or incident_id
                if not ko.get("mermaidDiagram", "").strip():
                    ko["mermaidDiagram"] = _build_fallback_mermaid(ko.get("resolution_note", ""), ko["topic"])
                ko["sources_text"] = f"Source file: {source_file}\n\nIncident ID: {incident_id}"
                logger.info("KO generated for incident: %s", incident_id)
                return {"incident_id": incident_id, "ko": ko}
            except Exception as exc:
                err_str = str(exc).lower()
                is_rate_limit = any(x in err_str for x in ["429", "rate limit", "too many requests", "throttl", "quota"])
                # Exponential backoff: 5s for normal errors, 30/60/90/120s for rate limits
                sleep = (30.0 * attempt) if is_rate_limit else (5.0 * attempt)
                logger.warning(
                    "KO attempt %d/5 failed for %s (%s, sleep=%.0fs): %s",
                    attempt, incident_id,
                    "rate-limited" if is_rate_limit else "error",
                    sleep, exc
                )
                if attempt < 5:
                    await asyncio.sleep(sleep)
        logger.error("KO generation failed for incident: %s after 5 attempts", incident_id)
        return None

    raw_results = await asyncio.gather(*[_generate_one(t) for t in normalized_tickets])

    # Collect all successful KOs into a single batch payload.
    # Calling create_individual_word_documents ONCE avoids concurrent file
    # writes where duplicate short_description titles would race over the
    # same png_path and delete each other's mermaid PNGs.
    ko_articles_payload: list[dict] = []
    for item in raw_results:
        if item is None:
            continue
        ko_articles_payload.append({
            "filename": item["incident_id"],
            "KO_Article": [item["ko"]],
        })

    if not ko_articles_payload:
        logger.warning("No KO articles generated in direct incident pipeline")
        return []

    logger.info("Writing %d KO articles to DOCX (single batch pass)...", len(ko_articles_payload))
    file_paths = await asyncio.to_thread(
        create_individual_word_documents,
        {"KO_Articles": ko_articles_payload},
        output_folder,
        header_image or None,
    )
    logger.info("Direct incident pipeline complete: %d KO articles written", len(ko_articles_payload))
    return file_paths


# ---------------------------------------------------------------------------
# Pipeline 2 — Cluster: existing flow, threshold-aware
# ---------------------------------------------------------------------------

async def _run_cluster_pipeline(
    phase1_result: dict,
    phase2_result: dict,
    llm,
    output_folder: str,
    lang: str,
    header_image: str,
    source_file: str,
    excel_csv_settings: dict | None,
    logger: logging.Logger,
) -> list[str]:
    """
    Wraps the existing cluster_ko_bridge pipeline.
    Resolves threshold from GUI settings before handing off.
    """
    from src.cluster_ko_bridge import run_cluster_ko_pipeline, calculate_cluster_threshold

    total_tickets = len(phase1_result.get("normalized_tickets", []))
    threshold = _resolve_threshold(excel_csv_settings, total_tickets)
    threshold_mode = (excel_csv_settings or {}).get("threshold_mode", "dynamic")

    if threshold_mode == "custom":
        logger.info("[INFO] Using custom threshold override: %d", threshold)
    else:
        logger.info("[INFO] Using dynamic threshold: %d", threshold)

    # Monkey-patch the threshold into phase2_result so cluster_ko_bridge
    # picks it up without any changes to that file.
    # cluster_ko_bridge.run_cluster_ko_pipeline accepts an optional
    # `cluster_threshold` kwarg — add it here directly.
    phase3_result = await run_cluster_ko_pipeline(
        phase1_result=phase1_result,
        phase2_result=phase2_result,
        llm=llm,
        output_folder=output_folder,
        lang=lang,
        header_image=header_image,
        source_file=source_file,
        logger=logger,
        cluster_threshold=threshold,
    )

    ignored = phase3_result.get("stats", {}).get("ignored_clusters", 0)
    if ignored:
        logger.info("[INFO] Ignored %d clusters below threshold", ignored)

    return phase3_result.get("file_paths", [])


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

async def process_excel_csv_tickets(
    file_path: str,
    output_folder: str,
    llm,
    lang: str,
    header_image: str,
    source_file: str,
    logger: logging.Logger,
    excel_csv_settings: dict | None = None,
) -> list[str]:
    """
    Route Excel/CSV processing based on excel_csv_settings.

    processing_mode == 'incident_to_ko'  -> _run_direct_incident_pipeline
    processing_mode == 'cluster_to_ko'   -> _run_cluster_pipeline  (default)
    excel_csv_settings is None/disabled  -> _run_cluster_pipeline  (backward compat)
    """
    try:
        from src.pipeline import process_ticket_file, cluster_tickets_anchor_based

        # Determine routing — default to cluster for backward compatibility
        settings = excel_csv_settings or {}
        processing_mode = settings.get("processing_mode", "cluster_to_ko") if settings.get("enabled") else "cluster_to_ko"

        logger.info("=" * 80)
        logger.info("TICKET PROCESSING — Excel/CSV File Detected")
        logger.info("=" * 80)
        logger.info("File: %s", file_path)
        logger.info("[INFO] Excel/CSV processing mode: %s", processing_mode)

        # ── Phase 1: Parse tickets (always required) ──────────────────────
        logger.info("-" * 80)
        logger.info("PHASE 1: Parsing ticket data")
        logger.info("-" * 80)

        phase1_result = process_ticket_file(file_path)
        stats = phase1_result["stats"]
        logger.info("Total rows read         : %d", stats.get("total_rows_read", 0))
        logger.info("Tickets parsed          : %d", stats.get("normalized_ticket_count", 0))
        logger.info("Rejected rows           : %d", stats.get("rejected_row_count", 0))
        logger.info("Avg words per ticket    : %.1f", stats.get("avg_ticket_text_word_count", 0))
        logger.info(
            "Confidence — High: %d | Medium: %d | Low: %d",
            stats.get("high_confidence_count", 0),
            stats.get("medium_confidence_count", 0),
            stats.get("low_confidence_count", 0),
        )

        normalized_tickets = phase1_result["normalized_tickets"]
        if not normalized_tickets:
            logger.warning("No tickets available after parsing")
            return []

        logger.info("Tickets ready for processing: %d", len(normalized_tickets))

        # ── Routing ───────────────────────────────────────────────────────
        if processing_mode == "incident_to_ko":
            return await _run_direct_incident_pipeline(
                normalized_tickets=normalized_tickets,
                llm=llm,
                output_folder=output_folder,
                lang=lang,
                header_image=header_image,
                source_file=source_file,
                logger=logger,
            )

        # ── cluster_to_ko (default) ───────────────────────────────────────
        logger.info("-" * 80)
        logger.info("PHASE 2: Clustering tickets")
        logger.info("-" * 80)
        logger.info("[INFO] Excel/CSV processing mode: cluster_to_ko")

        phase2_result = cluster_tickets_anchor_based(
            tickets=normalized_tickets,
            llm=llm,
            batch_size=25,
            hard_cap=1000,
        )

        anchors = phase2_result.get("anchors", [])
        assignments = phase2_result.get("assignments", [])
        unassigned = phase2_result.get("unassigned", [])

        from collections import defaultdict
        anchor_counts: dict[str, int] = defaultdict(int)
        for a in assignments:
            for aid in a.get("anchor_ids", []):
                anchor_counts[aid] += 1

        logger.info("Total clusters created  : %d", len(anchors))
        logger.info("Tickets assigned        : %d", len(assignments))
        logger.info("Tickets unassigned      : %d", len(unassigned))
        logger.info(
            "Single-ticket clusters  : %d",
            sum(1 for c in anchor_counts.values() if c == 1),
        )
        logger.info(
            "Multi-ticket clusters   : %d",
            sum(1 for c in anchor_counts.values() if c > 1),
        )

        if not anchors:
            logger.warning("No clusters created — skipping KO generation")
            return []

        logger.info("-" * 80)
        logger.info("PHASE 3: Generating topics and KO articles")
        logger.info("-" * 80)

        return await _run_cluster_pipeline(
            phase1_result=phase1_result,
            phase2_result=phase2_result,
            llm=llm,
            output_folder=output_folder,
            lang=lang,
            header_image=header_image,
            source_file=source_file,
            excel_csv_settings=excel_csv_settings,
            logger=logger,
        )

    except ImportError as exc:
        logger.error("Failed to import ticket processing modules: %s", exc)
        raise
    except Exception as exc:
        logger.error("Error processing Excel/CSV tickets: %s", exc, exc_info=True)
        raise


def is_ticket_file(file_path: str) -> bool:
    return file_path.lower().endswith((".xlsx", ".xls", ".csv"))
