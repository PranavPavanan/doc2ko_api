# DOC2KO Setup Guide

Complete setup instructions for cloning and configuring DOC2KO from scratch.

## System Requirements

- **Python**: 3.9 or higher
- **Node.js**: 18 or higher (for Mermaid diagrams)
- **RAM**: 8GB minimum (16GB recommended)
- **Disk**: 20GB+ for models and temporary files
- **OS**: Windows, Linux, or macOS

## Step 1: Clone Repository

```bash
git clone <repository-url>
cd doc2ko_api
```

## Step 2: Install Python Dependencies

```bash
pip install -r requirements.txt
```

This installs all required packages including FastAPI, LangChain, pandas, pydantic, python-docx, etc.

## Step 3: Install External Tools

### Required Tools

#### Mermaid CLI (Required for diagrams)
```bash
npm install -g @mermaid-js/mermaid-cli
```

**Verify installation**:
```bash
mmdc --version
# Should print version number like 11.x.x
```

#### LibreOffice (Required for .doc conversion)

**Ubuntu/Debian**:
```bash
sudo apt-get install libreoffice
```

**Windows**:
- Download from: https://www.libreoffice.org/download/download/
- Install to default location: `C:\Program Files\LibreOffice\program\soffice.exe`

**macOS**:
```bash
brew install --cask libreoffice
```

**Verify installation**:
```bash
# Linux/macOS
soffice --version

# Windows
"C:\Program Files\LibreOffice\program\soffice.exe" --version
```

### Optional Tools

#### Tesseract OCR (Optional - for Tesseract OCR method)

**Bundled**: The project includes Tesseract in `Tesseract-OCR/` folder next to `doc2ko_api/` (Windows). If missing or on Linux/macOS:

**Ubuntu/Debian**:
```bash
sudo apt-get install tesseract-ocr
```

**Windows**:
- Download from: https://github.com/UB-Mannheim/tesseract/wiki
- Install to project parent directory as `Tesseract-OCR/`
- Default path: Bundled version at `../Tesseract-OCR/tesseract.exe`

**macOS**:
```bash
brew install tesseract
```

**Verify installation**:
```bash
# Linux/macOS
tesseract --version

# Windows (bundled)
..\Tesseract-OCR\tesseract.exe --version
```

#### Faster-Whisper (Optional - for audio/video transcription)

**Bundled**: The project includes Whisper model in `faster-whisper-base/` folder next to `doc2ko_api/`. If missing:

```bash
pip install faster-whisper
# Model will auto-download on first use
```

**Manual download**: Place model files in `../faster-whisper-base/`:
- `config.json`
- `model.bin`
- `tokenizer.json`
- `vocabulary.txt`

Model available at: https://huggingface.co/Systran/faster-whisper-base

## Step 4: Configure Tool Paths

### Edit `config/CommonConfig.properties`

Open `config/CommonConfig.properties` and set paths to installed tools:

```ini
[Path]
libreoffice = /usr/bin/soffice
mmdclocation = /usr/local/bin/mmdc
pytesseract.path = 
whisper.model.path = 
puppeteer.path = 

[Features]
enable_mermaid = 1
```

#### Path Examples by OS

**Linux**:
```ini
libreoffice = /usr/bin/soffice
mmdclocation = /usr/local/bin/mmdc
pytesseract.path = /usr/bin/tesseract
whisper.model.path = /path/to/faster-whisper-base
puppeteer.path = 
```

**macOS**:
```ini
libreoffice = /Applications/LibreOffice.app/Contents/MacOS/soffice
mmdclocation = /usr/local/bin/mmdc
pytesseract.path = /usr/local/bin/tesseract
whisper.model.path = /path/to/faster-whisper-base
puppeteer.path = 
```

**Windows**:
```ini
libreoffice = C:\Program Files\LibreOffice\program\soffice.exe
mmdclocation = C:\Users\<user>\AppData\Roaming\npm\mmdc.cmd
pytesseract.path = C:\path\to\Tesseract-OCR\tesseract.exe
whisper.model.path = C:\path\to\faster-whisper-base
puppeteer.path = C:\Program Files\Google\Chrome\Application\chrome.exe
```

### Automatic Path Detection

**Empty paths are automatically detected** when the service starts:

- `pytesseract.path = ` → Looks for `../Tesseract-OCR/tesseract.exe` (bundled Windows) or system PATH
- `whisper.model.path = ` → Looks for `../faster-whisper-base/` (bundled)
- `puppeteer.path = ` → Mermaid CLI finds Chrome automatically

**You only need to set paths manually if**:
- Tools are installed in non-standard locations
- Automatic detection fails
- You want to use a specific version
- You want temp files in a different location

## Step 5: Create Tenant Configuration

Each tenant (account) needs a config file under `config/<ACCOUNT_ID>/`.

### Create Directory
```bash
mkdir -p config/MY_ACCOUNT
```

### Create `config/MY_ACCOUNT/config.properties`

