# DOC2KO — Document to Knowledge Object Generator

## Project Overview

**DOC2KO** is an enterprise-grade Knowledge Object (KO) generation platform that converts IT support documentation and ticket data into structured, actionable Knowledge Articles in DOCX format. The system supports two distinct operational pipelines:

1. **Document Pipeline** — Processes unstructured documents (PDF, DOCX, PPTX, images, videos) into topic-based KO articles.
2. **Excel/CSV Ticket Pipeline** — Processes structured incident/ticket data from spreadsheets into clustered or per-incident KO articles using LLM-powered anchor-based clustering.

The platform is built with Python, uses LangChain for LLM orchestration, and runs as a FastAPI REST service. It supports Azure AI, AWS Bedrock, Google Vertex AI, and OpenAI as LLM providers.

---

## Architecture Overview

```
┌─────────────────────────────────────────────────────────────────────────┐
│                    FastAPI REST Service                                  │
│                    topic_wise_ko_v2_opt.py                               │
│                    (Multi-tenant with X-Account-ID header)               │
└──────────────────────────────┬──────────────────────────────────────────┘
                               │
           ┌───────────────────┴───────────────────┐
           │                                       │
           ▼                                       ▼
┌──────────────────────┐              ┌──────────────────────────────────┐
│   Document Pipeline  │              │   Excel/CSV Ticket Pipeline       │
│                      │              │   excel_csv_integration.py        │
│ Endpoints:           │              │                                    │
│  /get-topics         │              │  ┌────────────────────────────┐   │
│  /regen-topics       │              │  │ Pipeline 1: incident_to_ko │   │
│  /extract-ko         │              │  │ (Direct: 1 ticket → 1 KO) │   │
│  /delete-records     │              │  └────────────────────────────┘   │
│                      │              │                                    │
│ Processing:          │              │  ┌────────────────────────────┐   │
│  API_/ (OCR, video)  │              │  │ Pipeline 2: cluster_to_ko  │   │
│  LangChain chains    │              │  │ (Cluster → Topic → KO)    │   │
└──────────────────────┘              │  │   cluster_ko_bridge.py     │   │
                                      │  └────────────────────────────┘   │
                                      └──────────────────────────────────┘
                               │
                               ▼
                   ┌───────────────────────┐
                   │   Output: DOCX Files  │
                   │   json_to_docx_new.py │
                   └───────────────────────┘
```

---

## Directory Structure

| Directory/File | Purpose |
|---|---|
| `topic_wise_ko_v2_opt.py` | **Main FastAPI server** — document processing endpoints |
| `excel_csv_integration.py` | **Excel/CSV pipeline router** — routes to incident_to_ko or cluster_to_ko |
| `cluster_ko_bridge.py` | **Phase 3: Cluster → Topic → KO generation** — LLM-powered clustering |
| `json_to_docx_new.py` | **DOCX generator** — converts KO JSON to Word documents |
| `process_excel/` | **Core ticket processing engine** (Phases 1 & 2) |
| `llm_factory/` | **LLM provider abstraction** — AWS, Azure, Google, OpenAI |
| `API_/` | **Document processing APIs** — OCR, video transcription, search |
| `config/` | **Configuration files** — per-tenant settings + prompts |
| `utils/` | **KO structure utilities** — base/extended KO models, subprocess helpers |
| `Prompt/` | **Legacy prompt templates** — incident/service request/topics |
| `uploads/` | **Uploaded files** (per-session, runtime) |
| `temp_uploads/` | **Temporary upload staging** (runtime) |
| `logs/` | **Per-tenant logs** (DEMO/, EUR/, NAT/, etc.) |
| `docs/` | **Project documentation** |

---

## The `process_excel` Module — Detailed Architecture

The `process_excel` package is the core engine for ticket-based KO generation. It implements a multi-phase processing pipeline that transforms raw Excel/CSV ticket exports into clustered, deduplicated, normalized ticket data ready for KO generation.

### Module Structure

```
process_excel/
├── __init__.py          # Public API exports (Phase 1 + Phase 2)
├── _pipeline.py         # Phase 1 entry point: process_ticket_file()
├── reader.py            # File I/O: Excel (.xlsx/.xls) and CSV readers
├── column_detector.py   # Intelligent column mapping via fuzzy matching
├── models.py            # Pydantic data models (Ticket, ColumnMapping)
├── preprocessor.py      # Boilerplate removal and ticket text construction
├── normalizer.py        # Text normalization, categorization, confidence scoring
├── deduplicator.py      # Duplicate ticket detection and resolution
├── pregrouper.py        # Pre-grouping by correct_ko field
└── cluster_engine.py    # Phase 2: LLM-powered anchor-based clustering
```

### Public API

```python
from process_excel import (
    # Phase 1
    process_ticket_file,         # Full ingestion pipeline
    infer_normalization_schema,  # Column detection only (no row processing)
    
    # Phase 2
    cluster_tickets_anchor_based,  # LLM-based anchor clustering
)
```

---

### Phase 1: Ticket Ingestion & Normalization (`_pipeline.py`)

**Entry Point:** `process_ticket_file(file_path: str) -> dict`

