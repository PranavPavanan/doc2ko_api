"""
Shared FastAPI dependencies: tenant resolution, config loading, LLM factory,
and bootstrap for the bundled Tesseract-OCR and faster-whisper-base folders.

Key points (reconciled against the real codebase, June 2026):
  - Section name in tenant config is `[SupporetedModels]` (sic) with keys
    `langmodels` and `visionmodels` — lower-case.
  - There is NO `[ExcelCSV]` section; processing_mode / cluster_threshold come
    in via the request body and default to `cluster_to_ko` / dynamic.
  - LLM factory signature: get_llm_provider(model_name, config, tenant_name)
  - `[GUI].header_image` is the per-tenant header image consumed by the DOCX
    renderer.
"""
from __future__ import annotations

import configparser
import logging
import os
import platform
from functools import lru_cache
from pathlib import Path
from typing import Optional

from fastapi import Header, HTTPException, status


# Project root — directory that contains config/, Tesseract-OCR/, faster-whisper-base/
PROJECT_ROOT = Path(os.environ.get("DOC2KO_ROOT", ".")).resolve()
CONFIG_ROOT = PROJECT_ROOT / "config"
COMMON_CONFIG = CONFIG_ROOT / "CommonConfig.properties"


def get_common_config_parser() -> configparser.ConfigParser:
    """Read CommonConfig.properties from the canonical, DOC2KO_ROOT-aware path.

    Every module that needs tool paths (mmdc, tesseract, LibreOffice …) should
    call this instead of constructing its own path relative to ``__file__``.
    """
    cfg = configparser.ConfigParser()
    with COMMON_CONFIG.open(encoding="utf-8-sig") as fh:
        cfg.read_file(fh)
    return cfg


# ---------------------------------------------------------------------------
# X-Account-ID dependency
# ---------------------------------------------------------------------------
def require_account_id(
    x_account_id: Optional[str] = Header(default=None, alias="X-Account-ID"),
) -> str:
    """Enforce X-Account-ID and validate the tenant has a config file."""
    if not x_account_id or not x_account_id.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="X-Account-ID header is required.",
        )
    account_id = x_account_id.strip()
    config_path = CONFIG_ROOT / account_id / "config.properties"
    if not config_path.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No tenant config found for account '{account_id}' "
                   f"(expected {config_path}).",
        )
    return account_id


# ---------------------------------------------------------------------------
# Tenant config loading (case-INsensitive; matches the rest of the codebase)
# ---------------------------------------------------------------------------
@lru_cache(maxsize=64)
def load_tenant_config(account_id: str) -> configparser.ConfigParser:
    """Read `config/{ACCOUNT_ID}/config.properties` + `config/CommonConfig.properties`.
    Cached; call `load_tenant_config.cache_clear()` after editing files at runtime.
    """
    cfg = configparser.ConfigParser()  # default optionxform = lowercase
    cfg.read(CONFIG_ROOT / account_id / "config.properties", encoding="utf-8")
    if COMMON_CONFIG.exists():
        cfg.read(COMMON_CONFIG, encoding="utf-8")
    return cfg


def tenant_default_model(account_id: str) -> str:
    cfg = load_tenant_config(account_id)
    raw = (cfg.get("SupporetedModels", "langmodels", fallback="azureai") or "azureai")
    return raw.split(",")[0].strip()


def tenant_header_image(account_id: str) -> str:
    cfg = load_tenant_config(account_id)
    return (cfg.get("GUI", "header_image", fallback="") or "").strip()


def tenant_lang(account_id: str, lang_code: Optional[str] = None) -> str:
    """Resolve the human-readable language name expected by downstream prompts.
    The KO pipelines accept the friendly form ('English', 'Spanish'), not 'en'.
    """
    cfg = load_tenant_config(account_id)
    raw = cfg.get("Lang", "supported_lang", fallback='{"en": "English"}')
    try:
        # supported_lang is stored as a Python-dict literal in the .properties file
        import ast
        lang_map = ast.literal_eval(raw)
    except Exception:
        lang_map = {"en": "English"}
    code = (lang_code or "en").strip().lower()
    return lang_map.get(code, lang_map.get("en", "English"))


# ---------------------------------------------------------------------------
# Tenant logger — matches the existing logs/{ACCOUNT_ID}/app.log convention
# ---------------------------------------------------------------------------
def get_tenant_logger(account_id: str) -> logging.Logger:
    logger_name = f"doc2ko.tenant.{account_id}"
    logger = logging.getLogger(logger_name)
    if logger.handlers:
        return logger
    log_dir = PROJECT_ROOT / "logs" / account_id
    log_dir.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(log_dir / "app.log", encoding="utf-8")
    handler.setFormatter(
        logging.Formatter("%(asctime)s - %(levelname)s - %(name)s - %(message)s")
    )
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return logger


