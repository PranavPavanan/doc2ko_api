"""
Phase wrappers + end-to-end orchestration.

Reconciled signatures (from the real codebase):

  Phase 1  process_excel.process_ticket_file(file_path) -> dict
  Phase 2  process_excel.cluster_tickets_anchor_based(tickets, llm, **opts) -> dict
  Phase 3  cluster_ko_bridge.run_cluster_ko_pipeline(...)              ASYNC
           takes phase1_result, phase2_result, llm, output_folder,
                 lang, header_image, source_file, logger, cluster_threshold
           returns {anchor_topics, ko_results, file_paths, stats}
  Phase 3' excel_csv_integration._run_direct_incident_pipeline(...)    ASYNC
           takes normalized_tickets, llm, output_folder, lang,
                 header_image, source_file, logger
           returns list[str] (file paths only — no KO JSON)

The direct-incident pipeline does not expose KO JSON, so when /ko_generation
or /run is invoked in JSON-in mode with mode=incident_to_ko we report the
generated file paths in the response (and surface a `note`).
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import tempfile
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional, Tuple

from .deps import (
    get_tenant_logger,
    resolve_llm,
    tenant_header_image,
    tenant_lang,
)

# Anchor to the repo root so CWD changes (e.g. running as a Windows service) don't matter.
# Adjust parents[N] depth so PROJECT_ROOT points at the repo root containing src/.
PROJECT_ROOT = Path(__file__).resolve().parents[2]

def get_runs_root() -> Path:
    override = os.environ.get("DOC2KO_RUNS_DIR")
    root = Path(override) if override else PROJECT_ROOT / ".doc2ko_runs"
    root.mkdir(parents=True, exist_ok=True)
    return root

_log = logging.getLogger(__name__)
_LOCK_ERRORS = (PermissionError, OSError)


EXCEL_CSV_EXTS = {".xls", ".xlsx", ".csv"}
DOCUMENT_EXTS = {
    ".pdf", ".docx", ".doc", ".pptx", ".ppt",
    ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp",
    ".mp3", ".wav",
    ".mp4", ".mov", ".avi", ".mkv", ".webm",
}

_FILE_LOCK_ATTEMPTS = int(os.environ.get("DOC2KO_FILE_LOCK_ATTEMPTS", "20"))


def _retry_on_sharing_violation(
    fn: Callable[[], Any],
    *,
    attempts: int = _FILE_LOCK_ATTEMPTS,
    initial_delay: float = 0.15,
    factor: float = 1.6,
    max_delay: float = 2.0,
) -> Any:
    """Retry a function that may fail with sharing violations on Windows."""
    delay = initial_delay
    last_exc = None
    for i in range(attempts):
        try:
            return fn()
        except _LOCK_ERRORS as e:
            last_exc = e
            is_sharing = (
                isinstance(e, PermissionError) or
                (isinstance(e, OSError) and getattr(e, 'winerror', None) in (5, 32, 33))
            )
            if not is_sharing:
                raise
            _log.debug(
                "Sharing violation retry %d/%d (delay=%.2fs): %s",
                i + 1, attempts, delay, e
            )
            time.sleep(delay)
            delay = min(delay * factor, max_delay)
    raise RuntimeError(
        f"Operation failed after {attempts} attempts; last error: {last_exc!r}"
    )


@dataclass
class PipelineResult:
    mode: str                                    # "cluster_to_ko" | "incident_to_ko" | "document"
    ko_articles: List[Dict[str, Any]] = field(default_factory=list)
    file_paths: List[str] = field(default_factory=list)
    stats: Dict[str, Any] = field(default_factory=dict)
    docx_dir: Optional[Path] = None
    parsing: Optional[Dict[str, Any]] = None     # raw Phase-1 dict (for /run JSON response)
    clustering: Optional[Dict[str, Any]] = None  # raw Phase-2 dict
    note: Optional[str] = None


# ---------------------------------------------------------------------------
# File-type routing
# ---------------------------------------------------------------------------
def classify_file(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in EXCEL_CSV_EXTS:
        return "ticket"
    if ext in DOCUMENT_EXTS:
        return "document"
    raise ValueError(f"Unsupported file extension: {ext}")


# ---------------------------------------------------------------------------
# Phase 1
# ---------------------------------------------------------------------------
def run_parsing(file_path: Path) -> Dict[str, Any]:
    from src.pipeline import process_ticket_file
    return process_ticket_file(str(file_path))


# ---------------------------------------------------------------------------
# Phase 2
# ---------------------------------------------------------------------------
def run_clustering(
    normalized_tickets: List[Dict[str, Any]],
    account_id: str,
    model_name: Optional[str] = None,
    batch_size: int = 25,
) -> Dict[str, Any]:
    from src.pipeline import cluster_tickets_anchor_based
    llm = resolve_llm(account_id, model_name)
    return cluster_tickets_anchor_based(
        tickets=normalized_tickets,
        llm=llm,
        batch_size=batch_size,
    )


# ---------------------------------------------------------------------------
# Phase 3 dispatcher
# ---------------------------------------------------------------------------
def _build_phase1_shell(normalized_tickets: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Reconstruct a minimal phase1_result for run_cluster_ko_pipeline when the
    caller only sent us the tickets."""
    return {
        "normalized_tickets": normalized_tickets,
        "clustering_input": [
            {"incident_id": t.get("incident_id"), "ticket_text": t.get("ticket_text")}
            for t in normalized_tickets
        ],
        "rejected_rows": [],
        "stats": {},
        "column_mapping": {},
        "ko_evaluation": {},
    }


