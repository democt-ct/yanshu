# This module is deprecated and will be removed.
# All online LLM-based recommendation helpers (query expansion, per-paper relevance)
# have been removed in favor of deterministic rules + optional offline enrichment.
# Keep the file minimal to avoid breaking any lingering imports until cleanup is complete.

import json
import re


def _safe_parse_json(text: str):
    """Deprecated: kept only for backward compatibility."""
    if not text:
        return None
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
        text = text.strip()
    try:
        return json.loads(text)
    except Exception:
        return None