Phase 1 transforms raw Excel/CSV data into clean, deduplicated, structured ticket objects.

#### Execution Flow

```
┌─────────────────────────────────────────────────────────────────────┐
│                    process_ticket_file(file_path)                     │
└──────────────────────────────────┬──────────────────────────────────┘
                                   │
                                   ▼
┌─────────────────────────────────────────────────────────────────────┐
│  Step 1: File Reading                                                │
│  ┌─────────────────┐    ┌──────────────────┐                        │
│  │ .xlsx / .xls    │    │ .csv             │                        │
│  │ read_excel_     │    │ read_csv_sheet() │                        │
│  │ sheets()        │    │                  │                        │
│  └─────────────────┘    └──────────────────┘                        │
│  Supports: openpyxl (xlsx), xlrd (xls), multi-encoding CSV          │
└──────────────────────────────────┬──────────────────────────────────┘
                                   │
                                   ▼
┌─────────────────────────────────────────────────────────────────────┐
│  Step 2: Sheet Filtering                                             │
│  _sheet_is_reference() — Skips lookup/reference/SOP/pivot sheets     │
│  Criteria: row count ≤ 2, sheet name contains "lookup"/"reference",  │
│  missing incident_id + text columns                                   │
└──────────────────────────────────┬──────────────────────────────────┘
                                   │
                                   ▼
┌─────────────────────────────────────────────────────────────────────┐
│  Step 3: Column Detection (per sheet)                                │
│  detect_columns(headers, samples) → ColumnMapping                    │
│  Uses fuzzy matching (rapidfuzz) against synonym dictionaries         │
│  Maps: incident_id, title, description, application, environment,    │
│        category, status, assignment_group, resolution, correct_ko,   │
│        wrong_ko, correct_ko_text, wrong_ko_text                      │
└──────────────────────────────────┬──────────────────────────────────┘
                                   │
                                   ▼
┌─────────────────────────────────────────────────────────────────────┐
│  Step 4: Row Normalization (_normalize_row)                          │
│  For each row in the sheet:                                          │
│    • Detect and skip header rows, empty rows, summary/pivot rows     │
│    • Extract and clean title, description, resolution fields         │
│    • Strip KO IDs from description (avoid leakage)                   │
│    • Strip embedded SOP content                                      │
│    • Deduplicate sentences within fields                             │
│    • Normalize environment (prod/qa/uat/dev inference)                │
│    • Categorize ticket (regex-based pattern matching)                 │
│    • Generate incident_id if missing                                  │
│    • Build structured ticket_text (composite of all relevant fields) │
│    • Score normalization confidence (high/medium/low)                 │
│    • Produce Ticket object or rejection record                        │
└──────────────────────────────────┬──────────────────────────────────┘
                                   │
                                   ▼
┌─────────────────────────────────────────────────────────────────────┐
│  Step 5: Cross-Sheet Deduplication                                   │
│  _deduplicate_tickets() — removes rows with identical                │
│  (incident_id, ticket_text) pairs across all sheets                  │
└──────────────────────────────────┬──────────────────────────────────┘
                                   │
                                   ▼
┌─────────────────────────────────────────────────────────────────────┐
│  Step 6: Batch KO ID Stripping                                       │
│  Removes all collected KO identifiers from ticket text fields        │
│  to prevent the LLM from "cheating" by seeing the answer             │
└──────────────────────────────────┬──────────────────────────────────┘
                                   │
                                   ▼
┌─────────────────────────────────────────────────────────────────────┐
│  Step 7: Statistics & Output                                         │
│  Returns:                                                            │
│    • normalized_tickets — list[dict] (Ticket model dumps)            │
│    • clustering_input   — list[{incident_id, ticket_text}]           │
│    • rejected_rows      — list[dict] with rejection reasons          │
│    • stats              — processing summary                         │
│    • column_mapping     — detected column assignments                │
│    • ko_evaluation      — correct_ko group analysis                  │
└─────────────────────────────────────────────────────────────────────┘
```

#### Key Sub-Components

##### `reader.py` — File I/O Layer

| Function | Description |
|---|---|
| `read_excel_sheets(file_path)` | Returns `dict[sheet_name, DataFrame]`. Uses `openpyxl` for `.xlsx`, `xlrd` for `.xls`. |
| `read_csv_sheet(file_path)` | Returns `(sheet_name, DataFrame)`. Tries encodings: `utf-8-sig`, `utf-8`, `latin-1`, `cp1252`. |
| `read_excel(file_path)` | Concatenates all sheets into one DataFrame. |
| `read_csv(file_path)` | Reads with fallback encoding chain. |

##### `column_detector.py` — Intelligent Column Mapping

Uses a synonym dictionary with fuzzy string matching (`rapidfuzz.fuzz`) to map arbitrary column headers to semantic roles:

