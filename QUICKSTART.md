# DOC2KO API - Quick Start Guide

## 5-Minute Setup

### Option 1: Docker (Recommended)

```bash
# 1. Build and run
docker-compose up --build

# 2. Access API
# Open: http://localhost:8000/docs
```

That's it! The API is ready.

### Option 2: Local Python

```bash
# 1. Install dependencies
pip install -r requirements.txt

# 2. Install system dependencies (Ubuntu/Debian)
sudo apt-get install -y libreoffice tesseract-ocr ffmpeg nodejs npm
npm install -g @mermaid-js/mermaid-cli

# 3. Configure paths
# Edit config/CommonConfig.properties with your system paths

# 4. Run the service
python topic_wise_ko_v2_opt.py

# 5. Access API
# Open: http://localhost:8000/docs
```

## First API Call

### Test with cURL

```bash
# 1. Upload a document and extract topics
curl -X POST "http://localhost:8000/get-topics" \
  -H "X-Account-ID: DEMO" \
  -F "files=@test.pdf" \
  -F "model_name=azureai" \
  -F "ocr_method=azureai" \
  -F "lang=en" \
  -F "prompt=Extract technical topics from this document" \
  -F "count=10"

# Response will include session_id and list of topics

# 2. Generate KO articles
curl -X POST "http://localhost:8000/extract-ko" \
  -H "X-Account-ID: DEMO" \
  -H "Content-Type: application/json" \
  -d '{
    "session_id": "<session_id_from_step1>",
    "topics": ["Topic 1", "Topic 2"],
    "model_name": "azureai",
    "lang": "en",
    "prompt": "Generate comprehensive knowledge article"
  }' \
  --output ko_articles.zip
```

## Configuration

### Minimum Required Configuration

Create `config/DEMO/config.properties`:

```ini
[Lang]
supported_lang={'en': 'English'}

[SupporetedModels]
LangModels=azureai
VisionModels=azureai

[AzureOpenAI]
api_key=YOUR_API_KEY_HERE
endpoint=https://YOUR_RESOURCE.openai.azure.com/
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

## Common Issues

### 1. "Missing X-Account-ID header"
**Solution:** Add `-H "X-Account-ID: DEMO"` to all requests

### 2. "Account not onboarded"
**Solution:** Create `config/<ACCOUNT_ID>/config.properties`

### 3. "LibreOffice not found"
**Solution:** Install LibreOffice and update path in `config/CommonConfig.properties`

### 4. Mermaid diagrams not rendering
**Solution:** 
```bash
npm install -g @mermaid-js/mermaid-cli
which mmdc  # Should return path like /usr/local/bin/mmdc
```

## Production Deployment

### Systemd Service (Linux)

Create `/etc/systemd/system/doc2ko-api.service`:

```ini
[Unit]
Description=DOC2KO API Service
After=network.target

[Service]
Type=simple
User=www-data
WorkingDirectory=/opt/doc2ko
Environment="PATH=/usr/local/bin:/usr/bin:/bin"
ExecStart=/usr/bin/uvicorn topic_wise_ko_v2_opt:app --host 0.0.0.0 --port 8000 --workers 4
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

Enable and start:
```bash
sudo systemctl daemon-reload
sudo systemctl enable doc2ko-api
sudo systemctl start doc2ko-api
sudo systemctl status doc2ko-api
```

### Nginx Reverse Proxy

```nginx
server {
    listen 80;
    server_name your-domain.com;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        
        # Increase timeout for long-running requests
        proxy_read_timeout 300s;
        proxy_connect_timeout 300s;
        
        # Increase max body size for file uploads
        client_max_body_size 100M;
    }
}
```

## Next Steps

1. **Review API Documentation:** http://localhost:8000/docs
2. **Read Full Documentation:** `README.md`
3. **Understand Architecture:** `docs/PROJECT_DOCUMENTATION.md`
4. **Configure Your Account:** `config/<YOUR_ACCOUNT>/config.properties`
5. **Scale Your Deployment:** See production deployment section

## Getting Help

- Check logs: `logs/<ACCOUNT_ID>/app.log`
- Review error messages in API responses
- Consult `CLEANUP_SUMMARY.md` for migration details
- See `README.md` for troubleshooting guide
