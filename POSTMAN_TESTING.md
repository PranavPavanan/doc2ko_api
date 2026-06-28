# Postman Testing Guide for DOC2KO API

## Prerequisites

1. Service running: `python -m uvicorn src.api:app --host 0.0.0.0 --port 8000`
2. Postman installed: https://www.postman.com/downloads/
3. Account configured in `config/<ACCOUNT_ID>/config.properties`

## Required Header for All Requests

**Every request needs this header**:
- Key: `X-Account-ID`
- Value: Your account ID (e.g., `DEMO`, `MY_ACCOUNT`)

---

## Request 1: Health Check

**Purpose**: Verify the service is running

**Method**: `GET`  
**URL**: `http://localhost:8000/health`

**Headers**:
- `X-Account-ID`: `DEMO`

**Expected Response**:
```json
{
  "status": "ok"
}
```

---

## Request 2: End-to-End Processing (Single File)

**Purpose**: Upload a file and get KO articles as ZIP

**Method**: `POST`  
**URL**: `http://localhost:8000/run`

**Headers**:
- `X-Account-ID`: `DEMO`

**Body** (form-data):
| Key | Type | Value |
|---|---|---|
| `file` | File | Select your Excel/PDF/DOCX file |
| `mode` | Text | `cluster_to_ko` (optional) |
| `lang` | Text | `en` (optional) |
| `model_name` | Text | `azureai` (optional) |

**Steps**:
1. Select **Body** tab
2. Select **form-data** radio button
3. Add row:
   - Key: `file`
   - Hover over the key and change type from "Text" to **File**
   - Value: Click **Select Files** → Choose file
4. Add optional parameters as Text type (mode, lang, model_name)
5. Click **Send**
6. Response will show "Save Response" button → Save as `output.zip`

**Expected Response**: Binary ZIP file containing:
- `*.docx` - KO articles
- `*.json` - Structured KO data
- `mermaid/*.mmd` - Diagram source files (if enabled)

---

## Request 3: End-to-End Processing (Multiple Files)

**Purpose**: Upload multiple documents at once

**Method**: `POST`  
**URL**: `http://localhost:8000/run`

**Headers**:
- `X-Account-ID`: `DEMO`

**Body** (form-data):
| Key | Type | Value |
|---|---|---|
| `files` | File | First document |
| `files` | File | Second document |
| `files` | File | Third document |
| `mode` | Text | `cluster_to_ko` |

**Note**: Use `files` (plural) when uploading multiple files. Add one row per file.

---

## Request 4: Phase 1 - Parse Tickets Only

**Purpose**: Normalize Excel/CSV tickets (no KO generation)

**Method**: `POST`  
**URL**: `http://localhost:8000/parsing`

**Headers**:
- `X-Account-ID`: `DEMO`
- `Content-Type`: `multipart/form-data` (auto-added by Postman)

**Body** (form-data):
| Key | Type | Value |
|---|---|---|
| `file` | File | Excel/CSV file with tickets |

**Expected Response**:
```json
{
  "normalized_tickets": [...],
  "clustering_input": [...],
  "rejected_rows": [...],
  "stats": {...},
  "column_mapping": {...},
  "ko_evaluation": {...}
}
```

**Save this JSON** to use in Phase 2.

---

## Request 5: Phase 2 - Cluster Tickets

**Purpose**: Cluster normalized tickets from Phase 1

**Method**: `POST`  
**URL**: `http://localhost:8000/clustering`

**Headers**:
- `X-Account-ID`: `DEMO`
- `Content-Type`: `application/json`

**Body** (raw JSON):
Paste the entire JSON response from Phase 1.

**Optional parameters** (add to JSON):
```json
{
  "normalized_tickets": [...],
  "clustering_input": [...],
  "model_name": "azureai",
  "batch_size": 25
}
```

**Expected Response**:
```json
{
  "anchors": [...],
  "assignments": [...],
  "unassigned": [...],
  "validation_report": {...},
  "stats": {...},
  "normalized_tickets": [...]
}
```

**Save this JSON** to use in Phase 3.

---

## Request 6: Phase 3 - Generate KO Articles

**Purpose**: Generate DOCX articles from clusters

**Method**: `POST`  
**URL**: `http://localhost:8000/ko_generation`

**Headers**:
- `X-Account-ID`: `DEMO`
- `Content-Type`: `application/json`

**Body** (raw JSON):
Paste the entire JSON response from Phase 2.