| Semantic Role | Example Header Synonyms |
|---|---|
| `incident_id` | "Incident ID", "Ticket Number", "Case ID", "RITM", "Reference" |
| `title` | "Short Description", "Summary", "Subject", "Issue" |
| `description` | "Long Description", "Details", "Comments", "Work Notes", "Narrative" |
| `application` | "Application", "App Name", "Service", "Module", "System" |
| `environment` | "Environment", "Env", "Instance", "Server", "Region" |
| `category` | "Category", "Type", "Issue Type", "Sub Category" |
| `status` | "Status", "State", "Ticket Status" |
| `assignment_group` | "Assignment Group", "Support Group", "Resolver Group", "Team" |
| `resolution` | "Resolution", "Fix", "Work Around", "Close Notes" |
| `correct_ko` | "Correct KO", "KO", "KB Article", "Knowledge Article" |
| `wrong_ko` | "Wrong KO", "Incorrect KO", "Previous KO" |

##### `models.py` — Data Models

**`Ticket`** (Pydantic BaseModel):
- `incident_id`, `generated_id` (bool), `title`, `description`
- `application`, `environment`, `category`, `status`, `assignment_group`
- `resolution`, `correct_ko`, `wrong_ko`
- `ticket_text` — The composite normalized text used for clustering
- `source_file`, `source_sheet`, `source_row`
- `normalization_confidence` — `"high"` | `"medium"` | `"low"`
- `normalization_notes` — Processing annotations

**`ColumnMapping`** (Pydantic BaseModel):
- Maps each semantic role to the actual column name in the source file
- `fallback_concat` flag: when no clear text columns found, concatenate all columns

##### `normalizer.py` — Text Processing

| Function | Purpose |
|---|---|
| `normalize_text(value)` | Whitespace normalization, `_x000D_` removal |
| `is_placeholder(value)` | Detects "N/A", "None", "Null", "-", "TBD" |
| `clean_noise(text)` | Combined normalization + placeholder detection |
| `normalize_environment(raw, context)` | Maps "prod"→"Production", "qa"→"QA", etc. |
| `categorize_ticket(category_raw, context)` | Pattern-based categorization (30+ patterns) |
| `split_ko_values(text)` | Tokenizes multi-KO fields |
| `strip_ko_ids(text, ko_set)` | Removes known KO identifiers from text |
| `strip_sop_content(text)` | Removes embedded SOP/procedure content |
| `dedupe_sentences(text)` | Sentence-level deduplication |
| `summarize_description(title, desc, max_sentences)` | Extracts summary from description |
| `score_normalization_confidence(...)` | Scores quality as high/medium/low |
| `build_structured_ticket_text(...)` | Assembles final composite ticket text |

##### `preprocessor.py` — Boilerplate Removal

| Function | Purpose |
|---|---|
| `remove_boilerplate(text)` | Strips email greetings, closings, forwards, disclaimers |
| `build_ticket_text(row, mapping, all_columns)` | Constructs ticket text from DataFrame row |

##### `deduplicator.py` — Duplicate Resolution

```python
dedup_tickets(tickets: list[Ticket]) -> list[Ticket]
```
- Keeps the **best** row per incident ID (prioritizes rows with `correct_ko` and longer text)
- Preserves first-seen insertion order

##### `pregrouper.py` — Pre-Clustering by KO Label

```python
pregroup_by_correct_ko(tickets) -> (ungrouped, ko_groups)
```
- Tickets with the same `correct_ko` value are pre-grouped
- Groups with fewer than 2 tickets are returned to the ungrouped pool

---

### Phase 2: LLM-Powered Anchor-Based Clustering (`cluster_engine.py`)

**Entry Point:** `cluster_tickets_anchor_based(tickets, llm, batch_size=25, ...) -> dict`

Phase 2 uses iterative LLM prompting to cluster tickets into semantic "anchors" based on root cause and failure type.

#### Algorithm Overview