```ini
[Lang]
supported_lang={'en': 'English', 'es': 'Spanish', 'de': 'German'}

[SupporetedModels]
LangModels=azureai,openai,aws,google
VisionModels=azureai,tesseract

# Configure your LLM provider (choose one):

# Option 1: Azure OpenAI
[AzureOpenAI]
api_key=<your-azure-openai-key>
endpoint=https://<resource-name>.openai.azure.com/
deployment_name=gpt-4o
api_version=2024-02-15-preview

# Option 2: OpenAI
[OpenAI]
api_key=<your-openai-key>
model_name=gpt-4o

# Option 3: AWS Bedrock
[AWS]
aws_access_key_id=<key>
aws_secret_access_key=<secret>
aws_region=us-east-1
model_id=anthropic.claude-3-5-sonnet-20240620-v1:0

# Option 4: Google Vertex AI
[Google]
project_id=<project-id>
location=us-central1
model_name=gemini-1.5-pro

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

[ExcelCSV]
enabled=true
processing_mode=cluster_to_ko
threshold_mode=dynamic
custom_threshold=5
```

## Step 6: Test Installation

Run the health check script:

```bash
cd doc2ko_api
python tests/test_tools_health.py
```

This verifies:
- ✅ LibreOffice is accessible
- ✅ Mermaid CLI is installed
- ✅ Tesseract is found (if bundled)
- ✅ Whisper model exists (if bundled)
- ✅ Python dependencies are importable

Expected output:
```
[PASS] LibreOffice found at: /usr/bin/soffice
[PASS] Mermaid CLI found at: /usr/local/bin/mmdc
[PASS] Tesseract found at: ../Tesseract-OCR/tesseract.exe
[PASS] Whisper model found at: ../faster-whisper-base/
[PASS] All Python imports successful
```

## Step 7: Start the Service

```bash
python -m uvicorn src.api:app --host 0.0.0.0 --port 8000
```

The service will start on **http://localhost:8000**.

**Optional flags**:
- Add `--reload` for auto-reload during development
- Add `--workers 4` for production (multiple processes)

Visit **http://localhost:8000/docs** for interactive API documentation.

## Step 8: Test First API Call

### Option A: Test with curl

**Health check**:
```bash
curl -X GET http://localhost:8000/health -H "X-Account-ID: MY_ACCOUNT"
# Expected: {"status": "ok"}
```

**Process a file**:
```bash
curl -X POST http://localhost:8000/run \
  -H "X-Account-ID: MY_ACCOUNT" \
  -F "file=@sample.xlsx" \
  -o output.zip
```

### Option B: Test with Postman

#### Request 1: Health Check
1. Create new request: `GET http://localhost:8000/health`
2. Headers tab → Add header:
   - Key: `X-Account-ID`
   - Value: `MY_ACCOUNT`
3. Click **Send**
4. Expected response: `{"status": "ok"}`

#### Request 2: Process File
1. Create new request: `POST http://localhost:8000/run`
2. Headers tab → Add header:
   - Key: `X-Account-ID`
   - Value: `MY_ACCOUNT`
3. Body tab → Select **form-data**
4. Add key-value:
   - Key: `file` (hover and change type to **File**)
   - Value: Click **Select Files** → Choose your Excel/PDF/DOCX file
5. (Optional) Add additional parameters:
   - Key: `mode`, Value: `cluster_to_ko` (text)
   - Key: `lang`, Value: `en` (text)
6. Click **Send**
7. Response will be a ZIP file → Click **Save Response** → Save as `output.zip`

#### Request 3: Process Multiple Files
1. Same as Request 2, but add multiple `file` keys in form-data
2. Each key should be named `files` (plural) and set to type **File**

### Option C: Test with Swagger UI

1. Open browser: http://localhost:8000/docs
2. Click on `/run` endpoint
3. Click **Try it out**
4. Fill in:
   - `X-Account-ID` header: `MY_ACCOUNT`
   - `file`: Click **Choose File** and select your file
5. Click **Execute**
6. Scroll down to see response and **Download file** button

## Configuration Reference

### `config/CommonConfig.properties` - Tool Paths

| Key | Purpose | Auto-Detected? | Required? |
|---|---|---|---|
| `libreoffice` | Convert .doc → .docx | ❌ | ✅ Yes |
| `mmdclocation` | Render Mermaid diagrams | ❌ | ✅ Yes (if diagrams enabled) |
| `pytesseract.path` | Tesseract OCR | ✅ Yes | ❌ Optional (only for Tesseract OCR method) |
| `whisper.model.path` | Whisper model | ✅ Yes | ❌ Optional (only for video/audio) |
| `puppeteer.path` | Chrome for Mermaid | ✅ Yes | ❌ Auto-detected by mmdc |
| `enable_mermaid` | Enable/disable diagrams | N/A | ✅ Yes (set to `1` or `0`) |

### `config/<ACCOUNT>/config.properties` - Tenant Settings

