# DOC2KO API Service

Enterprise-grade Knowledge Object (KO) generation API that converts IT support documentation and ticket data into structured, actionable Knowledge Articles.

## Features

- **Document Pipeline**: Process PDF, DOCX, PPTX, images, videos into topic-based KO articles
- **Excel/CSV Pipeline**: Process incident tickets with AI-powered clustering
- **Multi-tenant**: Account-based configuration with X-Account-ID header
- **Multi-cloud LLM Support**: Azure AI, AWS Bedrock, Google Vertex AI, OpenAI
- **Async Processing**: High-performance async/await architecture

## Architecture

```
FastAPI Service (topic_wise_ko_v2_opt.py)
├── Document Pipeline
│   ├── /get-topics          # Extract topics from documents
│   ├── /regen-topics        # Regenerate topics from session
│   └── /extract-ko          # Generate KO articles
├── Ticket Pipeline (excel_csv_integration.py)
│   ├── incident_to_ko       # Direct: 1 incident → 1 KO
│   └── cluster_to_ko        # Cluster → Topics → KOs
└── Utilities
    └── /delete-records      # Clean up session data
```

## Prerequisites

### Required
- Python 3.9+
- Node.js 18+ (for Mermaid diagram rendering)
- LibreOffice (for .doc to .docx conversion)

### Optional
- Tesseract OCR (for tesseract OCR method)
- FFmpeg (for video processing)
- Faster-Whisper (for audio transcription)

## Installation

### 1. Clone Repository
```bash
git clone <repository-url>
cd DOC_2_KO_V2_OptimizedV6
```

### 2. Install Python Dependencies
```bash
pip install -r requirements.txt
```

### 3. Install Mermaid CLI
```bash
npm install -g @mermaid-js/mermaid-cli
```

### 4. Install System Dependencies

#### Ubuntu/Debian
```bash
# LibreOffice
sudo apt-get install libreoffice

# Tesseract (optional)
sudo apt-get install tesseract-ocr

# FFmpeg (optional)
sudo apt-get install ffmpeg
```

#### Windows
- Download LibreOffice: https://www.libreoffice.org/download/
- Download Tesseract: https://github.com/UB-Mannheim/tesseract/wiki
- Download FFmpeg: https://ffmpeg.org/download.html

### 5. Configure Paths

Edit `config/CommonConfig.properties`:
```ini
[Path]
LibreOffice=/usr/bin/soffice
mmdcLocation=/usr/local/bin/mmdc
pytesseract.path=/usr/bin/tesseract
whisper.model.path=
puppeteer.path=
```

### 6. Setup Account Configuration

Create `config/<ACCOUNT_ID>/config.properties`:
```ini
[Lang]
supported_lang={'en': 'English', 'es': 'Spanish'}

[SupporetedModels]
LangModels=azureai,openai,aws,google
VisionModels=azureai,tesseract

[AzureOpenAI]
api_key=<your-api-key>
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
imageprocessingcount=10

[GUI]
header_image=
```

## Running the Service

### Development
```bash
python topic_wise_ko_v2_opt.py
# Service runs on http://localhost:8000
```

### Production (with Uvicorn)
```bash
uvicorn topic_wise_ko_v2_opt:app --host 0.0.0.0 --port 8000 --workers 4
```

### Production (with Gunicorn + Uvicorn Workers)
```bash
gunicorn topic_wise_ko_v2_opt:app \
  --workers 4 \
  --worker-class uvicorn.workers.UvicornWorker \
  --bind 0.0.0.0:8000 \
  --timeout 300
```

## API Documentation

Once running, visit:
- Interactive API docs: http://localhost:8000/docs
- ReDoc documentation: http://localhost:8000/redoc
- OpenAPI schema: http://localhost:8000/openapi.json

## API Usage

### Authentication
All requests require the `X-Account-ID` header:
```bash
curl -H "X-Account-ID: DEMO" http://localhost:8000/get-topics
```

### Document Processing Flow

#### 1. Extract Topics
```bash
POST /get-topics
Headers: X-Account-ID: DEMO
Body (multipart/form-data):
  - files: [file1.pdf, file2.docx]
  - model_name: azureai
  - ocr_method: azureai
  - lang: en
  - prompt: "Extract technical topics..."

Response:
{
  "Topics": ["Topic 1", "Topic 2", ...],
  "session_id": "abc123def456"
}
```

#### 2. Generate KO Articles
```bash
POST /extract-ko
Headers: X-Account-ID: DEMO
Body (JSON):
{
  "session_id": "abc123def456",
  "topics": ["Topic 1", "Topic 2"],
  "model_name": "azureai",
  "lang": "en",
  "prompt": "Generate comprehensive KO..."
}

Response: ZIP file containing DOCX + JSON + mermaid diagrams
```