```
┌─────────────────────────────────────────────────────────────────────┐
│              cluster_tickets_anchor_based(tickets, llm)               │
└──────────────────────────────────┬──────────────────────────────────┘
                                   │
                                   ▼
┌─────────────────────────────────────────────────────────────────────┐
│  Step 1: Input Deduplication                                         │
│  Remove duplicate ticket IDs, keeping first occurrence               │
└──────────────────────────────────┬──────────────────────────────────┘
                                   │
                                   ▼
┌─────────────────────────────────────────────────────────────────────┐
│  Step 2: Anchor Cap Calculation                                      │
│  total_cap = first_batch_limit + growth_factor × (batches^0.60)      │
│  Examples: 100 tickets → ~34 cap, 543 → ~62, 1000 → ~85             │
└──────────────────────────────────┬──────────────────────────────────┘
                                   │
                                   ▼
┌─────────────────────────────────────────────────────────────────────┐
│  Step 3: Batch 1 — Seed Anchor Creation                              │
│  Prompt: "Create up to N anchors for these tickets"                  │
│  Rules enforced:                                                     │
│    • Anchor name = <Business Process> <Failure Type>                 │
│    • BANNED: "Issue", "Error", "Problem", "Incident" as standalone   │
│    • Failure type matching is primary criterion                       │
│    • No catch-all anchors                                            │
│  Output: Initial anchors + ticket assignments                        │
│  Validation: Placeholder anchor names are discarded                  │
└──────────────────────────────────┬──────────────────────────────────┘
                                   │
                                   ▼
┌─────────────────────────────────────────────────────────────────────┐
│  Step 4: Batches 2..N — Incremental Assignment & Growth              │
│  For each subsequent batch of 25 tickets:                            │
│    • Budget: allowed_new = initial_limit / (batch^0.50)              │
│    • Prompt: "Assign to existing OR create new (max budget)"         │
│    • New anchors validated and appended                              │
│    • Assignments normalized (TEMP:/NEW: IDs → official A001 format)  │
│    • Unassigned tickets tracked for second-pass                      │
└──────────────────────────────────┬──────────────────────────────────┘
                                   │
                                   ▼
┌─────────────────────────────────────────────────────────────────────┐
│  Step 5: Placeholder Filtering                                       │
│  _filter_placeholder_anchors() removes anchors named:                │
│  "NEW", "Misc", "Other", "Unknown", "General", "TBD", "N/A"         │
│  Tickets assigned only to removed anchors → become unassigned        │
└──────────────────────────────────┬──────────────────────────────────┘
                                   │
                                   ▼
┌─────────────────────────────────────────────────────────────────────┐
│  Step 6: Semantic Consolidation                                      │
│  _build_consolidation_prompt() → merges fragmented anchors           │
│  Rules:                                                              │
│    • Merge ONLY when same root cause AND same resolution approach    │
│    • Do NOT merge different operational areas                        │
│    • Under-merging is safer than over-merging                        │
│  Validation: merge_map integrity check, ID preservation               │
│  Global consolidation: final cross-chunk pass over all anchors       │
└──────────────────────────────────┬──────────────────────────────────┘
                                   │
                                   ▼
┌─────────────────────────────────────────────────────────────────────┐
│  Step 7: Second-Pass Review (needs_review tickets)                   │
│  _run_second_pass() with relaxed rules:                              │
│    • More inclusive matching (exact failure type match not required)  │
│    • Can create small clusters (2-3 tickets)                         │
│    • "RARE" label only as absolute last resort (<5% target)          │
│  Result: Resolved assignments + still-unassigned tickets             │
└──────────────────────────────────┬──────────────────────────────────┘
                                   │
                                   ▼
┌─────────────────────────────────────────────────────────────────────┐
│  Step 8: Reconciliation & Integrity Check                            │
│  • Ensure every input ticket appears in assignments OR unassigned    │
│  • Validate all anchor_id references are valid (A001 format)         │
│  • Check rationale references match assigned anchors                 │
│  • Fill missing rationale with synthesized text                      │
│  • Deduplicate assignments by ticket                                 │
└──────────────────────────────────┬──────────────────────────────────┘
                                   │
                                   ▼
┌─────────────────────────────────────────────────────────────────────┐
│  Output:                                                             │
│    • anchors       — list[dict] with anchor_id, name,                │
│                      problem_pattern, resolution_pattern              │
│    • assignments   — list[dict] with incident_id, anchor_ids,        │
│                      rationale                                        │
│    • unassigned    — list[dict] with incident_id, reason             │
│    • validation_report — integrity check results                     │
│    • stats         — batch count, timing, anchor/ticket counts       │
└─────────────────────────────────────────────────────────────────────┘
```

#### Anchor Budget Decay Formula

The system uses a decaying budget to prevent anchor proliferation:

| Batch # | New Anchors Allowed (initial=15, power=0.50) |
|---|---|
| 1 | Up to 20 (seed batch) |
| 2 | 11 |
| 5 | 7 |
| 10 | 5 |
| 22 | 4 |

**Total Anchor Cap Formula:**
```
cap = first_batch_limit + ceil(growth_factor × total_batches^0.60)
```

| Total Tickets | Approximate Cap |
|---|---|
| 100 | ~34 |
| 543 | ~62 |
| 1000 | ~85 |
| 3000 | ~157 |

---

## The Two Pipelines — Detailed Execution

### Pipeline 1: Direct Incident-to-KO (`incident_to_ko`)

**Orchestrator:** `excel_csv_integration._run_direct_incident_pipeline()`

This pipeline processes each incident independently — no clustering step.

#### Flow

```
Excel/CSV File
     │
     ▼
Phase 1: process_ticket_file()
     │ (normalization, dedup, column detection)
     ▼
For each normalized ticket (concurrency: 25 via asyncio.Semaphore):
     │
     ├─→ LLM Call: Generate 1 KO (DirectIncidentKOList schema)
     │     • System: "You are a KO author for an IT service desk"
     │     • User: incident_id + title + ticket_text (800 chars max)
     │     • Output: short_description, long_description, symptoms,
     │               causes, resolution_note (400+ words), AET,
     │               mermaidDiagram, quality scores
     │     • Retries: 5 attempts with exponential backoff
     │     • Rate limit handling: 30/60/90/120s backoff
     │
     ▼
Batch DOCX Generation (single pass):
     │ create_individual_word_documents()
     │ Avoids concurrent file writes for mermaid PNGs
     ▼
Output: Individual .docx files per incident
```

#### When to Use
- Small ticket volumes where per-incident detail matters
- Tickets that are heterogeneous (no common failure patterns)
- When clustering overhead is unnecessary
- Selected via GUI: `processing_mode = "incident_to_ko"`

