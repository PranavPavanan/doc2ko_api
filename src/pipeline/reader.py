from __future__ import annotations

from pathlib import Path

import pandas as pd


def read_excel_sheets(file_path: str) -> dict[str, pd.DataFrame]:
    """Read all sheets from an Excel file and preserve sheet names."""
    path = Path(file_path)
    if not path.exists():
        raise ValueError(f"Excel file does not exist: {file_path}")

    try:
        ext = path.suffix.lower()
        engine = "xlrd" if ext == ".xls" else "openpyxl"
        sheets = pd.read_excel(path, sheet_name=None, dtype=str, engine=engine)
        if not sheets:
            return {}
        return {name: df.dropna(how="all") for name, df in sheets.items()}
    except Exception as exc:
        raise ValueError(f"Unable to read Excel file '{file_path}': {exc}") from exc


def read_csv_sheet(file_path: str) -> tuple[str, pd.DataFrame]:
    """Read a CSV and return it as a synthetic single-sheet dataset."""
    path = Path(file_path)
    sheet_name = path.stem or "Sheet1"
    return sheet_name, read_csv(file_path)


def read_excel(file_path: str) -> pd.DataFrame:
    """Read all sheets from an Excel file and return one raw DataFrame."""
    sheets = read_excel_sheets(file_path)
    if not sheets:
        return pd.DataFrame()
    df = pd.concat(sheets.values(), ignore_index=True)
    return df.dropna(how="all")


def read_csv(file_path: str) -> pd.DataFrame:
    """Read CSV using fallback encodings and return one raw DataFrame."""
    path = Path(file_path)
    if not path.exists():
        raise ValueError(f"CSV file does not exist: {file_path}")

    encodings = ["utf-8-sig", "utf-8", "latin-1", "cp1252"]
    last_error: Exception | None = None

    for encoding in encodings:
        try:
            df = pd.read_csv(path, dtype=str, encoding=encoding)
            return df.dropna(how="all")
        except Exception as exc:
            last_error = exc

    raise ValueError(
        f"Unable to read CSV file '{file_path}' with supported encodings: {last_error}"
    )