### Excel/CSV Ticket Processing

The ticket pipeline is triggered automatically when Excel/CSV files are uploaded. Configure pipeline mode in account settings:

```ini
[ExcelCSV]
enabled=true
processing_mode=cluster_to_ko  # or incident_to_ko
threshold_mode=dynamic         # or custom
custom_threshold=5
```

## Directory Structure (API Service)

```
DOC_2_KO_V2_OptimizedV6/
├── topic_wise_ko_v2_opt.py      # Main FastAPI service
├── excel_csv_integration.py     # Ticket pipeline router
├── cluster_ko_bridge.py         # Cluster → KO bridge
├── json_to_docx_new.py          # DOCX generator
├── llm_factory/                 # LLM provider abstraction
├── process_excel/               # Ticket processing engine
├── API_/                        # Document processing APIs
├── utils/                       # Utility modules
├── config/                      # Configuration files
│   ├── CommonConfig.properties
│   ├── prompts.yaml
│   └── <ACCOUNT_ID>/
│       └── config.properties
├── context/                     # Session context cache (runtime)
├── lookup/                      # Context lookup cache (runtime)
├── uploads/                     # Uploaded files (runtime)
└── logs/                        # Per-tenant logs (runtime)
```

## Deployment Considerations

### Docker
```dockerfile
FROM python:3.11-slim

# Install system dependencies
RUN apt-get update && apt-get install -y \
    libreoffice \
    tesseract-ocr \
    ffmpeg \
    nodejs \
    npm \
    && npm install -g @mermaid-js/mermaid-cli \
    && apt-get clean

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8000
CMD ["uvicorn", "topic_wise_ko_v2_opt:app", "--host", "0.0.0.0", "--port", "8000"]
```

### Environment Variables
```bash
# Override config paths via environment
export LIBREOFFICE_PATH=/usr/bin/soffice
export MMDC_PATH=/usr/local/bin/mmdc
export TESSERACT_PATH=/usr/bin/tesseract
```

### Resource Requirements
- **CPU**: 4+ cores (8+ recommended for concurrent processing)
- **RAM**: 8GB minimum (16GB+ recommended)
- **Disk**: 20GB+ for models and temporary files
- **Network**: Outbound HTTPS for LLM API calls

### Scaling
- Horizontal: Multiple Uvicorn workers (--workers flag)
- Vertical: Increase concurrent semaphore limits in code
- Caching: Redis for session/context storage (future enhancement)

## Monitoring

### Health Check
```bash
curl http://localhost:8000/docs
# Returns 200 if service is healthy
```

### Logs
Per-tenant logs are written to `logs/<ACCOUNT_ID>/app.log`

### Metrics
- Request rate: Monitor `/get-topics` and `/extract-ko` endpoints
- Session cleanup: Track `/delete-records` calls
- LLM latency: Monitor LLM provider response times

## Troubleshooting

### Common Issues

**1. LibreOffice conversion fails**
- Ensure LibreOffice is installed and path is correct
- Check file permissions

**2. Mermaid diagrams not rendering**
- Verify mmdc is in PATH: `which mmdc`
- Check Node.js version: `node --version` (should be 18+)
- Puppeteer Chrome may need: `--no-sandbox` flag

**3. Out of memory errors**
- Reduce concurrent processing limits
- Increase system RAM
- Enable swap space

**4. LLM rate limits**
- Adjust retry backoff in config
- Reduce concurrent workers
- Use exponential backoff (already implemented)

## Performance Tuning

### Concurrency Settings
Edit semaphore limits in code:
- `_image_analysis_semaphore`: Image OCR concurrency (default: 10)
- `_KO_SEMAPHORE`: KO generation concurrency (default: 12-25)
- `_TOPIC_SEMAPHORE`: Topic generation concurrency (default: 5)

### Token Optimization
- Adjust `document_context_size` in config
- Tune `chunk_overlap` in text splitters
- Use smaller models for non-critical tasks

## Security

### API Key Management
- Store API keys in environment variables
- Use secrets management (AWS Secrets Manager, Azure Key Vault)
- Rotate keys regularly

### File Upload Security
- Validate file types and sizes
- Scan uploads for malware
- Isolate processing in containers

### Network Security
- Use HTTPS/TLS in production
- Implement rate limiting
- Add API gateway (AWS API Gateway, Azure API Management)

## License

[Your License Here]

## Support

For issues and questions:
- GitHub Issues: [repository-url]/issues
- Documentation: [link-to-docs]
