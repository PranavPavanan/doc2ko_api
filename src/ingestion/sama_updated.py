# =============== Standard library imports =======================
import asyncio
import base64
import configparser
import concurrent.futures
import io
import json
import os
import re
import subprocess
import tempfile
import uuid
from io import StringIO
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from src.utils.subprocess_utils import run_hidden, Popen_hidden

# =================== Third-party library imports ================
import pdfplumber
import pymupdf
import pytesseract
import yaml
from docx import Document
from docx.document import Document as _Document
from docx.oxml.ns import qn
from docx.oxml.table import CT_Tbl
from docx.oxml.text.paragraph import CT_P
from docx.table import _Cell, Table
from docx.text.paragraph import Paragraph
from langchain.schema import HumanMessage
from PIL import Image
from pptx import Presentation
from tqdm import tqdm
from tqdm.asyncio import tqdm_asyncio

# =============  Local application imports =======================
# NOTE: florence (Microsoft vision OCR) imports torch, which is heavy and
# optional. It is only needed when ocr_method == "florence". Import it lazily
# at the call site so PDF/DOCX text extraction works without torch installed.
# from .florence import process_file_with_florence  # moved to call site
# from .googlevision import process_file_with_google_vision
# from .open import perform_ocr_with_gpt_vision


import sys


def _base_dir() -> str:
    if getattr(sys, 'frozen', False):
        return os.path.join(os.path.dirname(sys.executable), '_internal')
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


config = configparser.ConfigParser()
with open(os.path.join(os.path.dirname(_base_dir()), "config", "CommonConfig.properties"), encoding="utf-8-sig") as _f:
    config.read_file(_f)

pytesseract_path = config["Path"]["pytesseract.path"]
pytesseract.pytesseract.tesseract_cmd = pytesseract_path

office_path = config.get('Path', 'LibreOffice').strip()

# ============= Load prompts from config/prompts.yaml =============
_prompts_path = os.path.join(os.path.dirname(_base_dir()), "config", "prompts.yaml")
with open(_prompts_path, "r", encoding="utf-8") as _f:
    _prompts = yaml.safe_load(_f)
_IMAGE_ANALYSIS_PROMPT: str = _prompts["image_analysis_prompt"].strip()



def convert_wmf_to_png_with_libreoffice(wmf_stream):
    with tempfile.TemporaryDirectory() as tmpdir:
        # Save the WMF file
        input_path = Path(tmpdir) / "input.wmf"
        with open(input_path, "wb") as f:
            f.write(wmf_stream.read())

        # Run LibreOffice to convert it
        run_hidden(
            [
                office_path,
                "--headless",
                "--convert-to",
                "png",
                "--outdir",
                tmpdir,
                str(input_path),
            ],
            check=True,
        )

        # Load converted image
        output_path = Path(tmpdir) / "input.png"
        if not output_path.exists():
            raise FileNotFoundError("Conversion failed: PNG file not created.")

        with open(output_path, "rb") as f:
            png_bytes = f.read()

        return io.BytesIO(png_bytes)


def analyze_image_with_gpt4vision(
    image_stream, llm, user_prompt=None
):
    if user_prompt is None:
        user_prompt = _IMAGE_ANALYSIS_PROMPT
    # Load the image
    image = Image.open(image_stream)

    buffered = io.BytesIO()
    image.save(buffered, format="PNG")
    img_base64 = base64.b64encode(buffered.getvalue()).decode("utf-8")

    # print("between analyze_image_with_gpt4vision")
    # Create the HumanMessage with vision prompt
    vision_message = HumanMessage(
        content=[
            {"type": "text", "text": user_prompt},
            {
                "type": "image_url",
                "image_url": {"url": f"data:image/png;base64,{img_base64}"},
            },
        ]
    )

    response = llm.invoke([vision_message])
    return response.content


async def analyze_image_with_gpt4vision_async(
    image_id, image_stream, llm, _image_analysis_semaphore, user_prompt=None
):
    if user_prompt is None:
        user_prompt = _IMAGE_ANALYSIS_PROMPT
    # Limit concurrent execution to 10 at a time
    async with _image_analysis_semaphore:
        try:
            # Load the image
            image = Image.open(image_stream)

            buffered = io.BytesIO()
            image.save(buffered, format="PNG")
            img_base64 = base64.b64encode(buffered.getvalue()).decode("utf-8")

            # print("between analyze_image_with_gpt4vision")
            vision_message = HumanMessage(
                content=[
                    {"type": "text", "text": user_prompt},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{img_base64}"},
                    },
                ]
            )

            response = await llm.ainvoke([vision_message])
            return image_id, response.content
        except Exception as e:
            print(f"Error analyzing image {image_id}: {e}")
            return image_id, f"Error analyzing image: {str(e)}"


