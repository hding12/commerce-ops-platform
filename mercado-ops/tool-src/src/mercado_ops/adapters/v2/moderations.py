"""Bounded scalar projection of Mercado's official moderation response."""

from __future__ import annotations

from html.parser import HTMLParser
from typing import Any

from ._clean import utc_now

MAX_MODERATIONS = 5
MAX_EVIDENCES = 5
MAX_REASON_LENGTH = 2000
MAX_EVIDENCE_TEXT_LENGTH = 500


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _plain_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    parser = _TextExtractor()
    parser.feed(value[:20000])
    parser.close()
    return " ".join(" ".join(parser.parts).split())


def observed_moderation_values(records: list[Any]) -> dict[str, str | int]:
    """Flatten moderation records to bounded, scalar snapshot keys."""
    now = utc_now().isoformat()
    values: dict[str, str | int] = {
        "moderation.query_status": "succeeded",
        "moderation.observed_at": now,
        "moderation.is_stale": 0,
        "moderation.count": min(len(records), MAX_MODERATIONS),
    }
    for index, record in enumerate(records[:MAX_MODERATIONS]):
        if not isinstance(record, dict):
            raise ValueError("malformed moderation record")
        prefix = f"moderation.{index}."
        for field, source in (("code", "name"), ("id", "id"), ("date_created", "date_created")):
            item = record.get(source)
            if isinstance(item, (str, int)) and not isinstance(item, bool):
                values[prefix + field] = str(item)[:2000]
        wording_values: dict[str, list[str]] = {"REASON": [], "REMEDY": []}
        wordings = record.get("wordings", [])
        if not isinstance(wordings, list):
            raise ValueError("malformed moderation wording")
        for wording in wordings[:100]:
            if not isinstance(wording, dict):
                raise ValueError("malformed moderation wording")
            kind = wording.get("type")
            text = wording.get("value")
            if not isinstance(kind, str) or not isinstance(text, str):
                raise ValueError("malformed moderation wording")
            if kind in wording_values:
                cleaned = _plain_text(text)
                if cleaned:
                    wording_values[kind].append(cleaned)
        for kind, field in (("REASON", "reason"), ("REMEDY", "remedy")):
            joined = " ".join(wording_values[kind])
            if joined:
                values[prefix + field] = joined[:MAX_REASON_LENGTH]

        evidences = record.get("evidences")
        if evidences is None:
            evidences = record.get("evidence", [])
        if isinstance(evidences, dict):
            evidences = [evidences]
        if not isinstance(evidences, list):
            raise ValueError("malformed moderation evidence")
        values[prefix + "evidence_count"] = min(len(evidences), MAX_EVIDENCES)
        for evidence_index, evidence in enumerate(evidences[:MAX_EVIDENCES]):
            if not isinstance(evidence, dict):
                raise ValueError("malformed moderation evidence record")
            evidence_prefix = prefix + f"evidence.{evidence_index}."
            section = evidence.get("section_name")
            text = evidence.get("text_matched")
            if isinstance(section, str):
                values[evidence_prefix + "section"] = _plain_text(section)[:MAX_EVIDENCE_TEXT_LENGTH]
            if isinstance(text, str):
                values[evidence_prefix + "text"] = _plain_text(text)[:MAX_EVIDENCE_TEXT_LENGTH]
    return values


def failed_moderation_values(error_code: str) -> dict[str, str | int]:
    return {
        "moderation.query_status": "failed",
        "moderation.error_code": error_code,
        "moderation.queried_at": utc_now().isoformat(),
        "moderation.count": 0,
        "moderation.is_stale": 0,
    }
