from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Ticket(BaseModel):
    model_config = ConfigDict(extra="ignore")

    incident_id: str
    generated_id: bool = False
    title: str = ""
    description: str = ""
    application: str = ""
    environment: str = ""
    category: str = ""
    status: str = ""
    assignment_group: str = ""
    resolution: str = ""
    correct_ko: str = ""
    wrong_ko: str = ""
    correct_ko_text: str = ""
    wrong_ko_text: str = ""
    ticket_text: str
    source_file: str = ""
    source_sheet: str = ""
    source_row: int = 0
    normalization_confidence: Literal["high", "medium", "low"] = "low"
    normalization_notes: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _support_legacy_field_names(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data

        normalized = dict(data)
        if "title" not in normalized and "short_desc" in normalized:
            normalized["title"] = normalized.get("short_desc")
        if "description" not in normalized and "long_desc" in normalized:
            normalized["description"] = normalized.get("long_desc")

        for field_name in [
            "title",
            "description",
            "application",
            "environment",
            "category",
            "status",
            "assignment_group",
            "resolution",
            "correct_ko",
            "wrong_ko",
            "correct_ko_text",
            "wrong_ko_text",
            "source_file",
            "source_sheet",
        ]:
            value = normalized.get(field_name)
            if value is None:
                normalized[field_name] = ""

        if normalized.get("source_row") is None:
            normalized["source_row"] = 0

        if normalized.get("normalization_notes") is None:
            normalized["normalization_notes"] = []

        return normalized

    @property
    def short_desc(self) -> str:
        return self.title

    @property
    def long_desc(self) -> str:
        return self.description


class ColumnMapping(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    incident_id: Optional[str] = None
    title: Optional[str] = Field(default=None, alias="short_desc")
    description: Optional[str] = Field(default=None, alias="long_desc")
    application: Optional[str] = None
    environment: Optional[str] = None
    category: Optional[str] = None
    status: Optional[str] = None
    assignment_group: Optional[str] = None
    resolution: Optional[str] = None
    correct_ko: Optional[str] = None
    wrong_ko: Optional[str] = None
    correct_ko_text: Optional[str] = None
    wrong_ko_text: Optional[str] = None
    fallback_concat: bool = False

    @property
    def short_desc(self) -> Optional[str]:
        # Backward-compatible alias used by existing processing code and tests.
        return self.title

    @property
    def long_desc(self) -> Optional[str]:
        # Backward-compatible alias used by existing processing code and tests.
        return self.description