**Optional parameters** (add to JSON):
```json
{
  "anchors": [...],
  "assignments": [...],
  "normalized_tickets": [...],
  "mode": "cluster_to_ko",
  "model_name": "azureai",
  "cluster_threshold": 5,
  "lang": "en"
}
```

**Expected Response**:
```json
{
  "mode": "cluster_to_ko",
  "ko_articles": [...],
  "file_paths": {
    "docx": ["path1.docx", "path2.docx"],
    "json": ["path1.json"],
    "mermaid": ["path1.mmd"]
  },
  "stats": {...},
  "note": "..."
}
```

---

## Request 7: Get Manifest (Document Pipeline)

**Purpose**: Check Mermaid feature status and file counts

**Method**: `GET`  
**URL**: `http://localhost:8000/manifest`

**Headers**:
- `X-Account-ID`: `DEMO`

**Query Parameters**:
- `run_id`: The run identifier (from previous upload)

**Expected Response**:
```json
{
  "run_id": "doc2ko_run_abc123",
  "status": "completed",
  "file_counts": {
    "docx": 5,
    "json": 1,
    "mermaid": 5
  },
  "info_messages": []
}
```

---

## Common Issues

### Issue: 422 Unprocessable Entity
**Cause**: Missing or invalid `X-Account-ID` header  
**Fix**: Add header with valid account ID

### Issue: 404 Not Found on account config
**Cause**: Account config file doesn't exist  
**Fix**: Create `config/<ACCOUNT_ID>/config.properties`

### Issue: 500 Internal Server Error
**Cause**: Invalid LLM credentials or API configuration  
**Fix**: Check API keys in `config/<ACCOUNT_ID>/config.properties`

### Issue: Response is JSON instead of ZIP
**Cause**: Request was sent as JSON body instead of form-data  
**Fix**: Use form-data for file uploads, not raw JSON

### Issue: "Save Response" button doesn't appear
**Cause**: Response is JSON error, not binary file  
**Fix**: Check response for error message, verify headers and body

---

## Postman Collection Structure

Organize requests in folders:

```
DOC2KO API
├── Health
│   └── GET /health
├── End-to-End
│   ├── POST /run (Single File)
│   └── POST /run (Multiple Files)
├── Ticket Pipeline (3-Phase)
│   ├── POST /parsing (Phase 1)
│   ├── POST /clustering (Phase 2)
│   └── POST /ko_generation (Phase 3)
└── Utilities
    └── GET /manifest
```

### Collection Variables

Set at collection level:
- `base_url`: `http://localhost:8000`
- `account_id`: `DEMO`

Then use in requests:
- URL: `{{base_url}}/run`
- Header: `X-Account-ID` = `{{account_id}}`

---

## Testing Different File Types

### Excel/CSV Tickets
```
File: tickets.xlsx
Mode: cluster_to_ko or incident_to_ko
Expected: KO articles per cluster/incident
```

### PDF Document
```
File: manual.pdf
Mode: (not used, auto-detected as document)
Expected: Topic-based KO articles
```

### DOCX Document
```
File: procedures.docx
Expected: Topic-based KO articles
```

### Multiple Documents
```
Files: [doc1.pdf, doc2.docx, doc3.pptx]
Expected: Combined topic extraction → KO articles
```

---

## Advanced Testing

### Custom Prompts
Add to form-data (Text type):
- Key: `prompt`
- Value: `Focus on troubleshooting steps and error codes`

### Language Selection
Add to form-data:
- Key: `lang`
- Value: `es` (Spanish), `de` (German), etc.

### Model Override
Add to form-data:
- Key: `model_name`
- Value: `azureai`, `openai`, `aws`, or `google`

### OCR Method
Add to form-data (document uploads only):
- Key: `ocr_method`
- Value: `azureai` or `tesseract`

---

## Export/Import Collection

1. Create all requests in Postman
2. Click **...** on collection → **Export**
3. Choose **Collection v2.1**
4. Share `DOC2KO_API.postman_collection.json` with team

**To import**:
1. Click **Import** button
2. Drag exported JSON file
3. Update `account_id` variable with your account

---

## Quick Reference: All Endpoints

| Endpoint | Method | Purpose | Body Type |
|---|---|---|---|
| `/health` | GET | Health check | None |
| `/run` | POST | End-to-end processing | form-data |
| `/parsing` | POST | Parse tickets (Phase 1) | form-data |
| `/clustering` | POST | Cluster tickets (Phase 2) | JSON |
| `/ko_generation` | POST | Generate KOs (Phase 3) | JSON |
| `/manifest` | GET | Check run status | Query params |

**All require header**: `X-Account-ID: <your-account>`
