"""FastAPI app exposing the four DOC2KO routes.

Routes:
  POST /doc2ko/parsing         xlsx/csv upload → normalized tickets + stats
  POST /doc2ko/clustering      JSON → anchors + assignments + unassigned
  POST /doc2ko/ko_generation   JSON → KO articles (or file paths for incident_to_ko)
  POST /doc2ko                 file(s) or JSON → ZIP (file-in) or JSON (JSON-in)
  GET  /health                 liveness probe

Every mutating route requires the `X-Account-ID` header (validated by
`require_account_id`); that account drives both the tenant config file and
the LLM provider chosen by `llm_factory.get_llm_provider`.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import tempfile
import warnings
warnings.filterwarnings("ignore", category=UserWarning, module="pydantic")
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

# Anchor to the repo root so CWD changes (e.g. running as a Windows service) don't matter.
# Adjust parents[N] depth so PROJECT_ROOT points at the repo root containing src/.
PROJECT_ROOT = Path(__file__).resolve().parents[2]
log = logging.getLogger("doc2ko.api")
log.info(f"PROJECT_ROOT resolved to: {PROJECT_ROOT}")

def get_runs_root() -> Path:
    override = os.environ.get("DOC2KO_RUNS_DIR")
    root = Path(override) if override else PROJECT_ROOT / ".doc2ko_runs"
    root.mkdir(parents=True, exist_ok=True)
    return root

from fastapi import (
    BackgroundTasks,
    Body,
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
    status,
)
from fastapi.responses import FileResponse, JSONResponse

from .deps import bootstrap_common_config, get_tenant_logger, require_account_id, tenant_lang
from src.docx_renderer import _mermaid_enabled
from .runner import (
    DOCUMENT_EXTS,
    EXCEL_CSV_EXTS,
    PipelineResult,
    cleanup_path,
    make_zip_from_dir,
    resolve_mode,
    run_clustering,
    run_document_pipeline,
    run_ko_generation,
    run_parsing,
    run_ticket_pipeline_from_file,
    run_ticket_pipeline_from_json,
    save_upload_to_temp,
)
from .schemas import (
    ClusteringRequest,
    ClusteringResponse,
    KOGenerationRequest,
    KOGenerationResponse,
    ParsingResponse,
    ProcessingMode,
    RunJsonRequest,
    RunJsonResponse,
)

log = logging.getLogger("doc2ko.api")
MAX_FILE_BYTES = 500 * 1024 * 1024        # 500 MB per file
MAX_REQUEST_BYTES = 1024 * 1024 * 1024    # 1 GB total per request
MAX_FILES_PER_REQUEST = 50
UPLOAD_CHUNK_BYTES = 1024 * 1024          # 1 MB streaming write chunk


# ---------------------------------------------------------------------------
# Streaming upload helper
# ---------------------------------------------------------------------------
async def _stream_upload_to_disk(
    upload: UploadFile, dest: Path, remaining_budget: int
) -> int:
    """Stream an UploadFile to disk in fixed-size chunks.

    Returns the number of bytes written.  Raises HTTPException(413) if either
    the per-file limit (MAX_FILE_BYTES) or the request-wide remaining budget
    would be exceeded.
    """
    written = 0
    with dest.open("wb") as f:
        while True:
            chunk = await upload.read(UPLOAD_CHUNK_BYTES)
            if not chunk:
                break
            written += len(chunk)
            if written > MAX_FILE_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=f"File {upload.filename!r} exceeds per-file limit of {MAX_FILE_BYTES} bytes.",
                )
            if written > remaining_budget:
                raise HTTPException(
                    status_code=413,
                    detail=f"Total upload exceeds request limit of {MAX_REQUEST_BYTES} bytes.",
                )
            f.write(chunk)
    return written


# ---------------------------------------------------------------------------
# Lane helpers for /doc2ko multipart (parallel execution)
# ---------------------------------------------------------------------------
def _aggregate_status(items: List[Dict[str, Any]]) -> str:
    """Roll up per-item statuses to a lane-level status."""
    if not items:
        return "skipped"
    statuses = {it["status"] for it in items}
    if statuses == {"success"}:
        return "success"
    if statuses == {"failed"}:
        return "failed"
    return "partial"


async def _noop_lane() -> Dict[str, Any]:
    """Placeholder coroutine for a lane that has no files to process."""
    return {"status": "skipped", "items": []}


async def _run_ticket_lane(
    *,
    ticket_files: List[Path],
    output_dir: Path,
    account_id: str,
    mode: Optional[str],
    model_name: Optional[str],
    cluster_threshold: Optional[int],
    lang: Optional[str],
    logger: logging.Logger,
) -> Dict[str, Any]:
    """Run the ticket pipeline once per Excel/CSV file, in parallel.

    Returns a lane-level manifest entry with per-item status.  Never raises;
    any per-file failure is captured as status="failed" for that item.
    """

    async def _one(ticket_path: Path) -> Dict[str, Any]:
        try:
            logger.info("Ticket lane START: %s", ticket_path.name)
            pr: PipelineResult = await asyncio.to_thread(
                run_ticket_pipeline_from_file,
                file_path=ticket_path,
                account_id=account_id,
                mode=mode,
                model_name=model_name,
                cluster_threshold=cluster_threshold,
                output_folder=output_dir,
                lang_code=lang,
            )
            if pr.ko_articles:
                ko_json_path = output_dir / f"{ticket_path.stem}.ko_articles.json"
                ko_json_path.write_text(
                    json.dumps(pr.ko_articles, indent=2, default=str),
                    encoding="utf-8",
                )
            logger.info("Ticket lane FINISH: %s", ticket_path.name)
            return {
                "source_file": ticket_path.name,
                "status": "success",
                "mode": pr.mode,
                "ko_count": len(pr.ko_articles),
                "file_count": len(pr.file_paths),
                "stats": pr.stats,
                "note": pr.note,
            }
        except Exception as exc:  # noqa: BLE001 — intentional broad catch for lane isolation
            logger.exception("Ticket lane failed for %s", ticket_path.name)
            return {
                "source_file": ticket_path.name,
                "status": "failed",
                "error": f"{type(exc).__name__}: {exc}",
            }

    items = list(await asyncio.gather(*(_one(p) for p in ticket_files)))
    return {
        "status": _aggregate_status(items),
        "items": items,
    }


async def _run_document_lane(
    *,
    document_files: List[Path],
    output_dir: Path,
    account_id: str,
    model_name: Optional[str],
    prompt: Optional[str],
    lang: Optional[str],
    logger: logging.Logger,
) -> Dict[str, Any]:
    """Run the document pipeline once over all non-Excel files.

    The underlying `run_document_pipeline` already handles a list of file
    paths, so we make a single call.  Returns a lane-level manifest entry.
    Never raises.

    NOTE: Legacy .doc files serialize through _SOFFICE_LOCK inside
    sama_updated.convert_doc_to_docx, so concurrent .doc parsing won't
    actually parallelize.  This is a known LibreOffice-stability constraint
    and is out of scope for this refactor.
    """
    try:
        logger.info("Document lane START: %d file(s)", len(document_files))
        kos, paths, doc_stats = await asyncio.to_thread(
            run_document_pipeline,
            file_paths=document_files,
            account_id=account_id,
            model_name=model_name,
            output_folder=output_dir,
            prompt=prompt,
            lang=lang or "en",
        )
        if kos:
            (output_dir / "documents.ko_articles.json").write_text(
                json.dumps(kos, indent=2, default=str),
                encoding="utf-8",
            )
        logger.info("Document lane FINISH: %d KO(s)", len(kos))
        return {
            "status": "success",
            "source_files": [p.name for p in document_files],
            "ko_count": len(kos),
            "file_count": len(paths),
            "stats": doc_stats,
        }
    except Exception as exc:  # noqa: BLE001
        logger.exception("Document lane failed")
        return {
            "status": "failed",
            "source_files": [p.name for p in document_files],
            "error": f"{type(exc).__name__}: {exc}",
        }


# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    # Wire bundled Tesseract-OCR + faster-whisper-base into CommonConfig
    # at boot so the existing API_.sama_updated / API_.ProcessVideo modules
    # pick them up at call-time.
    try:
        bootstrap_common_config()
    except Exception as exc:  # pragma: no cover
        log.warning("bootstrap_common_config failed: %s", exc)
    yield


app = FastAPI(
    title="DOC2KO API",
    description=(
        "Stateless FastAPI surface over the existing DOC2KO pipelines. "
        "Per-step routes for parsing, clustering, and KO generation, plus a "
        "single /run endpoint that chains the full flow."
    ),
    version="0.1.0",
    lifespan=lifespan,
)


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# /parsing
# ---------------------------------------------------------------------------
@app.post("/doc2ko/parsing", response_model=ParsingResponse)
async def parsing(
    file: UploadFile = File(...),
    account_id: str = Depends(require_account_id),
) -> ParsingResponse:
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in EXCEL_CSV_EXTS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"/parsing requires an xlsx/xls/csv upload (got {suffix or 'unknown'}).",
        )
    saved = save_upload_to_temp(file.filename or "upload.xlsx", await file.read())
    try:
        result = run_parsing(saved)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        cleanup_path(saved.parent)
    return ParsingResponse(**result)


# ---------------------------------------------------------------------------
# /clustering
# ---------------------------------------------------------------------------
@app.post("/doc2ko/clustering", response_model=ClusteringResponse)
def clustering(
    payload: ClusteringRequest,
    account_id: str = Depends(require_account_id),
) -> ClusteringResponse:
    if not payload.normalized_tickets:
        raise HTTPException(status_code=400, detail="normalized_tickets is empty.")
    result = run_clustering(
        normalized_tickets=payload.normalized_tickets,
        account_id=account_id,
        model_name=payload.model_name,
        batch_size=payload.batch_size,
    )
    return ClusteringResponse(
        anchors=result.get("anchors", []),
        assignments=result.get("assignments", []),
        unassigned=result.get("unassigned", []),
        validation_report=result.get("validation_report", {}),
        stats=result.get("stats", {}),
        normalized_tickets=payload.normalized_tickets,
    )


# ---------------------------------------------------------------------------
# /ko_generation
# ---------------------------------------------------------------------------
@app.post("/doc2ko/ko_generation", response_model=KOGenerationResponse)
def ko_generation(
    payload: KOGenerationRequest,
    account_id: str = Depends(require_account_id),
) -> KOGenerationResponse:
    if not payload.normalized_tickets:
        raise HTTPException(status_code=400, detail="normalized_tickets is empty.")
    chosen_mode = resolve_mode(payload.mode.value if payload.mode else None)
    if chosen_mode == "cluster_to_ko" and not payload.anchors:
        raise HTTPException(
            status_code=400,
            detail="cluster_to_ko requires anchors / assignments (run /doc2ko/clustering first).",
        )
    lang_full = tenant_lang(account_id, payload.lang)
    ko_articles, file_paths, stats, note = run_ko_generation(
        account_id=account_id,
        normalized_tickets=payload.normalized_tickets,
        anchors=payload.anchors,
        assignments=payload.assignments,
        unassigned=payload.unassigned,
        mode=chosen_mode,
        model_name=payload.model_name,
        cluster_threshold=payload.cluster_threshold,
        output_folder=None,            # JSON-in → temp dir, scrubbed by runner
        lang=lang_full,
        source_file=payload.source_file or "",
    )
    return KOGenerationResponse(
        mode=ProcessingMode(chosen_mode),
        ko_articles=ko_articles,
        file_paths=file_paths,
        stats=stats,
        note=note,
    )


# ---------------------------------------------------------------------------
# /doc2ko — multipart (files) or JSON (tickets only)
# ---------------------------------------------------------------------------
@app.post("/doc2ko")
async def run(
    request: Request,
    background: BackgroundTasks,
    account_id: str = Depends(require_account_id),
    files: Optional[List[UploadFile]] = File(None),
    mode: Optional[str] = Form(default=None),
    model_name: Optional[str] = Form(default=None),
    cluster_threshold: Optional[int] = Form(default=None),
    lang: Optional[str] = Form(default=None),
    prompt: Optional[str] = Form(default=None),
):
    content_type = (request.headers.get("content-type") or "").lower()
    
    # --- DEBUG ---
    try:
        form_data = await request.form()
        _debug_logger = get_tenant_logger(account_id)
        _debug_logger.info("DEBUG form_data keys: %r", list(form_data.keys()))
        _debug_logger.info("DEBUG form_data 'files': %r", form_data.getlist("files"))
        _debug_logger.info("DEBUG form_data 'file': %r", form_data.getlist("file"))
    except Exception as e:
        pass
    # --- END DEBUG ---

    files = files or []

    # ---- JSON-in branch -------------------------------------------------
    if content_type.startswith("application/json"):
        try:
            payload_dict = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid JSON body: {exc}") from exc
        payload = RunJsonRequest(**payload_dict)
        if not payload.normalized_tickets:
            raise HTTPException(status_code=400, detail="normalized_tickets is empty.")
        result = await asyncio.to_thread(
            run_ticket_pipeline_from_json,
            normalized_tickets=payload.normalized_tickets,
            account_id=account_id,
            mode=payload.mode.value if payload.mode else None,
            model_name=payload.model_name,
            cluster_threshold=payload.cluster_threshold,
            output_folder=None,
            lang_code=payload.lang,
        )
        return JSONResponse(
            content=RunJsonResponse(
                mode=ProcessingMode(result.mode),
                ko_articles=result.ko_articles,
                file_paths=result.file_paths,
                stats=result.stats,
                note=result.note,
            ).model_dump()
        )

    # ---- multipart branch ----------------------------------------------
    if not files:
        raise HTTPException(
            status_code=400,
            detail="/run requires either a JSON body or a multipart upload with files.",
        )

    # --- Upload limits ---
    if len(files) > MAX_FILES_PER_REQUEST:
        raise HTTPException(
            status_code=413,
            detail=f"Too many files: {len(files)} exceeds limit of {MAX_FILES_PER_REQUEST}.",
        )

    workspace = Path(tempfile.mkdtemp(prefix="doc2ko_run_", dir=str(get_runs_root())))
    inputs_dir = workspace / "inputs"
    output_dir = workspace / "outputs"
    inputs_dir.mkdir()
    output_dir.mkdir()

    # Per-lane output subdirectories to avoid naming collisions
    tickets_output_dir = output_dir / "tickets"
    documents_output_dir = output_dir / "documents"
    tickets_output_dir.mkdir()
    documents_output_dir.mkdir()

    ticket_files: List[Path] = []
    document_files: List[Path] = []
    rejected: List[str] = []
    total_bytes = 0

    try:
        # --- Stream uploads to disk with size enforcement ---
        for upload in files:
            name = Path(upload.filename or "upload.bin").name
            ext = Path(name).suffix.lower()
            dest = inputs_dir / name
            remaining_budget = MAX_REQUEST_BYTES - total_bytes
            written = await _stream_upload_to_disk(upload, dest, remaining_budget)
            total_bytes += written
            if ext in EXCEL_CSV_EXTS:
                ticket_files.append(dest)
            elif ext in DOCUMENT_EXTS:
                document_files.append(dest)
            else:
                rejected.append(name)

        if not ticket_files and not document_files:
            cleanup_path(workspace)
            raise HTTPException(
                status_code=400,
                detail=f"No usable files. Rejected extensions: {rejected}",
            )

        # --- Run both lanes concurrently via asyncio.gather ---
        logger = get_tenant_logger(account_id)

        ticket_coro = (
            _run_ticket_lane(
                ticket_files=ticket_files,
                output_dir=tickets_output_dir,
                account_id=account_id,
                mode=mode,
                model_name=model_name,
                cluster_threshold=cluster_threshold,
                lang=lang,
                logger=logger,
            )
            if ticket_files
            else _noop_lane()
        )

        document_coro = (
            _run_document_lane(
                document_files=document_files,
                output_dir=documents_output_dir,
                account_id=account_id,
                model_name=model_name,
                prompt=prompt,
                lang=lang,
                logger=logger,
            )
            if document_files
            else _noop_lane()
        )

        ticket_result, document_result = await asyncio.gather(
            ticket_coro, document_coro
        )

        # --- Build enriched manifest ---
        manifest = {
            "account_id": account_id,
            "mode": resolve_mode(mode),
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "rejected_uploads": rejected,
            "tickets": ticket_result,
            "documents": document_result,
        }
        
        # Add info about Mermaid diagram generation if disabled
        if not _mermaid_enabled():
            manifest["info"] = {"mermaid_diagrams": "disabled (set enable_mermaid=1 in CommonConfig.properties [Features])"}

        # Decide overall HTTP semantics: 200 unless both lanes are
        # non-productive (failed or skipped with no output).
        both_unproductive = (
            ticket_result["status"] in {"failed", "skipped"}
            and document_result["status"] in {"failed", "skipped"}
        )

        (output_dir / "manifest.json").write_text(
            json.dumps(manifest, indent=2, default=str),
            encoding="utf-8",
        )

        if both_unproductive and (
            ticket_result["status"] == "failed"
            or document_result["status"] == "failed"
        ):
            # At least one lane attempted work but failed, and the other
            # produced nothing.  Return 422 with the manifest as detail.
            cleanup_path(workspace)
            raise HTTPException(status_code=422, detail=manifest)

        # Zip everything in output_dir and stream it back.
        zip_path = workspace / "doc2ko_output.zip"
        skipped_files = make_zip_from_dir(output_dir, zip_path, on_skip="warn")
        
        if skipped_files:
            manifest["warnings"] = manifest.get("warnings", {})
            manifest["warnings"]["skipped_files"] = skipped_files
            manifest["warnings"]["message"] = (
                f"{len(skipped_files)} file(s) could not be added to ZIP due to file locks. "
                "This typically happens when antivirus or other processes briefly hold file handles."
            )
            (output_dir / "manifest.json").write_text(
                json.dumps(manifest, indent=2, default=str),
                encoding="utf-8",
            )
            # Re-create ZIP with updated manifest
            zip_path.unlink(missing_ok=True)
            make_zip_from_dir(output_dir, zip_path, on_skip="warn")
        
        background.add_task(cleanup_path, workspace)
        return FileResponse(
            zip_path,
            media_type="application/zip",
            filename="doc2ko_output.zip",
        )
    except HTTPException:
        cleanup_path(workspace)
        raise
    except Exception as exc:
        cleanup_path(workspace)
        log.exception("/run failed for tenant %s", account_id)
        raise HTTPException(status_code=500, detail=f"/run failed: {exc}") from exc
