"""
In-process document pipeline used by /run when the upload is a PDF / DOCX /
PPTX / image / audio / video.

This factors the logic currently split across `topic_wise_ko_v2_opt.py`'s
/get-topics, /regen-topics, and /extract-ko handlers into a single callable:

    run_document_to_ko_endtoend(
        file_paths: list[str],
        account_id: str,
        model_name: str | None,
        output_folder: str | None,
        prompt: str | None,
        lang: str,
    ) -> tuple[list[dict], list[str], dict]   # (ko_articles, file_paths, stats)

It deliberately mirrors what the original endpoints do:
  1. Extract text per-file using the helpers in src/ingestion/extractors.py and
     src/ingestion/video_processor.py.
  2. Recursive split (80k chunk / 300 overlap, tiktoken length).
  3. Sub-chunk for the model (size driven by [Constant].document_context_size).
  4. Topic discovery via llm.with_structured_output(TopicList), with the
     `query_guidance_prompt` from prompts.yaml prepended when a prompt was
     supplied.
  5. Per-topic KO generation via llm.with_structured_output(ListKo), bounded
     by [Tries].tries / [Tries].sleeptime.
  6. TF-IDF dedup over the resulting KO short_descriptions using
     [Constant].ko_similarity_overlap.
  7. DOCX rendering via json_to_docx_new.create_individual_word_documents.

If any of the underlying helpers have signatures that differ from the
minimal `(path) -> str` assumption, adjust the small `_extract_text` switch
below — it is the only place that touches per-file extraction.
"""
from __future__ import annotations

import logging
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from .deps import (
    PROJECT_ROOT,
    get_tenant_logger,
    load_tenant_config,
    resolve_llm,
    tenant_header_image,
    tenant_lang,
)


_DEFAULT_PROMPTS_PATH = PROJECT_ROOT / "config" / "prompts.yaml"

_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp"}
_AUDIO_EXTS = {".mp3", ".wav"}
_VIDEO_EXTS = {".mp4", ".mov", ".avi", ".mkv", ".webm"}
_PDF_EXTS = {".pdf"}
_DOCX_EXTS = {".docx", ".doc"}
_PPTX_EXTS = {".pptx", ".ppt"}


def _tiktoken_len(text: str) -> int:
    try:
        import tiktoken
        enc = tiktoken.get_encoding("cl100k_base")
        return len(enc.encode(text))
    except Exception:
        # Tiktoken not installed / model unknown; fall back to character count.
        return len(text)


def _load_prompts() -> Dict[str, str]:
    if not _DEFAULT_PROMPTS_PATH.exists():
        return {}
    try:
        with _DEFAULT_PROMPTS_PATH.open("r", encoding="utf-8") as fh:
            return yaml.safe_load(fh) or {}
    except Exception:
        return {}


def _cfg_int(cfg, section: str, key: str, default: int) -> int:
    try:
        return int((cfg.get(section, key, fallback=str(default)) or str(default)).strip())
    except (ValueError, AttributeError):
        return default


def _cfg_float(cfg, section: str, key: str, default: float) -> float:
    try:
        return float((cfg.get(section, key, fallback=str(default)) or str(default)).strip())
    except (ValueError, AttributeError):
        return default


# ---------------------------------------------------------------------------
# Per-file text extraction
# ---------------------------------------------------------------------------
def _content_to_text(content) -> str:
    """extractors.process_pdf / read_docx return a LIST of content dicts
    (paragraph/table/image) on success. read_docx returns a str (the caught
    exception message) on internal failure - treat that as an error, not text.
    Flatten the list to plain markdown text; be defensive about bad items."""
    if isinstance(content, str):
        raise RuntimeError(
            f"extractor returned error string instead of content: {content[:200]}"
        )
    if not content:
        return ""
    from src.ingestion.extractors import convert_to_markdown
    parts: List[str] = []
    for item in content:
        try:
            parts.append(convert_to_markdown(item))
        except Exception:
            if isinstance(item, dict) and item.get("text"):
                parts.append(str(item["text"]))
    return "".join(parts)