def _build_phase2_shell(
    anchors: List[Dict[str, Any]],
    assignments: List[Dict[str, Any]],
    unassigned: List[Dict[str, Any]],
) -> Dict[str, Any]:
    return {
        "anchors": anchors,
        "assignments": assignments,
        "unassigned": unassigned,
        "validation_report": {},
        "stats": {},
    }


def run_ko_generation(
    *,
    account_id: str,
    normalized_tickets: List[Dict[str, Any]],
    anchors: List[Dict[str, Any]],
    assignments: List[Dict[str, Any]],
    unassigned: List[Dict[str, Any]],
    mode: str,
    model_name: Optional[str] = None,
    cluster_threshold: Optional[int] = None,
    output_folder: Optional[Path] = None,
    lang: str = "English",
    header_image: Optional[str] = None,
    source_file: str = "",
    phase1_result: Optional[Dict[str, Any]] = None,
    phase2_result: Optional[Dict[str, Any]] = None,
) -> Tuple[List[Dict[str, Any]], List[str], Dict[str, Any], Optional[str]]:
    """Phase-3 dispatcher.

    Returns (ko_articles, file_paths, stats, note).

    `output_folder` is REQUIRED by both downstream pipelines; if the caller
    didn't supply one (JSON-in flow) we materialise a temp directory so the
    pipeline can write its DOCX files there. For JSON-in flows the temp dir
    is cleaned up by the caller.
    """
    llm = resolve_llm(account_id, model_name)
    logger = get_tenant_logger(account_id)
    header_image = header_image if header_image is not None else tenant_header_image(account_id)

    # The downstream pipelines write to disk unconditionally — give them a folder.
    owns_temp_dir = output_folder is None
    if owns_temp_dir:
        output_folder = Path(tempfile.mkdtemp(prefix="doc2ko_ko_", dir=str(get_runs_root())))

    note: Optional[str] = None
    ko_articles: List[Dict[str, Any]] = []
    file_paths: List[str] = []
    stats: Dict[str, Any] = {}

    try:
        if mode == "incident_to_ko":
            from src.excel_csv_integration import _run_direct_incident_pipeline
            file_paths = asyncio.run(
                _run_direct_incident_pipeline(
                    normalized_tickets=normalized_tickets,
                    llm=llm,
                    output_folder=str(output_folder),
                    lang=lang,
                    header_image=header_image,
                    source_file=source_file,
                    logger=logger,
                )
            ) or []
            stats = {"mode": "incident_to_ko", "docx_count": len(file_paths)}
            note = (
                "incident_to_ko writes one DOCX per ticket; the underlying "
                "pipeline does not return KO JSON content, only file paths."
            )
        else:  # cluster_to_ko (default)
            from src.cluster_ko_bridge import run_cluster_ko_pipeline
            phase1 = phase1_result or _build_phase1_shell(normalized_tickets)
            phase2 = phase2_result or _build_phase2_shell(anchors, assignments, unassigned)
            result = asyncio.run(
                run_cluster_ko_pipeline(
                    phase1_result=phase1,
                    phase2_result=phase2,
                    llm=llm,
                    output_folder=str(output_folder),
                    lang=lang,
                    header_image=header_image,
                    source_file=source_file,
                    logger=logger,
                    cluster_threshold=cluster_threshold,
                )
            ) or {}
            ko_articles = list(result.get("ko_results", []) or [])
            file_paths = list(result.get("file_paths", []) or [])
            stats = dict(result.get("stats", {}) or {})
            stats["anchor_topics"] = result.get("anchor_topics", [])
            stats["mode"] = "cluster_to_ko"
    finally:
        # If we created the temp dir AND the caller didn't ask us to keep
        # the DOCX, scrub it. (Callers that *do* want the DOCX zip pass an
        # explicit output_folder.)
        if owns_temp_dir and output_folder is not None and output_folder.exists():
            shutil.rmtree(output_folder, ignore_errors=True)

    return ko_articles, file_paths, stats, note


