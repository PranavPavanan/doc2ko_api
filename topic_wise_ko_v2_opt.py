import os
import io
import ast
import json
import uuid
import stat
import time
import base64
import shutil
import zipfile
import logging
import asyncio
import tempfile
import threading
import subprocess
import configparser
from glob import glob
from typing import Dict
from pathlib import Path
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List, Union
from typing import List, Optional
from logging.handlers import RotatingFileHandler
from src.utils.subprocess_utils import run_hidden

import yaml
import contextvars
import uvicorn
import pythoncom
import tiktoken
from win32com import client
from contextvars import ContextVar
from pydantic import BaseModel, Field
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

from fastapi import FastAPI, File, UploadFile, Form, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.openapi.utils import get_openapi
from starlette.status import HTTP_429_TOO_MANY_REQUESTS
from starlette.middleware.base import BaseHTTPMiddleware

# LangChain and related modules
from langchain.prompts import PromptTemplate
from langchain.output_parsers import PydanticOutputParser, RetryWithErrorOutputParser
from langchain_core.runnables import RunnableLambda, RunnableParallel
from langchain.text_splitter import CharacterTextSplitter
from langchain_text_splitters import RecursiveCharacterTextSplitter
from langchain_core.messages import SystemMessage, HumanMessage

# from docx 
from src.docx_renderer import create_individual_word_documents

# Local API modules
from src.ingestion.sama_updated import (
    read_docx,
    process_pdf,
    convert_to_markdown,
    extract_text_from_pptx,
    get_text_from_image
)


# =========================== getllm ================================
from src.llm import get_llm_provider, ModelNotFoundException


# from API.googlevision import process_file_with_google_vision
# from API.caludeocr import process_file_with_claude
# from API.open import process_file_with_gpt_vision
from src.ingestion.ProcessVideo import (
    convert_to_mp4,
    get_audio_from_video,
    get_text_from_audio,
    create_screenshot
)




# ================ tenant_name =====================
account : ContextVar[str] = ContextVar("account_id")


current_config: ContextVar[configparser.ConfigParser] = ContextVar("current_config")
supported_lang = ContextVar("supported_lang")
supported_llm_models = ContextVar("supported_llm_models")
supported_vision_models = ContextVar("supported_vision_models")
soffice_paths = ContextVar("soffice_paths")
tries = ContextVar("tries",default=3)
sleep_time = ContextVar("sleep_time")
document_context_size = ContextVar("document_context_size")
context_splitter: ContextVar[CharacterTextSplitter] = ContextVar("context_splitter")
ko_similarity_overlap = ContextVar("ko_similarity_overlap")
n_parallel_process = ContextVar("n_parallel_process")


def _force_rmtree(path: str) -> None:
    """shutil.rmtree with a Windows read-only-file workaround."""
    def _onerror(func, fpath, exc_info):
        try:
            os.chmod(fpath, stat.S_IWRITE)
            func(fpath)
        except Exception:
            pass
    shutil.rmtree(path, onerror=_onerror)


# ================== common config ======================
common_config = configparser.ConfigParser()
common_config.read("./config/CommonConfig.properties")
soffice_paths.set(common_config.get("Path", "LibreOffice"))

# ================== prompts from yaml ======================
with open("./config/prompts.yaml", "r", encoding="utf-8") as _pf:
    _prompts_cfg = yaml.safe_load(_pf)
_VIDEO_SCREENSHOT_PROMPT: str = _prompts_cfg["video_screenshot_prompt"].strip()
_QUERY_GUIDANCE_PROMPT: str = _prompts_cfg["query_guidance_prompt"].strip()

# ================ logging variables =================
session_id_global = ContextVar("session_id_global", default="xxxxx")
endpoint_var: ContextVar[str] = ContextVar("endpoint", default="-")