---

### Pipeline 2: Cluster-to-KO (`cluster_to_ko`)

**Orchestrator:** `excel_csv_integration._run_cluster_pipeline()` → `cluster_ko_bridge.run_cluster_ko_pipeline()`

This pipeline groups similar tickets into clusters, extracts topics per cluster, and generates one KO per topic.

#### Flow

```
Excel/CSV File
     │
     ▼
Phase 1: process_ticket_file()
     │ (normalization, dedup, column detection)
     │
     ▼
Phase 2: cluster_tickets_anchor_based()
     │ (LLM-powered batched clustering)
     │ Output: anchors, assignments, unassigned
     │
     ▼
Phase 3: run_cluster_ko_pipeline()
     │
     ├─→ Step 3.1: Build anchor → ticket map
     │     build_anchor_ticket_map(assignments, normalized_tickets)
     │     Each ticket may appear in multiple anchors (multi-label)
     │
     ├─→ Step 3.2: Apply cluster threshold
     │     Clusters below threshold are ignored
     │     Dynamic threshold: min(100, max(3, 3 + 7.6×(log₁₀(n/200))^0.5))
     │     Custom threshold: user-specified integer (via GUI)
     │
     ├─→ Step 3.3: Generate topics per anchor (synchronous LLM)
     │     generate_topics_for_anchor(anchor, tickets, llm)
     │     Dynamic topic count:
     │       0-15 tickets  → 1 topic
     │       16-40         → 2 topics
     │       41-80         → 3 topics
     │       81-200        → 4 topics
     │       201-500       → 5 topics
     │       500+          → 6 topics
     │     Output: [{topic_name, summary, ticket_ids}]
     │
     ├─→ Step 3.4: Generate KO per topic (async LLM)
     │     generate_ko_for_topic(topic_name, summary, tickets, anchor, llm)
     │     LLM produces: TicketKOList schema
     │       • resolution_note: 400+ words
     │       • mermaidDiagram: flowchart TD syntax
     │       • Quality scores: Relevancy, Clarity, Completeness, Conciseness
     │     Sources section: Lists all contributing ticket IDs
     │
     ├─→ Step 3.5: DOCX Generation
     │     create_individual_word_documents(ko_articles, output_folder)
     │     Includes: header image, mermaid diagrams (PNG via mmdc),
     │              markdown rendering, page borders
     │
     ▼
Output: DOCX files (one per topic across all clusters)
```

#### Cluster Threshold Behavior

| Total Tickets | Dynamic Threshold |
|---|---|
| ≤ 300 | 3 |
| 301 – 600 | 4 |
| 601 – 1000 | 5 |
| 1001+ | 6 |

Clusters with fewer tickets than the threshold are **ignored** (not processed into KOs).

#### When to Use
- Large ticket volumes with recurring patterns
- When consolidating many similar incidents into single KO articles
- Default mode (backward compatible)
- Selected via GUI: `processing_mode = "cluster_to_ko"` or unset

---

## Pipeline Routing Logic

The routing between pipelines is handled by `excel_csv_integration.process_excel_csv_tickets()`:

```python
# Decision tree:
if excel_csv_settings is None or not enabled:
    → cluster_to_ko (backward compatibility)
elif processing_mode == "incident_to_ko":
    → Pipeline 1 (Direct)
else:
    → Pipeline 2 (Cluster)  # default
```

Both pipelines share Phase 1 (ticket parsing). The divergence occurs after normalization:
- **Pipeline 1** skips Phase 2 entirely and sends each ticket directly to the LLM.
- **Pipeline 2** runs Phase 2 (clustering) then Phase 3 (topic extraction + KO generation).

---

## LLM Factory (`llm_factory/`)

Abstraction layer for multi-cloud LLM provider support:

| File | Provider |
|---|---|
| `azureai_factory.py` | Azure OpenAI / Azure AI |
| `aws_factory.py` | AWS Bedrock |
| `google_factory.py` | Google Vertex AI |
| `openai_genengine_factory.py` | OpenAI / GenEngine |
| `bayer_factory.py` | Custom Bayer endpoint |
| `base.py` | Base exceptions (`ModelNotFoundException`) |

**Usage:**
```python
from llm_factory import get_llm_provider
llm = get_llm_provider("azureai", config=config, tenant_name="Default")
```

---

## Document Pipeline (Non-Excel Flow)

**Entry Points:** `standalone_ko_generator.py` (batch) / `topic_wise_ko_v2_opt.py` (FastAPI server)

Handles unstructured documents:

| Input Type | Processing |
|---|---|
| PDF | `process_pdf()` — text extraction + OCR fallback |
| DOCX/DOC | `read_docx()` — native text extraction |
| PPTX | `extract_text_from_pptx()` — slide-by-slide |
| Images (PNG/JPG) | `get_text_from_image()` — OCR (Azure/Tesseract/Florence) |
| Video (MP4/AVI) | `get_audio_from_video()` → Whisper transcription + screenshots |

