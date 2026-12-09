"""Perseus Vault plugin: recall-block construction (pure helpers + builder).

Extracted verbatim from the monolith provider and converted to module
functions (explicit ``client``/``ws_args``/``call_timeout`` params). Holds
the FTS keyword-hygiene rules (defect D-1) and the bounded recall builder
used by prefetch()/queue_prefetch().
"""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any, Dict, List

PREFETCH_LIMIT = 6
PREVIEW_CAP = 400

FTS_STOPWORDS = frozenset("""
a al algo algun alguna algunas alguno algunos antes ante aquel aquella aquellas
aquello aquellos asi con como cual cuando de del desde donde el ella ellas ellos
en era eran es esa esas ese eso esos esta estaban este estos estoy fue fueron
fui ha haber hasta hay la las le les lo los me mi mis modo mucho muchos muy mas
mas me nada ni nos nosotros nuestro o os para pero poco por porque que quien
se segun si sin sobre solo su sus tambien te tener ti tiene tienen todo todos
tu tus un una unas uno unos usted ustedes y ya yo
i me my we our you your he she it they this that what when where which who whom
how do does did is are was were be been being have has had will would can could
should shall may might must of in on at to for from with without about into over
under again then once here there all any both each few more most other some such
no nor not only own same so than too very just now
hola adios adi okay ok vale dale hey hola gracias favor oye ups listo
""".split())


def fts_query(text: str) -> str:
    """Normalize a message into an FTS keyword query (defect D-1).

    - lowercase, strip accents and punctuation.
    - drop common function words: OR over them returns the same
      decay-ranked global top-k for every message (noise, not recall)
      and an all-function-word expression can 500 the server preview
      path.
    - keep any token containing a digit (versions, host suffixes).
    - preserve order, deduplicate.

    Returns "" when nothing meaningful remains. Callers MUST skip the
    recall call in that case: an empty normalization is the absence of
    semantic signal, never an empty match expression. This is not
    stemming and not synonym expansion: keyword hygiene only.
    """
    if not text:
        return ""
    norm = unicodedata.normalize("NFKD", text.lower())
    norm = "".join(c for c in norm if not unicodedata.combining(c))
    toks = re.findall(r"[a-z0-9][a-z0-9._-]*", norm)
    kept = [t for t in toks
            if any(ch.isdigit() for ch in t)
            or (t not in FTS_STOPWORDS and len(t) >= 2)]
    return " ".join(dict.fromkeys(kept))


def build_recall_block(client, query: str, ws_args: Dict[str, str],
                      call_timeout: float) -> str:
    items: List[Dict[str, Any]] = []
    seen: set = set()

    fts = fts_query(query)
    if not fts:
        # No semantic signal: no call, no injection (by design).
        return ""

    res = client.call_tool(
        "perseus_vault_recall_when",
        {"context": fts, "limit": 4, **ws_args},
        timeout=call_timeout)
    for it in extract_items(res):
        if it.get("id") not in seen:
            seen.add(it.get("id"))
            items.append(it)

    res = client.call_tool(
        "perseus_vault_recall",
        {"query": fts, "limit": PREFETCH_LIMIT,
         "preview_cap": PREVIEW_CAP, **ws_args},
        timeout=call_timeout)
    if not res.get("ok"):
        # Bounded single retry: the server preview truncation slices
        # body_json by BYTES and panics when the cap lands inside a
        # multi-byte character (open server defect; HTTP 500).
        # Without preview_cap the full body is returned and
        # _item_text truncates locally. Exactly one retry, never a
        # loop.
        res = client.call_tool(
            "perseus_vault_recall",
            {"query": fts, "limit": PREFETCH_LIMIT, **ws_args},
            timeout=call_timeout)
    for it in extract_items(res):
        if it.get("id") not in seen:
            seen.add(it.get("id"))
            items.append(it)

    if not items:
        return ""
    lines = ["## Recalled from Perseus Vault (shared memory)"]
    for it in items[:PREFETCH_LIMIT + 2]:
        text = item_text(it)
        if text:
            lines.append(f"- [{it.get('category', '')}/{it.get('key', '')}] {text}")
    return "\n".join(lines) if len(lines) > 1 else ""


def extract_items(res: Dict[str, Any]) -> List[Dict[str, Any]]:
    if not res.get("ok"):
        return []
    payload = res.get("data")
    if not isinstance(payload, dict):
        try:
            payload = json.loads(res.get("text", "") or "{}")
        except Exception:
            return []
    inner = payload.get("result")
    if isinstance(inner, str):
        try:
            payload = json.loads(inner)
        except Exception:
            return []
    items = payload.get("entities") or payload.get("items") or []
    return items if isinstance(items, list) else []


def item_text(it: Dict[str, Any]) -> str:
    text = it.get("summary") or it.get("content") or it.get("body") or ""
    if isinstance(text, (dict, list)):
        text = json.dumps(text)
    text = str(text).strip().replace("\n", " ")
    return text[:PREVIEW_CAP]
