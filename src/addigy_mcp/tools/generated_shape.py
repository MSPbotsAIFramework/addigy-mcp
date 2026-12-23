"""Paging text for generated Addigy list tools: how to fetch the next page, and what to do when a page is cut."""
import json
from typing import Any

from . import generated as G


def _paging(op: dict, kw: dict) -> str | None:
    """Name the paging fields the call can use (they live in the JSON body or the query string)."""
    body = kw.get("body") if isinstance(kw.get("body"), dict) else {}
    names = {p["py"] for p in op["params"]}
    if "page" in body or "per_page" in body or {"page", "per_page"} & names:
        cur = int(body.get("page") or kw.get("page") or 1)
        return f"page={cur + 1} (keep per_page the same)"
    if "skip" in body or "limit" in body or {"skip", "limit"} & names:
        lim = int(body.get("limit") or kw.get("limit") or 0)
        skip = int(body.get("skip") or kw.get("skip") or 0)
        return f"skip={skip + lim} (keep limit the same)" if lim else None
    return None


def shape(op: dict, kw: dict, data: Any) -> str | None:
    if op["cls"] not in ("read", "restricted_read"):
        return None
    out = json.loads(G.render(data))
    if not isinstance(out, dict):
        out = {"items": out} if isinstance(out, list) else None
    if out is None:
        return None
    rows = data if isinstance(data, list) else next((v for v in data.values() if isinstance(v, list)), None) if isinstance(data, dict) else None
    cut = out.get("truncated") is True and "partial" in out or (isinstance(rows, list) and len(rows) > G.MAX_ITEMS)
    nxt = _paging(op, kw)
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
