"""Paging text for generated Addigy list tools: how to fetch the next page, and what to do when a page is cut."""
import json
import re
from typing import Any

from . import generated as G


def _int(v: Any, default: int = 0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _paging(op: dict, kw: dict) -> tuple[str, frozenset] | None:
    """The next-page instruction and the paging parameter names it uses (they live in the JSON body or the query string)."""
    body = kw.get("body") if isinstance(kw.get("body"), dict) else {}
    names = {p["py"] for p in op["params"]}
    bdesc = (op.get("body") or {}).get("desc") or ""
    names |= {w for w in ("page", "per_page", "limit", "skip") if re.search(rf"\b{w}\b", bdesc)}
    if "page" in body or "per_page" in body or {"page", "per_page"} & names:
        cur = _int(body.get("page") or kw.get("page"), 1) or 1
        return f"page={cur + 1} (keep per_page the same)", frozenset(("per_page", "page"))
    if "page" in names and "limit" in names:
        cur = _int(kw.get("page"), 1) or 1
        return f"page={cur + 1} (keep limit the same)", frozenset(("limit", "page"))
    if "skip" in body or "limit" in body or {"skip", "limit"} & names:
        lim = _int(body.get("limit") or kw.get("limit"))
        skip = _int(body.get("skip") or kw.get("skip"))
        return (f"skip={skip + lim} (keep limit the same)", frozenset(("limit", "skip"))) if lim else None
    return None


def shape(op: dict, kw: dict, data: Any) -> str | None:
    if op["cls"] not in ("read", "restricted_read"):
        return None
    params = frozenset(q["py"] for q in op["params"]) | frozenset(kw.get("body") or ()) if isinstance(kw.get("body"), dict) else frozenset(q["py"] for q in op["params"])
    strict = op["name"] not in G.SECRET_TOOLS
    if strict and isinstance(data, dict) and isinstance(data.get("raw_response"), str) and G.DROP_PATTERN.search(data["raw_response"]):
        return json.dumps({"raw_response": "[omitted: this answer is not JSON and may contain passwords, keys or tokens, so it is not returned]"})
    paged = _paging(op, kw)
    nxt = paged[0] if paged else None
    if paged:
        params = params | paged[1]
    out = json.loads(G.render(data, params, strict=strict))
    if not isinstance(out, dict):
        out = {"items": out} if isinstance(out, list) else None
    if out is None:
        return None
    rows = data if isinstance(data, list) else next((v for v in data.values() if isinstance(v, list)), None) if isinstance(data, dict) else None
    cut = out.get("truncated") is True and "partial" in out or (isinstance(rows, list) and len(rows) > G.MAX_ITEMS)
    notes = []
    if cut:
        notes.append("This answer was cut to fit, so rows are missing. Repeat the same call (same page or skip) with a smaller "
                     "per_page or limit, for example 25, to see every row" + (f"; after that continue with {nxt}." if nxt else "."))
    elif nxt and isinstance(rows, list) and rows:
        notes.append(f"If there are more rows, repeat the same call with {nxt}.")
    if not notes:
        return None
    out["paging"] = " ".join(notes)
    return json.dumps(out, ensure_ascii=False, separators=(",", ":"))