| Section | Key | Description |
|---|---|---|
| `[Lang]` | `supported_lang` | Languages: `{'en': 'English', 'es': 'Spanish'}` |
| `[SupporetedModels]` | `LangModels` | LLM providers: `azureai,openai,aws,google` |
| `[SupporetedModels]` | `VisionModels` | OCR methods: `azureai,tesseract` |
| `[Tries]` | `tries` | LLM retry attempts (default: 3) |
| `[Tries]` | `sleeptime` | Backoff sleep seconds (default: 2) |
| `[Constant]` | `document_context_size` | Max context chars (default: 5000) |
| `[Constant]` | `ko_similarity_overlap` | Dedup threshold (default: 0.85) |
| `[Constant]` | `n_parallel_process` | Parallel workers (default: 4) |
| `[ExcelCSV]` | `enabled` | Enable ticket pipeline (`true`/`false`) |
| `[ExcelCSV]` | `processing_mode` | `cluster_to_ko` or `incident_to_ko` |
| `[ExcelCSV]` | `threshold_mode` | `dynamic` or `custom` |
| `[ExcelCSV]` | `custom_threshold` | Min cluster size (if mode=custom) |

## Environment Variables (Optional)

Override config at runtime:

| Variable | Description | Default |
|---|---|---|
| `DOC2KO_ENABLE_MERMAID` | Enable Mermaid diagrams | Uses `CommonConfig.properties [Features] enable_mermaid` |
| `DOC2KO_MMDC_WORKERS` | Parallel Mermaid workers | `4` |
| `DOC2KO_NODE_MODULES` | Custom Node modules path | Auto-detected |

Example:
```bash
export DOC2KO_ENABLE_MERMAID=1
export DOC2KO_MMDC_WORKERS=8
uvicorn src.api.service:app --host 0.0.0.0 --port 8000
```

## Troubleshooting

### LibreOffice Not Found
**Symptom**: `.doc` conversion fails
**Solution**: 
```bash
# Find LibreOffice
which soffice  # Linux/macOS
where soffice  # Windows

# Update config/CommonConfig.properties with correct path
```

### Mermaid Diagrams Not Rendering
**Symptom**: DOCX has no diagrams
**Solution**:
1. Check Node.js version: `node --version` (must be 18+)
2. Reinstall mmdc: `npm install -g @mermaid-js/mermaid-cli`
3. Verify: `mmdc --version`
4. Set `enable_mermaid=1` in `CommonConfig.properties`

### Tesseract OCR Not Working
**Symptom**: Image text extraction fails
**Solution**:
- **If bundled**: Ensure `Tesseract-OCR/` exists in parent directory
- **If system**: Install via package manager and set `pytesseract.path`

### Whisper Model Not Found
**Symptom**: Video/audio transcription fails
**Solution**:
- Ensure `faster-whisper-base/` exists in parent directory
- Or let it auto-download: `pip install faster-whisper` (requires internet on first run)

### LLM API Errors
**Symptom**: KO generation fails with 401/403
**Solution**:
- Verify API keys in `config/<ACCOUNT>/config.properties`
- Check endpoint URLs are correct
- Test API key with provider's CLI/SDK

### Port Already in Use
**Symptom**: `uvicorn` fails to start
**Solution**:
```bash
# Find process using port 8000
lsof -i :8000  # Linux/macOS
netstat -ano | findstr :8000  # Windows

# Kill process or use different port
uvicorn src.api.service:app --port 8001
```

## Next Steps

1. **Read the API docs**: http://localhost:8000/docs
2. **Test with sample data**: Use files in `tests/test_input/`
3. **Configure production settings**: See README.md "Deployment" section
4. **Set up monitoring**: Configure logging in `logs/<ACCOUNT>/app.log`

## Production Deployment

### Recommended Stack
- **Web Server**: Uvicorn with Gunicorn
- **Reverse Proxy**: Nginx or AWS ALB
- **Secrets**: AWS Secrets Manager or Azure Key Vault
- **Monitoring**: CloudWatch, Datadog, or Prometheus

### Production Command
```bash
# Simple production start
python -m uvicorn src.api:app --host 0.0.0.0 --port 8000 --workers 4

# Or with Gunicorn (advanced)
gunicorn src.api:app \
  --workers 4 \
  --worker-class uvicorn.workers.UvicornWorker \
  --bind 0.0.0.0:8000 \
  --timeout 300 \
  --access-logfile - \
  --error-logfile -
```

### Docker Compose
```yaml
version: '3.8'
services:
  doc2ko:
    build: .
    ports:
      - "8000:8000"
    volumes:
      - ./config:/app/config
      - ./logs:/app/logs
    environment:
      - DOC2KO_ENABLE_MERMAID=1
      - DOC2KO_MMDC_WORKERS=4
```

## Support

- **API Documentation**: http://localhost:8000/docs
- **GitHub Issues**: [repository-url]/issues
- **Configuration Help**: See `config/DEMO/config.properties` for reference