def analyze_image_with_cluade(
    image_stream, llm, user_prompt="Please analyze this document"
):
    image = Image.open(image_stream)

    buffered = io.BytesIO()
    image.save(buffered, format="PNG")
    img_base64 = base64.b64encode(buffered.getvalue()).decode("utf-8")
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": img_base64}},
                {"type": "text", "text": user_prompt}
            ]
        }
    ]

    # # Invoke the model
    response = llm.invoke(messages)
    return response.content


def get_text_from_image(
    image, ocr_method, uploads_folder="uploads", llm=None, image_upload_path=None
):
    try:
        refrence_image_upload_path = os.path.join(image_upload_path, "refrence_images")
        os.makedirs(refrence_image_upload_path, exist_ok=True)

        if ocr_method == "tesseract":
            text = pytesseract.image_to_string(image)
        elif ocr_method == "azureai":
            text = analyze_image_with_gpt4vision(image, llm)
        elif ocr_method == "google":
            # COMMENTED OUT - Google Vision requires Google Gemini API (future development)
            # text = process_file_with_google_vision(image, uploads_folder)
            raise Exception("Google Vision OCR is not currently available. Use 'azureai', 'tesseract', or 'florence' instead.")
        elif ocr_method == "aws":
            text = analyze_image_with_cluade(image, llm)
        elif ocr_method == "florence":
            from .florence import process_file_with_florence  # lazy: needs torch
            text = process_file_with_florence(image, uploads_folder)
        else:
            raise Exception("Model Not supported for OCR")
        image_id = uuid.uuid4().hex[:5]
        text = f"""\nUnique Image-id : `{image_id}`\n extracted image analysis: {text}"""

        image = Image.open(image)
        image.save(os.path.join(refrence_image_upload_path, f"{image_id}.png"))
        return text
    except Exception as e:
        print(e)
        raise Exception(str(e))


async def analyze_images_in_parallel(inputs_for_parallel, llm, _image_analysis_semaphore, user_prompt="Please analyze this document"):
    """Async function to analyze images in parallel with semaphore-based rate limiting."""
    tasks = []

    for image_id, stream in inputs_for_parallel:
        tasks.append(
            asyncio.create_task(
                analyze_image_with_gpt4vision_async(image_id, stream, llm, _image_analysis_semaphore, user_prompt)
            )
        )

    results = {}
    for coro in tqdm_asyncio.as_completed(tasks, desc="Analyzing images"):
        image_id, text = await coro
        results[image_id] = text

    return results


def iter_block_items(parent):
    if isinstance(parent, _Document):
        parent_elm = parent.element.body
    elif isinstance(parent, _Cell):
        parent_elm = parent._tc
    else:
        raise ValueError("something's not right")

    for child in parent_elm.iterchildren():
        if isinstance(child, CT_P):
            yield Paragraph(child, parent)
        elif isinstance(child, CT_Tbl):
            yield Table(child, parent)


def extract_text_from_pptx(file_path):
    pptx_text = StringIO()
    prs = Presentation(file_path)
    for slide in prs.slides:
        for shape in slide.shapes:
            if hasattr(shape, "text"):
                pptx_text.write(shape.text)
    pptx_text.seek(0)
    return pptx_text.read()


def uniqeformat(image_id):
    return f"_@_##_{image_id}_##_@_"


