"""Pydantic request / response models for the doc2ko_api routes."""
from __future__ import annotations

from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class ProcessingMode(str, Enum):
    cluster_to_ko = "cluster_to_ko"
    incident_to_ko = "incident_to_ko"


# ---------------------------------------------------------------------------
# /parsing
# ---------------------------------------------------------------------------
class ParsingResponse(BaseModel):
    normalized_tickets: List[Dict[str, Any]] = Field(default_factory=list)
    clustering_input: List[Dict[str, Any]] = Field(default_factory=list)
    rejected_rows: List[Dict[str, Any]] = Field(default_factory=list)
    stats: Dict[str, Any] = Field(default_factory=dict)
    column_mapping: Dict[str, Any] = Field(default_factory=dict)
    ko_evaluation: Dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# /clustering
# ---------------------------------------------------------------------------
class ClusteringRequest(BaseModel):
    normalized_tickets: List[Dict[str, Any]]
    model_name: Optional[str] = None
    batch_size: int = 25


class ClusteringResponse(BaseModel):
    anchors: List[Dict[str, Any]] = Field(default_factory=list)
    assignments: List[Dict[str, Any]] = Field(default_factory=list)
    unassigned: List[Dict[str, Any]] = Field(default_factory=list)
    validation_report: Dict[str, Any] = Field(default_factory=dict)
    stats: Dict[str, Any] = Field(default_factory=dict)
    # Passed through so /ko_generation can be called without re-sending Phase 1.
    normalized_tickets: List[Dict[str, Any]] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# /ko_generation
# ---------------------------------------------------------------------------
class KOGenerationRequest(BaseModel):
    normalized_tickets: List[Dict[str, Any]]
    anchors: List[Dict[str, Any]] = Field(default_factory=list)
    assignments: List[Dict[str, Any]] = Field(default_factory=list)
    unassigned: List[Dict[str, Any]] = Field(default_factory=list)
    mode: Optional[ProcessingMode] = None
    model_name: Optional[str] = None
    cluster_threshold: Optional[int] = None
    lang: Optional[str] = None
    source_file: Optional[str] = None


class KOGenerationResponse(BaseModel):
    mode: ProcessingMode
    ko_articles: List[Dict[str, Any]] = Field(default_factory=list)
    # incident_to_ko returns only file paths from the underlying pipeline.
    file_paths: List[str] = Field(default_factory=list)
    stats: Dict[str, Any] = Field(default_factory=dict)
    note: Optional[str] = None


# ---------------------------------------------------------------------------
# /run (JSON-in)
# ---------------------------------------------------------------------------
class RunJsonRequest(BaseModel):
    normalized_tickets: List[Dict[str, Any]]
    mode: Optional[ProcessingMode] = None
    model_name: Optional[str] = None
    cluster_threshold: Optional[int] = None
    lang: Optional[str] = None
    source_file: Optional[str] = None


class RunJsonResponse(BaseModel):
    mode: ProcessingMode
    ko_articles: List[Dict[str, Any]] = Field(default_factory=list)
    file_paths: List[str] = Field(default_factory=list)
    stats: Dict[str, Any] = Field(default_factory=dict)
    note: Optional[str] = None
