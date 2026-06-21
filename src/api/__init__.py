"""DOC2KO FastAPI service package (src/api).

Run with:
    uvicorn src.api:app --host 0.0.0.0 --port 8000 --workers 4
"""
from .service import app  # re-export for `uvicorn src.api:app`

__all__ = ["app"]