async def read_docx(file_path, process_with_llm=None, _image_analysis_semaphore=None, image_upload_path="./output"):
    try:
        doc = Document(file_path)
        full_content = []

        refrence_image_upload_path = os.path.join(image_upload_path, "refrence_images")
        os.makedirs(refrence_image_upload_path, exist_ok=True)

        namespaces = {
            "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
            "wp": "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing",
            "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
            "pic": "http://schemas.openxmlformats.org/drawingml/2006/picture",
            "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
        }

        image_list_for_parallel_process = []

        for block in iter_block_items(doc):
            if isinstance(block, Paragraph):
                paragraph_content = {
                    "type": "paragraph",
                    "text": block.text,
                    "style": block.style.name if block.style else None,
                    "bold": False,
                    "italic": False,
                    "underline": False,
                    "font_size": None,
                    "font_color": None,
                }

                # Check for text formatting
                for run in block.runs:
                    if run.bold:
                        paragraph_content["bold"] = True
                    if run.italic:
                        paragraph_content["italic"] = True
                    if run.underline:
                        paragraph_content["underline"] = True
                    if run.font.size:
                        paragraph_content["font_size"] = run.font.size
                    if run.font.color and run.font.color.rgb:
                        paragraph_content["font_color"] = run.font.color.rgb

                full_content.append(paragraph_content)

                # Process inline shapes (which include images)
                for run in block.runs:
                    drawing_elements = run._element.findall(
                        ".//w:drawing", namespaces=namespaces
                    )
                    for drawing in drawing_elements:
                        inline = drawing.find(".//wp:inline", namespaces=namespaces)
                        if inline is not None:
                            blip = inline.find(".//a:blip", namespaces=namespaces)
                            if blip is not None:
                                image_rid = blip.get(qn("r:embed"))
                                image_part = doc.part.related_parts[image_rid]
                                image_stream = io.BytesIO(image_part.blob)
                                image = Image.open(image_stream)
                                if image.format not in ("JPEG", "PNG", "JPG"):
                                    # image_stream = convert_wmf_to_png_with_libreoffice(image_stream)
                                    # image = Image.open(image_stream)
                                    print(f"[WARN] Skipping unsupported image format '{image.format}' in docx — only JPEG/PNG supported. Install LibreOffice to handle WMF/EMF images.")
                                    continue

                                image_id = None
                                if process_with_llm:
                                    # analyze_image_with_gpt4vision(image_stream,process_with_llm)
                                    image_id = uuid.uuid4().hex[:5]
                                    text = uniqeformat(image_id)
                                    image_list_for_parallel_process.append(
                                        (image_id, image_stream)
                                    )
                                    text = ""

                                else:
                                    try:
                                        image_id, text = (
                                            uuid.uuid4().hex[:5],
                                            pytesseract.image_to_string(image),
                                        )
                                    except Exception as e:
                                        text = "pytesseract not able to read this image"
                                        print(e)

                                    text = f"""Unique Image-id :`{image_id}`\n extracted image text analysis: {text} ,"""

                                # print(text)
                                image.save(
                                    os.path.join(
                                        refrence_image_upload_path, f"{image_id}.png"
                                    )
                                )

                                extent = inline.find(
                                    ".//wp:extent", namespaces=namespaces
                                )
                                width = (
                                    int(extent.get("cx")) if extent is not None else 0
                                )
                                height = (
                                    int(extent.get("cy")) if extent is not None else 0
                                )

                                full_content.append(
                                    {
                                        "type": "image",
                                        "text": text,
                                        "width": width,
                                        "height": height,
                                        "image_id": image_id,
                                    }
                                )

            elif isinstance(block, Table):
                table_data = []
                for row in block.rows:
                    row_data = [cell.text for cell in row.cells]
                    table_data.append(row_data)
                full_content.append({"type": "table", "data": table_data})

        if process_with_llm and image_list_for_parallel_process:
            print(f"Analysizing {len(image_list_for_parallel_process)} images")
            analyzed_results = await analyze_images_in_parallel(
                image_list_for_parallel_process,
                llm=process_with_llm,
                _image_analysis_semaphore = _image_analysis_semaphore,
                user_prompt=_IMAGE_ANALYSIS_PROMPT,
            )

            for entry in full_content:
                if entry["type"] == "image" and "image_id" in entry:
                    image_id = entry["image_id"]
                    if image_id in analyzed_results:
                        entry["text"] = (
                            f"""Unique Image-id :`{image_id}`\n extracted image text analysis: {analyzed_results[image_id]}"""
                        )
                    del entry["image_id"]  # clean up if you don't need to keep it
        # print(full_content)
        return full_content
    except Exception as e:
        print("Error in read_docx", e)
        return str(e)


