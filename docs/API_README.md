# doc2ko_api

Stateless FastAPI surface over the existing DOC2KO pipelines.

## Routes

| Route | Body | Returns |
|---|---|---|
| `POST /parsing` | multipart `file=` (xlsx/xls/csv) | JSON: `normalized_tickets`, `clustering_input`, `rejected_rows`, `stats`, `column_mapping`, `ko_evaluation` |
| `POST /clustering` | JSON from `/parsing` (+ optional `model_name`, `batch_size`) | JSON: `anchors`, `assignments`, `unassigned`, `validation_report`, `stats` + `normalized_tickets` passthrough |
| `POST /ko_generation` | JSON from `/clustering` (+ optional `mode`, `model_name`, `cluster_threshold`, `lang`) | JSON: `mode`, `ko_articles`, `file_paths`, `stats`, `note` |
| `POST /run` | file(s) **or** JSON tickets | ZIP of DOCX (file in) or JSON (JSON in) |
| `GET /health` | — | `{"status":"ok"}` |

Every route requires `X-Account-ID: <tenant>` matching a directory under `config/<tenant>/config.properties`.

## Install + run

```bash
pip install fastapi uvicorn python-multipart pyyaml pydantic
uvicorn doc2ko_api:app --host 0.0.0.0 --port 8000
```

Optional: set `DOC2KO_ROOT=/path/to/project` if the API isn't launched from the project root.

## Behaviour notes

- **Mode resolution.** `cluster_to_ko` is the default; the legacy `[ExcelCSV]` tenant section does not exist (it was a frontend-only GUI arg), so the only way to override is via the request body.
- **incident_to_ko** generates DOCX per ticket but does not return KO JSON content. The response carries the resulting `file_paths` plus a `note` explaining the limitation. Use `/run` if you want those files zipped.
- **Phase-3 plumbing.** `run_cluster_ko_pipeline` is async and is called via `asyncio.run(...)`. It receives the full Phase-1 + Phase-2 dicts (`phase1_result`, `phase2_result`), the resolved LLM, an output folder, the friendly language name, tenant header image, source filename, a per-tenant file logger, and the optional `cluster_threshold`.
- **Per-tenant logger.** `logs/<account>/app.log` is created on demand and is what gets passed into the async pipelines.
- **Bundled tools.** At startup, `bootstrap_common_config()` fills in blank `pytesseract.path` and `whisper.model.path` keys in `config/CommonConfig.properties` so that `API_/sama_updated.py` and `API_/ProcessVideo.py` pick up `./Tesseract-OCR/tesseract(.exe)` and `./faster-whisper-base/` automatically. `TESSDATA_PREFIX` is also exported when a sibling `tessdata/` folder exists.
- **Tenant config.** The known sections we read at runtime are `[SupporetedModels]`, `[Tries]`, `[Constant]`, `[Lang]`, `[GUI]` and `[KeyVault]` (used by `llm_factory` directly).

## Layout

```
doc2ko_api/
├── __init__.py          # re-exports `app`
├── api_schemas.py       # Pydantic request/response models
├── api_deps.py          # X-Account-ID, tenant config, LLM factory, bootstrap
├── api_runner.py        # Phase wrappers + end-to-end orchestration
├── api_doc_pipeline.py  # PDF/DOCX/PPTX/img/audio/video → KO orchestrator
├── api_service.py       # FastAPI app + routes + lifespan
└── README.md
```

## curl examples

```bash
# 1) Parse
curl -F file=@tickets.xlsx -H 'X-Account-ID: acme' \
     http://localhost:8000/parsing

# 2) Cluster (feed Phase-1 output)
curl -H 'Content-Type: application/json' -H 'X-Account-ID: acme' \
     -d @phase1.json http://localhost:8000/clustering

# 3) Generate KOs (feed Phase-2 output)
curl -H 'Content-Type: application/json' -H 'X-Account-ID: acme' \
     -d @phase2.json http://localhost:8000/ko_generation

# 4) End-to-end with files → ZIP
curl -H 'X-Account-ID: acme' -F files=@tickets.xlsx -F files=@design.pdf \
     -F mode=cluster_to_ko -o doc2ko_output.zip \
     http://localhost:8000/run

# 5) End-to-end with JSON → JSON
curl -H 'Content-Type: application/json' -H 'X-Account-ID: acme' \
     -d '{"normalized_tickets": [...], "mode": "cluster_to_ko"}' \
     http://localhost:8000/run
```

## Things to verify in your tree

- `utils.base_structure` (or `utils.extended_structure`) exports `TopicList` and `ListKo`. If they live under a different path, update `_load_schemas()` in `api_doc_pipeline.py`.
- The document text-extraction helpers in `API_.sama_updated` / `API_.ProcessVideo` accept a single path argument and return a string. If yours have extra required args, adjust `_extract_text()` in `api_doc_pipeline.py` (the only place that touches them).
- The video pipeline here skips `get_images_stamps_from_video` + `create_screenshot` because the KO flow only needs transcript text; turn them back on inside `_extract_text()` if you want screenshots bundled into the output zip.
