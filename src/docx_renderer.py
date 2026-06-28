import io
import json
import html
import docx
import logging
import os
import sys
import signal
import time
import warnings
warnings.filterwarnings("ignore", category=UserWarning, module="pydantic")
from concurrent.futures import ThreadPoolExecutor, as_completed
from docx.shared import Pt, Inches
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.style import WD_STYLE_TYPE
import re
import uuid
import datetime
from docx.enum.text import WD_PARAGRAPH_ALIGNMENT, WD_TAB_LEADER
from docx.shared import Inches, Pt
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
import random
import json
from pathlib import Path
import sys
import configparser
import subprocess
from PIL import Image
import shutil
import tempfile
import os
import base64
import requests
from src.utils.subprocess_utils import run_hidden, Popen_hidden
from src.utils.diag_lock import who_locks_file, dump_our_open_handles

try:
    import psutil
    _HAS_PSUTIL = True
except ImportError:
    _HAS_PSUTIL = False


def _wait_for_chrome_children(parent_pid: int, timeout: float = 5.0) -> None:
    """After mmdc exits, ensure all chromium children are fully gone.
    Required on Windows: the PNG is written by the Chrome child, not by node/mmdc,
    and Chrome may still hold the file handle (without FILE_SHARE_READ) briefly
    after mmdc returns.
    """
    if not _HAS_PSUTIL:
        time.sleep(0.5)  # Fallback: wait 500ms if psutil unavailable
        return
    try:
        parent = psutil.Process(parent_pid)
    except psutil.NoSuchProcess:
        time.sleep(0.2)  # Parent gone, wait briefly for filesystem flush
        return
    children = parent.children(recursive=True)
    if not children:
        time.sleep(0.2)  # No children, wait briefly for filesystem flush
        return
    for c in children:
        try:
            c.terminate()
        except psutil.NoSuchProcess:
            pass
    gone, alive = psutil.wait_procs(children, timeout=timeout)
    for c in alive:
        try:
            c.kill()
        except psutil.NoSuchProcess:
            pass
    if alive:
        psutil.wait_procs(alive, timeout=timeout)
    time.sleep(0.3)  # Final wait for filesystem flush after all children gone

_LOCK_ERRORS = (PermissionError, OSError)
_log = logging.getLogger(__name__)


def _diag_file_acl(path: str) -> str:
    """Return icacls output for the file — reveals owner and ACL entries."""
    try:
        r = subprocess.run(
            ["icacls", path], capture_output=True, text=True, timeout=5
        )
        return r.stdout.strip() or r.stderr.strip() or "(no output)"
    except Exception as e:
        return f"(icacls failed: {e})"


def _diag_chrome_procs() -> list[str]:
    """Return name+pid of every chrome/node/mmdc process alive right now."""
    if not _HAS_PSUTIL:
        return ["(psutil unavailable)"]
    hits = []
    for p in psutil.process_iter(["pid", "name", "status"]):
        try:
            n = (p.info["name"] or "").lower()
            if any(x in n for x in ("chrome", "node", "mmdc")):
                hits.append(f"{p.info['name']}(pid={p.info['pid']},status={p.info['status']})")
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    return hits or ["NONE"]


def wait_until_readable(path: str, attempts: int = 40, base_delay: float = 0.05, max_delay: float = 1.0, timeout: float = float(os.environ.get("DOC2KO_READ_TIMEOUT", "30"))) -> bytes:
    """Probe with open(rb): requests GENERIC_READ + FILE_SHARE_READ, which is
    the most permissive option on Windows. Returns the file bytes once readable.

    Retries on a wall-clock budget (`timeout` seconds) rather than a fixed
    attempt count, so a transient share-mode lock (lingering node/Chrome OR an
    EDR post-write scan) is ridden out even if it lasts hundreds of ms to a few
    seconds. PermissionError errno=13 maps to both winerror 5 (ACL) and 32
    (sharing violation); both are retried identically."""
    p = Path(path)
    delay = base_delay
    last_err: Exception | None = None
    started = time.monotonic()
    deadline = started + timeout

    attempt = -1
    while time.monotonic() < deadline:
        attempt += 1
        try:
            with open(p, "rb") as f:
                data = f.read()
            if not data.startswith(b"\x89PNG\r\n\x1a\n"):
                raise OSError(f"{p} is not a valid PNG (missing magic bytes)")
            if attempt > 0:
                print(f"[{p.name}] >>> PNG READABLE after {attempt} attempts / {time.monotonic()-started:.1f}s", flush=True)
            return data
        except PermissionError as e:
            last_err = e

            if attempt == 0:
                _log.warning(f"[{p.name}] === LOCK DETECTED === attempt {attempt+1}/{attempts}")
                _log.warning(f"[{p.name}] File locked, will retry with backoff")
                # --- targeted diagnostics on first hit only ---
                # winerror distinguishes ACL-deny (5) from sharing-violation (32)
                _log.warning(f"[{p.name}] errno={e.errno}, winerror={getattr(e, 'winerror', 'n/a')}, strerror={e.strerror!r}")
                # Can stat() see the file at all?
                try:
                    st = os.stat(p)
                    _log.warning(f"[{p.name}] os.stat OK: size={st.st_size}, mode=0o{st.st_mode:o}")
                except Exception as se:
                    _log.warning(f"[{p.name}] os.stat FAILED: {se}")
                # icacls shows owner + ACL entries
                _log.warning(f"[{p.name}] icacls:\n{_diag_file_acl(str(p))}")
                # all chrome/node processes system-wide right now
                _log.warning(f"[{p.name}] chrome/node procs: {_diag_chrome_procs()}")

            time.sleep(delay)
            delay = min(delay * 1.5, max_delay)
    
    # After all retries exhausted, NOW run expensive diagnostics
    print(f"[{p.name}] >>> LOCK GAVE UP after {attempt+1} attempts / {time.monotonic()-started:.1f}s (timeout={timeout}s)", flush=True)
    _log.error(f"[{p.name}] Lock persisted after {attempts} attempts - running diagnostics...")
    _log.error(f"[{p.name}] LOCK OWNER:\n{who_locks_file(str(p))}")
    our_handles = dump_our_open_handles()
    _log.error(f"[{p.name}] OUR open handles in run dir: {our_handles}")
    
    raise PermissionError(f"{p} still locked after {attempts} attempts: {last_err}")


