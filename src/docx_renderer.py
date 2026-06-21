import io
import json
import html
import docx
import os
import sys
import signal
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
import tempfile
import os
import base64
import requests
from src.utils.subprocess_utils import run_hidden, Popen_hidden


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
_MMDC_WORKERS = 4


def _batch_mermaid_to_png(tasks: list[tuple[str, str]]) -> dict[str, bool]:
    """
    Convert multiple mermaid diagrams to PNG in parallel.

    Parameters
    ----------
    tasks : list of (mermaid_code, output_png_path)

    Returns
    -------
    dict mapping output_png_path -> True/False (conversion success)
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
                print(f"Warning: mermaid batch conversion raised for '{path}': {exc}")
                results[path] = False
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

    created_files = []
    ko_articles = data.get("KO_Articles", [])

    # ── Pass 1: collect metadata and write JSON/MMD side-files ──────────────
    # We build a flat list of all articles with their resolved paths so that
    # Pass 2 can convert all diagrams in parallel before any DOCX is written.
    article_metas: list[dict] = []
    mermaid_tasks: list[tuple[str, str]] = []   # (mermaid_code, png_path)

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

            png_path = None
            if resolution_mermaid_code:
                mmd_path = os.path.join(mermaid_folder, f"{safe_title}.mmd")
                if os.path.exists(mmd_path):
                    mmd_path = os.path.join(mermaid_folder, f"{safe_title}_{uuid.uuid4().hex[:6]}.mmd")
                with open(mmd_path, "w", encoding="utf-8") as f:
                    f.write(resolution_mermaid_code)
                created_files.append(mmd_path)

                png_path = os.path.join(docx_folder, f"{safe_title}_{uuid.uuid4().hex[:8]}.png")
                mermaid_tasks.append((resolution_mermaid_code, png_path))

            article_metas.append({
                "filename": filename,
                "article": article,
                "safe_title": safe_title,
                "full_path": full_path,
                "json_dump_path": json_dump_path,
                "png_path": png_path,
            })

    # ── Pass 2: convert ALL mermaid diagrams in parallel ────────────────────
    print(f"Converting {len(mermaid_tasks)} mermaid diagram(s) with up to {_MMDC_WORKERS} workers...")
    png_results: dict[str, bool] = _batch_mermaid_to_png(mermaid_tasks)

    # ── Pass 3: build and save each DOCX (diagram PNG already on disk) ───────
    for meta in article_metas:
        filename = meta["filename"]
        article = meta["article"]
        safe_title = meta["safe_title"]
        full_path = meta["full_path"]
        json_dump_path = meta["json_dump_path"]
        png_path = meta["png_path"]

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

        # Add logo — convert to PNG in-memory so any format (JPG/PNG) works
        # Use custom header image if provided, otherwise fall back to default image.png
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
                    # Convert to RGB PNG in memory to avoid format mismatch (JPG/palette/RGBA all handled)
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
        doc.add_paragraph()  # Empty line

        # Long Description
        doc.add_paragraph("1.1.2 Long Description", style="Heading Style")
        doc.add_paragraph(long_desc, style="Normal Style")
        doc.add_paragraph()  # Empty line

        # Symptoms
        doc.add_paragraph("1.1.3 Symptoms", style="Heading Style")
        doc.add_paragraph(symptoms, style="Normal Style")
        doc.add_paragraph()  # Empty line

        # Causes
        doc.add_paragraph("1.1.4 Causes", style="Heading Style")
        doc.add_paragraph(causes, style="Normal Style")
        doc.add_paragraph()  # Empty line

        doc.add_paragraph("1.1.5 Resolution Summary", style="Heading Style")
        doc.add_paragraph(resolution_summary, style="Normal Style")
        doc.add_paragraph()  # Empty line

        # Resolution
        doc.add_paragraph("1.1.6 Resolution Note", style="Heading Style")
        render_markdown(doc, resolution)

        doc.add_paragraph()
        doc.add_paragraph("1.1.7 AET", style="Heading Style")
        doc.add_paragraph(f" {AET} mins", style="Normal Style")

        # Insert diagram — PNG already rendered by the parallel batch step above
        if png_path and png_results.get(png_path, False):
            try:
                doc.add_page_break()
                doc.add_paragraph(
                    "1.1.8 Resolution Flow Digram", style="Heading Style"
                )

                max_width = 5
                with Image.open(png_path) as img:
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

                    doc.add_picture(
                        png_path,
                        width=Inches(new_width),
                        height=min(Inches(8.1), Inches(new_height)),
                    )

                last_paragraph = doc.paragraphs[-1]
                last_paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER

            except Exception as e:
                print(f"Warning: Could not insert mermaid diagram for '{safe_title}': {type(e).__name__}: {e}")
            finally:
                if os.path.exists(png_path):
                    os.remove(png_path)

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
                )  # Adjust width as needed

        # Sources section (only present for Excel/ticket-sourced KOs)
        if sources_text:
            doc.add_paragraph()
            doc.add_paragraph("1.2.0 Sources", style="Heading Style")
            doc.add_paragraph(sources_text, style="Normal Style")

        # Save the document
        doc.save(full_path)

        created_files.append(full_path)
        created_files.append(json_dump_path)

    return created_files



def mermaid_to_png(mermaid_code: str, output_path="output.png"):
    import os
    import tempfile
    import subprocess

    # If Mermaid was skipped during install, return False gracefully — .mmd file is still saved
    if "mermaid" in SKIPPED_COMPONENTS:
        print("Mermaid CLI not installed (skipped during setup) — diagram saved as .mmd only.")
        return False

    # Read config fresh each call — avoids stale module-level mmdc_path captured before
    # _write_bundled_paths() rewrites CommonConfig.properties at startup
    _cfg = _read_common_config()
    mmdc_path = _cfg.get("Path", "mmdcLocation", fallback="").strip()
    PUPPETEER_EXECUTABLE_PATH = _cfg.get("Path", "puppeteer.path", fallback="").strip()

    # If mmdc path is empty or missing, return False gracefully
    if not mmdc_path or not Path(mmdc_path).exists():
        print(f"Mermaid CLI not found at: '{mmdc_path}' — diagram saved as .mmd only.")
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
    env["PUPPETEER_EXECUTABLE_PATH"] = PUPPETEER_EXECUTABLE_PATH
    env["NODE_OPTIONS"] = "--max-old-space-size=4096"  # prevent OOM
    env["PUPPETEER_PROTOCOL_TIMEOUT"] = "60000"
    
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

        proc = Popen_hidden(
            [mmdc_path, "-i", temp_input_path, "-o", mmdc_output_path],
            **popen_kwargs
        )
        try:
            stdout, stderr = proc.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            print(f"Timeout: mmdc hung for '{output_path}', killing process tree...")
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

        if proc.returncode != 0:
            raise subprocess.CalledProcessError(proc.returncode, proc.args, stdout, stderr)

        # Verify mmdc actually wrote the output file (exits 0 but may produce nothing
        # if the mermaid syntax is parsed but generates no output, e.g. mixed-slash paths)
        if not os.path.exists(output_path) or os.path.getsize(output_path) == 0:
            print(f"mermaid_to_png: mmdc exited 0 but output PNG is missing or empty: {output_path}")
            return False

        return True
    except subprocess.TimeoutExpired:
        # Should not reach here, but guard anyway
        return False
    except subprocess.CalledProcessError as e:
        print("Error in image conversion:")
        print(f"STDOUT: {e.stdout if hasattr(e, 'stdout') else 'None'}")
        print(f"STDERR: {e.stderr}")
        return False
    except FileNotFoundError as e:
        print(f"FileNotFoundError: {str(e)}")
        return False
    except Exception as e:
        print(f"Unexpected error: {str(e)}")
        return False
    finally:
        if temp_input_path and os.path.exists(temp_input_path):
            os.remove(temp_input_path)
            
   