**Flow:**
1. Document ingestion and format detection
2. Text extraction (OCR for images/scans)
3. Context splitting (RecursiveCharacterTextSplitter)
4. Topic extraction (LLM: extract N topics from document)
5. Per-topic KO generation (LLM: structured output)
6. Similarity deduplication (TF-IDF + cosine similarity)
7. DOCX output generation

---

## Configuration Management

### Per-Tenant Configuration

Each tenant has a dedicated configuration file: `config/{ACCOUNT_ID}/config.properties`

**Example: `config/DEMO/config.properties`**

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

[ExcelCSV]
enabled=true
processing_mode=cluster_to_ko
threshold_mode=dynamic
custom_threshold=5
```

### Common Configuration

**`config/CommonConfig.properties`** — Shared tool paths

```ini
[Path]
LibreOffice=/usr/bin/soffice
mmdcLocation=/usr/local/bin/mmdc
pytesseract.path=/usr/bin/tesseract
whisper.model.path=
puppeteer.path=
```

### Prompt Templates

**`config/prompts.yaml`** — Centralized prompt definitions

```yaml
video_screenshot_prompt: |
  Extract key timestamps from video transcript...

query_guidance_prompt: |
  The user is specifically interested in: {queries}...
```

---

## Output Format

Each generated KO article is a DOCX file containing:

| Section | Content |
|---|---|
| Header | Company logo/image (configurable) |
| Short Description | Brief KO title (10-15 words) |
| Long Description | Detailed description (50-60 words) |
| Symptoms | Observable signs of the problem |
| Causes | Underlying root causes |
| Resolution Note | Step-by-step resolution (400-800+ words) |
| AET | Estimated resolution time (minutes) |
| Resolution Summary | Success message for support engineers |
| Mermaid Diagram | Flowchart visualization (rendered to PNG via mmdc) |
| Quality Scores | Relevancy, Clarity, Completeness, Conciseness (0-100) |
| Sources | List of contributing ticket IDs / source file |

---

## Configuration Reference



---

## Dependencies

Key libraries (from `requirements.txt`):

| Library | Purpose |
|---|---|
| `langchain`, `langchain-core` | LLM orchestration and structured output |
| `pandas` | DataFrame manipulation for Excel/CSV |
| `openpyxl`, `xlrd` | Excel file reading |
| `pydantic` | Data validation and model schemas |
| `rapidfuzz` | Fuzzy string matching for column detection |
| `python-docx` | DOCX document generation |
| `tiktoken` | Token counting for context management |
| `scikit-learn` | TF-IDF vectorization and cosine similarity |
| `PyYAML` | Prompt template loading |
| `Pillow` | Image processing |
| `faster-whisper` | Audio transcription (optional) |
| `uvicorn`, `fastapi` | REST API server (topic_wise_ko_v2_opt) |

---

## Execution Modes

| Mode | Command | Description |
|---|---|---|
| **FastAPI Server** | `python topic_wise_ko_v2_opt.py` | Main production REST API (port 8000) |
| **Uvicorn** | `uvicorn topic_wise_ko_v2_opt:app --host 0.0.0.0 --port 8000` | Production server with auto-reload |
| **Docker** | `docker-compose up` | Containerized deployment |

---

## Error Handling & Resilience

- **LLM Retries**: All LLM calls use exponential backoff (3-5 attempts)
- **Rate Limit Detection**: Specific handling for HTTP 429 / quota errors (30-120s backoff)
- **Encoding Fallbacks**: CSV reader tries 4 encodings before failing
- **Graceful Degradation**: Missing optional components (Whisper, Mermaid, Tesseract) are detected and skipped
- **Integrity Validation**: Post-clustering validation ensures no tickets are lost, no invalid references exist
- **Placeholder Filtering**: Prevents LLM-generated garbage anchors from entering the taxonomy

---

## Summary of Data Flow

```
Input File (.xlsx / .xls / .csv / .pdf / .docx / .pptx / image / video)
    │
    ├── [Excel/CSV detected] ──→ process_excel_csv_tickets()
    │       │
    │       ├── Phase 1: Ticket Normalization
    │       │       reader → column_detector → normalizer → deduplicator
    │       │
    │       ├── [incident_to_ko] ──→ Direct LLM per ticket ──→ DOCX
    │       │
    │       └── [cluster_to_ko] ──→ Phase 2: Anchor Clustering
    │                                   │
    │                                   └──→ Phase 3: Topic → KO → DOCX
    │
    └── [Document detected] ──→ standalone_ko_generator / topic_wise_ko
            │
            ├── Text Extraction (OCR / Whisper / Native)
            ├── Topic Discovery (LLM)
            ├── Per-Topic KO Generation (LLM)
            └── DOCX Output
```


---

## API Usage Examples

### Authentication

All API requests require the `X-Account-ID` header:

```bash
curl -H "X-Account-ID: DEMO" http://localhost:8000/get-topics
```

### 1. Extract Topics from Documents

```bash
curl -X POST "http://localhost:8000/get-topics" \
  -H "X-Account-ID: DEMO" \
  -F "files=@document1.pdf" \
  -F "files=@document2.docx" \
  -F "model_name=azureai" \
  -F "ocr_method=azureai" \
  -F "lang=en" \
  -F "prompt=Extract technical troubleshooting topics from these documents"