def _extract_text(
    path: Path,
    account_id: str,
    logger: logging.Logger,
    output_folder: Optional[str] = None,
) -> str:
    ext = path.suffix.lower()

    if ext in _IMAGE_EXTS:
        from src.ingestion.extractors import get_text_from_image
        # Use the output folder (or the file's own parent dir) as the image
        # upload path so reference images land inside the request workspace.
        img_upload_path = output_folder or str(path.parent)
        return get_text_from_image(
            str(path),
            ocr_method="tesseract",
            image_upload_path=img_upload_path,
        ) or ""

    if ext in _AUDIO_EXTS:
        from src.ingestion.video_processor import get_text_from_audio
        return get_text_from_audio(str(path)) or ""

    if ext in _VIDEO_EXTS:
        from src.ingestion.video_processor import (
            convert_to_mp4,
            get_audio_from_video,
            get_text_from_audio,
        )
        mp4 = convert_to_mp4(str(path))
        audio = get_audio_from_video(mp4)
        # Screenshot capture (timestamps + create_screenshot) is handled by
        # the original endpoint as a side artefact; not required for the KO
        # text pipeline. Re-enable here if you want screenshots in the zip.
        return get_text_from_audio(audio) or ""

    if ext in _PDF_EXTS:
        import asyncio
        from src.ingestion.extractors import process_pdf
        # process_pdf is async and returns a list of content dicts. This runs
        # inside asyncio.to_thread (no running loop), so asyncio.run is safe.
        return _content_to_text(asyncio.run(process_pdf(str(path))))

    if ext in _DOCX_EXTS:
        import asyncio
        from src.ingestion.extractors import read_docx
        if ext == ".doc":
            try:
                from src.ingestion.extractors import convert_doc_to_docx
                converted = convert_doc_to_docx(str(path))
                return _content_to_text(asyncio.run(read_docx(converted)))
            except ImportError:
                logger.warning("convert_doc_to_docx unavailable; trying read_docx directly")
        return _content_to_text(asyncio.run(read_docx(str(path))))

    if ext in _PPTX_EXTS:
        from src.ingestion.extractors import extract_text_from_pptx
        return extract_text_from_pptx(str(path)) or ""

    raise ValueError(f"Unsupported document extension: {ext}")


# ---------------------------------------------------------------------------
# Structured-output schemas — imported from the project's existing utils.
# If yours live elsewhere, change these two imports.
# ---------------------------------------------------------------------------
def _load_schemas():
    try:
        from src.utils.base_structure import TopicList, ListKo  # type: ignore
        return TopicList, ListKo
    except Exception:
        try:
            from src.utils.extended_structure import TopicList, ListKo  # type: ignore
            return TopicList, ListKo
        except Exception as exc:
            raise RuntimeError(
                "Could not import TopicList / ListKo schemas from utils.* . "
                "Adjust _load_schemas() in api_doc_pipeline.py to point at the "
                "correct module."
            ) from exc


# ---------------------------------------------------------------------------
# Splitter helpers
# ---------------------------------------------------------------------------
def _initial_split(text: str) -> List[str]:
    from langchain_text_splitters import RecursiveCharacterTextSplitter
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=80000,
        chunk_overlap=300,
        length_function=_tiktoken_len,
        is_separator_regex=False,
    )
    return splitter.split_text(text)


def _sub_split(text: str, max_chars: int) -> List[str]:
    from langchain_text_splitters import CharacterTextSplitter
    splitter = CharacterTextSplitter(chunk_size=max_chars, chunk_overlap=50)
    return splitter.split_text(text)


# ---------------------------------------------------------------------------
# Topic discovery & KO generation
# ---------------------------------------------------------------------------
def _discover_topics(llm, chunks: List[str], user_prompt: Optional[str]) -> List[Dict[str, Any]]:
    TopicList, _ = _load_schemas()
    prompts = _load_prompts()
    guidance = ""
    if user_prompt:
        template = prompts.get("query_guidance_prompt", "")
        guidance = template.format(queries=user_prompt) if "{queries}" in template else (
            f"{template}\n\nUser request: {user_prompt}".strip()
        )

    discovered: List[Dict[str, Any]] = []
    structured_llm = llm.with_structured_output(TopicList)
    for chunk in chunks:
        message = (
            "Extract the distinct technical topics that this document supports "
            "writing a Knowledge Object for. Return each topic with a short "
            "name and the verbatim spans from the document that support it.\n\n"
            f"{guidance}\n\n--- DOCUMENT CHUNK ---\n{chunk}"
        ).strip()
        try:
            result = structured_llm.invoke(message)
            topics = getattr(result, "Topics", None) or []
            for t in topics:
                discovered.append({
                    "topic": getattr(t, "topic", None),
                    "relevant_context": list(getattr(t, "relevant_context", []) or []),
                })
        except Exception as exc:
            logging.getLogger("doc2ko.api").warning("Topic discovery failed on a chunk: %s", exc)
    return discovered


def _generate_kos(
    llm,
    topics: List[Dict[str, Any]],
    context_size: int,
    tries: int,
    sleeptime: int,
) -> List[Dict[str, Any]]:
    import time
    _, ListKo = _load_schemas()
    structured_llm = llm.with_structured_output(ListKo)

    articles: List[Dict[str, Any]] = []
    for topic in topics:
        merged_ctx = "\n\n".join(topic.get("relevant_context") or [])
        for sub in _sub_split(merged_ctx, context_size) or [merged_ctx]:
            message = (
                "You are a senior IT KO author. Using only the supplied context, "
                f"write Knowledge Objects for the topic: {topic.get('topic')!r}.\n\n"
                f"--- CONTEXT ---\n{sub}"
            )
            last_exc: Optional[Exception] = None
            for attempt in range(1, max(tries, 1) + 1):
                try:
                    result = structured_llm.invoke(message)
                    for ko in (getattr(result, "list_ko", None) or []):
                        ko_dict = ko.dict() if hasattr(ko, "dict") else dict(ko)
                        ko_dict.setdefault("topic_name", topic.get("topic"))
                        articles.append(ko_dict)
                    last_exc = None
                    break
                except Exception as exc:
                    last_exc = exc
                    time.sleep(sleeptime * attempt)
            if last_exc is not None:
                logging.getLogger("doc2ko.api").warning(
                    "KO generation gave up on topic %r after %d attempts: %s",
                    topic.get("topic"), tries, last_exc,
                )
    return articles