def _base_dir() -> str:
    """Root directory — works both as a script and as a PyInstaller exe."""
    if getattr(sys, 'frozen', False):
        return os.path.join(os.path.dirname(sys.executable), '_internal')
    return os.path.dirname(os.path.abspath(__file__))


def _load_skipped_components() -> set:
    """Read skipped_components.json — same logic as standalone_ko_generator."""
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


env = os.environ.copy()


def _mermaid_enabled() -> bool:
    """Check if Mermaid diagram generation is enabled.
    
    Default is DISABLED (0) to avoid Windows file-lock errors during PNG generation.
    Can be enabled via:
    1. CommonConfig.properties [Features] section: enable_mermaid=1
    2. Environment variable (overrides config): DOC2KO_ENABLE_MERMAID=1
    """
    # Check environment variable first (highest priority)
    env_value = os.environ.get("DOC2KO_ENABLE_MERMAID", "").strip().lower()
    if env_value in ("1", "true", "yes", "on"):
        return True
    if env_value in ("0", "false", "no", "off"):
        return False
    
    # Fall back to CommonConfig.properties
    try:
        cfg = _read_common_config()
        config_value = cfg.get("Features", "enable_mermaid", fallback="0").strip()
        return config_value in ("1", "true", "yes", "on")
    except Exception:
        return False


def _read_common_config():
    """Read CommonConfig.properties fresh — avoids stale module-level values."""
    cfg = configparser.ConfigParser()
    cc_path = os.path.join(os.path.dirname(_base_dir()), "config", "CommonConfig.properties")
    with open(cc_path, encoding="utf-8-sig") as _f:
        cfg.read_file(_f)
    return cfg


def _add_inline_runs(paragraph, text: str):
    parts = re.split(r"(\*\*.*?\*\*|`[^`]+`)", text)
    for part in parts:
        if part.startswith("**") and part.endswith("**"):
            paragraph.add_run(part[2:-2]).bold = True
        elif part.startswith("`") and part.endswith("`"):
            run = paragraph.add_run(part[1:-1])
            run.font.name = "Courier New"
        else:
            paragraph.add_run(part)


def render_markdown(doc, text: str):
    text = html.unescape(text)
    text = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
    # Split inline numbered steps onto separate lines e.g. "text. 1. Step one. 2. Step two"
    text = re.sub(r"(?<=[.!?])\s+(\d+\.\s+)", r"\n\1", text)
    for line in text.splitlines():
        stripped = line.rstrip()
        h5 = re.match(r"^#{5,}\s+(.*)", stripped)
        h4 = re.match(r"^#{4}\s+(.*)", stripped)
        h3 = re.match(r"^#{3}\s+(.*)", stripped)
        h2 = re.match(r"^#{2}\s+(.*)", stripped)
        if h5:
            p = doc.add_paragraph(style="Normal Style")
            run = p.add_run(h5.group(1))
            run.bold = True
            run.font.size = Pt(11)
            continue
        if h4:
            p = doc.add_paragraph(style="Normal Style")
            run = p.add_run(h4.group(1))
            run.bold = True
            run.font.size = Pt(11)
            continue
        if h3 or h2:
            p = doc.add_paragraph(style="Subheading Style")
            p.add_run((h3 or h2).group(1))
            continue
        bullet = re.match(r"^(\s*)[-*]\s+(.*)", stripped)
        if bullet:
            indent = len(bullet.group(1))
            p = doc.add_paragraph(style="List Bullet" if indent == 0 else "List Bullet 2")
            _add_inline_runs(p, bullet.group(2))
            continue
        numbered = re.match(r"^(\s*)\d+\.\s+(.*)", stripped)
        if numbered:
            indent = len(numbered.group(1))
            p = doc.add_paragraph(style="List Number" if indent == 0 else "List Number 2")
            _add_inline_runs(p, numbered.group(2))
            continue
        if not stripped:
            continue
        p = doc.add_paragraph(style="Normal Style")
        _add_inline_runs(p, stripped)

def add_bottom_border(paragraph):
    """Add a bottom border to a paragraph."""
    p = paragraph._p  # Get the paragraph's XML element
    pPr = p.get_or_add_pPr()  # Get or add the paragraph properties element
    pBdr = OxmlElement("w:pBdr")  # Create paragraph borders element

    # Create bottom border element and set its attributes
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")  # single line
    bottom.set(qn("w:sz"), "4")  # size (4 = 1pt)
    bottom.set(qn("w:space"), "1")  # spacing
    bottom.set(qn("w:color"), "000000")  # color (black)

    pBdr.append(bottom)  # Add bottom border to paragraph borders
    pPr.append(pBdr)  # Add borders to paragraph properties


def add_page_border(section):
    """Add a border around the entire page"""
    # Create the page borders element
    pgBorders = OxmlElement("w:pgBorders")
    pgBorders.set(qn("w:offsetFrom"), "page")  # Set offset from page edge (not text)

    # Create all four borders: top, right, bottom, left
    for border_side in ["top", "left", "bottom", "right"]:
        border = OxmlElement(f"w:{border_side}")
        border.set(qn("w:val"), "single")  # Single line
        border.set(qn("w:sz"), "4")  # 1 point width (4 = 1pt)
        border.set(qn("w:space"), "24")  # 24 points from content
        border.set(qn("w:color"), "000000")  # Black color
        pgBorders.append(border)

    # Get the section properties element
    sectPr = section._sectPr
    # Append the page borders to the section properties
    sectPr.append(pgBorders)


