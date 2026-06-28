# DOC2KO API

Enterprise Knowledge Object (KO) generation API that converts IT support documentation and ticket data into structured DOCX Knowledge Articles using LLM-powered analysis.

## Overview

DOC2KO processes two types of input:

1. **Documents** (PDF, DOCX, PPTX, images, videos) → Topic-based KO articles
2. **Excel/CSV tickets** → Clustered or per-incident KO articles

The API is multi-tenant, asynchronous, and supports Azure AI, AWS Bedrock, Google Vertex AI, and OpenAI.

## Quick Start

### Prerequisites
- Python 3.9+
- Node.js 18+ (for Mermaid diagrams)
- LibreOffice (for .doc conversion)

### Installation
```bash
# Clone and install
git clone <repository-url>
cd doc2ko_api
pip install -r requirements.txt

# Install Mermaid CLI
npm install -g @mermaid-js/mermaid-cli

# Configure (see SETUP.md for details)
cp config/DEMO/config.properties config/<YOUR_ACCOUNT>/config.properties
# Edit config/<YOUR_ACCOUNT>/config.properties with your LLM credentials

# Start the service
python -m uvicorn src.api:app --host 0.0.0.0 --port 8000
# Service runs on http://localhost:8000
```

### First API Call

**Test with curl**:
```bash
curl -X POST http://localhost:8000/run \
  -H "X-Account-ID: <YOUR_ACCOUNT>" \
  -F "file=@tickets.xlsx" \
  -o output.zip
```

**Test with Postman**:
1. Create new request: `POST http://localhost:8000/run`
2. Add header: `X-Account-ID` = `<YOUR_ACCOUNT>`
3. Body → form-data → Add key `file` (type: File) → Select your Excel/PDF file
4. Click **Send**
5. Save response as `output.zip`

Visit http://localhost:8000/docs for interactive API documentation.

## Architecture

```
FastAPI Service (src/api/service.py)
│
├── Document Pipeline (src/api/doc_pipeline.py)
│   ├── Text extraction (PDF/DOCX/PPTX/images/videos)
│   ├── Topic discovery (LLM)
│   └── KO generation per topic
│
├── Ticket Pipeline (src/excel_csv_integration.py)
│   ├── Phase 1: Normalization (src/pipeline/)
│   ├── Phase 2: Clustering (LLM-based anchors)
│   └── Phase 3: Topic extraction → KO generation
│
└── Rendering (src/docx_renderer.py)
    ├── DOCX generation with structured sections
    └── Mermaid flowchart diagrams (optional)
```

## Core APIs

### `/run` - End-to-End Processing
Accepts files or JSON tickets, returns ZIP with DOCX/JSON/Mermaid artifacts.

**Headers**: `X-Account-ID: <tenant>`

**Form data**:
- `file` or `files`: Document(s) or Excel/CSV
- `mode`: `cluster_to_ko` (default) or `incident_to_ko`
- `model_name`, `lang`, `prompt` (optional)

**Response**: ZIP file

### `/parsing` - Phase 1 (Tickets Only)
Normalizes Excel/CSV → structured ticket JSON.

**Returns**: `normalized_tickets`, `clustering_input`, `column_mapping`, `stats`, `ko_evaluation`

### `/clustering` - Phase 2 (Tickets Only)
Clusters normalized tickets using LLM-powered anchor-based algorithm.

**Returns**: `anchors`, `assignments`, `unassigned`, `validation_report`

### `/ko_generation` - Phase 3 (Tickets Only)
Generates KO articles from clusters.

**Returns**: `ko_articles`, `file_paths`, `stats`

### `/health`
Health check endpoint.

## Configuration

### Tenant Config (`config/<ACCOUNT_ID>/config.properties`)
```ini
[Lang]
supported_lang={'en': 'English', 'es': 'Spanish'}

[SupporetedModels]
LangModels=azureai,openai,aws,google
VisionModels=azureai,tesseract

[AzureOpenAI]
api_key=<key>
endpoint=https://<resource>.openai.azure.com/
deployment_name=gpt-4o
api_version=2024-02-15-preview

[Tries]
tries=3
sleeptime=2

[Constant]
document_context_size=5000
ko_similarity_overlap=0.85
n_parallel_process=4

[ExcelCSV]
enabled=true
processing_mode=cluster_to_ko
threshold_mode=dynamic
```

### Common Config (`config/CommonConfig.properties`)
Tool paths (mmdc, LibreOffice, Tesseract, Whisper) - see SETUP.md for details.