# Response:
{
  "Topics": [
    "Database Connection Timeout Resolution",
    "Application Server Memory Leak Diagnosis",
    "User Authentication Failure Troubleshooting"
  ],
  "session_id": "a1b2c3d4e5f6"
}
```

### 2. Regenerate Topics from Existing Session

```bash
curl -X POST "http://localhost:8000/regen-topics" \
  -H "X-Account-ID: DEMO" \
  -H "Content-Type: application/json" \
  -d '{
    "session_id": "a1b2c3d4e5f6",
    "model_name": "azureai",
    "lang": "en",
    "prompt": "Focus on performance and scalability issues",
    "queries": "Emphasize error handling patterns"
  }'
```

### 3. Generate KO Articles

```bash
curl -X POST "http://localhost:8000/extract-ko" \
  -H "X-Account-ID: DEMO" \
  -H "Content-Type: application/json" \
  -d '{
    "session_id": "a1b2c3d4e5f6",
    "topics": [
      "Database Connection Timeout Resolution",
      "Application Server Memory Leak Diagnosis"
    ],
    "model_name": "azureai",
    "lang": "en",
    "prompt": "Generate comprehensive KO articles with step-by-step resolution procedures"
  }' \
  --output ko_articles.zip

# ZIP contents:
# - document1.docx
# - document2.docx
# - combined.json
# - mermaid/diagram1.mmd
# - mermaid/diagram2.mmd
```

### 4. Clean Up Session Data

```bash
curl -X POST "http://localhost:8000/delete-records" \
  -H "X-Account-ID: DEMO" \
  -F "session_id=a1b2c3d4e5f6"

# Response:
{
  "message": "Deleted successfully `a1b2c3d4e5f6`"
}
```

### 5. Process Excel/CSV Ticket File

Excel/CSV files are automatically detected and routed through `excel_csv_integration.py`:

```bash
curl -X POST "http://localhost:8000/get-topics" \
  -H "X-Account-ID: DEMO" \
  -F "files=@incident_export.xlsx" \
  -F "model_name=azureai" \
  -F "lang=en" \
  -F "prompt=Generate KO articles from support tickets"

# Routing behavior:
# - If config has processing_mode=incident_to_ko → 1 ticket = 1 KO
# - If config has processing_mode=cluster_to_ko → clustering pipeline
# - Default: cluster_to_ko (backward compatible)
```

---

## Docker Deployment

### Dockerfile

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

### docker-compose.yml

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
      - ./uploads:/app/uploads
      - ./output_folder:/app/output_folder
    environment:
      - LIBREOFFICE_PATH=/usr/bin/soffice
      - MMDC_PATH=/usr/local/bin/mmdc
      - TESSERACT_PATH=/usr/bin/tesseract
```

### Build and Run

```bash
# Build image
docker-compose build

# Run service
docker-compose up -d

# View logs
docker-compose logs -f

# Stop service
docker-compose down
```

---

## Monitoring and Troubleshooting

### Health Check

```bash
# Check service status
curl http://localhost:8000/docs

# Expected: 200 OK with Swagger UI
```

### Logs

Per-tenant logs are written to `logs/{ACCOUNT_ID}/app.log`:

```bash
# View logs for DEMO tenant
tail -f logs/DEMO/app.log

# Log format:
# 2024-01-15 10:23:45 - a1b2c3d4e5 - /get-topics - INFO - Processing file: document.pdf
```

### Common Issues

**1. LibreOffice conversion fails**
- Verify LibreOffice is installed: `soffice --version`
- Check path in `config/CommonConfig.properties`
- Ensure file permissions allow execution

**2. Mermaid diagrams not rendering**
- Verify mmdc is installed: `mmdc --version`
- Check Node.js version: `node --version` (requires 18+)
- For Docker: ensure Puppeteer dependencies are installed

**3. Out of memory errors**
- Reduce concurrent processing limits in config
- Increase Docker memory allocation
- Lower `imageprocessingcount` value

**4. LLM rate limits**
- Adjust `tries` and `sleeptime` in tenant config
- Reduce concurrent workers (semaphore limits in code)
- Use exponential backoff (already implemented)

**5. Clustering produces too many/too few clusters**
- Adjust `threshold_mode` to `custom` in Excel/CSV settings
- Set `custom_threshold` to desired minimum cluster size
- Review anchor budget decay parameters in `cluster_engine.py`

---

## Performance Tuning

### Concurrency Settings

**Document Pipeline (topic_wise_ko_v2_opt.py):**
- `_image_analysis_semaphore`: 10 (OCR concurrency)
- `n_parallel_process`: 4 (general parallel tasks)

**Ticket Pipeline (excel_csv_integration.py):**
- `_KO_SEMAPHORE`: 25 (KO generation concurrency)
- `_TOPIC_SEMAPHORE`: 5 (topic generation concurrency)

**Cluster Pipeline (cluster_ko_bridge.py):**
- `_TOPIC_SEMAPHORE`: 5 (topic extraction per cluster)
- `_KO_SEMAPHORE`: 12 (KO generation per topic)

### Token Optimization