# ============== Per-tenant loggers ================
class TenantContextFilter(logging.Filter):
    """Adds record.tenant from the ContextVar; falls back to '-' if missing."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            record.session_id = session_id_global.get()
            record.endpoint = endpoint_var.get()
        except LookupError:
            record.tenant = "-"
        except Exception:
            record.tenant = "-"
        return True
    
_ACCT_LOGGERS = {}
_ACCT_LOCK = threading.RLock()

# ================= Base / global logging dir =================
log_path = "./logs"
if log_path[-1] != "/":
    log_path += "/"

os.makedirs(log_path, exist_ok=True)

def _build_tenant_logger(tenant: str) -> logging.Logger:
    fmt = "%(asctime)s - %(session_id)s - %(endpoint)s - %(levelname)s - %(message)s"

    formatter = logging.Formatter(fmt)

    tenant_dir = os.path.join(log_path, tenant)
    os.makedirs(tenant_dir, exist_ok=True)
    file_path = os.path.join(tenant_dir, "app.log")

    fh = RotatingFileHandler(file_path, maxBytes=10 * 1024 * 1024, backupCount=5)
    fh.setLevel(logging.INFO)
    fh.setFormatter(formatter)
    fh.addFilter(TenantContextFilter())

    l = logging.getLogger(f"knowledge_article_api.{tenant}")
    l.setLevel(logging.INFO)
    l.handlers.clear()
    l.addHandler(fh)
    l.propagate = False
    return l


def get_request_logger() -> logging.Logger:
    """Return a per-tenant logger if tenant_name is set"""
    try:
        t = account.get()
    except LookupError:
        t = None

    with _ACCT_LOCK:
        if t not in _ACCT_LOGGERS:
            _ACCT_LOGGERS[t] = _build_tenant_logger(t)
        return _ACCT_LOGGERS[t]
    
    

_DOCS_PATHS = {"/docs", "/redoc", "/openapi.json"}

class ExtendedConfigLoaderMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        # Allow OpenAPI/docs routes through without auth
        if request.url.path in _DOCS_PATHS:
            return await call_next(request)

        try:
            account_id = request.headers.get("X-Account-ID")
            if not account_id:
                return JSONResponse(status_code=400, content={"message": "Missing X-Account-ID header"})

            config_path = f"config/{account_id}/config.properties"
            account.set(account_id)
            endpoint_var.set(request.url.path)
            
            logger = get_request_logger()
            
            if not os.path.exists(config_path):
                logger.info(f"Config not found for account '{account_id}")
                return JSONResponse(status_code=400, content={"message": f"Account '{account_id}' is not onboarded to use this service"})

            config = configparser.ConfigParser()
            config.read(config_path)
            current_config.set(config)
            
            # Set context variables
            supported_lang.set(ast.literal_eval(config.get('Lang', 'supported_lang')))
            supported_llm_models.set(config.get('SupporetedModels', 'LangModels').split(','))
            supported_vision_models.set(config.get('SupporetedModels', 'VisionModels').split(','))
            
            tries.set(int(config.get('Tries', 'tries').strip()))
            sleep_time.set(int(config.get('Tries', 'sleeptime').strip()))

            document_context_size.set(int(config.get('Constant', 'document_context_size').strip()))
            ko_similarity_overlap.set(float(config.get('Constant', 'ko_similarity_overlap').strip()))
            n_parallel_process.set(int(config.get('Constant', 'n_parallel_process').strip()))
            

            return await call_next(request)

        except Exception as e:
            return JSONResponse(status_code=500, content={"message": f"Error loading config: {str(e)}"})
        
app = FastAPI()
app.add_middleware(ExtendedConfigLoaderMiddleware)


def _custom_openapi():
    if app.openapi_schema:
        return app.openapi_schema
    schema = get_openapi(
        title="DOC2KO API",
        version="1.0.0",
        description="Knowledge Article generation API. Use the **Authorize** button to set your `X-Account-ID` header.",
        routes=app.routes,
    )
    schema.setdefault("components", {})
    schema["components"]["securitySchemes"] = {
        "AccountID": {
            "type": "apiKey",
            "in": "header",
            "name": "X-Account-ID",
        }
    }
    schema["security"] = [{"AccountID": []}]
    app.openapi_schema = schema
    return schema


app.openapi = _custom_openapi


# Directory to store uploaded files
uploads = "uploads"
os.makedirs(uploads, exist_ok=True)


encoding = tiktoken.get_encoding("o200k_base")

def tiktoken_len(text: str) -> int:
    return len(encoding.encode(text))

text_splitter = RecursiveCharacterTextSplitter(
    chunk_size=80000,
    chunk_overlap=300,
    length_function=tiktoken_len,
    is_separator_regex=False,
)



class KO(BaseModel):
    short_description: str = Field(
        ..., description="A brief and short description of document, and it should not contain any special character"
    )
    long_description: str = Field(
        ...,
        description="A detailed and good enhanced \
        description of document of 50-60 words",
    )
    symptoms: str = Field(
        ...,
        description="Symptoms refer to the observable signs, \
        behaviors, or effects that indicate the presence of a problem/issue",
    )
    causes: str = Field(
        ...,
        description="Causes refer to the underlying reasons or \
        factors that lead to the occurrence of a problem or issue",
    )
    resolution_note: str = Field(
        ...,
        description="step by step 250-500 word detailed \
        Enhanced knowledge article which covers all the scenarios",
    )
    AET: int = Field(
        ...,
        description = "How Much time (in minutes) the implementation of Resolution_note will take"
    )
    resolution_summary: str = Field(
        ...,
        description= "success message for this perticular resolution which support engineer can use"
    )
    
    Relevancy: int = Field(
        ...,
        description="Relevancy score of the knowledge article, \
        representing how closely it matches user needs, ranging from 0(least relevant) to 95 (most relevant).",
    )
    Clarity: int = Field(
        ...,
        description="Clarity score of the answer, indicating \
        how easily understandable and well-structured it is, from 0 (confusing) to 100 (very clear).",
    )
    Completeness: int = Field(
        ...,
        description="Completeness score of the answer, \
        measuring whether it covers all necessary points of the question, from 0 (very incomplete) to 100 (fully complete).",
    )
    Conciseness: int = Field(
        ...,
        description="Conciseness score of the answer,\
        assessing how effectively it conveys information without unnecessary length, from 0 (too verbose) to 100 (concise and to the point).",
    )
    mermaidDiagram: str = Field(
        ...,
        description="mermaid Diagram code from \
        the the resolution note",
    )
    list_of_referenced_images: List[str] = Field(
        default=[],
        description="List \
        of referenced image id associated with the refrenced images",
    )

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
            "Relevancy": (
                self.Relevancy + self.Clarity + self.Completeness + self.Conciseness
            )
            / 4,
            "mermaidDiagram": self.mermaidDiagram,
            "list_of_referenced_images": self.list_of_referenced_images,
        }

class ListKo(BaseModel):
    list_ko : list[KO] = Field(..., description = "List of KO")


@app.post("/delete-records")
def delete(session_id: str = Form(None)):
    logger = get_request_logger()
    if not session_id:
        logger.warning("Delete request received without session_id.")
        return JSONResponse(status_code=400, content={"message": "please provide the session_id"})

    logger.info("Delete request received for session_id: %s", session_id)

    try:
        context_file = os.path.join("context", f"{session_id}.json")
        if os.path.exists(context_file):
            os.remove(context_file)
            logger.info("Deleted context file: %s", context_file)
        else:
            logger.warning("Context file not found for session_id: %s", session_id)

        uploads_folder = os.path.join("uploads", session_id)
        if os.path.exists(uploads_folder):
            _force_rmtree(uploads_folder)
            logger.info("Deleted uploads folder: %s", uploads_folder)
        else:
            logger.warning("Uploads folder not found for session_id: %s", session_id)

        return JSONResponse(status_code=200, content={"message": f"Deleted successfully `{session_id}`"})

    except Exception as e:
        logger.error("Error while deleting records for session_id %s: %s", session_id, str(e), exc_info=True)
        return JSONResponse(status_code=500, content={"message": "Error during deletion process."})
    
class Topic(BaseModel):
    topic: str = Field(
        ..., description = "unique topic from document."
    )
    relevant_context:List[str] = Field(
        ..., description = "List context_chunk_id's for topic from document which is relevant for the topic"
    )                                            
class TopicList(BaseModel):
    Topics: List[Topic] = Field(..., validation_alias='topics')
    
    model_config = {'populate_by_name': True}
    
# fetching the relevent screen-shot from
class MajorVideoScreenShot(BaseModel):
    major_timestamp: str = Field(
        ...,
        description=(
            "The exact timestamp IN SECONDS (integer or decimal) at which the screenshot should be captured. "
            "Choose the timestamp that is AT or JUST AFTER the spoken cue — e.g. if the speaker says "
            "'let me show you this screen' at second 142, use 143 or 144, NOT the second before. "
            "Never use 0. Extract from the transcript format: 'start second: X'."
        )
    )
    description: str = Field(
        ...,
        description=(
            "A precise description of what is happening on screen at this moment — e.g. "
            "'Presenter navigates to the Incident form and fills in the Category field', "
            "'Error message displayed after clicking Submit button', "
            "'Configuration settings panel showing connection string values'. "
            "Must be specific enough to stand alone as a caption in a knowledge article."
        )
    )


class ListScreenShot(BaseModel):
    allscreensshot: List[MajorVideoScreenShot] = Field(..., description="List of KO")





def split_context(content, session_id, config, logger):
    try:
        logger.info("Splitting context for session_id: %s", session_id)


        chunks = CharacterTextSplitter(
                chunk_size=int(config.get('Constant', 'document_context_size').strip()),
                chunk_overlap=50
            ).create_documents([content])
        logger.debug("Number of chunks created: %d", len(chunks))

        combined_chunks = ''
        total_context = {}

        for chunk in chunks:
            chunk_id = f"##{uuid.uuid4().hex[:7]}"
            combined_chunks += f"""Context_Chunk_id :: `{chunk_id}`\nContext :: {chunk.page_content} \n"""
            total_context[chunk_id] = chunk.page_content
        
        os.makedirs("./lookup/", exist_ok=True)
        lookup_file = f"./lookup/{session_id}.json"

        if os.path.exists(lookup_file):
            with open(lookup_file, "r", encoding="utf-8") as f:
                history_chunks = json.load(f)
                logger.info("Existing lookup file found. Loaded %d previous chunks.", len(history_chunks))

            total_context.update(history_chunks)
            logger.info("Total context updated to %d chunks after merging history.", len(total_context))

        with open(lookup_file, "w", encoding="utf-8") as f:
            json.dump(total_context, f, indent=4, ensure_ascii=False)
        
        logger.info("Lookup file created/updated successfully at: %s", lookup_file)
        return combined_chunks

    except Exception as e:
        logger.error("Error occurred during context splitting for session_id %s: %s", session_id, str(e), exc_info=True)
        return str(e)      
        
        
def convert_doc_to_docx(file_path, logger):
    """
    Converts a .doc file to .docx using LibreOffice's command-line interface.
    """
    try:
        logger.info("Starting conversion for file: %s", file_path)

        if not os.path.exists(file_path):
            logger.error("File not found: %s", file_path)
            raise FileNotFoundError(f"File not found: {file_path}")
        
        # soffice_path = r"C:\Program Files\LibreOffice\program\soffice.exe"  
        soffice_path = soffice_paths.get()
        logger.debug("Using LibreOffice at path: %s", soffice_path)

        run_hidden([
            soffice_path,
            "--headless",
            "--convert-to", "docx",
            file_path,
            "--outdir", os.path.dirname(file_path)
        ], check=True)

        converted_file = os.path.splitext(file_path)[0] + ".docx"

        if os.path.exists(converted_file):
            logger.info("Conversion successful: %s", converted_file)
            return converted_file
        else:
            logger.error("Conversion failed: Output file not found for %s", file_path)
            return None

    except subprocess.CalledProcessError as cpe:
        logger.error("Subprocess failed during conversion for file %s: %s", file_path, str(cpe), exc_info=True)
    except Exception as e:
        logger.error("Unexpected error during conversion for file %s: %s", file_path, str(e), exc_info=True)
        
@app.post("/get-topics")
async def get_topic(
        files: list[UploadFile] = File(...),  
        model_name: str = Form("azureai"),
        ocr_method: str = Form("azureai"),
        count: int = Form(15),
        lang : str = Form("en"),
        prompt: str | None = Form(None),
        queries: str = Form(None)
    ):
    try:
        logger = get_request_logger()
        session_id = uuid.uuid4().hex  
        session_id_global.set(str(session_id)[:10])
        
        uploads_folder = os.path.join(os.path.abspath("uploads"), session_id)
        result_path = os.path.join("output_folder", session_id)
        logger.info("Session created for new request")
        
        os.makedirs(uploads_folder, exist_ok=True)
        os.makedirs(result_path, exist_ok=True)

        if lang not in supported_lang.get().keys():
            logger.warning("Unsupported language: %s", lang)
            return JSONResponse(status_code=400, content={"message": "Language not supported"})
        
        if prompt is None:
            logger.warning("Prompt value not provided for session: %s", session_id)
            return JSONResponse(
                status_code=400, content={"message": "Please Provide prompt Value"}
            )
        
        lang = supported_lang.get().get(lang)

        if model_name not in supported_llm_models.get():
            logger.warning("Unsupported LLM model: %s", model_name)
            return JSONResponse(status_code=400, content={"message": f"No LLM Model with name '{model_name}' supported"})
        
        if ocr_method not in supported_vision_models.get():
            logger.warning("Unsupported OCR method: %s", ocr_method)
            return JSONResponse(status_code=400, content={"message": f"No Method type with name '{ocr_method}' supported for ocr"})
        
        logger.info("Proceeding with topic generation for session")
        
        if queries and queries.strip():
            logger.info("Additional Queries Recieved For Topics  :: %s ", queries)
            prompt += "\n\n" + _QUERY_GUIDANCE_PROMPT.format(queries=queries)
        
        try:
            llm = get_llm_provider(model_name, config = current_config.get(), tenant_name = account.get())
        except ModelNotFoundException as e:
            logger.error(f"Unsupported Model {str(e)}")
            raise HTTPException(status_code=400, detail=str(e))
        
        logger.info("LLM model initialized: %s", model_name)

        _image_analysis_semaphore = asyncio.Semaphore(current_config.get().getint('Constant','imageprocessingcount', fallback=10))
        
        all_ko_objects = await asyncio.gather(
            *[async_from_generate_topics(file, llm, ocr_method, lang, _image_analysis_semaphore, uploads_folder, prompt, result_path, session_id, logger) for file in files]
        )
        
        logger.info("Completed topic generation for session")

        _JSON_OBJECT = {}
        _ALL_TOPICS = []
        
        for file_name, _list_topics_with_context, _Topics in all_ko_objects:
            logger.debug("Processing topics for file: %s", file_name)
            logger.debug("Generated topics: %s", _Topics)

            if isinstance(_Topics[0], dict):
                logger.error("Error in topic generation for file %s: %s", file_name, _Topics)
                return JSONResponse(status_code=400, content={"Error": _Topics[0]['message']})
            else:
                _ALL_TOPICS.extend(_Topics)
                _JSON_OBJECT |= _list_topics_with_context
        
        os.makedirs("context", exist_ok=True)
        context_path = f"context/{session_id}.json"
        with open(context_path, "w") as f:
            json.dump(_JSON_OBJECT, f, indent=4)
        
        logger.info("Context JSON saved")
        logger.debug("All topics before sorting: %s", _ALL_TOPICS)

        _ALL_TOPICS = [topic for topic, _ in sorted(_ALL_TOPICS, key=lambda x: x[0][1], reverse=True)]
        logger.debug("All topics after sorting: %s", _ALL_TOPICS)

        _force_rmtree(uploads_folder)
        logger.info("Uploads folder cleaned up: %s", uploads_folder)

        _JSON_OBJECT
        return {"Topics": _ALL_TOPICS, "session_id": session_id}
            
    except Exception as e:
        logger.error("Unexpected error during Topics creation", str(e), exc_info=True)
        return JSONResponse(status_code=429, content={"message":str(e)})

    

async def async_from_generate_topics(file, llm, ocr_method, lang, _image_analysis_semaphore, uploads_folder, template1, result_path, session_id, logger):
    try:
        return await extract_generate_topics(file, llm, ocr_method, lang, _image_analysis_semaphore, uploads_folder, template1, result_path, session_id, current_config.get(), logger)
    except Exception as e:
        return e


def get_images_stamps_from_video(all_text_with_time_stamp, llm, logger):
    Prompt = _VIDEO_SCREENSHOT_PROMPT
    
    logger.info("Starting extraction of image timestamps from video transcript.")
    texts_list = text_splitter.create_documents([all_text_with_time_stamp])
    logger.debug("Transcript split into %d text chunks.", len(texts_list))

    all_list_time_stamp = []

    for index, text_page in enumerate(texts_list):
        logger.debug("Processing text chunk %d.", index + 1)
        ssllm = llm.with_structured_output(ListScreenShot)
        tries = 3
        while tries > 0:
            try:
                KeyPoints = ssllm.invoke(
                    [
                        SystemMessage(content=Prompt),
                        HumanMessage(content=text_page.page_content),
                    ]
                )
                all_list_time_stamp.extend(KeyPoints.allscreensshot)
                logger.info("Successfully extracted key points for chunk %d.", index + 1)
                break
            except Exception as e:
                tries -= 1
                logger.warning("Failed to extract key points for chunk %d, retries left: %d, error: %s", index + 1, tries, str(e))
                if tries == 0:
                    logger.error("Exhausted retries for chunk %d due to error: %s", index + 1, str(e), exc_info=True)

    list_time_stamp = [
        (i.major_timestamp, i.description) for i in all_list_time_stamp
    ]

    logger.info("Total timestamps extracted: %d", len(list_time_stamp))
    return list_time_stamp



def filter_unique_file_pairs(file_groups, logger = None, similarity_threshold = None):
    similarity_threshold = similarity_threshold or ko_similarity_overlap.get()
    logger.info("Starting unique file pairs filtering with similarity threshold: %f", similarity_threshold)
    
    base_to_paths = defaultdict(dict)
    for group in file_groups:
        for file_path in group:
            base, ext = os.path.splitext(file_path)
            base_name = os.path.basename(base)
            base_to_paths[base_name][ext] = file_path

    base_names = list(base_to_paths.keys())
    vectorizer = TfidfVectorizer().fit_transform(base_names)
    similarity_matrix = cosine_similarity(vectorizer)

    filtered_file_count = 0
    selected_indices = []
    for idx, row in enumerate(similarity_matrix):
        if all(similarity_matrix[idx][j] < similarity_threshold for j in selected_indices):
            filtered_file_count += 1
            selected_indices.append(idx)

    unique_pairs = []
    for idx in selected_indices:
        base_name = base_names[idx]
        paths = base_to_paths[base_name]
        if '.docx' in paths and '.json' in paths:
            unique_pairs.append([paths['.docx'], paths['.json']])
        elif ".txt" in paths:
            unique_pairs.append([paths['.txt']])
            
    logger.info("Total unique file pairs identified: %d", len(unique_pairs))
    logger.info("Number of similar KOs filtered out: %d", len(base_to_paths) - filtered_file_count)
    
    return unique_pairs


def get_from_look_up(session_id, context_ids, topic, logger):
    
    lookup_path = f"./lookup/{session_id}.json"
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
        logger.info("No matching context chunks found for session_id: %s", session_id)
        return None

    logger.info("Retrieved %d context chunks with chunk id %s for Topic: %s", len(all_text),",".join(context_ids), topic)
    return result

async def extract_generate_topics(
    file: UploadFile,
    llm,
    ocr_method: str,
    lang: str,
    _image_analysis_semaphore,
    uploads_folder,
    template1,
    result_path,
    session_id,
    config,
    logger
):
    try:
        
        os.makedirs(uploads_folder, exist_ok=True)
        file_path = os.path.join(uploads_folder, file.filename)

        with open(file_path, "wb") as f:
            f.write(file.file.read())

        logger.info("Processing file: %s", file.filename)
        if file.filename.endswith((".png", ".jpeg", ".jpg", ".wmf")):
            all_text = await asyncio.to_thread(
                get_text_from_image, file_path, ocr_method, uploads_folder, llm, result_path
            )

        elif file.filename.endswith((".wav", ".mp3")):
            logger.info("Processing audio file: %s", file.filename)
            all_text, _ = await asyncio.to_thread(
                get_text_from_audio, file_path, n_parallel_process=n_parallel_process.get()
            )

        elif file.filename.endswith((".mp4", ".mkv", ".wmv")):
            if file.filename.endswith((".mkv", ".wmv")):
                status_flag, status, result = await asyncio.to_thread(convert_to_mp4, file_path)
                logger.info("%s converted to mp4: %s", file.filename, status_flag)
                if not status_flag:
                    logger.error("FFmpeg conversion error: %s", result.stderr.decode())
                    raise ValueError(f"not able to convert to .mp4: {file.filename} || FFmpeg error: {result.stderr.decode()}")

            audio_path = await asyncio.to_thread(
                get_audio_from_video,
                uploads_folder,
                os.path.join(uploads_folder, Path(file_path).stem + ".mp4"),
                llm,
            )
            all_text, all_text_with_time_stamp = await asyncio.to_thread(
                get_text_from_audio, audio_path, n_parallel_process=n_parallel_process.get()
            )
            if all_text_with_time_stamp is None:
                raise Exception("Memory issue while transcribing - likely server ran out of RAM.")

            list_time_stamp = await asyncio.to_thread(
                get_images_stamps_from_video, all_text_with_time_stamp, llm, logger
            )
            if ocr_method == "azureai":
                image_id_with_text = await asyncio.to_thread(
                    create_screenshot, file_path, list_time_stamp, result_path, ocr_method, llm
                )
            else:
                image_id_with_text = await asyncio.to_thread(
                    create_screenshot, file_path, list_time_stamp, result_path, ocr_method
                )
            all_text += "Here are the images_id's with image analysis and its content : " + ", ".join(image_id_with_text)

        else:
            if ocr_method == "tesseract":
                if file.filename.endswith(".pdf"):
                    content = await process_pdf(file_path, image_upload_path=result_path)
                    all_text = "".join(convert_to_markdown(item) for item in content)
                elif file.filename.endswith((".doc", ".docx")):
                    if file.filename.endswith(".docx"):
                        logger.info("Reading docx via tesseract: %s", file.filename)
                        content = await read_docx(file_path, image_upload_path=result_path)
                    else:
                        await asyncio.to_thread(convert_doc_to_docx, file_path, logger)
                        new_filename = os.path.splitext(file.filename)[0] + ".docx"
                        temp_docx_path = os.path.join(uploads_folder, new_filename)
                        try:
                            content = await read_docx(temp_docx_path, image_upload_path=result_path)
                        finally:
                            pass
                    all_text = "".join(convert_to_markdown(item) for item in content)
                elif file.filename.endswith(".pptx"):
                    all_text = await asyncio.to_thread(extract_text_from_pptx, file_path)
                else:
                    return {"error": f"Unsupported file format: {file.filename}"}

                logger.info("Extracted text from document with tesseract")

            elif ocr_method == "azureai":
                if file.filename.endswith(".pdf"):
                    content = await process_pdf(file_path, process_with_llm=llm, _image_analysis_semaphore = _image_analysis_semaphore ,image_upload_path=result_path)
                    all_text = "".join(convert_to_markdown(item) for item in content)
                elif file.filename.endswith(".pptx"):
                    all_text = await asyncio.to_thread(extract_text_from_pptx, file_path)
                elif file.filename.endswith((".doc", ".docx")):
                    if file.filename.endswith(".docx"):
                        logger.info("Reading docx via azureai: %s", file.filename)
                        content = await read_docx(file_path, process_with_llm=llm, _image_analysis_semaphore = _image_analysis_semaphore, image_upload_path=result_path)
                    else:
                        await asyncio.to_thread(convert_doc_to_docx, file_path, logger)
                        new_filename = os.path.splitext(file.filename)[0] + ".docx"
                        temp_docx_path = os.path.join(uploads_folder, new_filename)
                        try:
                            content = await read_docx(temp_docx_path, process_with_llm=llm, _image_analysis_semaphore = _image_analysis_semaphore, image_upload_path=result_path)
                        finally:
                            if os.path.exists(temp_docx_path):
                                os.remove(temp_docx_path)
                    all_text = "".join(convert_to_markdown(item) for item in content)
                logger.info("Extracted text from document with azureai")

            elif ocr_method == "google":
                pass
                # all_text = process_file_with_google_vision(file_path, uploads_folder, verbose=True)

            elif ocr_method == "claude":
                pass
                # all_text = process_file_with_claude(file_path, uploads_folder, verbose=True)
                # all_text = all_text[0].get("text")

        with open(os.path.join(result_path, f"{file.filename.split('.')[0]}.md"), "w", encoding="utf-8") as f:
            f.write(all_text)

        texts_list = text_splitter.create_documents([all_text])

        def process_text(filename, text, logger):
            tokenlength = tiktoken_len(text.page_content)
            if tokenlength > 80000:
                print("Token length exceeded 80000, sleeping for 50 seconds")
                logger.warning("Token length for a chunk exceeded 80000 tokens: %d. Sleeping for 50 seconds to mitigate potential rate limits or memory issues.", tokenlength)
                time.sleep(50)
            logger.info("Processing document chunk of token length: %d", tokenlength)
            text = split_context(text.page_content, session_id, config, logger)
            return generate_topics(filename, text, llm, lang, template1, session_id, config, logger)

        def _run_topic_chunks():
            _t, _l = [], {}
            with ThreadPoolExecutor() as executor:
                futures = [executor.submit(contextvars.copy_context().run, process_text, file.filename, text, logger) for text in texts_list]
                for future in as_completed(futures):
                    _topic, _list_object = future.result()
                    _t.extend(_topic)
                    _l |= _list_object
            return _t, _l

        _Topics, _list_topics_obj = await asyncio.to_thread(_run_topic_chunks)

        
        logger.info("Topic generation complete for file: %s", file.filename)
        return file.filename, _list_topics_obj, _Topics

        
    except Exception as e:
        logger.error("Error processing file %s: %s", file.filename, str(e), exc_info=True)
       
        return file.filename, "", [{"status_code":400, "message": str(e)}]


    
def generate_topics(filename, text, llm, lang, template1, session_id, config, logger):
    try:
        template1 += """,Your responses must follow this exact structure given below:"""\
                    """class Topic(BaseModel):  
                        topic: str  
                        relevant_context: List of relevant context_chunk_id's for topic
                        
                    class TopicList(BaseModel):  
                        Topics: List[Topic] """\
                    """Only unique Topics must be Provided and ALL relevant context_chunk_id must be added for a topic to make relevant_context as rich as possible."""
        
        template2 = f"""\nDocument information: {text}\n\n Strictly follow the specified format,."""
        template = [SystemMessage(content=str(template1))] + [HumanMessage(str(template2) + f"\n\nProvide the response **strictly in {lang}** and ensure each field is filled, Response:")]
        topicllm = llm.with_structured_output(TopicList) 
        
        tries = int(config.get('Tries', 'tries').strip())
        sleep_time = int(config.get('Tries', 'sleeptime').strip())
        _tries = tries
        while _tries > 0:
            try:
                logger.info("Invoking LLM for topic generation, attempt %d", tries - _tries + 1)
                result = topicllm.invoke(template)
                
                # Handle both dict and object responses
                if isinstance(result, dict):
                    # Try both uppercase (Azure/Google) and lowercase (AWS) field names
                    _list_of_topics = result.get('Topics', result.get('topics', []))
                else:
                    _list_of_topics = result.Topics
                                      
                _list_topics_with_content = {}
                _Topics = []
                for topic_obj in _list_of_topics:
                    # context = get_from_look_up(session_id, topic_obj.relevant_context, topic_obj.topic.strip() )
                    # xored = bytes([b ^ 117 for b in context.encode("utf-8")])
                    # b64 = base64.urlsafe_b64encode(xored).decode()
                    # _list_topics_with_content[topic_obj.topic.strip()] = b64[::-1]
                    _list_topics_with_content[topic_obj.topic.strip()] = {"filename": filename, "context": topic_obj.relevant_context}
                    _Topics.append((topic_obj.topic.strip(), 90))

                logger.info("Generated %d topics", len(_Topics))
                return _Topics, _list_topics_with_content

            except Exception as e:
                _tries -= 1
                error_message = str(e)
                logger.warning("Error generating topics: %s | Tries left: %d", error_message, _tries)

                if "content_filter" in error_message or "ResponsibleAIPolicyViolation" in error_message:
                    message = e.__dict__.get("body", {}).get("message", "An unexpected error occurred.")
                    logger.error("Content policy violation: %s", message)
                    raise Exception(message)

                time.sleep(sleep_time)

    except Exception as e:
        logger.error("Failed to generate topics: %s", str(e), exc_info=True)
        return [{"status_code":400, "message": str(e)}], ""

    finally:
        try:
            del template, text
        except Exception:
            pass


def create_prompt(System_prompt, user_input):
    if not user_input: return System_prompt
    System_prompt += f"\nThe user is specifically interested in, user_input: `{user_input}`. If this input is found in the context, generate output accordingly. If not, ignore the user input and strictly base the output only on the given context."
    return System_prompt


# ========================= /regen-topics =========================

class RegenTopicsRequest(BaseModel):
    session_id: str
    model_name: str = "azureai"
    ocr_method: str = "azureai"
    lang: str = "en"
    prompt: str
    queries: Optional[str] = None


@app.post("/regen-topics")
async def regen_topics(request: RegenTopicsRequest):
    logger = get_request_logger()
    try:
        session_id = request.session_id
        session_id_global.set(str(session_id)[:10])
        model_name = request.model_name
        lang = request.lang
        prompt = request.prompt
        queries = request.queries

        result_path = os.path.join("output_folder", session_id)
        if not os.path.exists(result_path):
            logger.warning("No output folder found for session_id")
            return JSONResponse(status_code=400, content={"message": f"No session found for session_id: {session_id}"})

        md_files = glob(os.path.join(result_path, "*.md"))
        if not md_files:
            logger.warning("No .md files found for session_id")
            return JSONResponse(status_code=400, content={"message": f"No processed documents found for session_id: {session_id}"})

        # Delete Ko_documents folder so KO generation starts clean
        ko_docs_folder = os.path.join(result_path, "Ko_documents")
        if os.path.exists(ko_docs_folder):
            _force_rmtree(ko_docs_folder)
            logger.info("Deleted Ko_documents folder for session_id")

        # Clear existing lookup and context files so topics are fully regenerated
        lookup_file = f"./lookup/{session_id}.json"
        context_file = f"./context/{session_id}.json"
        for stale_file in (lookup_file, context_file):
            if os.path.exists(stale_file):
                os.remove(stale_file)
                logger.info("Removed stale file: %s", stale_file)

        if lang not in supported_lang.get().keys():
            logger.warning("Unsupported language: %s", lang)
            return JSONResponse(status_code=400, content={"message": "Language not supported"})

        if not prompt:
            return JSONResponse(status_code=400, content={"message": "Please Provide prompt Value"})

        lang = supported_lang.get().get(lang)

        if model_name not in supported_llm_models.get():
            logger.warning("Unsupported LLM model: %s", model_name)
            return JSONResponse(status_code=400, content={"message": f"No LLM Model with name '{model_name}' supported"})

        if queries and queries.strip():
            logger.info("Additional Queries Received For Regen Topics :: %s", queries)
            prompt += "\n\n" + _QUERY_GUIDANCE_PROMPT.format(queries=queries)

        try:
            llm = get_llm_provider(model_name, config=current_config.get(), tenant_name=account.get())
        except ModelNotFoundException as e:
            logger.error("Unsupported Model %s", str(e))
            raise HTTPException(status_code=400, detail=str(e))

        logger.info("LLM model initialized for regen-topics: %s", model_name)
        config = current_config.get()

        _JSON_OBJECT = {}
        _ALL_TOPICS = []

        def process_md_file(md_file_path: str):
            filename = os.path.basename(md_file_path)
            logger.info("Processing .md file for regen: %s", filename)

            with open(md_file_path, "r", encoding="utf-8") as f:
                all_text = f.read()

            texts_list = text_splitter.create_documents([all_text])
            _Topics_local: list = []
            _list_topics_obj_local: dict = {}

            def process_text_chunk(fname, text, log):
                tokenlength = tiktoken_len(text.page_content)
                if tokenlength > 80000:
                    log.warning("Token length exceeded 80000 tokens: %d. Sleeping for 50 seconds.", tokenlength)
                    time.sleep(50)
                log.info("Processing document chunk of token length: %d", tokenlength)
                text_split = split_context(text.page_content, session_id, config, log)
                return generate_topics(fname, text_split, llm, lang, prompt, session_id, config, log)

            with ThreadPoolExecutor() as executor:
                futures = [
                    executor.submit(contextvars.copy_context().run, process_text_chunk, filename, text, logger)
                    for text in texts_list
                ]
                for future in as_completed(futures):
                    _topic, _list_object = future.result()
                    _Topics_local.extend(_topic)
                    _list_topics_obj_local |= _list_object

            logger.info("Topic generation complete for .md file: %s", filename)
            return filename, _list_topics_obj_local, _Topics_local

        all_results = await asyncio.gather(
            *[asyncio.to_thread(contextvars.copy_context().run, process_md_file, md_file) for md_file in md_files]
        )

        for file_name, _list_topics_with_context, _Topics in all_results:
            logger.debug("Aggregating results for file: %s", file_name)
            if _Topics and isinstance(_Topics[0], dict):
                logger.error("Error in topic generation for file %s: %s", file_name, _Topics)
                return JSONResponse(status_code=400, content={"Error": _Topics[0]['message']})
            _ALL_TOPICS.extend(_Topics)
            _JSON_OBJECT |= _list_topics_with_context

        os.makedirs("context", exist_ok=True)
        with open(f"context/{session_id}.json", "w", encoding="utf-8") as f:
            json.dump(_JSON_OBJECT, f, indent=4)
        logger.info("Context JSON overwritten for regen session: %s", session_id)

        _ALL_TOPICS = [topic for topic, _ in sorted(_ALL_TOPICS, key=lambda x: x[0][1], reverse=True)]

        logger.info("regen-topics completed for session_id: %s, total topics: %d", session_id, len(_ALL_TOPICS))
        return {"Topics": _ALL_TOPICS, "session_id": session_id}

    except Exception as e:
        logger.error("Unexpected error during regen-topics: %s", str(e), exc_info=True)
        return JSONResponse(status_code=500, content={"message": str(e)})


# ========================= /extract-ko models =========================

class Topic(BaseModel):
    file_name: str
    topics_object: dict

class ExtractRequest(BaseModel):
    session_id: Optional[str] = None
    topics: List[str]
    model_name: str = "azureai"
    ocr_method: str = "azureai"
    count: int = 1
    lang: str = "en"
    prompt: Optional[str] = None



def decode_value(encoded: str) -> str:
    unshuffled = encoded[::-1]
    xored = base64.urlsafe_b64decode(unshuffled)
    original = bytes([b ^ 117 for b in xored]).decode("utf-8")
    return original


@app.post("/extract-ko")
async def extract_ko(request: ExtractRequest):
    try:
        session_id = request.session_id
        session_id_global.set(str(session_id)[:10])
        logger = get_request_logger()
        
        topics = request.topics
        model_name = request.model_name
        ocr_method = request.ocr_method
        count = request.count
        lang  = request.lang
        prompt = request.prompt
        
        
        logger.info("Request received for session_id")

        if prompt is None:
            logger.warning("Prompt value is missing in the request")
            return JSONResponse(status_code=400, content={"message": "Please Provide Appropriate The Prompt Value."})

        if lang not in supported_lang.get():
            logger.warning("Unsupported language: %s", lang)
            return JSONResponse(status_code=400, content={"message": "Language not supported"})

        lang = supported_lang.get()[lang]

        context_path = f"context/{session_id}.json"
        if not session_id or not os.path.exists(context_path):
            logger.warning("No data found for session_id: %s", session_id)
            return JSONResponse(status_code=400, content={"message": f"No data found for session id {session_id}"})

        if not topics:
            logger.warning("No topics provided")
            return JSONResponse(status_code=400, content={"message": "Please specify the topics"})

        if model_name not in supported_llm_models.get():
            logger.warning("Unsupported model_name: %s", model_name)
            return JSONResponse(status_code=400, content={"message": f"No LLM Model with name '{model_name}' supported"})

        try:
            llm = get_llm_provider(model_name, config = current_config.get(), tenant_name = account.get())
        except ModelNotFoundException as e:
            logger.error(f"Unsupported Model {str(e)}")
            raise HTTPException(status_code=400, detail=str(e))

        if ocr_method not in supported_vision_models.get():
            logger.warning("Unsupported OCR method: %s", ocr_method)
            return JSONResponse(status_code=400, content={"message": f"No Method type with name '{ocr_method}' supported for ocr"})

        result_path = os.path.join("output_folder", session_id)

        uploads_json_path = os.path.join("context", f"{session_id}.json")
        with open(uploads_json_path, "r", encoding="utf-8") as f:
            uploads_json = json.load(f)
            
        # logger.info("Initiating KO Generation for topics: %s", topics.keys())
        # decode_value(context)
    
        # allfilepath = await asyncio.gather(
        #     *[async_from_generate_ko(topic.strip(), context_ids, topics_per_doc.file_name, llm, ocr_method, lang, count, uploads_json, prompt, result_path, session_id, logger) 
        #       for topics_per_doc in topics for topic, context_ids in topics_per_doc.topics_object.items()]
        # )
        
        allfilepath = await asyncio.gather(
            *[async_from_generate_ko(topic.strip(), llm, ocr_method, lang, count, uploads_json, prompt, result_path, session_id, logger) 
              for topic in topics]
        )

        logger.info("KO Generation completed, filtering unique file pairs")
        allfilepath = filter_unique_file_pairs(allfilepath, logger = logger)

        zip_buffer = io.BytesIO()
        combined_json_data = []

        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zip_file:
            for folderpath in allfilepath:
                for file_path in folderpath:
                    if os.path.exists(file_path):
                        ext = os.path.splitext(file_path)[1].lower()
                        if ext == ".json":
                            try:
                                with open(file_path, "r", encoding="utf-8") as f:
                                    data = json.load(f)
                                    combined_json_data.append(data)
                            except json.JSONDecodeError:
                                logger.warning("Failed to decode JSON in %s", file_path)
                        else:
                            zip_file.write(file_path, os.path.basename(file_path))

            # Include mermaid .mmd files from all Ko_documents/mermaid folders
            processed_result_paths = {os.path.join("output_folder", session_id)}
            for result_folder in processed_result_paths:
                mermaid_folder = os.path.join(result_folder, "Ko_documents", "mermaid")
                if os.path.isdir(mermaid_folder):
                    for mmd_file in Path(mermaid_folder).glob("*.mmd"):
                        zip_file.write(str(mmd_file), f"mermaid/{mmd_file.name}")

            if combined_json_data:
                combined_json_str = json.dumps(combined_json_data, indent=2)
                zip_file.writestr("combined.json", combined_json_str)

        zip_buffer.seek(0)
        logger.info("ZIP archive created successfully for session_id: %s", session_id)
        
        # clean_up(session_id)
        
        return StreamingResponse(
            zip_buffer,
            media_type="application/zip",
            headers={"Content-Disposition": "attachment; filename=documents.zip"},
        )

    except Exception as e:
        logger.error("Internal Server Error during KO extraction: %s", str(e), exc_info=True)
        return JSONResponse(status_code=500, content={"message": "Internal Server Error", "details": str(e)})

def clean_up(session_id):
    context_path = f"./context/{session_id}.json"
    lookup = f"./lookup/{session_id}.json"
    uploads = f"./uploads/{session_id}"
    if os.path.exists(context_path):
        os.remove(context_path)
    
    if os.path.exists(lookup):
        os.remove(lookup)
    
    if os.path.exists(uploads):
        _force_rmtree(uploads)
    
        
    


async def async_from_generate_ko(topic, llm, ocr_method, lang, count, uploads_json, template1, uploads_folder, session_id, logger):
    return await generate_ko(topic, llm, ocr_method, lang, count, uploads_json, template1, uploads_folder, session_id, current_config.get(), logger)

    
async def generate_ko(topic, llm, ocr_method, lang, count, uploads_json, template1, uploads_folder, session_id, config, logger):
    try:
        topic_details = uploads_json.get(topic, None)
        
        if not topic_details:
            logger.warning("Context not found for topic: %s", topic)
            return log_error_file(topic, uploads_folder, f"Please verify the topic name :: `{topic}`. No data found.", logger)
 
        context = get_from_look_up(session_id, topic_details["context"], topic, logger)
        file_name = topic_details.get("filename", None)

        logger.info("Processing topic: %s", topic)
        
        template2 = (
            "\nResolution_note_summary:success message for this perticular resolution which support engineer can use"
            f"\nFor Topic: ```{topic}```, Document information for context: ```{context}```"
            "\n\nStrictly follow the specified format."
            f"\n\nProvide the response **strictly in {lang}**. Provide unique KOs covering different scenarios "
            "with 500-800+ words resolution note. Provide list of relevant image IDs from context in "
            "`list_of_referenced_images` if applicable."
        )

        conversation = [
            SystemMessage(template1 + ", Must Provide list of relevant image IDs from context in `list_of_referenced_images` if applicable."),
            HumanMessage(template2)
        ]

        main_chain = llm.with_structured_output(ListKo)
        ko_object = None

        retries = int(config.get('Tries', 'tries').strip())
        sleep_time = int(config.get('Tries', 'sleeptime').strip())
        
        while retries > 0:
            try:
                result = await main_chain.ainvoke(conversation)
                ko_object = [ko.getko(topic) for ko in result.list_ko]
                ko_object = [{"filename": file_name, "KO_Article": ko_object}]
                logger.info("KO object generated for topic: %s", topic)
                break
            except Exception as e:
                retries -= 1
                logger.error("KO generation failed for topic: %s. Error: %s. Retries left: %d", topic, str(e), retries)
                if retries == 0:
                    return log_error_file(topic, uploads_folder, f"KO generation failed after retries. Error: {str(e)}", logger)
                await asyncio.sleep(sleep_time)

        if ko_object:
            # Get custom header image path from config
            header_image = config.get('GUI', 'header_image', fallback='').strip()
            file_paths = await asyncio.to_thread(
                create_individual_word_documents, {"KO_Articles": ko_object}, uploads_folder, header_image
            )
            return file_paths

        return log_error_file(topic, uploads_folder, "No data found for the specified topic.", logger)

    except Exception as e:
        logger.exception("Error while generating KO for topic: %s. Error: %s", topic, str(e))
        return log_error_file(topic, uploads_folder, f"Unexpected error: {str(e)}", logger)

def log_error_file(topic, uploads_folder, message, logger):
    error_dir = os.path.join(uploads_folder, "Ko_documents")
    os.makedirs(error_dir, exist_ok=True)
    error_file = os.path.join(error_dir, f"{topic}_error_log.txt")
    with open(error_file, "w", encoding="utf-8") as f:
        f.write(message)
    logger.error("Error logged for topic %s in: %s", topic, error_file)
    return [error_file]


