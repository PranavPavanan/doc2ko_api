"""
Standalone KO Generator
Automatically processes documents and generates Knowledge Articles without user interaction
"""

import os
import io
import re
import ast
import sys
import json
import uuid
import stat
import time
import base64
import shutil
import zipfile
import logging
import asyncio
import ctypes
import tempfile
import threading
import subprocess
import configparser
from glob import glob
from typing import Dict, List, Optional
from pathlib import Path
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from logging.handlers import RotatingFileHandler
from utils.subprocess_utils import run_hidden

import yaml
import contextvars
import pythoncom
import tiktoken
from win32com import client
from contextvars import ContextVar
from pydantic import BaseModel, Field
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

# LangChain and related modules
from langchain.prompts import PromptTemplate
from langchain.output_parsers import PydanticOutputParser, RetryWithErrorOutputParser
from langchain_core.runnables import RunnableLambda, RunnableParallel
from langchain.text_splitter import CharacterTextSplitter
from langchain_text_splitters import RecursiveCharacterTextSplitter
from langchain_core.messages import SystemMessage, HumanMessage

# from docx
from json_to_docx_new import create_individual_word_documents

# Local API modules
from API_.sama_updated import (
    read_docx,
    process_pdf,
    convert_to_markdown,
    extract_text_from_pptx,
    get_text_from_image
)

# from getllm
from llm_factory import get_llm_provider, ModelNotFoundException

# from ProcessVideo - optional for video support
try:
    from API_.ProcessVideo import (
        convert_to_mp4,
        get_audio_from_video,
        get_text_from_audio,
        create_screenshot
    )
    VIDEO_SUPPORT = True
except ImportError as e:
    VIDEO_SUPPORT = False
    print(f"Warning: Video processing disabled due to missing dependencies: {e}")


# ==================== Configuration ====================

# Input/Output Configuration
INPUT_FOLDER = "./input_documents"           # Folder containing documents to process
OUTPUT_FOLDER = "./output_results"           # Main output folder
ACCOUNT_ID = "DEMO"                          # Account/config to use
MODEL_NAME = "azureai"                       # LLM model to use
OCR_METHOD = "azureai"                       # OCR method (azureai, tesseract, florence)
LANGUAGE = "en"                              # Language code
TOPIC_COUNT = 15                             # Number of topics to extract

# Prompts
TOPIC_PROMPT = """You are an expert technical content analyst. Extract distinct, meaningful topics from the provided document.

Guidelines:
- Each topic must be unique and represent a specific problem, procedure, or concept
- Topics should be clear, specific, and searchable
- Avoid overly broad or generic topics
- Focus on actionable items that would make good knowledge articles
- Include configuration steps, troubleshooting procedures, how-to guides, and error resolutions
"""

KO_PROMPT = """You are an expert technical writer. Create a comprehensive knowledge article based STRICTLY on the provided topic and context.

CRITICAL GROUNDING RULES â€” READ CAREFULLY:
- Every fact, step, error code, system name, field name, and configuration detail MUST come directly from the provided context.
- Do NOT invent steps, assume default values, or add information that is not present in the context.
- If the context does not describe a specific step, do not fabricate it. Only document what is explicitly stated.
- Do NOT generalise or pad the resolution with common IT advice not present in the context.

The knowledge article must include:
- A clear short description (concise summary, grounded in the context)
- A detailed long description (50-60 words, grounded in the context)
- Symptoms that indicate when this article applies (from the context)
- Root causes of the issue or prerequisite conditions (from the context)
- Step-by-step resolution with complete details (500-800 words minimum, strictly from the context)
- Estimated time to complete (AET in minutes, based on the complexity described in context)
- A success message for support engineers
- MANDATORY: A mermaid flowchart diagram showing the exact resolution process steps described in the context. Use 'flowchart TD' syntax. Every box must map to an actual step from the resolution. You MUST always provide a non-empty mermaidDiagram.
- Referenced image IDs from the context if applicable

Hallucination is strictly forbidden. Stick to the context.
"""


# ==================== Global Variables ====================

# Context variables
account = ContextVar("account_id")
current_config = ContextVar("current_config")
supported_lang = ContextVar("supported_lang")
supported_llm_models = ContextVar("supported_llm_models")
supported_vision_models = ContextVar("supported_vision_models")
soffice_paths = ContextVar("soffice_paths")
tries = ContextVar("tries", default=3)
sleep_time = ContextVar("sleep_time")
document_context_size = ContextVar("document_context_size")
context_splitter = ContextVar("context_splitter")
ko_similarity_overlap = ContextVar("ko_similarity_overlap")
n_parallel_process = ContextVar("n_parallel_process")
session_id_global = ContextVar("session_id_global", default="xxxxx")


def _base_dir() -> str:
    """Root directory â€” works both as a script and as a PyInstaller exe."""
    if getattr(sys, 'frozen', False):
        return os.path.join(os.path.dirname(sys.executable), '_internal')
    return os.path.dirname(os.path.abspath(__file__))


def _load_skipped_components() -> set:
    """
    Read skipped_components.json written by install_dependencies.py.
    Returns a set of skipped component names: 'tesseract', 'whisper', 'mermaid'.
    Falls back to empty set if file is missing (all components assumed installed).
    """
    try:
        if getattr(sys, 'frozen', False):
            marker = Path(os.path.dirname(sys.executable)) / "skipped_components.json"
        else:
            marker = Path(os.path.dirname(os.path.abspath(__file__))) / "skipped_components.json"
        if marker.exists():
            with open(marker, encoding="utf-8") as f:
                data = json.load(f)
            return set(data.get("skipped", []))
    except Exception:
        pass
    return set()


SKIPPED_COMPONENTS: set = _load_skipped_components()


def _ensure_mmdc_node_modules(base: str) -> None:
    """
    The installer ships mmdc/node_modules as a zip to keep the install
    package small. On first launch, extract it in-place so mmdc.cmd can
    resolve @mermaid-js/mermaid-cli/src/cli.js. Idempotent: a noop once
    extracted.
    """
    try:
        mmdc_dir = Path(base) / "mmdc"
        # Check nested commander (runtime dep) â€” cli.js exists even in partial extracts
        commander_dir = mmdc_dir / "node_modules" / "@mermaid-js" / "mermaid-cli" / "node_modules" / "commander"
        if commander_dir.exists():
            return
        zip_path = mmdc_dir / "node_modules.zip"
        if not zip_path.exists():
            return
        print("Extracting bundled Mermaid dependencies (first run, ~80 MB)...")
        import zipfile
        with zipfile.ZipFile(str(zip_path), "r") as zf:
            zf.extractall(str(mmdc_dir))
        if cli_js.exists():
            try:
                zip_path.unlink()  # free disk
            except Exception:
                pass
            print("Mermaid dependencies extracted.")
    except Exception as _e:
        # never crash the app due to extraction issues â€” fall back to .mmd-only output
        print(f"Warning: could not extract mmdc node_modules: {_e}")


def _write_bundled_paths() -> None:
    """
    Write bundled tool paths into CommonConfig.properties at startup.
    Always uses bundled tools from _internal/ â€” never falls back to system
    installs. This ensures consistent behaviour regardless of what the user
    has installed on their machine.
    LibreOffice is the only exception â€” it is never bundled and requires a
    manual system install.
    """
    try:
        base = _base_dir()
        # Ensure bundled mmdc node_modules is extracted before we write its path
        _ensure_mmdc_node_modules(base)
        cc_path = os.path.join(base, "config", "CommonConfig.properties")
        if not os.path.exists(cc_path):
            return

        config = configparser.ConfigParser()
        with open(cc_path, encoding="utf-8-sig") as f:
            config.read_file(f)
        if not config.has_section("Path"):
            config.add_section("Path")

        # Detect all paths â€” bundled only (except LibreOffice which is system-only)
        # Always write every key, even if blank, to prevent stale system paths persisting

        # Bundled Tesseract â€” always use _internal/Tesseract-OCR/
        tess = os.path.join(base, "Tesseract-OCR", "tesseract.exe")
        config.set("Path", "pytesseract.path", tess if os.path.exists(tess) else "")

        # Bundled Whisper model â€” always use _internal/faster-whisper-base/
        whisper = os.path.join(base, "faster-whisper-base")
        config.set("Path", "whisper.model.path", (whisper + os.sep) if os.path.exists(whisper) else "")

        # Bundled mmdc â€” search _internal/mmdc/ in base and installed app location
        mmdc_path = ""
        _mmdc_search_bases = [base]
        # When running as script (dev), also check the installed app's _internal folder
        if not getattr(sys, 'frozen', False):
            import glob as _glob
            for _installed in _glob.glob(
                os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "KO_Generator_V3", "_internal")
            ):
                _mmdc_search_bases.append(_installed)
        for _search_base in _mmdc_search_bases:
            for mmdc_candidate in [
                os.path.join(_search_base, "mmdc", "mmdc.cmd"),
                os.path.join(_search_base, "mmdc", "bin", "mmdc.cmd"),
            ]:
                if os.path.exists(mmdc_candidate):
                    mmdc_path = mmdc_candidate
                    break
            if mmdc_path:
                break
        config.set("Path", "mmdcLocation", mmdc_path)

        # Bundled Puppeteer â€” search _internal/puppeteer/ in base and installed app location
        pup_path = ""
        for _search_base in _mmdc_search_bases:
            pup_base = os.path.join(_search_base, "puppeteer")
            if os.path.exists(pup_base):
                for root, _, files in os.walk(pup_base):
                    if "chrome-headless-shell.exe" in files:
                        pup_path = os.path.join(root, "chrome-headless-shell.exe")
                        break
            if pup_path:
                break
        config.set("Path", "puppeteer.path", pup_path)

        # LibreOffice â€” never bundled, check standard system install locations only
        lo_path = ""
        for lo in [
            r"C:\Program Files\LibreOffice\program\soffice.exe",
            r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
        ]:
            if os.path.exists(lo):
                lo_path = lo
                break
        config.set("Path", "LibreOffice", lo_path)

        with open(cc_path, "w", encoding="utf-8") as f:
            config.write(f)

    except Exception:
        pass  # never crash the app


