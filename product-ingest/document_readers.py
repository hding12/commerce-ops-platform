"""Document readers for product-ingest metadata candidates.

Supported formats (per design/06):
  - .md:   YAML front matter (structured fields) + body text
  - .txt:  body text only
  - .docx: extracted plain text only (no structured fields)

Allowed front matter fields:
  - localized_texts
  - facts
  - channel_hints
  - labels
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

# Front matter fields allowed in .md files (per design/06-原始目录元信息与manifest方案.md)
ALLOWED_FRONT_MATTER_KEYS = frozenset({
    "localized_texts",
    "facts",
    "channel_hints",
    "labels",
})


def _filter_front_matter(
    raw: dict[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """Filter front matter to only allowed keys, return (filtered, warnings).

    Unknown keys are placed in an ``_extra`` sub-dict and a warning is
    emitted for each discarded key.
    """
    filtered: dict[str, Any] = {}
    extra: dict[str, Any] = {}
    warnings: list[str] = []
    for k, v in raw.items():
        if k in ALLOWED_FRONT_MATTER_KEYS:
            filtered[k] = v
        else:
            extra[k] = v
            warnings.append(f"Unknown front matter key '{k}' moved to _extra")
    if extra:
        filtered["_extra"] = extra
    return filtered, warnings


def read_md(path: Path) -> dict[str, Any]:
    """Parse a .md file with optional YAML front matter.

    Returns:
        {
            "format": "md",
            "front_matter": {...} or None,
            "body": "...",
            "errors": [],
            "warnings": [],
        }

    Front matter structure fields are only the allowed set.
    Other keys in the YAML block are NOT passed through as structure fields
    (they are recorded in a "_extra" key if needed).
    """
    result: dict[str, Any] = {
        "format": "md",
        "front_matter": None,
        "body": "",
        "errors": [],
        "warnings": [],
    }

    if path.suffix.lower() != ".md":
        result["errors"].append(f"Not a .md file: {path}")
        return result

    try:
        text = path.read_text(encoding="utf-8")
    except Exception as e:
        result["errors"].append(f"Read error: {e}")
        return result

    # Split front matter: first line must be "---"
    lines = text.split("\n")
    if lines and lines[0].strip() == "---":
        # Find closing "---"
        end_idx = None
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                end_idx = i
                break
        if end_idx is not None:
            fm_text = "\n".join(lines[1:end_idx])
            body_text = "\n".join(lines[end_idx + 1:])
            import yaml
            try:
                fm = yaml.safe_load(fm_text) or {}
                if not isinstance(fm, dict):
                    result["warnings"].append(
                        f"Front matter is not a dict (type={type(fm).__name__})"
                    )
                    fm = {}
                filtered_fm, filter_warnings = _filter_front_matter(fm)
                result["front_matter"] = filtered_fm
                result["warnings"].extend(filter_warnings)
                result["body"] = body_text.strip()
            except yaml.YAMLError as e:
                result["errors"].append(f"YAML parse error: {e}")
                result["body"] = text.strip()
        else:
            # Opening --- found but no closing ---, treat as body
            result["warnings"].append("Opening --- without closing ---, treating as body")
            result["body"] = text.strip()
    else:
        # No front matter
        result["body"] = text.strip()

    return result


def read_txt(path: Path) -> dict[str, Any]:
    """Read a .txt file as body text only.

    Returns:
        {"format": "txt", "body": "...", "errors": [], "warnings": []}
    """
    result: dict[str, Any] = {
        "format": "txt",
        "body": "",
        "errors": [],
        "warnings": [],
    }

    if path.suffix.lower() != ".txt":
        result["errors"].append(f"Not a .txt file: {path}")
        return result

    try:
        result["body"] = path.read_text(encoding="utf-8").strip()
    except Exception as e:
        result["errors"].append(f"Read error: {e}")

    return result


def read_docx(path: Path) -> dict[str, Any]:
    """Extract plain text from a .docx file.

    Only body text is extracted — no structured fields.
    Uses python-docx for extraction.

    Returns:
        {"format": "docx", "body": "...", "errors": [], "warnings": []}
    """
    result: dict[str, Any] = {
        "format": "docx",
        "body": "",
        "errors": [],
        "warnings": [],
    }

    if path.suffix.lower() != ".docx":
        result["errors"].append(f"Not a .docx file: {path}")
        return result

    try:
        from docx import Document
        doc = Document(str(path))
        paragraphs: list[str] = []
        for para in doc.paragraphs:
            text = para.text.strip()
            if text:
                paragraphs.append(text)
        result["body"] = "\n".join(paragraphs)
    except ImportError:
        result["errors"].append("python-docx not installed")
    except Exception as e:
        result["errors"].append(f"docx parse error: {e}")

    return result


# ── Dispatch ──

CANDIDATE_EXTENSIONS = {".md", ".txt", ".docx"}

_READERS = {
    ".md": read_md,
    ".txt": read_txt,
    ".docx": read_docx,
}


def read_candidate(path: Path) -> dict[str, Any]:
    """Dispatch to the correct reader based on file extension.

    Returns the reader's result dict with an added "file" field.
    If the extension is unsupported, returns an error entry.
    """
    ext = path.suffix.lower()
    reader = _READERS.get(ext)
    if reader is None:
        return {
            "file": str(path),
            "format": ext.lstrip(".") if ext else "unknown",
            "body": "",
            "errors": [f"Unsupported format: {ext}"],
            "warnings": [],
        }
    result = reader(path)
    result["file"] = str(path)
    return result


def collect_candidates(scope_path: Path) -> list[dict[str, Any]]:
    """Scan a scope directory for all candidate doc files.

    Returns a list of candidate result dicts, sorted by filename.
    Excludes hidden files and non-candidate extensions.
    """
    candidates: list[dict[str, Any]] = []
    try:
        for entry in sorted(scope_path.iterdir()):
            if not entry.is_file():
                continue
            if entry.name.startswith("."):
                continue
            if entry.suffix.lower() not in CANDIDATE_EXTENSIONS:
                continue
            candidates.append(read_candidate(entry))
    except PermissionError:
        pass
    return candidates