async def process_pdf(file_path, process_with_llm=None, _image_analysis_semaphore=None, image_upload_path="./output"):
    pdf_content = []

    refrence_image_upload_path = os.path.join(image_upload_path, "refrence_images")
    os.makedirs(refrence_image_upload_path, exist_ok=True)
    image_list_for_parallel_process = []
    with pymupdf.open(file_path) as pdf_document:
        for page_number in range(len(pdf_document)):
            page = pdf_document[page_number]
            text = page.get_text("text")
            pdf_content.append(
                {"type": "paragraph", "text": text, "page_number": page_number + 1}
            )

            image_list = page.get_images(full=True)
            for img in image_list:
                xref = img[0]
                base_image = pdf_document.extract_image(xref)
                image_bytes = base_image["image"]
                image_stream = io.BytesIO(image_bytes)
                image = Image.open(image_stream)

                # ocr_text = pytesseract.image_to_string(image)
                if image.format not in ("JPEG", "PNG", "JPG"):
                    # image_stream = convert_wmf_to_png_with_libreoffice(image_stream)
                    # image = Image.open(image_stream)
                    print(f"[WARN] Skipping unsupported image format '{image.format}' in PDF — only JPEG/PNG supported.")
                    continue

                image_id = None
                if process_with_llm:
                    # analyze_image_with_gpt4vision(image_stream,process_with_llm)
                    image_id = uuid.uuid4().hex[:5]
                    # text = uniqeformat(image_id)
                    image_list_for_parallel_process.append(
                        (image_id, image_stream)
                    )
                    text = ""

                else:
                    try:
                        image_id, text = (
                            uuid.uuid4().hex[:5],
                            pytesseract.image_to_string(image),
                        )
                    except Exception as e:
                        text = "pytesseract not able to read this image"
                        print(e)

                    text = f"""Unique Image-id :`{image_id}`\n extracted image text analysis: {text} ,"""

                
                image.save(
                    os.path.join(refrence_image_upload_path, f"{image_id}.png")
                )

                pdf_content.append(
                    {"type": "image", "text": text, "page_number": page_number + 1,"image_id": image_id}
                )

    # Process tables separately
    with pdfplumber.open(file_path) as pdf:
        for page_number, page in enumerate(pdf.pages):
            tables = page.extract_tables()
            for table in tables:
                pdf_content.append(
                    {"type": "table", "data": table, "page_number": page_number + 1}
                )
                
    if process_with_llm and image_list_for_parallel_process:
        print(f"Analysizing {len(image_list_for_parallel_process)} images")
        analyzed_results = await analyze_images_in_parallel(
            image_list_for_parallel_process,
            llm=process_with_llm,
            _image_analysis_semaphore = _image_analysis_semaphore,
            user_prompt=_IMAGE_ANALYSIS_PROMPT,
        )
        # print("\n\n++==++==\n\n",analyzed_results)
        for entry in pdf_content:
            if entry["type"] == "image" and "image_id" in entry:
                image_id = entry["image_id"]
                if image_id in analyzed_results:
                    entry["text"] = (
                        f"""Unique Image-id :`{image_id}`\n extracted image text analysis: {analyzed_results[image_id]}"""
                    )
                del entry["image_id"]  # clean up if you don't need to keep it
                    
    return pdf_content


def convert_to_markdown(content):
    if content["type"] == "paragraph":
        text = content.get("text", "")  # Get text safely, default to empty if missing

        # Only try to access 'style' if it's present
        style = content.get("style", None)

        if style and style.startswith("Heading"):
            try:
                level = int("".join(filter(str.isdigit, style)))
            except ValueError:
                level = 1
            return f"{'#' * level} {text}\n\n"

        # Formatting options
        formatting = []
        if content.get("bold"):
            formatting.append("**")
        if content.get("italic"):
            formatting.append("*")
        if content.get("underline"):
            formatting.append("__")

        formatted_text = f"{''.join(formatting)}{text}{''.join(reversed(formatting))}"

        color_info = (
            f"[Color: {content.get('font_color')}]" if content.get("font_color") else ""
        )
        size_info = (
            f"[Size: {content.get('font_size')}]" if content.get("font_size") else ""
        )

        return f"{formatted_text} {color_info}{size_info}\n\n"

    elif content["type"] == "table":
        table_md = ""
        for i, row in enumerate(content["data"]):
            # Convert each row, replacing None with an empty string
            table_md += (
                "| "
                + " | ".join(str(cell) if cell is not None else "" for cell in row)
                + " |\n"
            )
            if i == 0:
                table_md += "|" + "|".join(["---" for _ in row]) + "|\n"
        return table_md + "\n"

    elif content["type"] == "image":
        return f"[Image Content: {content.get('text', '')}]\n\n"

    # Fallback in case content type is not recognized
    return f"Unsupported content type: {content['type']}\n\n"


# Main execution
if __name__ == "__main__":
    # Specify the paths to your files (both DOCX and PDF)
    file_paths = ["testddoc.docx", "testddoc1.pdf"]

    for file_path in file_paths:
        print(f"Processing {file_path}")

        if file_path.endswith(".docx"):
            content = read_docx(file_path)
        elif file_path.endswith(".pdf"):
            content = process_pdf(file_path)
        elif file_path.endswith(".pptx"):
            content = extract_text_from_pptx(file_path)
        else:
            print(f"Unsupported file format: {file_path}")
            continue

        # Get the base filename without extension
        base_filename = os.path.splitext(os.path.basename(file_path))[0]

        # Create the output filename
        output_file = f"{base_filename}_converted.md"

        # Convert to markdown and write to a file
        with open(output_file, "w", encoding="utf-8") as f:
            for item in content:
                f.write(convert_to_markdown(item))

        print(f"Converted content has been written to '{output_file}'\n")

    print("All files have been processed and converted to markdown.")