# Write bundled paths immediately at import time
_write_bundled_paths()

# Suppress harmless 'Event loop is closed' noise from httpx/anyio cleanup
# on Python 3.12+ Windows after asyncio.run() exits.
import warnings as _warnings
_warnings.filterwarnings(
    "ignore",
    message=".*Event loop is closed.*",
    category=RuntimeWarning,
)


def _force_rmtree(path: str) -> None:
    """shutil.rmtree with a Windows read-only-file workaround."""
    def _onerror(func, fpath, exc_info):
        try:
            os.chmod(fpath, stat.S_IWRITE)
            func(fpath)
        except Exception:
            pass
    shutil.rmtree(path, onerror=_onerror)



def _auto_configure():
    """
    Silently re-detect tool paths and update CommonConfig.properties on every run.
    This ensures paths stay correct even if tools are installed/moved after first setup.
    Runs the bundled configure_paths.py using the bundled Python interpreter.
    Falls back gracefully if the script or Python is not found.
    """
    try:
        base = _base_dir()
        python_exe = os.path.join(base, "python", "python.exe")
        script    = os.path.join(base, "scripts", "configure_paths.py")

        if not os.path.exists(python_exe) or not os.path.exists(script):
            return  # not running from installed exe, skip silently

        # Run non-interactively â€” only update paths, skip folder prompts
        # We pass SKIP_FOLDER_PROMPT env var which configure_paths.py checks
        env = os.environ.copy()
        env["SKIP_FOLDER_PROMPT"] = "1"
        env["INSTALL_DIR"] = os.path.dirname(base)  # parent of _internal

        run_hidden(
            [python_exe, script],
            env=env,
            timeout=30,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass  # never crash the app due to configure failure


# ==================== Logging Setup ====================

def _user_data_dir() -> str:
    """Writable user data directory â€” works both frozen and as script."""
    if getattr(sys, 'frozen', False):
        # Installed exe: use parent of _internal (the app install folder)
        return os.path.dirname(os.path.dirname(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def setup_logger(account_id: str, log_dir: str = None) -> logging.Logger:
    """Setup a logger for the account â€” console only, no file logging."""
    logger = logging.getLogger(f"ko_generator.{account_id}")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    # Console handler only
    ch = logging.StreamHandler()
    ch.setLevel(logging.INFO)
    ch.setFormatter(logging.Formatter('%(asctime)s - %(levelname)s - %(message)s'))
    logger.addHandler(ch)

    return logger


# ==================== Load Configuration ====================

def load_configuration(account_id: str, logger: logging.Logger):
    """Load configuration for the specified account"""
    try:
        # Load common config
        common_config = configparser.ConfigParser()
        _cc_path = os.path.join(_base_dir(), "config", "CommonConfig.properties")
        with open(_cc_path, encoding="utf-8-sig") as _f:
            common_config.read_file(_f)
        soffice_paths.set(common_config.get("Path", "LibreOffice", fallback=""))

        # Load account config
        config_path = os.path.join(_base_dir(), "config", account_id, "config.properties")
        if not os.path.exists(config_path):
            raise FileNotFoundError(f"Configuration not found for account: {account_id}")

        config = configparser.ConfigParser()
        with open(config_path, encoding='utf-8-sig') as _cf:
            config.read_file(_cf)
        current_config.set(config)

        # Set context variables
        account.set(account_id)
        supported_lang.set(ast.literal_eval(config.get('Lang', 'supported_lang')))
        supported_llm_models.set(config.get('SupporetedModels', 'LangModels').split(','))
        supported_vision_models.set(config.get('SupporetedModels', 'VisionModels').split(','))

        tries.set(int(config.get('Tries', 'tries').strip()))
        sleep_time.set(int(config.get('Tries', 'sleeptime').strip()))

        document_context_size.set(int(config.get('Constant', 'document_context_size').strip()))
        ko_similarity_overlap.set(float(config.get('Constant', 'ko_similarity_overlap').strip()))
        n_parallel_process.set(int(config.get('Constant', 'n_parallel_process').strip()))

        logger.info(f"Configuration loaded successfully for account: {account_id}")
        return config

    except Exception as e:
        logger.error(f"Error loading configuration: {str(e)}")
        raise


def get_folders_from_config(account_id: str) -> tuple[str, str]:
    config = configparser.ConfigParser()
    config.read(os.path.join(_base_dir(), "config", account_id, "config.properties"))
    input_f = config.get("Folders", "input_folder", fallback="").strip().strip('"').strip("'")
    output_f = config.get("Folders", "output_folder", fallback="").strip().strip('"').strip("'")
    return (input_f or INPUT_FOLDER), (output_f or OUTPUT_FOLDER)


def validate_config_paths(logger: logging.Logger) -> bool:
    common_config = configparser.ConfigParser()
    _cc_path = os.path.join(_base_dir(), "config", "CommonConfig.properties")
    with open(_cc_path, encoding="utf-8-sig") as _f:
        common_config.read_file(_f)

    # If skipped_components.json doesn't exist (no installer ran),
    # treat all optional components as non-critical â€” only fail on missing paths
    # that actually exist in config but point to wrong locations.
    skipped = SKIPPED_COMPONENTS

    checks = [
        ("mmdcLocation",       "mmdc (Mermaid CLI)",      "mermaid"   not in skipped),
        ("LibreOffice",        "LibreOffice soffice.exe", False),
        ("puppeteer.path",     "Puppeteer Chrome shell",  "mermaid"   not in skipped),
        ("whisper.model.path", "faster-whisper model",    "whisper"   not in skipped),
        ("pytesseract.path",   "Tesseract OCR",           "tesseract" not in skipped),
    ]
    all_ok = True
    for key, label, critical in checks:
        if key == "mmdcLocation"       and "mermaid"   in skipped:
            logger.info("SKIP %-22s (not installed by user choice)", label); continue
        if key == "puppeteer.path"     and "mermaid"   in skipped:
            logger.info("SKIP %-22s (not installed by user choice)", label); continue
        if key == "whisper.model.path" and "whisper"   in skipped:
            logger.info("SKIP %-22s (not installed by user choice)", label); continue
        if key == "pytesseract.path"   and "tesseract" in skipped:
            logger.info("SKIP %-22s (not installed by user choice)", label); continue

        raw = common_config.get("Path", key, fallback="").strip()
        if not raw:
            # Path not set â€” warn but never hard-fail (configure_paths will set it)
            logger.warning("Optional path not set: '%s' (%s)", key, label)
            continue
        if not Path(raw).exists():
            msg = f"'{key}' does not exist: {raw} ({label})"
            if critical:
                logger.error("INVALID PATH: %s", msg)
                all_ok = False
            else:
                logger.warning("Optional path not found: %s", msg)
        else:
            logger.info("OK  %-22s -> %s", label, raw)
    return all_ok


# ==================== Load Prompts ====================

def load_prompts(logger: logging.Logger):
    """Load prompts from YAML file"""
    try:
        with open(os.path.join(_base_dir(), "config", "prompts.yaml"), "r", encoding="utf-8") as pf:
            prompts_cfg = yaml.safe_load(pf)

        video_screenshot_prompt = prompts_cfg["video_screenshot_prompt"].strip()
        query_guidance_prompt = prompts_cfg["query_guidance_prompt"].strip()

        logger.info("Prompts loaded successfully")
        return video_screenshot_prompt, query_guidance_prompt

    except Exception as e:
        logger.error(f"Error loading prompts: {str(e)}")
        raise


# ==================== Text Splitter ====================

encoding = tiktoken.get_encoding("o200k_base")

def tiktoken_len(text: str) -> int:
    return len(encoding.encode(text))

text_splitter = RecursiveCharacterTextSplitter(
    chunk_size=80000,
    chunk_overlap=300,
    length_function=tiktoken_len,
    is_separator_regex=False,
)


# ==================== Pydantic Models ====================

class KO(BaseModel):
    short_description: str = Field(..., description="A brief and short description of document")
    long_description: str = Field(..., description="A detailed description of 50-60 words")
    symptoms: str = Field(..., description="Observable signs that indicate the problem")
    causes: str = Field(..., description="Underlying reasons for the problem")
    resolution_note: str = Field(..., description="Step by step 500-800 word detailed resolution strictly derived from the provided context â€” no invented steps")
    AET: int = Field(..., description="Time in minutes for implementation")
    resolution_summary: str = Field(..., description="Success message for support engineers")
    Relevancy: int = Field(..., description="Relevancy score 0-95")
    Clarity: int = Field(..., description="Clarity score 0-100")
    Completeness: int = Field(..., description="Completeness score 0-100")
    Conciseness: int = Field(..., description="Conciseness score 0-100")
    mermaidDiagram: str = Field(..., description="MANDATORY non-empty mermaid flowchart (flowchart TD syntax) mapping every resolution step from the context. Must never be empty string.")
    list_of_referenced_images: List[str] = Field(default=[], description="List of image IDs")

    def getko(self, topic):
        return {
            "topic": topic,
            "short_description": self.short_description,
            "long_description": self.long_description,
            "symptoms": self.symptoms,
            "causes": self.causes,
            "resolution_summary": self.resolution_summary,
            "resolution_note": self.resolution_note,
            "AET": self.AET,
            "Relevancy": (self.Relevancy + self.Clarity + self.Completeness + self.Conciseness) / 4,
            "mermaidDiagram": self.mermaidDiagram,
            "list_of_referenced_images": self.list_of_referenced_images,
        }


class ListKo(BaseModel):
    list_ko: list[KO] = Field(..., description="List of KO")


class Topic(BaseModel):
    topic: str = Field(..., description="unique topic from document")
    relevant_context: List[str] = Field(..., description="List of context chunk IDs")


class TopicList(BaseModel):
    Topics: List[Topic] = Field(..., validation_alias='topics')
    
    model_config = {'populate_by_name': True}


class MajorVideoScreenShot(BaseModel):
    major_timestamp: str = Field(..., description="Exact timestamp in seconds")
    description: str = Field(..., description="Description of what's happening on screen")


class ListScreenShot(BaseModel):
    allscreensshot: List[MajorVideoScreenShot] = Field(..., description="List of screenshots")


# ==================== Helper Functions ====================

def split_context(content, session_id, config, logger):
    """Split content into chunks and save lookup"""
    try:
        logger.info("Splitting context for session_id: %s", session_id)

        chunks = CharacterTextSplitter(
            chunk_size=int(config.get('Constant', 'document_context_size').strip()),
            chunk_overlap=50
        ).create_documents([content])

        combined_chunks = ''
        total_context = {}

        for chunk in chunks:
            chunk_id = f"##{uuid.uuid4().hex[:7]}"
            combined_chunks += f"""Context_Chunk_id :: `{chunk_id}`\nContext :: {chunk.page_content} \n"""
            total_context[chunk_id] = chunk.page_content

        lookup_dir = os.path.join(_user_data_dir(), "lookup")
        os.makedirs(lookup_dir, exist_ok=True)
        lookup_file = os.path.join(lookup_dir, f"{session_id}.json")

        if os.path.exists(lookup_file):
            with open(lookup_file, "r", encoding="utf-8") as f:
                history_chunks = json.load(f)
            total_context.update(history_chunks)

        with open(lookup_file, "w", encoding="utf-8") as f:
            json.dump(total_context, f, indent=4, ensure_ascii=False)

        logger.info("Context split complete: %d chunks", len(chunks))
        return combined_chunks

    except Exception as e:
        logger.error("Error splitting context: %s", str(e))
        return str(e)


def get_from_look_up(session_id, context_ids, topic, logger):
    """Retrieve context from lookup file"""
    lookup_path = os.path.join(_user_data_dir(), "lookup", f"{session_id}.json")
    if not os.path.exists(lookup_path):
        logger.warning("Lookup file not found for session_id: %s", session_id)
        return None

    with open(lookup_path, "r", encoding="utf-8") as f:
        all_chunks = json.load(f)

    all_text = []
    for c_id in context_ids:
        chunk_text = all_chunks.get(c_id)
        if chunk_text:
            all_text.append(chunk_text)

    result = "\n".join(all_text).strip()
    if not result:
        logger.info("No matching context chunks for topic: %s", topic)
        return None

    logger.info("Retrieved %d context chunks for topic: %s", len(all_text), topic)
    return result


_SOFFICE_LOCK = threading.Lock()


def convert_doc_to_docx(file_path, logger):
    """
    Converts .doc to .docx via LibreOffice headless.
    - Global lock: LibreOffice is not thread-safe.
    - Safe temp filename: avoids LibreOffice misreading dots in the stem.
    - Resets SetDllDirectory: prevents 0xC0000142 crash inside PyInstaller EXE.
    """
    file_path = os.path.abspath(file_path)
    logger.info("Starting .doc conversion: %s", file_path)

    if not os.path.exists(file_path):
        raise FileNotFoundError(f"File not found: {file_path}")

    soffice_path = soffice_paths.get()
    out_dir = os.path.dirname(file_path)
    safe_name = f"conv{uuid.uuid4().hex}.doc"
    safe_path = os.path.join(out_dir, safe_name)

    # Reset PyInstaller DLL search path so soffice finds its own DLLs
    if getattr(sys, 'frozen', False):
        ctypes.windll.kernel32.SetDllDirectoryW(None)

    shutil.copy2(file_path, safe_path)
    try:
        with _SOFFICE_LOCK:
            result = run_hidden(
                [soffice_path, "--headless", "--convert-to", "docx", safe_path, "--outdir", out_dir],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=120,
            )
        stdout = result.stdout.decode(errors="replace")
        stderr = result.stderr.decode(errors="replace")
        if result.returncode != 0:
            logger.error("soffice exit %d | stdout: %s | stderr: %s",
                         result.returncode, stdout[:300], stderr[:300])
            raise RuntimeError(
                f"LibreOffice exited with code {result.returncode} for: {file_path}\n{stderr[:300]}"
            )
        logger.debug("soffice stdout: %s", stdout[:200])
    finally:
        if os.path.exists(safe_path):
            os.remove(safe_path)

    converted_safe = os.path.join(out_dir, os.path.splitext(safe_name)[0] + ".docx")
    converted_file = os.path.splitext(file_path)[0] + ".docx"

    if not os.path.exists(converted_safe):
        raise RuntimeError(f"LibreOffice produced no output for: {file_path}")

    if os.path.exists(converted_file):
        os.remove(converted_file)
    os.rename(converted_safe, converted_file)
    logger.info("Conversion successful: %s", converted_file)
    return converted_file


def filter_unique_file_pairs(file_groups, logger=None, similarity_threshold=None):
    """Filter unique KO documents based on similarity."""
    similarity_threshold = similarity_threshold or ko_similarity_overlap.get()
    logger.info("Filtering unique file pairs with threshold: %f", similarity_threshold)

    # Build map: base_name -> {ext: full_path}
    # Now .docx and .json live in different folders so we key only on stem
    base_to_paths = defaultdict(dict)
    for group in file_groups:
        for file_path in group:
            base, ext = os.path.splitext(file_path)
            base_name = os.path.basename(base)
            base_to_paths[base_name][ext] = file_path

    base_names = list(base_to_paths.keys())

    if not base_names:
        logger.warning("No files to filter")
        return []

    if len(base_names) == 1:
        base_name = base_names[0]
        paths = base_to_paths[base_name]
        result = []
        if '.docx' in paths and '.json' in paths:
            result.append([paths['.docx'], paths['.json']])
        elif '.txt' in paths:
            result.append([paths['.txt']])
        return result

    vectorizer = TfidfVectorizer().fit_transform(base_names)
    similarity_matrix = cosine_similarity(vectorizer)

    selected_indices = []
    for idx in range(len(base_names)):
        if all(similarity_matrix[idx][j] < similarity_threshold for j in selected_indices):
            selected_indices.append(idx)

    unique_pairs = []
    for idx in selected_indices:
        base_name = base_names[idx]
        paths = base_to_paths[base_name]
        if '.docx' in paths and '.json' in paths:
            unique_pairs.append([paths['.docx'], paths['.json']])
        elif '.txt' in paths:
            unique_pairs.append([paths['.txt']])

    logger.info("Unique file pairs: %d, Filtered out: %d",
                len(unique_pairs), len(base_to_paths) - len(selected_indices))
    return unique_pairs


def get_images_stamps_from_video(all_text_with_time_stamp, llm, video_screenshot_prompt, logger):
    """Extract key timestamps from video transcript"""
    logger.info("Extracting image timestamps from video transcript")

    texts_list = text_splitter.create_documents([all_text_with_time_stamp])
    all_list_time_stamp = []

    for index, text_page in enumerate(texts_list):
        logger.debug("Processing text chunk %d", index + 1)
        ssllm = llm.with_structured_output(ListScreenShot)
        retries = 3

        while retries > 0:
            try:
                KeyPoints = ssllm.invoke([
                    SystemMessage(content=video_screenshot_prompt),
                    HumanMessage(content=text_page.page_content),
                ])
                all_list_time_stamp.extend(KeyPoints.allscreensshot)
                logger.info("Extracted key points for chunk %d", index + 1)
                break
            except Exception as e:
                retries -= 1
                logger.warning("Failed to extract key points for chunk %d, retries left: %d",
                             index + 1, retries)
                if retries == 0:
                    logger.error("Exhausted retries for chunk %d: %s", index + 1, str(e))

    list_time_stamp = [(i.major_timestamp, i.description) for i in all_list_time_stamp]
    logger.info("Total timestamps extracted: %d", len(list_time_stamp))
    return list_time_stamp


# ==================== Core Processing Functions ====================

async def extract_generate_topics(
    file_path: str,
    llm,
    ocr_method: str,
    lang: str,
    image_analysis_semaphore,
    uploads_folder,
    template1,
    result_path,
    session_id,
    config,
    video_screenshot_prompt,
    logger
):
    """Extract text and generate topics from a file"""
    try:
        filename = os.path.basename(file_path)
        logger.info("Processing file: %s", filename)

        # Process based on file type
        if filename.endswith((".png", ".jpeg", ".jpg", ".wmf")):
            if ocr_method == "tesseract" and "tesseract" in SKIPPED_COMPONENTS:
                logger.warning("Tesseract not installed â€” skipping image file: %s", filename)
                return filename, "", [{
                    "status_code": 400,
                    "message": (
                        "Tesseract OCR was not installed during setup and ocr_method is set to 'tesseract'. "
                        "Image files cannot be processed. "
                        "Either re-run the installer and check 'Tesseract OCR', "
                        "or change ocr_method to 'azureai' in your config."
                    )
                }]
            all_text = await asyncio.to_thread(
                get_text_from_image, file_path, ocr_method, uploads_folder, llm, result_path
            )

        elif filename.endswith((".wav", ".mp3")):
            if "whisper" in SKIPPED_COMPONENTS:
                logger.warning("Whisper not installed â€” skipping audio file: %s", filename)
                return filename, "", [{
                    "status_code": 400,
                    "message": (
                        "Faster-Whisper was not installed during setup. "
                        "Audio files cannot be processed. "
                        "Re-run the installer and check 'Faster-Whisper' to enable audio support."
                    )
                }]
            if not VIDEO_SUPPORT:
                logger.warning("Audio processing not available - skipping %s", filename)
                return filename, "", [{"status_code": 400, "message": "Video processing not available"}]
            logger.info("Processing audio file: %s", filename)
            all_text, _ = await asyncio.to_thread(
                get_text_from_audio, file_path, n_parallel_process=n_parallel_process.get()
            )

        elif filename.endswith((".mp4", ".mkv", ".wmv")):
            if "whisper" in SKIPPED_COMPONENTS:
                logger.warning("Whisper not installed â€” skipping video file: %s", filename)
                return filename, "", [{
                    "status_code": 400,
                    "message": (
                        "Faster-Whisper was not installed during setup. "
                        "Video files cannot be processed. "
                        "Re-run the installer and check 'Faster-Whisper' to enable video support."
                    )
                }]
            if not VIDEO_SUPPORT:
                logger.warning("Video processing not available - skipping %s", filename)
                return filename, "", [{"status_code": 400, "message": "Video processing not available"}]
            if filename.endswith((".mkv", ".wmv")):
                status_flag, status, result = await asyncio.to_thread(convert_to_mp4, file_path)
                logger.info("%s converted to mp4: %s", filename, status_flag)
                if not status_flag:
                    raise ValueError(f"Cannot convert to .mp4: {filename}")
                mp4_path = str(Path(file_path).with_suffix(".mp4"))
                # Delete the converted mp4 immediately after use â€” original wmv/mkv goes to archive
                _converted_mp4 = mp4_path
            else:
                mp4_path = file_path
                _converted_mp4 = None

            audio_path = await asyncio.to_thread(
                get_audio_from_video,
                uploads_folder,
                mp4_path,
            )

            if not audio_path or not os.path.exists(audio_path):
                raise Exception(f"Failed to extract audio from: {filename}. ffmpeg could not process the video.")

            all_text, all_text_with_time_stamp = await asyncio.to_thread(
                get_text_from_audio, audio_path, n_parallel_process=n_parallel_process.get()
            )

            if (all_text in ("MEMORY_ERROR",) or
                    (isinstance(all_text, str) and all_text.startswith("UNEXPECTED_ERROR")) or
                    all_text_with_time_stamp is None):
                raise Exception(f"Transcription failed for: {filename} â€” {all_text}")

            list_time_stamp = await asyncio.to_thread(
                get_images_stamps_from_video, all_text_with_time_stamp, llm,
                video_screenshot_prompt, logger
            )

            if ocr_method == "azureai":
                image_id_with_text = await asyncio.to_thread(
                    create_screenshot, file_path, list_time_stamp, result_path, ocr_method, llm
                )
            else:
                image_id_with_text = await asyncio.to_thread(
                    create_screenshot, file_path, list_time_stamp, result_path, ocr_method
                )
            all_text += "Here are the images_id's with image analysis: " + ", ".join(image_id_with_text)

            # Clean up converted mp4 â€” original wmv/mkv will be archived
            if _converted_mp4 and os.path.exists(_converted_mp4):
                try:
                    os.remove(_converted_mp4)
                    logger.info("Deleted converted mp4: %s", _converted_mp4)
                except Exception as e:
                    logger.warning("Could not delete converted mp4 %s: %s", _converted_mp4, e)

        else:
            # Document processing
            if ocr_method == "tesseract" and "tesseract" in SKIPPED_COMPONENTS:
                logger.warning("Tesseract not installed â€” cannot use tesseract OCR for: %s", filename)
                return filename, "", [{
                    "status_code": 400,
                    "message": (
                        "Tesseract OCR was not installed during setup and ocr_method is set to 'tesseract'. "
                        f"{filename} cannot be processed. "
                        "Either re-run the installer and check 'Tesseract OCR', "
                        "or change ocr_method to 'azureai' in your config."
                    )
                }]

            if ocr_method == "tesseract":
                if filename.endswith(".pdf"):
                    content = await process_pdf(file_path, image_upload_path=result_path)
                    all_text = "".join(convert_to_markdown(item) for item in content)
                elif filename.endswith((".doc", ".docx")):
                    if filename.endswith(".docx"):
                        content = await read_docx(file_path, image_upload_path=result_path)
                    else:
                        # .doc requires LibreOffice
                        soffice = soffice_paths.get()
                        if not soffice or not Path(soffice).exists():
                            return filename, "", [{
                                "status_code": 400,
                                "message": (
                                    "LibreOffice is not installed. "
                                    ".doc files cannot be converted. "
                                    "Install LibreOffice from https://www.libreoffice.org and re-run the installer."
                                )
                            }]
                        temp_docx_path = await asyncio.to_thread(convert_doc_to_docx, file_path, logger)
                        try:
                            content = await read_docx(temp_docx_path, image_upload_path=result_path)
                        finally:
                            if temp_docx_path and os.path.exists(temp_docx_path):
                                os.remove(temp_docx_path)
                    all_text = "".join(convert_to_markdown(item) for item in content)
                elif filename.endswith(".pptx"):
                    all_text = await asyncio.to_thread(extract_text_from_pptx, file_path)
                else:
                    return filename, "", [{"status_code": 400, "message": f"Unsupported file format: {filename}"}]

            elif ocr_method == "azureai":
                if filename.endswith(".pdf"):
                    content = await process_pdf(
                        file_path, process_with_llm=llm,
                        _image_analysis_semaphore=image_analysis_semaphore,
                        image_upload_path=result_path
                    )
                    all_text = "".join(convert_to_markdown(item) for item in content)
                elif filename.endswith(".pptx"):
                    all_text = await asyncio.to_thread(extract_text_from_pptx, file_path)
                elif filename.endswith((".doc", ".docx")):
                    if filename.endswith(".docx"):
                        content = await read_docx(
                            file_path, process_with_llm=llm,
                            _image_analysis_semaphore=image_analysis_semaphore,
                            image_upload_path=result_path
                        )
                    else:
                        # .doc requires LibreOffice
                        soffice = soffice_paths.get()
                        if not soffice or not Path(soffice).exists():
                            return filename, "", [{
                                "status_code": 400,
                                "message": (
                                    "LibreOffice is not installed. "
                                    ".doc files cannot be converted. "
                                    "Install LibreOffice from https://www.libreoffice.org and re-run the installer."
                                )
                            }]
                        temp_docx_path = await asyncio.to_thread(convert_doc_to_docx, file_path, logger)
                        try:
                            content = await read_docx(
                                temp_docx_path, process_with_llm=llm,
                                _image_analysis_semaphore=image_analysis_semaphore,
                                image_upload_path=result_path
                            )
                        finally:
                            if temp_docx_path and os.path.exists(temp_docx_path):
                                os.remove(temp_docx_path)
                    all_text = "".join(convert_to_markdown(item) for item in content)
                else:
                    return filename, "", [{"status_code": 400, "message": f"Unsupported file format: {filename}"}]

        # Split into chunks and generate topics
        texts_list = text_splitter.create_documents([all_text])

        def process_text(fname, text, log):
            tokenlength = tiktoken_len(text.page_content)
            if tokenlength > 80000:
                log.warning("Token length exceeded 80000: %d. Sleeping 50 seconds", tokenlength)
                time.sleep(50)
            log.info("Processing document chunk: %d tokens", tokenlength)
            text_split = split_context(text.page_content, session_id, config, log)
            return generate_topics(fname, text_split, llm, lang, template1, session_id, config, log)

        def _run_topic_chunks():
            _t, _l = [], {}
            with ThreadPoolExecutor() as executor:
                futures = [
                    executor.submit(contextvars.copy_context().run, process_text, filename, text, logger)
                    for text in texts_list
                ]
                for future in as_completed(futures):
                    _topic, _list_object = future.result()
                    _t.extend(_topic)
                    _l |= _list_object
            return _t, _l

        _Topics, _list_topics_obj = await asyncio.to_thread(_run_topic_chunks)

        logger.info("Topic generation complete for file: %s", filename)
        return filename, _list_topics_obj, _Topics

    except Exception as e:
        logger.error("Error processing file %s: %s", filename, str(e), exc_info=True)
        return filename, "", [{"status_code": 400, "message": str(e)}]


def generate_topics(filename, text, llm, lang, template1, session_id, config, logger):
    """Generate topics from text"""
    try:
        template1 += """,Your responses must follow this exact structure given below:""" \
                    """class Topic(BaseModel):
                        topic: str
                        relevant_context: List of relevant context_chunk_id's for topic

                    class TopicList(BaseModel):
                        Topics: List[Topic] """ \
                    """Only unique Topics must be Provided and ALL relevant context_chunk_id must be added."""

        template2 = f"""\nDocument information: {text}\n\n Strictly follow the specified format."""
        template = [
            SystemMessage(content=str(template1)),
            HumanMessage(str(template2) + f"\n\nProvide the response **strictly in {lang}**:")
        ]

        topicllm = llm.with_structured_output(TopicList)

        _tries = tries.get()
        _sleep = sleep_time.get()

        while _tries > 0:
            try:
                logger.info("Invoking LLM for topic generation, attempt %d", tries.get() - _tries + 1)
                result = topicllm.invoke(template)
                logger.debug("LLM response type: %s", type(result))

                # Handle both dict and object responses
                if isinstance(result, dict):
                    # Try both uppercase (Azure/Google) and lowercase (AWS) field names
                    _list_of_topics = result.get('Topics', result.get('topics', []))
                else:
                    _list_of_topics = result.Topics

                _list_topics_with_content = {}
                _Topics = []
                for topic_obj in _list_of_topics:
                    # Handle both dict and object
                    if isinstance(topic_obj, dict):
                        topic_text = topic_obj.get('topic', '').strip()
                        context_ids = topic_obj.get('relevant_context', [])
                    else:
                        topic_text = topic_obj.topic.strip()
                        context_ids = topic_obj.relevant_context

                    _list_topics_with_content[topic_text] = {
                        "filename": filename,
                        "context": context_ids
                    }
                    _Topics.append((topic_text, 90))

                logger.info("Generated %d topics", len(_Topics))
                return _Topics, _list_topics_with_content

            except Exception as e:
                _tries -= 1
                error_message = str(e)
                logger.warning("Error generating topics: %s | Tries left: %d", error_message, _tries)
                logger.debug("Exception details:", exc_info=True)

                if "content_filter" in error_message or "ResponsibleAIPolicyViolation" in error_message:
                    logger.error("Content policy violation")
                    raise Exception("Content policy violation")

                time.sleep(_sleep)

        return [{"status_code": 400, "message": "Failed to generate topics"}], ""

    except Exception as e:
        logger.error("Failed to generate topics: %s", str(e))
        return [{"status_code": 400, "message": str(e)}], ""


def _build_fallback_mermaid(resolution_note: str, topic: str) -> str:
    """
    Build a minimal 'flowchart TD' mermaid diagram from numbered steps in the
    resolution note.  Used when the LLM returns an empty mermaidDiagram.

    Extracts up to 10 numbered steps (e.g. '1. Do X', '2. Do Y') and chains them.
    Falls back to a three-box Startâ†’Resolveâ†’Verify diagram if no steps are found.
    """
    import re

    # Match lines that start with a number followed by a dot/paren
    step_pattern = re.compile(r'^\s*\d+[.)]\s+(.+)', re.MULTILINE)
    raw_steps = step_pattern.findall(resolution_note)

    # Sanitise: strip quotes, truncate to 60 chars, remove mermaid special chars
    def _clean(text: str) -> str:
        text = text.strip().replace('"', "'").replace('[', '(').replace(']', ')')
        return text[:60] + ('...' if len(text) > 60 else '')

    steps = [_clean(s) for s in raw_steps[:10] if s.strip()]

    if len(steps) < 2:
        # Generic fallback
        safe_topic = _clean(topic)
        return (
            'flowchart TD\n'
            f'    A["Start: {safe_topic}"] --> B["Execute Resolution Steps"]\n'
            '    B --> C["Verify Resolution"]\n'
            '    C --> D["Issue Resolved"]'
        )

    # Build chain of nodes
    lines = ['flowchart TD']
    node_ids = [chr(65 + i) for i in range(len(steps))]  # A, B, C ...
    for i, (nid, step) in enumerate(zip(node_ids, steps)):
        lines.append(f'    {nid}["{i + 1}. {step}"]')
    for i in range(len(node_ids) - 1):
        lines.append(f'    {node_ids[i]} --> {node_ids[i + 1]}')

    return '\n'.join(lines)


async def generate_ko(topic, llm, ocr_method, lang, count, uploads_json, template1,
                     uploads_folder, session_id, config, logger,
                     ko_semaphore: asyncio.Semaphore | None = None):
    """Generate KO article for a topic"""
    try:
        topic_details = uploads_json.get(topic, None)

        if not topic_details:
            logger.warning("Context not found for topic: %s", topic)
            return log_error_file(topic, uploads_folder,
                                f"No data found for topic: {topic}", logger)

        context = get_from_look_up(session_id, topic_details["context"], topic, logger)
        file_name = topic_details.get("filename", None)

        logger.info("Generating KO for topic: %s", topic)

        template2 = (
            "\nResolution_note_summary: success message for support engineers"
            f"\nFor Topic: ```{topic}```, Document information: ```{context}```"
            "\n\nSTRICT RULES:"
            "\n- Every fact, step, system name, error code, and configuration detail in your response MUST come directly from the Document information above."
            "\n- Do NOT invent any step, value, or detail not present in the context."
            "\n- MANDATORY: mermaidDiagram must be a valid non-empty 'flowchart TD' diagram mapping the exact resolution steps from the context. Do not leave it blank."
            "\n\nStrictly follow the specified format."
            f"\n\nProvide the response **strictly in {lang}**. Provide unique KOs with "
            "500-800+ words resolution note. Include relevant image IDs in "
            "`list_of_referenced_images` if applicable."
        )

        conversation = [
            SystemMessage(
                template1
                + " Must provide relevant image IDs in `list_of_referenced_images`."
                + " MANDATORY: mermaidDiagram must always be a non-empty valid 'flowchart TD' mermaid diagram derived from the resolution steps in the context."
                + " All content must be strictly grounded in the provided context \u2014 do not hallucinate or add information not present in the document."
            ),
            HumanMessage(template2)
        ]

        main_chain = llm.with_structured_output(ListKo)
        ko_object = None

        retries = tries.get()
        _sleep = sleep_time.get()

        while retries > 0:
            try:
                # Honour the shared semaphore when provided â€” keeps concurrent LLM
                # calls within a safe ceiling regardless of how many topics exist.
                if ko_semaphore is not None:
                    async with ko_semaphore:
                        result = await main_chain.ainvoke(conversation)
                else:
                    result = await main_chain.ainvoke(conversation)
                logger.debug("KO LLM response type: %s", type(result))

                # Handle both dict and object responses
                if isinstance(result, dict):
                    list_ko_data = result.get('list_ko', [])
                else:
                    list_ko_data = result.list_ko

                # Process each KO
                ko_list = []
                for ko in list_ko_data:
                    if isinstance(ko, dict):
                        # If it's already a dict, use it directly
                        ko_dict = {
                            "topic": topic,
                            "short_description": ko.get("short_description", ""),
                            "long_description": ko.get("long_description", ""),
                            "symptoms": ko.get("symptoms", ""),
                            "causes": ko.get("causes", ""),
                            "resolution_summary": ko.get("resolution_summary", ""),
                            "resolution_note": ko.get("resolution_note", ""),
                            "AET": ko.get("AET", 0),
                            "Relevancy": (ko.get("Relevancy", 0) + ko.get("Clarity", 0) +
                                        ko.get("Completeness", 0) + ko.get("Conciseness", 0)) / 4,
                            "mermaidDiagram": ko.get("mermaidDiagram", ""),
                            "list_of_referenced_images": ko.get("list_of_referenced_images", []),
                        }
                    else:
                        # If it's an object, use getko method
                        ko_dict = ko.getko(topic)

                    # Fallback: if LLM returned empty mermaidDiagram, build a minimal
                    # flowchart from the numbered steps in the resolution note.
                    if not ko_dict.get("mermaidDiagram", "").strip():
                        ko_dict["mermaidDiagram"] = _build_fallback_mermaid(
                            ko_dict.get("resolution_note", ""), topic
                        )
                        logger.debug("Fallback mermaid diagram generated for topic: %s", topic)

                    ko_list.append(ko_dict)

                ko_object = [{"filename": file_name, "KO_Article": ko_list}]
                logger.info("KO object generated for topic: %s (%d articles)", topic, len(ko_list))
                break
            except Exception as e:
                retries -= 1
                logger.error("KO generation failed for topic: %s. Error: %s. Retries: %d",
                           topic, str(e), retries)
                logger.debug("Exception details:", exc_info=True)
                if retries == 0:
                    return log_error_file(topic, uploads_folder,
                                        f"KO generation failed: {str(e)}", logger)
                await asyncio.sleep(_sleep)

        if ko_object:
            # Get custom header image path from config
            # Use account config value; only fall back to user_config.txt if account config has no value set
            header_image = config.get('GUI', 'header_image', fallback='').strip()
            if not header_image:
                user_cfg = configparser.ConfigParser()
                user_cfg_path = os.path.join(_base_dir(), "config", "user_config.txt")
                if os.path.exists(user_cfg_path):
                    user_cfg.read(user_cfg_path, encoding='utf-8-sig')
                    fallback_image = user_cfg.get('GUI', 'header_image', fallback='').strip()
                    if fallback_image and os.path.exists(fallback_image):
                        header_image = fallback_image
            if header_image and not os.path.exists(header_image):
                logger.warning("Header image path does not exist, ignoring: '%s'", header_image)
                header_image = ''
            logger.info("Header image path: '%s' (exists=%s)", header_image, os.path.exists(header_image) if header_image else False)
            file_paths = await asyncio.to_thread(
                create_individual_word_documents, {"KO_Articles": ko_object}, uploads_folder, header_image
            )
            return file_paths

        return log_error_file(topic, uploads_folder, "No data found for topic", logger)

    except Exception as e:
        logger.exception("Error generating KO for topic: %s. Error: %s", topic, str(e))
        return log_error_file(topic, uploads_folder, f"Unexpected error: {str(e)}", logger)


def log_error_file(topic, uploads_folder, message, logger):
    """Log error to file"""
    error_dir = os.path.join(uploads_folder, "Ko_documents")
    os.makedirs(error_dir, exist_ok=True)
    safe_topic = re.sub(r'[<>:"/\\|?*]', '_', topic)[:100]
    error_file = os.path.join(error_dir, f"{safe_topic}_error_log.txt")
    with open(error_file, "w", encoding="utf-8") as f:
        f.write(message)
    logger.error("Error logged for topic %s in: %s", topic, error_file)
    return [error_file]


# ==================== Archive Folder Logic ====================

def get_archive_folder(input_folder: str) -> str:
    return os.path.join(input_folder, "archive")

def move_files_to_archive(file_paths: list, input_folder: str, logger: logging.Logger):
    archive = get_archive_folder(input_folder)
    os.makedirs(archive, exist_ok=True)
    for f in file_paths:
        try:
            dest = os.path.join(archive, os.path.basename(f))
            if os.path.exists(dest):
                base, ext = os.path.splitext(os.path.basename(f))
                dest = os.path.join(archive, f"{base}_{uuid.uuid4().hex[:4]}{ext}")
            shutil.copy2(f, dest)
            os.remove(f)
            logger.info("Archived: %s -> %s", os.path.basename(f), dest)
        except Exception as e:
            logger.warning("Could not archive %s: %s", f, e)

def get_new_files(input_folder: str, all_files: list) -> list:
    """Return only files whose names are NOT already present in the archive folder."""
    archive = get_archive_folder(input_folder)
    if not os.path.exists(archive):
        return all_files
    archived_names = {f.lower() for f in os.listdir(archive)}
    return [f for f in all_files if os.path.basename(f).lower() not in archived_names]


# ==================== Main Processing Function ====================

async def process_documents_automatically(
    input_folder: str,
    output_folder: str,
    account_id: str,
    model_name: str,
    ocr_method: str,
    language: str,
    topic_prompt: str,
    ko_prompt: str,
    logger: logging.Logger,
    excel_csv_settings: dict | None = None,
):
    """
    Main function to process all documents automatically.
    Detects file types and routes to appropriate processor:
    - Excel/CSV files â†’ Ticket processing pipeline
    - Other files (PDF, DOCX, etc.) â†’ Document processing pipeline
    """
    session_id = uuid.uuid4().hex[:10]
    uploads_folder = os.path.join(_user_data_dir(), "temp_uploads", session_id)
    result_path = os.path.join(output_folder, session_id)

    try:
        # Load configuration
        logger.info("=" * 80)
        logger.info("Starting automatic KO generation")
        logger.info("=" * 80)

        config = load_configuration(account_id, logger)
        video_screenshot_prompt, query_guidance_prompt = load_prompts(logger)

        # Create session ID
        session_id_global.set(session_id)
        logger.info("Session ID: %s", session_id)

        # Setup folders
        os.makedirs(result_path, exist_ok=True)
        os.makedirs(uploads_folder, exist_ok=True)
        os.makedirs(result_path, exist_ok=True)
        os.makedirs(uploads_folder, exist_ok=True)

        # Get input files
        supported_extensions = [
            "*.pdf", "*.doc", "*.docx", "*.pptx",
            "*.xlsx", "*.xls", "*.csv",
            "*.png", "*.jpg", "*.jpeg", "*.wmf",
            "*.mp4", "*.mkv", "*.wmv",
            "*.wav", "*.mp3"
        ]

        all_files = []
        for ext in supported_extensions:
            all_files.extend(glob(os.path.join(input_folder, ext)))

        if not all_files:
            logger.error("No supported files found in input folder: %s", input_folder)
            return

        # Skip files already in archive folder
        new_files = get_new_files(input_folder, all_files)

        if not new_files:
            logger.info("No new files to process. All %d file(s) already in archive.", len(all_files))
            return

        skipped = len(all_files) - len(new_files)
        if skipped:
            logger.info("Skipping %d already-archived file(s)", skipped)

        all_files = new_files
        logger.info("Found %d files to process", len(all_files))
        for f in all_files:
            logger.info("  - %s", os.path.basename(f))

        # Separate Excel/CSV ticket files from document files
        ticket_files = [f for f in all_files if f.lower().endswith(('.xlsx', '.xls', '.csv'))]
        document_files = [f for f in all_files if not f.lower().endswith(('.xlsx', '.xls', '.csv'))]
        
        if ticket_files:
            logger.info("Detected %d ticket file(s): %s", 
                       len(ticket_files), 
                       [os.path.basename(f) for f in ticket_files])
        if document_files:
            logger.info("Detected %d document file(s)",  len(document_files))

        # Validate settings
        lang = supported_lang.get().get(language)
        if not lang:
            logger.error("Unsupported language: %s", language)
            return

        if model_name not in supported_llm_models.get():
            logger.error("Unsupported model: %s", model_name)
            return

        if ocr_method not in supported_vision_models.get():
            logger.error("Unsupported OCR method: %s", ocr_method)
            return

        # Initialize LLM
        logger.info("Initializing LLM: %s", model_name)
        try:
            llm = get_llm_provider(model_name, config=config, tenant_name=account_id)
        except ModelNotFoundException as e:
            logger.error("Model not found: %s", str(e))
            return
        
        # Get header image from config
        header_image = config.get('GUI', 'header_image', fallback='').strip()
        if header_image and not os.path.exists(header_image):
            logger.warning("Header image path does not exist, ignoring: '%s'", header_image)
            header_image = ''
        
        # Shared KO semaphore â€” caps total concurrent LLM KO-generation calls
        # across BOTH pipelines combined.  Ticket pipeline already has its own
        # _KO_SEMAPHORE(12) in cluster_ko_bridge; this one guards the document
        # pipeline.  Together they stay safely under the API rate-limit ceiling.
        _doc_ko_semaphore = asyncio.Semaphore(12)

        # â”€â”€ Pipeline-scoped loggers â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
        # Thin adapter that prepends a fixed tag to every message so ticket
        # and document log lines stay visually separated even when interleaved.
        class _PrefixLogger(logging.LoggerAdapter):
            def process(self, msg, kwargs):
                return f"{self.extra['prefix']} {msg}", kwargs
            # Ensure propagation works with all handler types including GUI queue handlers
            def log(self, level, msg, *args, **kwargs):
                msg, kwargs = self.process(msg, kwargs)
                self.logger.log(level, msg, *args, **kwargs)

        ticket_log = _PrefixLogger(logger, {"prefix": "[TICKETS]"})
        doc_log    = _PrefixLogger(logger, {"prefix": "[DOCS]   "})

        # â”€â”€ Ticket pipeline coroutine â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
        async def _run_ticket_pipeline() -> list:
            """Isolated coroutine for Excel/CSV ticket processing."""
            if not ticket_files:
                return []
            ticket_log.info("=" * 72)
            ticket_log.info("PROCESSING TICKET FILES (Excel/CSV)")
            ticket_log.info("=" * 72)
            output_files: list = []
            try:
                from excel_csv_integration import process_excel_csv_tickets
                for ticket_file in ticket_files:
                    ticket_log.info(">>> START: %s", os.path.basename(ticket_file))
                    file_output_files = await process_excel_csv_tickets(
                        file_path=ticket_file,
                        output_folder=result_path,
                        llm=llm,
                        lang=lang,
                        header_image=header_image,
                        source_file=os.path.basename(ticket_file),
                        logger=ticket_log,
                        excel_csv_settings=excel_csv_settings,
                    )
                    output_files.extend(file_output_files)
                    ticket_log.info("<<< DONE : %s", os.path.basename(ticket_file))
                move_files_to_archive(ticket_files, input_folder, ticket_log)
            except Exception as exc:
                # An error in the ticket pipeline must never crash the document pipeline
                ticket_log.error("Error processing ticket files: %s", str(exc), exc_info=True)
            return output_files

        # â”€â”€ Document pipeline coroutine â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
        async def _run_document_pipeline() -> tuple:
            """Isolated coroutine for PDF/DOCX/image/video document processing."""
            if not document_files:
                return [], [], {}, []

            doc_log.info("=" * 72)
            doc_log.info("PROCESSING DOCUMENT FILES (PDF, DOCX, etc.)")
            doc_log.info("=" * 72)

            doc_log.info("-" * 72)
            doc_log.info("STEP 1: Extracting text and generating topics")
            doc_log.info("-" * 72)

            _image_analysis_semaphore = asyncio.Semaphore(
                config.getint('Constant', 'imageprocessingcount', fallback=10)
            )

            async def _process_one_doc(fp):
                doc_log.info(">>> START: %s", os.path.basename(fp))
                result = await extract_generate_topics(
                    fp, llm, ocr_method, lang, _image_analysis_semaphore,
                    uploads_folder, topic_prompt, result_path, session_id,
                    config, video_screenshot_prompt, doc_log,
                )
                doc_log.info("<<< DONE : %s", os.path.basename(fp))
                return result

            all_results = await asyncio.gather(*[
                _process_one_doc(fp) for fp in document_files
            ])

            _JSON_OBJECT: dict = {}
            _ALL_TOPICS: list = []
            _failed_files: list[tuple[str, str]] = []

            for file_name, _list_topics_with_context, _Topics in all_results:
                doc_log.info("Results for file: %s", file_name)
                if not _Topics:
                    doc_log.warning("No topics generated for file: %s", file_name)
                    _failed_files.append((file_name, "No topics could be extracted from the file."))
                    continue
                if isinstance(_Topics, list) and _Topics and isinstance(_Topics[0], dict):
                    error_msg = _Topics[0].get("message", "Unknown error")
                    doc_log.error("Error in topic generation: %s", _Topics)
                    lower_msg = error_msg.lower()
                    if "faster-whisper was not installed" in lower_msg:
                        reason = error_msg
                    elif "tesseract ocr was not installed" in lower_msg:
                        reason = error_msg
                    elif "libreoffice is not installed" in lower_msg:
                        reason = error_msg
                    elif "failed to convert .doc" in lower_msg or "convert_doc_to_docx" in lower_msg:
                        reason = (
                            "Could not convert .doc to .docx. "
                            "The file may be corrupted, password-protected, or in an unsupported legacy format. "
                            "Try opening it in Microsoft Word and saving as .docx, then run again."
                        )
                    elif "timed out" in lower_msg or "timeout" in lower_msg:
                        reason = "Conversion timed out. The file may be too large or the system was under load. Try again."
                    elif "password" in lower_msg or "encrypted" in lower_msg:
                        reason = "File appears to be password-protected or encrypted. Remove the password and try again."
                    elif "corrupt" in lower_msg or "invalid" in lower_msg:
                        reason = "File appears to be corrupted or is not a valid document."
                    else:
                        reason = f"Processing failed: {error_msg}"
                    _failed_files.append((file_name, reason))
                    continue
                else:
                    _ALL_TOPICS.extend(_Topics)
                    _JSON_OBJECT |= _list_topics_with_context
                    doc_log.info("  Generated %d topics", len(_Topics))

            # Save context
            context_dir = os.path.join(_user_data_dir(), "context")
            os.makedirs(context_dir, exist_ok=True)
            context_path = os.path.join(context_dir, f"{session_id}.json")
            with open(context_path, "w") as f:
                json.dump(_JSON_OBJECT, f, indent=4)
            doc_log.info("Context saved to: %s", context_path)

            _ALL_TOPICS = [topic for topic, _ in sorted(_ALL_TOPICS, key=lambda x: x[1], reverse=True)]
            doc_log.info("Total unique topics generated: %d", len(_ALL_TOPICS))

            if not _ALL_TOPICS:
                doc_log.error("No topics were generated from any file.")
                return [], _failed_files, _JSON_OBJECT, document_files

            doc_log.info("-" * 72)
            doc_log.info("Generated Topics:")
            doc_log.info("-" * 72)
            for idx, topic in enumerate(_ALL_TOPICS, 1):
                doc_log.info("%3d. %s", idx, topic)

            doc_log.info("-" * 72)
            doc_log.info("STEP 2: Generating KO articles for all topics")
            doc_log.info("-" * 72)

            with open(context_path, "r", encoding="utf-8") as f:
                uploads_json = json.load(f)

            allfilepath = await asyncio.gather(*[
                generate_ko(
                    topic.strip(), llm, ocr_method, lang, 1, uploads_json,
                    ko_prompt, result_path, session_id, config, doc_log,
                    ko_semaphore=_doc_ko_semaphore,
                )
                for topic in _ALL_TOPICS
            ])
            doc_log.info("KO generation completed for all topics")

            doc_log.info("-" * 72)
            doc_log.info("STEP 3: Filtering unique KO documents")
            doc_log.info("-" * 72)
            allfilepath = filter_unique_file_pairs(allfilepath, logger=doc_log)

            doc_log.info("-" * 72)
            doc_log.info("STEP 4: Creating ZIP archive")
            doc_log.info("-" * 72)
            zip_filename = os.path.join(result_path, f"KO_Documents_{session_id}.zip")
            combined_json_data = []
            with zipfile.ZipFile(zip_filename, "w", zipfile.ZIP_DEFLATED) as zip_file:
                for folderpath in allfilepath:
                    for fp in folderpath:
                        if os.path.exists(fp):
                            ext = os.path.splitext(fp)[1].lower()
                            if ext == ".json":
                                try:
                                    with open(fp, "r", encoding="utf-8") as f:
                                        data = json.load(f)
                                        combined_json_data.append(data)
                                except json.JSONDecodeError:
                                    doc_log.warning("Failed to decode JSON: %s", fp)
                                zip_file.write(fp, os.path.join("json", os.path.basename(fp)))
                            elif ext == ".docx":
                                zip_file.write(fp, os.path.join("docx", os.path.basename(fp)))
                            else:
                                zip_file.write(fp, os.path.basename(fp))
                mermaid_folder = os.path.join(result_path, "Ko_documents", "mermaid")
                if os.path.isdir(mermaid_folder):
                    for mmd_file in Path(mermaid_folder).glob("*.mmd"):
                        zip_file.write(str(mmd_file), f"mermaid/{mmd_file.name}")
                if combined_json_data:
                    zip_file.writestr("combined.json", json.dumps(combined_json_data, indent=2))
            doc_log.info("ZIP archive created: %s", zip_filename)

            failed_names = {fname for fname, _ in _failed_files}
            files_to_archive = [f for f in document_files if os.path.basename(f) not in failed_names]
            move_files_to_archive(files_to_archive, input_folder, doc_log)

            for md_file in glob(os.path.join(result_path, "*.md")):
                try:
                    os.remove(md_file)
                except Exception:
                    pass

            return allfilepath, _failed_files, _JSON_OBJECT, document_files

        # â”€â”€ Run both pipelines concurrently â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
        # Each pipeline is fully isolated â€” different data, different output
        # files, different archive calls.  A failure in one does NOT affect
        # the other because each has its own try/except boundary.
        # Only run gather when BOTH pipelines have work; otherwise run the
        # one that has files to avoid unnecessary task overhead.
        if ticket_files and document_files:
            logger.info("Both ticket and document files detected â€” running pipelines concurrently")
            ticket_result, doc_result = await asyncio.gather(
                _run_ticket_pipeline(),
                _run_document_pipeline(),
                return_exceptions=False,   # let real exceptions propagate naturally
            )
        elif ticket_files:
            ticket_result = await _run_ticket_pipeline()
            doc_result = ([], [], {}, [])
        else:
            ticket_result = []
            doc_result = await _run_document_pipeline()

        ticket_output_files = ticket_result if isinstance(ticket_result, list) else []
        doc_pipeline_out    = doc_result if isinstance(doc_result, tuple) else ([], [], {}, [])
        allfilepath, _failed_files, _JSON_OBJECT, _doc_files_processed = doc_pipeline_out
        _ALL_TOPICS = list(_JSON_OBJECT.keys()) if _JSON_OBJECT else []
        document_output_files = allfilepath

        # Final summary
        logger.info("=" * 80)
        logger.info("PROCESSING COMPLETE")
        logger.info("=" * 80)
        logger.info("Session ID: %s", session_id)

        if ticket_files:
            logger.info("Ticket files processed: %d", len(ticket_files))
            ko_count = len([f for f in ticket_output_files if isinstance(f, str) and f.endswith(".docx")])
            logger.info("KO documents from tickets: %d", ko_count)

        if document_files:
            doc_ko_count = sum(len(pair) for pair in allfilepath) // 2 if allfilepath else 0
            doc_topics   = len(_ALL_TOPICS) if _ALL_TOPICS else 0
            logger.info("Document files processed: %d", len(document_files))
            for fp in document_files:
                fname = os.path.basename(fp)
                if _failed_files and any(f == fname for f, _ in _failed_files):
                    reason = next(r for f, r in _failed_files if f == fname)
                    logger.warning("  FAILED : %s â€” %s", fname, reason)
                else:
                    logger.info("  OK     : %s", fname)
            logger.info("Topics generated from documents: %d", doc_topics)
            logger.info("KO articles from documents: %d", doc_topics)

        logger.info("Output folder: %s", result_path)

        if _failed_files:
            logger.warning("="*80)
            logger.warning("FILES THAT COULD NOT BE PROCESSED (%d):", len(_failed_files))
            for fname, reason in _failed_files:
                logger.warning("  âœ— %s", fname)
                logger.warning("    Reason: %s", reason)
            logger.warning("="*80)

        logger.info("=" * 80)



    except Exception as e:
        logger.error("Fatal error in main processing: %s", str(e), exc_info=True)
        raise
    finally:
        # Always clean up temp_uploads regardless of success or crash
        if os.path.exists(uploads_folder):
            logger.info("Cleaning up temporary files")
            _force_rmtree(uploads_folder)
        # Clean up stale temp_uploads from previous crashed sessions
        temp_uploads_root = os.path.join(_user_data_dir(), "temp_uploads")
        if os.path.exists(temp_uploads_root):
            for stale in os.listdir(temp_uploads_root):
                stale_path = os.path.join(temp_uploads_root, stale)
                if stale != session_id and os.path.isdir(stale_path):
                    try:
                        _force_rmtree(stale_path)
                        logger.info("Cleaned stale temp folder: %s", stale)
                    except Exception:
                        pass
        # Remove intermediate .md files from result_path
        if os.path.exists(result_path):
            for md_file in glob(os.path.join(result_path, "*.md")):
                try:
                    os.remove(md_file)
                except Exception:
                    pass


# ==================== Entry Point ====================

def main():
    """Main entry point"""
    print("\n" + "=" * 80)
    print("STANDALONE KO GENERATOR")
    print("Automatic Knowledge Article Generation")
    print("=" * 80)

    # Setup logger
    logger = setup_logger(ACCOUNT_ID)

    logger.info("Validating tool paths from CommonConfig.properties...")
    if not validate_config_paths(logger):
        print("\nERROR: One or more required tool paths are missing or invalid.")
        print("Please fix the paths in config/CommonConfig.properties and retry.")
        return

    input_folder, output_folder = get_folders_from_config(ACCOUNT_ID)

    if not os.path.exists(input_folder):
        logger.error("Input folder does not exist: %s", input_folder)
        print(f"\nERROR: Input folder not found: {input_folder}")
        return

    supported_extensions = (".pdf", ".doc", ".docx", ".pptx", ".xlsx", ".xls", ".csv", ".png", ".jpg", ".jpeg", ".wmf", ".mp4", ".mkv", ".wmv", ".wav", ".mp3")
    archive_dir = os.path.join(input_folder, "archive")
    if not any(
        f.lower().endswith(supported_extensions)
        for f in os.listdir(input_folder)
        if os.path.join(input_folder, f) != archive_dir
    ):
        logger.error("Input folder is empty or has no supported files: %s", input_folder)
        print(f"\nERROR: No supported files found in: {input_folder}")
        return

    os.makedirs(output_folder, exist_ok=True)

    # Display configuration
    print(f"\nConfiguration:")
    print(f"  Input Folder:  {os.path.abspath(input_folder)}")
    print(f"  Output Folder: {os.path.abspath(output_folder)}")
    print(f"  Account ID:    {ACCOUNT_ID}")
    print(f"  Model:         {MODEL_NAME}")
    print(f"  OCR Method:    {OCR_METHOD}")
    print(f"  Language:      {LANGUAGE}")
    print("\n" + "=" * 80)
    print("Starting processing...")
    print("=" * 80 + "\n")

    # Run async processing
    try:
        asyncio.run(process_documents_automatically(
            input_folder=input_folder,
            output_folder=output_folder,
            account_id=ACCOUNT_ID,
            model_name=MODEL_NAME,
            ocr_method=OCR_METHOD,
            language=LANGUAGE,
            topic_prompt=TOPIC_PROMPT,
            ko_prompt=KO_PROMPT,
            logger=logger
        ))

        print("\n" + "=" * 80)
        print("SUCCESS: Processing completed successfully!")
        print(f"Check output folder: {os.path.abspath(output_folder)}")
        print("=" * 80 + "\n")

    except Exception as e:
        print("\n" + "=" * 80)
        print("ERROR: Processing failed!")
        print(f"Error: {str(e)}")
        print("Check logs for details")
        print("=" * 80 + "\n")
        logger.error("Processing failed: %s", str(e), exc_info=True)


if __name__ == "__main__":
    main()