## Ticket Pipeline Modes

### `cluster_to_ko` (Default)
1. Normalize tickets
2. LLM-based clustering into semantic anchors
3. Extract topics per cluster
4. Generate one KO per topic

**Best for**: Large volumes with recurring patterns

### `incident_to_ko`
1. Normalize tickets
2. Generate one KO per ticket (no clustering)

**Best for**: Small volumes or heterogeneous tickets

## Output Format

Each KO article (DOCX) contains:
- **Short/Long Description**: Problem summary
- **Symptoms**: Observable signs
- **Causes**: Root cause analysis
- **Resolution Note**: Step-by-step fix (400+ words)
- **AET**: Estimated resolution time
- **Mermaid Diagram**: Flowchart (optional)
- **Quality Scores**: Relevancy, Clarity, Completeness
- **Sources**: Contributing ticket IDs or documents

## Directory Structure

```
doc2ko_api/
├── src/
│   ├── api/                    # FastAPI service
│   │   ├── service.py          # Routes + lifespan
│   │   ├── doc_pipeline.py     # Document processing
│   │   ├── runner.py           # Phase orchestration
│   │   ├── deps.py             # Dependencies
│   │   └── schemas.py          # Pydantic models
│   ├── pipeline/               # Ticket processing
│   │   ├── _pipeline.py        # Phase 1: Normalization
│   │   ├── cluster_engine.py   # Phase 2: Clustering
│   │   └── reader.py, normalizer.py, ...
│   ├── llm/                    # LLM provider abstraction
│   ├── ingestion/              # OCR, video, search
│   ├── utils/                  # KO models, helpers
│   ├── cluster_ko_bridge.py    # Phase 3: Cluster→KO
│   ├── excel_csv_integration.py # Ticket pipeline router
│   ├── docx_renderer.py        # DOCX + Mermaid
│   └── render_mermaid_stdout.mjs # Node.js Mermaid wrapper
├── config/
│   ├── CommonConfig.properties
│   ├── prompts.yaml
│   └── <ACCOUNT_ID>/config.properties
├── prompts/                    # Legacy text prompts
├── tests/                      # Test scripts
├── .doc2ko_runs/              # Runtime outputs (ignored)
├── logs/                       # Per-tenant logs
├── requirements.txt
└── standalone_ko_generator.py  # Batch script

# External dependencies (bundled, parent directory):
../faster-whisper-base/         # Whisper model
../Tesseract-OCR/              # OCR engine
```

## Environment Variables

- `DOC2KO_ENABLE_MERMAID`: Set to `1` to enable Mermaid diagrams (default: off)
- `DOC2KO_MMDC_WORKERS`: Parallel Mermaid workers (default: 4)
- `DOC2KO_NODE_MODULES`: Custom Node modules path (optional)

## Deployment

### Docker
```dockerfile
FROM python:3.11-slim

RUN apt-get update && apt-get install -y \
    libreoffice tesseract-ocr ffmpeg nodejs npm && \
    npm install -g @mermaid-js/mermaid-cli && \
    apt-get clean

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

EXPOSE 8000
CMD ["uvicorn", "src.api.service:app", "--host", "0.0.0.0", "--port", "8000"]
```

### Production
```bash
python -m uvicorn src.api:app --host 0.0.0.0 --port 8000 --workers 4
```

## Troubleshooting

| Issue | Solution |
|---|---|
| LibreOffice conversion fails | Verify path in `CommonConfig.properties`, check file permissions |
| Mermaid not rendering | `npm install -g @mermaid-js/mermaid-cli`, ensure Node 18+ |
| Out of memory | Reduce semaphore limits in code, increase system RAM |
| LLM rate limits | Adjust `tries`/`sleeptime` in config, reduce concurrent workers |

## Performance Tuning

- **Mermaid workers**: `DOC2KO_MMDC_WORKERS=1` (serialize) or `8` (parallelize)
- **Concurrency**: Edit semaphore limits in `doc_pipeline.py`, `excel_csv_integration.py`, `cluster_ko_bridge.py`
- **Context size**: Adjust `document_context_size` in tenant config

## Security

- Store API keys in environment variables or secrets manager
- Use HTTPS/TLS in production
- Validate file uploads (type, size, malware scan)
- Implement rate limiting at API gateway level

## Support

- API Documentation: http://localhost:8000/docs
- Setup Guide: See SETUP.md
- Issues: [repository-url]/issues
