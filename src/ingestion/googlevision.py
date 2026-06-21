"""
Google Vision OCR Module

NOTE: This module is currently INACTIVE for future development.
Google Vision OCR requires Google Gemini API (google.generativeai) which uses
the gemini-2.5-flash model for image processing. Since Google Gemini provider
has been commented out in the main application, this OCR method is not available.

To re-enable:
1. Uncomment Google Gemini provider in ko_generator_gui.py
2. Add 'google' back to OCR dropdown values
3. Add 'google' back to visionmodels in config.properties
4. Uncomment import in API_/sama_updated.py
"""

import fitz  # PyMuPDF
import os
import shutil
import json
from PIL import Image
import numpy as np
import docx  # For DOCX file processing
from time import sleep
import google.generativeai as genai
import os
import configparser

# Load configuration
config = configparser.ConfigParser()
config.read('config.properties')

api_key = config.get('google', 'api_key', fallback='').strip()
if not api_key:
    raise ValueError(
        "Google Vision API Key is not configured. "
        "Please configure your Google API key in the GUI or config file."
    )

genai.configure(api_key=api_key)

# Set up Google Vision model
def load_google_vision_model():
    return genai.GenerativeModel("gemini-2.5-flash")

# Utility function to extract images from PDF pages
def extract_pages_as_images(pdf_path, output_folder):
    doc = fitz.open(pdf_path)
    for page_number in range(len(doc)):
        page = doc.load_page(page_number)
        image_list = page.get_images(full=True)

        for image_index, img in enumerate(image_list):
            xref = img[0]
            base_image = doc.extract_image(xref)
            image_bytes = base_image["image"]
            image_ext = base_image["ext"]
            image_filename = f"{output_folder}/page_{page_number + 1}_image_{image_index + 1}.{image_ext}"
            with open(image_filename, "wb") as image_file:
                image_file.write(image_bytes)

# Utility function to extract text from DOCX files
def extract_text_from_docx(docx_path):
    doc = docx.Document(docx_path)
    text_content = [paragraph.text for paragraph in doc.paragraphs]
    return "\n".join(text_content)


# Main function to process files and perform OCR using Google Vision
def process_file_with_google_vision(file_path, output_folder, verbose=False):
    file_extension = os.path.splitext(file_path)[-1].lower()
    if not os.path.exists(output_folder):
        os.makedirs(output_folder)

    ocr_results = []
    model = load_google_vision_model()

    if file_extension == ".pdf":
        print("google for pdf")
        with open(file_path, "rb") as f:
            sample_pdf = genai.upload_file(f, mime_type="application/pdf")
        response = model.generate_content(["extract all the text word by word from this pdf file.", sample_pdf])
        return response.text

    elif file_extension in ['.docx', '.doc']:
        from docx2pdf import convert
        import tempfile
  
        print(f"Converting {file_extension} to PDF...")
        with tempfile.TemporaryDirectory() as temp_dir:
            # Generate temp PDF path
            temp_pdf = os.path.join(temp_dir, "temp.pdf")
            
            try:
                # Convert DOCX to PDF
                convert(file_path, temp_pdf)
                
                # Process the PDF
                with open(temp_pdf, "rb") as f:
                    pdf_file = genai.upload_file(f, mime_type="application/pdf")
                response = model.generate_content([
                    "Extract all the text word by word from this document, including any tables, lists, and formatting. If there are graphs or charts, provide analysis.",
                    pdf_file
                ])
                # print(response.text)
                return response.text
            except Exception as conversion_error:
                raise Exception(f"Error converting document to PDF: {str(conversion_error)}")
    
    elif file_extension in ('.png','.jpeg','.jpg'):
        img = Image.open(file_path)
            
        # Generate the prompt based on image content
        prompt = """Analyze this image in detail:
        1. Extract any visible text
        2. If there are graphs or charts, provide analysis
        3. Describe key elements and their relationships
        4. Identify any patterns or notable features"""
        
        print("google for image")

        response = model.generate_content([prompt, img])
        # print(response.text)
        return response.text

    else:
        raise ValueError(f"Unsupported file type: {file_extension}")

    if verbose:
        print("Processing complete. Cleaned up temporary files.")

    return ocr_results