# Maximum parallel mmdc processes. Chrome/Puppeteer is memory-heavy;
# 4 concurrent conversions is safe on a 8-16 GB machine.
# Raise to 6-8 only if you have 16 GB+ RAM free during runs.
_MMDC_WORKERS = int(os.environ.get("DOC2KO_MMDC_WORKERS", "4"))
_FILE_LOCK_ATTEMPTS = int(os.environ.get("DOC2KO_FILE_LOCK_ATTEMPTS", "20"))


def _batch_mermaid_to_png(tasks: list[tuple[str, str]]) -> dict[str, bool]:
    """
    Convert multiple mermaid diagrams to PNG in parallel.

    Parameters
    ----------
    tasks : list of (mermaid_code, output_png_path)

    Returns
    -------
    dict mapping output_png_path -> success (True if PNG created, False if failed)
    """
    results: dict[str, bool] = {}
    if not tasks:
        return results
    with ThreadPoolExecutor(max_workers=_MMDC_WORKERS) as pool:
        future_to_path = {
            pool.submit(mermaid_to_png, code, path): path
            for code, path in tasks
        }
        for future in as_completed(future_to_path):
            path = future_to_path[future]
            try:
                results[path] = future.result()
            except Exception as exc:
                _log.warning(f"mermaid batch conversion raised for '{path}': {exc}")
                results[path] = False
    return results


# ---------------------------------------------------------------------------
# Filesystem-bypass mermaid renderer
#
# Corporate EDR/AV on this machine share-locks freshly written PNGs in BOTH
# %TEMP% and the project tree, so reopening a rendered PNG fails with
# PermissionError errno=13 for many seconds. To sidestep it entirely we render
# via a small Node wrapper (render_mermaid_stdout.mjs) that returns the PNG
# BYTES on stdout -- nothing is ever written to a scanned path, so there is no
# file handle for the scanner to lock.
# ---------------------------------------------------------------------------
_MERMAID_WRAPPER_NAME = "render_mermaid_stdout.mjs"


def _find_mermaid_wrapper():
    """Locate render_mermaid_stdout.mjs (env override, then common locations)."""
    env_path = os.environ.get("DOC2KO_MERMAID_WRAPPER", "").strip()
    if env_path and os.path.exists(env_path):
        return env_path
    candidates = [
        os.path.join(_base_dir(), _MERMAID_WRAPPER_NAME),
        os.path.join(os.path.dirname(_base_dir()), _MERMAID_WRAPPER_NAME),
        os.path.join(_base_dir(), "src", _MERMAID_WRAPPER_NAME),
    ]
    return next((c for c in candidates if os.path.exists(c)), None)


def _resolve_node_and_modules(mmdc_path):
    """Return (node_exe, global_node_modules). node_modules sits next to mmdc."""
    node_exe = os.environ.get("DOC2KO_NODE_EXE", "").strip() or shutil.which("node") or "node"
    node_modules = os.environ.get("DOC2KO_NODE_MODULES", "").strip()
    if not node_modules and mmdc_path:
        node_modules = os.path.join(os.path.dirname(mmdc_path), "node_modules")
    return node_exe, node_modules


def _clean_mermaid_code(mermaid_code):
    """Same LLM-output cleanup mermaid_to_png() applies before rendering."""
    mermaid_code = re.sub(r'^```mermaid\s*', '', mermaid_code.strip(), flags=re.IGNORECASE)
    mermaid_code = re.sub(r'```\s*$', '', mermaid_code.strip())
    mermaid_code = mermaid_code.strip()
    mermaid_code = re.sub(r'(\[[^\]]+\])\.', r'\1', mermaid_code)
    mermaid_code = re.sub(r'\(([^)]+)\)', r'\1', mermaid_code)
    mermaid_code = mermaid_code.replace('\\n', '\n')
    if len(re.findall(r'-->|---', mermaid_code)) > 40:
        mermaid_code = "graph TD\n    A[Start] --> B[Process] --> C[End]"
    mermaid_code = re.sub(r'(\[[^\]]*?)\|([^\]]*?\])', r'\1 \2', mermaid_code)
    mermaid_code = html.unescape(mermaid_code)
    return mermaid_code.strip()