# ---------------------------------------------------------------------------
# Document pipeline wrapper
# ---------------------------------------------------------------------------
def run_document_pipeline(
    file_paths: List[Path],
    account_id: str,
    model_name: Optional[str] = None,
    output_folder: Optional[Path] = None,
    prompt: Optional[str] = None,
    lang: str = "en",
) -> Tuple[List[Dict[str, Any]], List[str], Dict[str, Any]]:
    """Run the document flow (PDF / DOCX / PPTX / image / audio / video).

    Delegates to `doc2ko_api.api_doc_pipeline.run_document_to_ko_endtoend`,
    a clean in-process reimplementation of the logic that currently lives
    across topic_wise_ko_v2_opt's /get-topics + /extract-ko handlers.
    """
    from .doc_pipeline import run_document_to_ko_endtoend
    return run_document_to_ko_endtoend(
        file_paths=[str(p) for p in file_paths],
        account_id=account_id,
        model_name=model_name,
        output_folder=str(output_folder) if output_folder else None,
        prompt=prompt,
        lang=lang,
    )


# ---------------------------------------------------------------------------
# End-to-end ticket runners (used by /run)
# ---------------------------------------------------------------------------
DEFAULT_MODE = "cluster_to_ko"


def resolve_mode(mode_override: Optional[str]) -> str:
    """No tenant-config fallback: the real codebase only sets this via the
    frontend's `excel_csv_settings` arg. Body wins; otherwise default.
    """
    if mode_override:
        m = mode_override.strip()
        if m in {"cluster_to_ko", "incident_to_ko"}:
            return m
    return DEFAULT_MODE


def run_ticket_pipeline_from_file(
    file_path: Path,
    account_id: str,
    *,
    mode: Optional[str] = None,
    model_name: Optional[str] = None,
    cluster_threshold: Optional[int] = None,
    output_folder: Optional[Path] = None,
    lang_code: Optional[str] = None,
) -> PipelineResult:
    """Excel/CSV → Phase 1 → (optional Phase 2) → Phase 3 → DOCX."""
    chosen_mode = resolve_mode(mode)
    parsing = run_parsing(file_path)
    normalized_tickets = parsing.get("normalized_tickets", [])

    clustering: Optional[Dict[str, Any]] = None
    if chosen_mode == "cluster_to_ko":
        clustering = run_clustering(
            normalized_tickets=normalized_tickets,
            account_id=account_id,
            model_name=model_name,
        )

    ko_articles, file_paths, stats, note = run_ko_generation(
        account_id=account_id,
        normalized_tickets=normalized_tickets,
        anchors=(clustering or {}).get("anchors", []),
        assignments=(clustering or {}).get("assignments", []),
        unassigned=(clustering or {}).get("unassigned", []),
        mode=chosen_mode,
        model_name=model_name,
        cluster_threshold=cluster_threshold,
        output_folder=output_folder,
        lang=tenant_lang(account_id, lang_code),
        source_file=file_path.name,
        phase1_result=parsing,
        phase2_result=clustering,
    )

    return PipelineResult(
        mode=chosen_mode,
        ko_articles=ko_articles,
        file_paths=file_paths,
        stats=stats,
        docx_dir=output_folder,
        parsing=parsing,
        clustering=clustering,
        note=note,
    )