- Adjust `document_context_size` in tenant config (default: 5000)
- Tune chunk overlap in RecursiveCharacterTextSplitter (default: 300)
- Use smaller LLM models for non-critical tasks

### Caching Strategy

- **Context files**: `context/{session_id}.json` — reusable across /regen-topics
- **Lookup files**: `lookup/{session_id}.json` — chunk_id → text mapping
- **Markdown files**: `output_folder/{session_id}/*.md` — processed document text

---

## Security Best Practices

### API Key Management

- Store API keys in environment variables
- Use secrets management (AWS Secrets Manager, Azure Key Vault)
- Rotate keys regularly
- Never commit keys to version control

### File Upload Security

- Validate file types and sizes before processing
- Scan uploads for malware (antivirus integration)
- Isolate processing in containers (Docker)
- Clean up temp files after processing

### Network Security

- Use HTTPS/TLS in production
- Implement rate limiting (API gateway)
- Add authentication middleware (JWT tokens)
- Restrict access to /docs endpoint in production

### Multi-tenancy Isolation

- Each tenant has isolated config (`config/{ACCOUNT_ID}/`)
- Logs are separated per tenant (`logs/{ACCOUNT_ID}/`)
- Session data is unique per tenant (session_id namespacing)

---

## Project Structure Summary

```
DOC_2_KO_V2_OptimizedV6/
├── topic_wise_ko_v2_opt.py          # Main FastAPI server
├── excel_csv_integration.py         # Excel/CSV pipeline router
├── cluster_ko_bridge.py             # Phase 3: Cluster → KO generation
├── json_to_docx_new.py              # DOCX generator
│
├── process_excel/                   # Ticket processing engine
│   ├── __init__.py
│   ├── _pipeline.py                 # Phase 1: Normalization
│   ├── cluster_engine.py            # Phase 2: Clustering
│   ├── reader.py, column_detector.py, normalizer.py, ...
│
├── llm_factory/                     # LLM provider abstraction
│   ├── azureai_factory.py, aws_factory.py, google_factory.py, ...
│
├── API_/                            # Document processing APIs
│   ├── sama_updated.py              # PDF/DOCX/PPTX processing
│   ├── ProcessVideo.py              # Video transcription
│   ├── florence.py, googlevision.py, caludeocr.py, ...
│
├── utils/                           # KO structure utilities
│   ├── base_structure.py, extended_structure.py
│   ├── ko_generators.py, ko_orchestrator.py
│   ├── subprocess_utils.py
│
├── config/                          # Configuration
│   ├── CommonConfig.properties      # Tool paths
│   ├── prompts.yaml                 # Prompt templates
│   ├── DEMO/config.properties       # Per-tenant config
│
├── Prompt/                          # Legacy prompt files
│   ├── incident_prompt.txt
│   ├── service_request_prompt.txt
│   ├── Topics_prompt.txt
│
├── logs/                            # Per-tenant logs (runtime)
├── uploads/                         # Uploaded files (runtime)
├── temp_uploads/                    # Temporary staging (runtime)
├── output_folder/                   # Generated KO documents (runtime)
│
├── docs/                            # Documentation
│   └── PROJECT_DOCUMENTATION.md     # This file
│
├── requirements.txt                 # Python dependencies
├── Dockerfile                       # Docker image definition
├── docker-compose.yml               # Docker Compose configuration
├── README.md                        # Quick start guide
└── QUICKSTART.md                    # User guide
```

---

## For Planning Agents

This project documentation provides comprehensive context for:

1. **System Architecture** — Multi-tenant FastAPI service with document and ticket pipelines
2. **Data Flow** — Phase 1 (parse) → Phase 2 (cluster) → Phase 3 (KO generation)
3. **Code Organization** — Modular structure with clear separation of concerns
4. **Configuration** — Per-tenant settings, prompt templates, tool paths
5. **API Contracts** — REST endpoints, request/response schemas, authentication
6. **Deployment** — Docker, uvicorn, production considerations
7. **Performance** — Concurrency controls, token optimization, caching
8. **Security** — Multi-tenancy isolation, API key management, file upload safety

**Key Files to Review for Planning:**
- `topic_wise_ko_v2_opt.py` — Main server logic, endpoints, middleware
- `excel_csv_integration.py` — Pipeline routing logic
- `cluster_ko_bridge.py` — Phase 3 KO generation flow
- `process_excel/_pipeline.py` — Phase 1 ticket normalization
- `process_excel/cluster_engine.py` — Phase 2 anchor-based clustering
- `json_to_docx_new.py` — DOCX generation with mermaid diagrams
- `llm_factory/` — LLM provider abstraction

**External Dependencies:**
- LibreOffice — .doc to .docx conversion
- Mermaid CLI (mmdc) — Flowchart diagram rendering
- Tesseract OCR — Image text extraction (optional)
- FFmpeg — Video processing (optional)
- Faster-Whisper — Audio transcription (optional)

**Testing Strategy:**
- Unit tests: Individual module testing (reader, normalizer, deduplicator)
- Integration tests: End-to-end pipeline execution
- Load tests: Concurrent request handling, rate limit behavior
- Validation tests: Output quality, integrity checks, schema validation