# ---------------------------------------------------------------------------
# TF-IDF dedup
# ---------------------------------------------------------------------------
def _dedup_kos(articles: List[Dict[str, Any]], threshold: float) -> List[Dict[str, Any]]:
    if len(articles) < 2:
        return articles
    try:
        from sklearn.feature_extraction.text import TfidfVectorizer
        from sklearn.metrics.pairwise import cosine_similarity
    except Exception:
        return articles

    base_names = [
        (a.get("short_description") or a.get("topic_name") or "").strip()
        for a in articles
    ]
    if not any(base_names):
        return articles

    matrix = TfidfVectorizer().fit_transform(base_names)
    sim = cosine_similarity(matrix)
    keep_mask = [True] * len(articles)
    for i in range(len(articles)):
        if not keep_mask[i]:
            continue
        for j in range(i + 1, len(articles)):
            if keep_mask[j] and sim[i, j] >= threshold:
                keep_mask[j] = False
    return [a for a, keep in zip(articles, keep_mask) if keep]


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def run_document_to_ko_endtoend(
    *,
    file_paths: List[str],
    account_id: str,
    model_name: Optional[str] = None,
    output_folder: Optional[str] = None,
    prompt: Optional[str] = None,
    lang: str = "en",
) -> Tuple[List[Dict[str, Any]], List[str], Dict[str, Any]]:
    logger = get_tenant_logger(account_id)
    cfg = load_tenant_config(account_id)
    llm = resolve_llm(account_id, model_name)

    context_size = _cfg_int(cfg, "Constant", "document_context_size", 4000)
    tries = _cfg_int(cfg, "Tries", "tries", 3)
    sleeptime = _cfg_int(cfg, "Tries", "sleeptime", 5)
    sim_threshold = _cfg_float(cfg, "Constant", "ko_similarity_overlap", 0.6)
    header_image = tenant_header_image(account_id)
    lang_full = tenant_lang(account_id, lang)

    # 1) Extract text per file.
    extracted_chunks: List[str] = []
    source_names: List[str] = []
    extraction_errors: List[str] = []
    for fp in file_paths:
        p = Path(fp)
        try:
            text = _extract_text(p, account_id, logger, output_folder=output_folder)
        except Exception as exc:
            logger.exception("Text extraction failed for %s", fp)
            extraction_errors.append(f"{p.name}: {type(exc).__name__}: {exc}")
            continue
        if text and text.strip():
            extracted_chunks.append(text)
            source_names.append(p.name)
        else:
            extraction_errors.append(f"{p.name}: extractor returned empty text")

    if not extracted_chunks:
        reason = (
            "extraction failed: " + " | ".join(extraction_errors)
            if extraction_errors
            else "no extractable text"
        )
        return [], [], {"sources": source_names, "reason": reason}

    # 2) Initial recursive split (80k chunks).
    big_chunks: List[str] = []
    for blob in extracted_chunks:
        big_chunks.extend(_initial_split(blob))

    # 3) Topic discovery.
    topics = _discover_topics(llm, big_chunks, prompt)

    # 4) KO generation per topic.
    articles = _generate_kos(
        llm,
        topics,
        context_size=context_size,
        tries=tries,
        sleeptime=sleeptime,
    )

    # 5) TF-IDF dedup.
    articles = _dedup_kos(articles, sim_threshold)

    # 6) DOCX rendering (only when caller wants files).
    file_paths_out: List[str] = []
    if output_folder and articles:
        out = Path(output_folder)
        out.mkdir(parents=True, exist_ok=True)
        try:
            from src.docx_renderer import create_individual_word_documents
            # Build the envelope the renderer requires, mirroring the Excel lane.
            # filename = index prefix + short_description/topic_name (display label
            # only; the renderer derives the actual DOCX filename from
            # short_description internally and handles collisions itself).
            # sources_text populated from the source file names already collected.
            sources_display = ", ".join(source_names) if source_names else ""
            ko_articles_payload = [
                {
                    "filename": f"{idx:03d} — {ko.get('short_description') or ko.get('topic_name') or 'article'}",
                    "KO_Article": [dict(ko, sources_text=sources_display)],
                }
                for idx, ko in enumerate(articles, start=1)
            ]
            file_paths_out = create_individual_word_documents(
                {"KO_Articles": ko_articles_payload},
                str(out),
                header_image,
            )
        except Exception as exc:
            logger.exception("DOCX rendering failed: %s", exc)

    stats = {
        "sources": source_names,
        "chunk_count": len(big_chunks),
        "topic_count": len(topics),
        "ko_count": len(articles),
        "lang": lang_full,
    }
    return articles, file_paths_out, stats