# ---------------------------------------------------------------------------
# LLM resolution
# ---------------------------------------------------------------------------
def resolve_llm(account_id: str, model_name: Optional[str] = None):
    """Instantiate an LLM via llm_factory.get_llm_provider(model_name, config, tenant_name)."""
    from src.llm import get_llm_provider  # lazy — keeps app boot resilient

    provider = (model_name or tenant_default_model(account_id)).strip()
    cfg = load_tenant_config(account_id)
    try:
        return get_llm_provider(provider, cfg, account_id)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Could not initialise LLM provider '{provider}' for "
                   f"tenant '{account_id}': {exc}",
        ) from exc


# ---------------------------------------------------------------------------
# Bootstrap bundled tool paths into CommonConfig.properties
# ---------------------------------------------------------------------------
def _resolve_tool_path(tool: str, root: Path) -> Optional[Path]:
    """Auto-detect paths for various tools based on the tool name."""
    import shutil
    os_name = platform.system()
    
    if tool == "pytesseract.path":
        for base in [root / "vendor" / "Tesseract-OCR", root / "Tesseract-OCR"]:
            if not base.exists():
                continue
            for c in [base / "tesseract.exe", base / "tesseract", base / "bin" / "tesseract"]:
                if c.exists():
                    return c
    
    elif tool == "whisper.model.path":
        for candidate in [root / "models" / "faster-whisper-base", root / "faster-whisper-base"]:
            if candidate.exists():
                return candidate
    
    elif tool == "mmdclocation":
        mmdc = shutil.which("mmdc")
        if mmdc:
            return Path(mmdc)
        if os_name == "Windows":
            npm_path = Path(os.environ.get("APPDATA", "")) / "npm" / "mmdc.cmd"
            if npm_path.exists():
                return npm_path
    
    elif tool == "libreoffice":
        if os_name == "Windows":
            for c in [Path(r"C:\Program Files\LibreOffice\program\soffice.exe"),
                     Path(r"C:\Program Files (x86)\LibreOffice\program\soffice.exe")]:
                if c.exists():
                    return c
        else:
            soffice = shutil.which("soffice")
            if soffice:
                return Path(soffice)
            if os_name == "Darwin":
                mac_path = Path("/Applications/LibreOffice.app/Contents/MacOS/soffice")
                if mac_path.exists():
                    return mac_path
    
    elif tool == "puppeteer.path":
        candidates = []
        if os_name == "Windows":
            candidates = [
                Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
                Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
                Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
            ]
        elif os_name == "Darwin":
            candidates = [Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")]
        else:
            candidates = [Path("/usr/bin/google-chrome"), Path("/usr/bin/chromium-browser"), Path("/usr/bin/chromium")]
        for c in candidates:
            if c.exists():
                return c
    
    return None


def bootstrap_common_config() -> None:
    """Populate `CommonConfig.properties` with the bundled tool paths if blank.

    Existing non-empty values are preserved — we only fill missing keys.
    `src/ingestion/extractors.py` (Tesseract) and `src/ingestion/video_processor.py` (Whisper)
    both re-read this file at call-time, so writing it on startup is enough.
    """
    if not COMMON_CONFIG.exists():
        # Don't silently create a new file; the tenant deploy is expected to
        # ship one. Just log a warning and bail.
        logging.getLogger("doc2ko.api").warning(
            "CommonConfig.properties not found at %s — bundled tool paths "
            "were not auto-resolved.",
            COMMON_CONFIG,
        )
        return

    cfg = configparser.ConfigParser()
    cfg.read(COMMON_CONFIG, encoding="utf-8")
    if not cfg.has_section("Path"):
        cfg.add_section("Path")

    changed = False

    def _maybe_set(key: str, value: Optional[Path]) -> None:
        nonlocal changed
        existing = (cfg.get("Path", key, fallback="") or "").strip()
        if existing or value is None:
            return
        cfg.set("Path", key, str(value))
        changed = True

    for tool in ["pytesseract.path", "whisper.model.path", "mmdclocation", "libreoffice", "puppeteer.path"]:
        _maybe_set(tool, _resolve_tool_path(tool, PROJECT_ROOT))

    # Ensure TESSDATA_PREFIX is set for Tesseract regardless of who calls it.
    tess_bin = cfg.get("Path", "pytesseract.path", fallback="").strip()
    if tess_bin:
        tessdata = Path(tess_bin).parent / "tessdata"
        if tessdata.exists():
            os.environ.setdefault("TESSDATA_PREFIX", str(tessdata))

    if changed:
        with COMMON_CONFIG.open("w", encoding="utf-8") as fh:
            cfg.write(fh)
        # Invalidate any cached configs that included the old (blank) values.
        load_tenant_config.cache_clear()
        logging.getLogger("doc2ko.api").info(
            "Bootstrapped CommonConfig.properties (os=%s, root=%s).",
            platform.system(),
            PROJECT_ROOT,
        )