def mermaid_to_png_bytes(mermaid_code, label="diagram"):
    """Render a Mermaid diagram to PNG BYTES via the Node stdout wrapper.

    No PNG file is written anywhere, so EDR/AV cannot share-lock it. Returns
    PNG bytes on success, or None on any failure (caller skips the diagram).
    """
    if "mermaid" in SKIPPED_COMPONENTS:
        _log.info("Mermaid CLI not installed (skipped during setup) -- diagram skipped.")
        return None

    _cfg = _read_common_config()
    mmdc_path = _cfg.get("Path", "mmdclocation", fallback="").strip()
    puppeteer_exec = _cfg.get("Path", "puppeteer.path", fallback="").strip()

    wrapper = _find_mermaid_wrapper()
    if not wrapper:
        _log.error("[%s] %s not found (set DOC2KO_MERMAID_WRAPPER); cannot render." % (label, _MERMAID_WRAPPER_NAME))
        return None

    node_exe, node_modules = _resolve_node_and_modules(mmdc_path)
    if not node_modules or not os.path.isdir(node_modules):
        _log.error("[%s] global node_modules not found at '%s' (set DOC2KO_NODE_MODULES); cannot render." % (label, node_modules))
        return None

    code = _clean_mermaid_code(mermaid_code)
    if not code:
        return None

    env = os.environ.copy()
    env["DOC2KO_NODE_MODULES"] = node_modules
    env["NODE_OPTIONS"] = "--max-old-space-size=4096"
    env["PUPPETEER_PROTOCOL_TIMEOUT"] = "60000"
    if puppeteer_exec:
        env["PUPPETEER_EXECUTABLE_PATH"] = puppeteer_exec

    is_windows = sys.platform == "win32"
    popen_kwargs = dict(
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    if is_windows:
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["preexec_fn"] = os.setsid

    print("[%s] mermaid -> PNG bytes via stdout wrapper (no temp file)" % label, flush=True)
    try:
        proc = Popen_hidden([node_exe, wrapper], **popen_kwargs)
    except Exception as e:
        _log.error("[%s] failed to launch node wrapper: %s" % (label, e))
        return None

    try:
        stdout, stderr = proc.communicate(input=code.encode("utf-8"), timeout=90)
    except subprocess.TimeoutExpired:
        _log.error("[%s] mermaid wrapper TIMEOUT -- killing" % label)
        if is_windows:
            run_hidden(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        else:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except ProcessLookupError:
                proc.kill()
        try:
            proc.communicate(timeout=10)
        except Exception:
            pass
        return None

    def _as_text(b):
        if isinstance(b, bytes):
            return b.decode("utf-8", "replace")
        return b or ""

    if proc.returncode != 0:
        _log.error("[%s] mermaid wrapper exit %s: %s" % (label, proc.returncode, _as_text(stderr)[:800]))
        return None

    png_magic = bytes.fromhex("89504e470d0a1a0a")
    if not stdout or stdout[:8] != png_magic:
        _log.error("[%s] wrapper produced no valid PNG bytes. stderr: %s" % (label, _as_text(stderr)[:800]))
        return None

    _log.info("[%s] SUCCESS -- %d PNG bytes (in-memory, no file)" % (label, len(stdout)))
    return stdout


def _batch_mermaid_to_png_bytes(tasks):
    """Render multiple diagrams to PNG bytes in parallel.

    tasks : list of (mermaid_code, key). Returns {key: png_bytes} for successes.
    """
    results = {}
    if not tasks:
        return results
    with ThreadPoolExecutor(max_workers=_MMDC_WORKERS) as pool:
        future_to_key = {
            pool.submit(mermaid_to_png_bytes, code, key): key
            for code, key in tasks
        }
        for future in as_completed(future_to_key):
            key = future_to_key[future]
            try:
                data = future.result()
                if data:
                    results[key] = data
            except Exception as exc:
                _log.warning("mermaid batch (bytes) raised for '%s': %s" % (key, exc))
    return results


def create_individual_word_documents(json_data, output_folder="output_documents", header_image_path=None):
    reference_image_folder = os.path.join(output_folder, "refrence_images")
    ko_folder  = os.path.join(output_folder, "Ko_documents")
    docx_folder = os.path.join(ko_folder, "docx")
    json_folder = os.path.join(ko_folder, "json")
    mermaid_folder = os.path.join(ko_folder, "mermaid")

    if isinstance(json_data, str):
        data = json.loads(json_data)
    else:
        data = json_data

    os.makedirs(docx_folder, exist_ok=True)
    os.makedirs(json_folder, exist_ok=True)
    os.makedirs(mermaid_folder, exist_ok=True)
    os.makedirs(reference_image_folder, exist_ok=True)

    # Diagrams are rendered to PNG BYTES over stdout (filesystem bypass) and
    # embedded from memory -- no PNG is ever written to disk, so corporate
    # EDR/AV cannot share-lock it. No scratch workdir needed.

    created_files = []
    ko_articles = data.get("KO_Articles", [])

    try:
        # -- Pass 1: collect metadata and write JSON/MMD side-files --------------
        # Build a flat list of all articles with resolved paths so Pass 2 can
        # convert all diagrams in parallel before any DOCX is written.
        article_metas: list[dict] = []
        mermaid_tasks: list[tuple[str, str]] = []   # (mermaid_code, png_key)

        for file_entry in ko_articles:
            filename = file_entry.get("filename", "Unknown File")
            articles = file_entry.get("KO_Article", [])

            for article in articles:
                short_desc = article.get("short_description", "Unknown Article")
                resolution_mermaid_code = article.get("mermaidDiagram", None)

                safe_title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', short_desc.strip())[:100].strip()
                if not safe_title:
                    safe_title = f"KO_{uuid.uuid4().hex[:8]}"

                json_dump_path = os.path.join(json_folder, f"{safe_title}.json")
                full_path = os.path.join(docx_folder, f"{safe_title}.docx")
                if os.path.exists(json_dump_path):
                    suffix = uuid.uuid4().hex[:6]
                    json_dump_path = os.path.join(json_folder, f"{safe_title}_{suffix}.json")
                    full_path = os.path.join(docx_folder, f"{safe_title}_{suffix}.docx")

                with open(json_dump_path, "w", encoding="utf-8") as f:
                    json.dump(article, f)

                png_key = None
                if resolution_mermaid_code and _mermaid_enabled():
                    mmd_path = os.path.join(mermaid_folder, f"{safe_title}.mmd")
                    if os.path.exists(mmd_path):
                        mmd_path = os.path.join(mermaid_folder, f"{safe_title}_{uuid.uuid4().hex[:6]}.mmd")
                    with open(mmd_path, "w", encoding="utf-8") as f:
                        f.write(resolution_mermaid_code)
                    created_files.append(mmd_path)

                    # Render to PNG BYTES in-memory (no file -> no EDR lock).
                    # Keyed by a unique id; Pass 2 fills png_bytes_map[key].
                    png_key = uuid.uuid4().hex
                    mermaid_tasks.append((resolution_mermaid_code, png_key))

                article_metas.append({
                    "filename": filename,
                    "article": article,
                    "safe_title": safe_title,
                    "full_path": full_path,
                    "json_dump_path": json_dump_path,
                    "png_key": png_key,
                })

        # -- Pass 2: render ALL mermaid diagrams to PNG bytes in parallel -------
        png_bytes_map: dict[str, bytes] = {}
        if _mermaid_enabled() and mermaid_tasks:
            _log.info(f"Rendering {len(mermaid_tasks)} mermaid diagram(s) to PNG bytes with up to {_MMDC_WORKERS} workers...")
            png_bytes_map = _batch_mermaid_to_png_bytes(mermaid_tasks)
        elif mermaid_tasks:
            _log.info(f"Mermaid diagrams disabled (DOC2KO_ENABLE_MERMAID not set); skipping {len(mermaid_tasks)} diagram(s).")
        else:
            _log.info("No mermaid diagrams found in input data.")

        # -- Pass 3: build and save each DOCX (all Chrome gone; PNGs safe) ------
        for meta in article_metas:
            filename = meta["filename"]
            article = meta["article"]
            safe_title = meta["safe_title"]
            full_path = meta["full_path"]
            json_dump_path = meta["json_dump_path"]
            png_key = meta["png_key"]

            short_desc = article.get("short_description", "Unknown Article")
            long_desc = article.get("long_description", "No description provided.")
            symptoms = article.get("symptoms", "No symptoms provided.")
            causes = article.get("causes", "No causes provided.")
            resolution = article.get("resolution_note", "No resolution provided.").replace("<br><br>", "\n\n ")
            resolution_summary = article.get("resolution_summary", None)
            AET = article.get("AET", None)
            list_of_referenced_images = article.get("list_of_referenced_images", [])
            sources_text = article.get("sources_text", "")

            doc = docx.Document()
            section = doc.sections[0]

            add_page_border(section)
            header = section.header
            header_paragraph = (
                header.paragraphs[0] if header.paragraphs else header.add_paragraph()
            )
            run = header_paragraph.add_run()

            # Add logo -- convert to PNG in-memory so any format (JPG/PNG) works
            if header_image_path and os.path.exists(header_image_path):
                logo_path = header_image_path
            else:
                logo_path = os.path.join(os.path.dirname(_base_dir()), "image.png")
            if os.path.exists(logo_path):
                try:
                    max_width = Inches(2)
                    max_height = Inches(0.6)
                    with Image.open(logo_path) as img:
                        original_width, original_height = img.size
                        aspect_ratio = original_width / original_height
                        buf = io.BytesIO()
                        rgb = img.convert("RGBA") if img.mode in ("P", "LA", "RGBA") else img.convert("RGB")
                        rgb.save(buf, format="PNG")
                        buf.seek(0)
                    if aspect_ratio > (max_width.inches / max_height.inches):
                        run.add_picture(buf, width=max_width)
                    else:
                        run.add_picture(buf, height=max_height)
                except Exception as e:
                    print(f"Warning: Could not load logo: {e}")
            else:
                print(f"Warning: Logo file not found at {logo_path}")

            header_paragraph.alignment = WD_PARAGRAPH_ALIGNMENT.LEFT

            line_paragraph2 = header.add_paragraph()
            add_bottom_border(line_paragraph2)

            styles = doc.styles
            title_style = styles.add_style("Title Style", WD_STYLE_TYPE.PARAGRAPH)
            title_font = title_style.font
            title_font.name = "Arial"
            title_font.size = Pt(16)
            title_font.bold = True

            heading_style = styles.add_style("Heading Style", WD_STYLE_TYPE.PARAGRAPH)
            heading_font = heading_style.font
            heading_font.name = "Arial"
            heading_font.size = Pt(14)
            heading_font.bold = True

            subheading_style = styles.add_style(
                "Subheading Style", WD_STYLE_TYPE.PARAGRAPH
            )
            subheading_font = subheading_style.font
            subheading_font.name = "Arial"
            subheading_font.size = Pt(12)
            subheading_font.bold = True

            normal_style = styles.add_style("Normal Style", WD_STYLE_TYPE.PARAGRAPH)
            normal_font = normal_style.font
            normal_font.name = "Arial"
            normal_font.size = Pt(11)

            title = doc.add_paragraph("Knowledge Base Article", style="Title Style")
            title.alignment = WD_ALIGN_PARAGRAPH.CENTER
            title = doc.add_paragraph(short_desc, style="Title Style")
            title.alignment = WD_ALIGN_PARAGRAPH.CENTER
            line_paragraph3 = doc.add_paragraph()
            add_bottom_border(line_paragraph3)

            doc.add_paragraph()
            doc.add_paragraph()

            toc_heading = doc.add_paragraph("Version", style="Heading Style")
            toc_heading.alignment = WD_ALIGN_PARAGRAPH.CENTER
            table = doc.add_table(rows=2, cols=4)
            table.style = "Table Grid"

            hdr_cells = table.rows[0].cells
            hdr_cells[0].text = "Date"
            hdr_cells[1].text = "Version"
            hdr_cells[2].text = "Author"
            hdr_cells[3].text = "Description"

            row_cells = table.rows[1].cells
            row_cells[0].text = datetime.datetime.today().strftime("%d/%m/%Y")
            row_cells[1].text = "1.0"
            row_cells[2].text = ""
            row_cells[3].text = short_desc

            for row in table.rows:
                row.cells[0].width = Inches(1.2)
                row.cells[1].width = Inches(1.0)
                row.cells[2].width = Inches(1.5)
                row.cells[3].width = Inches(3.5)

            doc.add_paragraph()
            doc.add_paragraph()

            toc_heading = doc.add_paragraph("Table of Contents", style="Heading Style")
            toc_heading.alignment = WD_ALIGN_PARAGRAPH.CENTER

            toc_entries = [
                ("1.1.1 Short Description", "ii"),
                ("1.1.2 Long Description", " ii"),
                ("1.1.3 Symptoms", "ii"),
                ("1.1.4 Causes", "iii"),
                ("1.1.4 Resolution Summary", "iv"),
                ("1.1.5 Resolution Note", "iv"),
                ("1.1.6 Resolution Flow Digram", "v"),
                ("1.1.7 AET", "vi"),
                ("1.1.8 References", "vi"),
            ]

            for entry, page in toc_entries:
                toc_paragraph = doc.add_paragraph()
                toc_paragraph.alignment = WD_PARAGRAPH_ALIGNMENT.LEFT
                run = toc_paragraph.add_run(entry)
                run.bold = True
                run.font.size = Pt(11)
                tab_stops = toc_paragraph.paragraph_format.tab_stops
                tab_stops.add_tab_stop(Inches(6), WD_TAB_LEADER.DOTS)
                toc_paragraph.add_run("\t" + page)

            for row in table.rows:
                for cell in row.cells:
                    for paragraph in cell.paragraphs:
                        paragraph.paragraph_format.space_after = Pt(5)

            doc.add_page_break()
            doc.add_paragraph()

            doc.add_paragraph("1.1.1 Short Description", style="Heading Style")
            doc.add_paragraph(short_desc, style="Normal Style")
            doc.add_paragraph()

            doc.add_paragraph("1.1.2 Long Description", style="Heading Style")
            doc.add_paragraph(long_desc, style="Normal Style")
            doc.add_paragraph()

            doc.add_paragraph("1.1.3 Symptoms", style="Heading Style")
            doc.add_paragraph(symptoms, style="Normal Style")
            doc.add_paragraph()

            doc.add_paragraph("1.1.4 Causes", style="Heading Style")
            doc.add_paragraph(causes, style="Normal Style")
            doc.add_paragraph()

            doc.add_paragraph("1.1.5 Resolution Summary", style="Heading Style")
            doc.add_paragraph(resolution_summary, style="Normal Style")
            doc.add_paragraph()

            doc.add_paragraph("1.1.6 Resolution Note", style="Heading Style")
            render_markdown(doc, resolution)

            doc.add_paragraph()
            doc.add_paragraph("1.1.7 AET", style="Heading Style")
            doc.add_paragraph(f" {AET} mins", style="Normal Style")

            # Insert diagram -- PNG bytes already rendered in-memory by Pass 2.
            png_bytes = png_bytes_map.get(png_key) if png_key else None
            if png_bytes:
                try:
                    doc.add_page_break()
                    doc.add_paragraph(
                        "1.1.8 Resolution Flow Digram", style="Heading Style"
                    )

                    max_width = 5
                    with Image.open(io.BytesIO(png_bytes)) as img:
                        img.load()
                        original_width, original_height = img.size
                        original_width_inch = original_width / 96
                        original_height_inch = original_height / 96

                        if original_width_inch > max_width:
                            scaling_factor = max_width / original_width_inch
                            new_width = max_width
                            new_height = original_height_inch * scaling_factor
                        else:
                            new_width = original_width_inch
                            new_height = original_height_inch

                    # Fresh stream for python-docx (Image.open above consumed one).
                    doc.add_picture(
                        io.BytesIO(png_bytes),
                        width=Inches(new_width),
                        height=min(Inches(8.1), Inches(new_height)),
                    )

                    last_paragraph = doc.paragraphs[-1]
                    last_paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER

                except Exception as e:
                    _log.warning(f"Could not insert mermaid diagram for '{safe_title}': {type(e).__name__}: {e}")

            doc.add_paragraph()

            doc.add_paragraph("1.1.9 References", style="Heading Style")
            doc.add_paragraph(f"Source: {filename}", style="Normal Style")

            for idx, image_id in enumerate(list_of_referenced_images, start=1):
                image_path = os.path.join(reference_image_folder, f"{image_id}.png")
                if os.path.exists(image_path):
                    doc.add_paragraph(
                        f"Figure {idx}: Source: {image_id}.png", style="Caption"
                    )
                    doc.add_picture(
                        os.path.join(reference_image_folder, f"{image_id}.png"),
                        width=Inches(4.0),
                    )

            # Sources section (only present for Excel/ticket-sourced KOs)
            if sources_text:
                doc.add_paragraph()
                doc.add_paragraph("1.2.0 Sources", style="Heading Style")
                doc.add_paragraph(sources_text, style="Normal Style")

            # Save the document ALWAYS (not conditional on sources_text)
            doc.save(full_path)
            created_files.append(full_path)
            created_files.append(json_dump_path)

    finally:
        # Nothing to clean up: diagrams never touched the filesystem.
        pass

    return created_files



def _resolve_mmdc_invocation(mmdc_path: str) -> list[str]:
    """Return the base command used to launch mermaid-cli.

    On Windows `mmdc_path` points at `mmdc.cmd`, a cmd.exe shim that runs
    `node.exe ...\\cli.js %*`. Launching the shim means the pid we hold is
    cmd.exe, which exits immediately and ORPHANS the real node/Chrome workers.
    Those orphaned writers keep the PNG write handle open (no FILE_SHARE_READ)
    -> ERROR_SHARING_VIOLATION -> PermissionError(errno=13) on read, and
    proc.communicate() returning no longer means the writer is gone.

    FIX: when we can locate the mermaid-cli entrypoint, invoke `node` on it
    DIRECTLY. Then proc.pid IS node, proc.communicate() truly blocks until node
    (and its Puppeteer-spawned Chrome, via browser.close()) have fully exited,
    so the file handle is released before we ever probe the PNG.
    """
    p = Path(mmdc_path)
    candidates = [
        p.parent / "node_modules" / "@mermaid-js" / "mermaid-cli" / "src" / "cli.js",
        p.parent / "node_modules" / "@mermaid-js" / "mermaid-cli" / "dist" / "cli.js",
    ]
    cli_js = next((c for c in candidates if c.exists()), None)
    if cli_js is not None:
        node_exe = shutil.which("node") or "node"
        print(f"[mermaid] >>> NODE-DIRECT base argv: {node_exe} {cli_js}", flush=True)
        return [node_exe, str(cli_js)]
    print(f"[mermaid] >>> SHIM-FALLBACK: cli.js not found near {mmdc_path} (orphaned-node lock risk remains)", flush=True)
    return [mmdc_path]


def mermaid_to_png(mermaid_code: str, output_path: str = "output.png") -> bool:
    """
    Render a Mermaid diagram to PNG using mmdc CLI.
    
    Returns True if the PNG was successfully created and validated, False otherwise.
    This function is fully synchronous and blocks until mmdc/Chrome fully exit.
    """
    import os
    import tempfile
    import subprocess

    # If Mermaid was skipped during install, return False gracefully — .mmd file is still saved
    if "mermaid" in SKIPPED_COMPONENTS:
        _log.info("Mermaid CLI not installed (skipped during setup) — diagram saved as .mmd only.")
        return False

    # Read config fresh each call — avoids stale module-level mmdc_path captured before
    # _write_bundled_paths() rewrites CommonConfig.properties at startup
    _cfg = _read_common_config()
    mmdc_path = _cfg.get("Path", "mmdclocation", fallback="").strip()
    PUPPETEER_EXECUTABLE_PATH = _cfg.get("Path", "puppeteer.path", fallback="").strip()

    # If mmdc path is empty or missing, return False gracefully
    if not mmdc_path or not Path(mmdc_path).exists():
        _log.info(f"Mermaid CLI not found at: '{mmdc_path}' — diagram saved as .mmd only.")
        return False
    mermaid_code = re.sub(r'^```mermaid\s*', '', mermaid_code.strip(), flags=re.IGNORECASE)
    mermaid_code = re.sub(r'```\s*$', '', mermaid_code.strip())
    mermaid_code = mermaid_code.strip()

    # Fix common LLM syntax errors: trailing period after ] e.g. I[End].
    mermaid_code = re.sub(r'(\[[^\]]+\])\.', r'\1', mermaid_code)
    # Fix parentheses inside node labels e.g. A[Step (optional)] -> A[Step optional]
    mermaid_code = re.sub(r'\(([^)]+)\)', r'\1', mermaid_code)
    # Fix literal \\n strings that LLM outputs instead of real newlines
    mermaid_code = mermaid_code.replace('\\n', '\n')
    # Simplify overly complex diagrams that cause mmdc to hang
    # If more than 40 nodes/edges, replace with a simple placeholder diagram
    node_count = len(re.findall(r'-->|---', mermaid_code))
    if node_count > 40:
        mermaid_code = "graph TD\n    A[Start] --> B[Process] --> C[End]"
    # Fix pipe characters inside node labels e.g. C[Run ps | grep] -> C[Run ps grep]
    mermaid_code = re.sub(r'(\[[^\]]*?)\|([^\]]*?\])', r'\1 \2', mermaid_code)
    # Unescape HTML entities e.g. --&gt; → -->
    import html
    mermaid_code = html.unescape(mermaid_code)
    # Build a per-call env (don't mutate the module-level dict)
    env = os.environ.copy()
    
    # Set Puppeteer environment variables that mmdc will read
    if PUPPETEER_EXECUTABLE_PATH:
        env["PUPPETEER_EXECUTABLE_PATH"] = PUPPETEER_EXECUTABLE_PATH
        _log.info(f"Using custom Chrome at: {PUPPETEER_EXECUTABLE_PATH}")
    
    env["NODE_OPTIONS"] = "--max-old-space-size=4096"  # 4GB RAM limit prevents OOM
    env["PUPPETEER_PROTOCOL_TIMEOUT"] = "60000"  # 60 second timeout for Chrome DevTools Protocol
    
    # Note: PUPPETEER_EXECUTABLE_PATH env var is set above if custom Chrome path is configured.
    # The --puppeteerConfigFile flag (added below) takes precedence and forces headless mode.
    
    temp_input_path = None
    try:
        
        with tempfile.NamedTemporaryFile(
            delete=False, suffix=".mmd", mode="w", encoding="utf-8"
        ) as tmp_file:
            tmp_file.write(mermaid_code)
            temp_input_path = tmp_file.name
        
        print(f"Using mmdc at: {mmdc_path}")
        print(f"Converting: {temp_input_path} to {output_path}")

        # Normalise to forward slashes — mmdc (Node.js) handles mixed slashes
        # poorly on Windows when the path contains spaces; pure forward slashes
        # are always safe for Node.js file I/O.
        mmdc_output_path = output_path.replace("\\", "/")

        # Make sure output directory exists
        os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
        # Use Popen directly so we hold the process reference for tree-kill on timeout.
        # On macOS/Linux we use os.setsid to create a process group so we can kill
        # the entire tree (mmdc spawns node/Chrome children) on timeout.
        is_windows = sys.platform == "win32"
        popen_kwargs = dict(
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        if is_windows:
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            popen_kwargs["preexec_fn"] = os.setsid

        # Path to mmdc config file (forces headless Chrome)
        # Check repo root first (correct location), then src/ as fallback
        _repo_root = Path(os.path.dirname(_base_dir()))
        _candidates = [
            _repo_root / ".mmdc" / "config.json",      # repo root (correct location)
            Path(_base_dir()) / ".mmdc" / "config.json",  # legacy fallback
        ]
        config_file = next((c for c in _candidates if c.exists()), None)
        
        # DIAGNOSTIC: Log exact command
        argv = _resolve_mmdc_invocation(mmdc_path) + ["-i", temp_input_path, "-o", mmdc_output_path]
        
        # Add --puppeteerConfigFile flag to force headless mode
        temp_config_path = None
        if config_file and config_file.exists():
            argv.extend(["--puppeteerConfigFile", str(config_file)])
            print(f"[{Path(output_path).name}] Using Puppeteer config: {config_file} (exists={config_file.exists()})")
            _log.info(f"[{Path(output_path).name}] Using Puppeteer config: {config_file} (exists={config_file.exists()})")
        else:
            # Defensive: create temp config to NEVER launch headed Chrome
            print(f"[{Path(output_path).name}] Puppeteer config not found at candidates: {_candidates}")
            print(f"[{Path(output_path).name}] Creating temp config to force headless")
            _log.warning(f"[{Path(output_path).name}] Puppeteer config not found, creating temp config to force headless")
            with tempfile.NamedTemporaryFile(delete=False, suffix=".json", mode="w", encoding="utf-8") as tmp_cfg:
                json.dump({
                    "headless": "new",
                    "args": ["--no-sandbox", "--disable-setuid-sandbox", "--disable-dev-shm-usage", "--disable-gpu"]
                }, tmp_cfg)
                temp_config_path = tmp_cfg.name
            argv.extend(["--puppeteerConfigFile", temp_config_path])
            print(f"[{Path(output_path).name}] Using temp Puppeteer config: {temp_config_path}")
            _log.info(f"[{Path(output_path).name}] Using temp Puppeteer config: {temp_config_path}")
        
        _log.info(f"[{Path(output_path).name}] ====== MMDC START ======")
        _log.info(f"[{Path(output_path).name}] argv: {' '.join(argv)}")
        
        started_at = time.time()
        proc = Popen_hidden(argv, **popen_kwargs)
        _log.info(f"[{Path(output_path).name}] pid={proc.pid}, started={started_at}")
        
        try:
            stdout, stderr = proc.communicate(timeout=60)
            elapsed = time.time() - started_at
            
            # DIAGNOSTIC: Log subprocess result
            _log.info(f"[{Path(output_path).name}] ====== MMDC DONE ======")
            _log.info(f"[{Path(output_path).name}] returncode={proc.returncode}, elapsed={elapsed:.2f}s")
            _log.info(f"[{Path(output_path).name}] stdout: {stdout[:500] if stdout else '(empty)'}")
            if stderr:
                _log.info(f"[{Path(output_path).name}] stderr: {stderr[:500]}")
            
            # DIAGNOSTIC: File state
            file_exists = os.path.exists(output_path)
            file_size = os.path.getsize(output_path) if file_exists else 0
            _log.info(f"[{Path(output_path).name}] file: exists={file_exists}, size={file_size}")
            
            # DIAGNOSTIC: Process state
            if _HAS_PSUTIL:
                pid_alive = psutil.pid_exists(proc.pid)
                try:
                    pid_status = psutil.Process(proc.pid).status() if pid_alive else "GONE"
                except:
                    pid_status = "ERROR"
                _log.info(f"[{Path(output_path).name}] process {proc.pid}: alive={pid_alive}, status={pid_status}")
                
                # DIAGNOSTIC: Descendants
                try:
                    parent = psutil.Process(proc.pid)
                    descendants = parent.children(recursive=True)
                    if descendants:
                        desc_info = [f"{c.name()}(pid={c.pid},status={c.status()})" for c in descendants]
                        _log.warning(f"[{Path(output_path).name}] === DESCENDANTS ALIVE === {desc_info}")
                    else:
                        _log.info(f"[{Path(output_path).name}] no descendants")
                except psutil.NoSuchProcess:
                    _log.info(f"[{Path(output_path).name}] parent process gone")
            
            # DIAGNOSTIC: Our handles BEFORE probe
            our_handles = dump_our_open_handles()
            _log.info(f"[{Path(output_path).name}] OUR handles before probe: {our_handles}")
            
        except subprocess.TimeoutExpired:
            _log.error(f"[{Path(output_path).name}] TIMEOUT - killing tree")
            if is_windows:
                run_hidden(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True,
                )
            else:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except ProcessLookupError:
                    proc.kill()
            proc.communicate()  # drain pipes, reap zombie
            return False
        finally:
            _wait_for_chrome_children(proc.pid, timeout=5.0)

        if proc.returncode != 0:
            raise subprocess.CalledProcessError(proc.returncode, proc.args, stdout, stderr)

        # Verify mmdc wrote output and validate PNG using the wait_until_readable
        # function that handles Windows file locks with exponential backoff
        if not os.path.exists(output_path) or os.path.getsize(output_path) == 0:
            _log.error(f"[{Path(output_path).name}] mmdc exited 0 but PNG missing/empty")
            return False
        
        # Use wait_until_readable to handle Chrome's file lock on Windows
        try:
            # Log file state and workdir listing right before the probe
            try:
                st = os.stat(output_path)
                _log.info(f"[{Path(output_path).name}] pre-probe stat: size={st.st_size}, mode=0o{st.st_mode:o}")
            except Exception as se:
                _log.warning(f"[{Path(output_path).name}] pre-probe stat FAILED: {se}")
            try:
                workdir = os.path.dirname(os.path.abspath(output_path))
                listing = os.listdir(workdir)
                _log.info(f"[{Path(output_path).name}] workdir listing ({workdir}): {listing}")
            except Exception as le:
                _log.warning(f"[{Path(output_path).name}] workdir listing FAILED: {le}")
            png_data = wait_until_readable(output_path, attempts=_FILE_LOCK_ATTEMPTS)
            if not png_data.startswith(b"\x89PNG\r\n\x1a\n"):
                _log.error(f"[{Path(output_path).name}] File exists but not a valid PNG")
                return False
        except PermissionError as e:
            _log.error(f"[{Path(output_path).name}] Could not validate PNG: {e}")
            return False
        except Exception as e:
            _log.error(f"[{Path(output_path).name}] Could not validate PNG: {e}")
            return False
        
        _log.info(f"[{Path(output_path).name}] SUCCESS - PNG validated ({os.path.getsize(output_path)} bytes)")
        return True
    except subprocess.TimeoutExpired:
        return False
    except subprocess.CalledProcessError as e:
        _log.error(f"[{Path(output_path).name}] Error in image conversion:")
        _log.error(f"[{Path(output_path).name}] STDOUT: {e.stdout if hasattr(e, 'stdout') else 'None'}")
        _log.error(f"[{Path(output_path).name}] STDERR: {e.stderr}")
        return False
    except FileNotFoundError as e:
        _log.error(f"FileNotFoundError: {str(e)}")
        return False
    except Exception as e:
        _log.error(f"Unexpected error: {str(e)}")
        return False
    finally:
        if temp_input_path and os.path.exists(temp_input_path):
            os.remove(temp_input_path)
        if temp_config_path and os.path.exists(temp_config_path):
            os.remove(temp_config_path)
            
   