def run_ticket_pipeline_from_json(
    normalized_tickets: List[Dict[str, Any]],
    account_id: str,
    *,
    mode: Optional[str] = None,
    model_name: Optional[str] = None,
    cluster_threshold: Optional[int] = None,
    output_folder: Optional[Path] = None,
    lang_code: Optional[str] = None,
) -> PipelineResult:
    chosen_mode = resolve_mode(mode)

    clustering: Optional[Dict[str, Any]] = None
    if chosen_mode == "cluster_to_ko":
        clustering = run_clustering(
            normalized_tickets=normalized_tickets,
            account_id=account_id,
            model_name=model_name,
        )

    ko_articles, file_paths, stats, note = run_ko_generation(
        account_id=account_id,
        normalized_tickets=normalized_tickets,
        anchors=(clustering or {}).get("anchors", []),
        assignments=(clustering or {}).get("assignments", []),
        unassigned=(clustering or {}).get("unassigned", []),
        mode=chosen_mode,
        model_name=model_name,
        cluster_threshold=cluster_threshold,
        output_folder=output_folder,
        lang=tenant_lang(account_id, lang_code),
        phase2_result=clustering,
    )

    return PipelineResult(
        mode=chosen_mode,
        ko_articles=ko_articles,
        file_paths=file_paths,
        stats=stats,
        docx_dir=output_folder,
        clustering=clustering,
        note=note,
    )


# ---------------------------------------------------------------------------
# File / zip helpers
# ---------------------------------------------------------------------------
def save_upload_to_temp(filename: str, content: bytes) -> Path:
    safe_name = Path(filename).name or f"upload-{uuid.uuid4().hex}"
    tmpdir = Path(tempfile.mkdtemp(prefix="doc2ko_", dir=str(get_runs_root())))
    out_path = tmpdir / safe_name
    out_path.write_bytes(content)
    return out_path


def make_zip_from_dir(
    src_dir: Path,
    zip_path: Optional[Path] = None,
    *,
    on_skip: Literal["raise", "warn"] = "warn",
) -> List[str]:
    """Create ZIP with retry on file locks. Returns list of skipped files.
    
    Parameters
    ----------
    src_dir : Path
        Source directory to zip
    zip_path : Optional[Path]
        Output ZIP path. If None, creates {src_dir.name}.zip in parent directory.
    on_skip : Literal["raise", "warn"]
        Behavior when files are skipped due to locks:
        - "raise": Raise RuntimeError (old behavior)
        - "warn": Return list of skipped files and let caller decide (default)
    
    Returns
    -------
    List[str]
        List of skipped file paths (relative to src_dir)
    """
    if zip_path is None:
        zip_path = src_dir.parent / f"{src_dir.name}.zip"
    skipped: List[str] = []
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for root, _, files in os.walk(src_dir):
            for fn in files:
                fp = Path(root) / fn
                arcname = fp.relative_to(src_dir)
                try:
                    _retry_on_sharing_violation(
                        lambda: zf.write(fp, arcname=arcname),
                        attempts=_FILE_LOCK_ATTEMPTS,
                        initial_delay=0.15,
                        factor=1.6,
                        max_delay=2.0,
                    )
                except RuntimeError as e:
                    _log.error("Skipping locked file %s: %s", fp, e)
                    skipped.append(str(arcname))
    if skipped and on_skip == "raise":
        raise RuntimeError(
            f"ZIP creation completed with {len(skipped)} skipped file(s): {skipped}"
        )
    return skipped


def cleanup_path(*paths: Path) -> None:
    for p in paths:
        try:
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            elif p.exists():
                p.unlink()
        except Exception:
            pass
