# SPDX-License-Identifier: MIT
"""Output budgets.

Pure logic. The point of code mode is that only what the program chooses to
return reaches the model, so the runtime caps what comes back and always says
when it cut something and by how much. A silent cut would let a model reason
over half a value as if it were whole.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Tuple


def _marker(dropped: int) -> str:
    return "\n[... %d chars dropped ...]\n" % dropped


def truncate_text(text: str, budget: int, keep: str = "head") -> Tuple[str, int]:
    """Cut ``text`` to about ``budget`` characters. Returns (text, dropped).

    ``keep="head"`` keeps the start; ``keep="both"`` keeps a quarter from the
    start and the rest from the end, because the end of a log is usually where
    the failure is. The marker is added on top of the budget, so the output is
    at most ``budget`` plus one short marker.
    """
    budget = max(0, int(budget))
    if len(text) <= budget:
        return text, 0
    dropped = len(text) - budget
    if keep == "both":
        head = budget // 4
        tail = budget - head
        return text[:head] + _marker(dropped) + (text[len(text) - tail :] if tail else ""), dropped
    return text[:budget] + _marker(dropped), dropped


def budget_result(value: Any, budget: int) -> Tuple[Any, bool, int]:
    """Return (shown, truncated, total_chars) for a result value.

    Under budget the value passes through untouched. Over budget the caller
    gets a string preview flagged as truncated: for lists and dicts with a
    reasonable budget (>= 80 chars), complete leading items/entries are
    shown cleanly instead of cutting JSON mid-token.
    """
    budget = max(0, int(budget))
    text = json.dumps(value, ensure_ascii=True)
    total = len(text)
    if total <= budget:
        return value, False, total
    if budget >= 80:
        if isinstance(value, list) and value:
            kept: List[str] = []
            used = 2  # []
            for item in value:
                chunk = json.dumps(item, ensure_ascii=True)
                sep = 2 if kept else 0
                if used + sep + len(chunk) > budget:
                    break
                kept.append(chunk)
                used += sep + len(chunk)
            if kept:
                body = "[" + ", ".join(kept) + "]"
                note = "\n[... %d of %d items shown; %d chars dropped ...]\n" % (len(kept), len(value), total - len(body))
                return body + note, True, total
        elif isinstance(value, dict) and value:
            kept_kv: List[str] = []
            used = 2  # {}
            for k, v in value.items():
                k_json = json.dumps(str(k), ensure_ascii=True)
                v_json = json.dumps(v, ensure_ascii=True)
                if len(v_json) > budget // 2:
                    v_json = json.dumps({"$shape": shape_of(v, depth=2, keys=8)}, ensure_ascii=True)
                entry = "%s: %s" % (k_json, v_json)
                sep = 2 if kept_kv else 0
                if used + sep + len(entry) > budget:
                    break
                kept_kv.append(entry)
                used += sep + len(entry)
            if kept_kv:
                body = "{" + ", ".join(kept_kv) + "}"
                note = "\n[... %d of %d keys shown; %d chars dropped ...]\n" % (len(kept_kv), len(value), total - len(body))
                return body + note, True, total
    preview, _ = truncate_text(text, budget, keep="head")
    return preview, True, total


def shape_of(value: Any, depth: int = 3, keys: int = 12) -> Any:
    """The structure of a value without its content: keys, types and sizes.

    The same function the sandbox offers as ``shape()``. The host uses it to
    say what is in a value it will not print in full: a result over the
    budget, the variables of a program that failed.
    """
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str[%d]" % len(value)
    if isinstance(value, dict):
        if depth <= 0:
            return "dict[%d keys]" % len(value)
        out = {}
        for name in list(value)[: max(1, int(keys))]:
            out[str(name)] = shape_of(value[name], depth - 1, keys)
        if len(value) > len(out):
            out["..."] = "+%d keys" % (len(value) - len(out))
        return out
    if isinstance(value, (list, tuple)):
        if not value:
            return "list[0]"
        if depth <= 0:
            return "list[%d]" % len(value)
        return {"list": len(value), "of": shape_of(value[0], depth - 1, keys)}
    return type(value).__name__


class BoundedLog:
    """Collects log text in bounded memory: the first ``head`` characters and
    the last ``tail`` characters, with a count of what fell out between."""

    def __init__(self, budget: int) -> None:
        budget = max(0, int(budget))
        self._head_cap = budget // 4
        self._tail_cap = budget - self._head_cap
        self._head: List[str] = []
        self._head_len = 0
        self._tail: List[str] = []
        self._tail_len = 0
        self.total = 0

    def add(self, text: str) -> None:
        self.total += len(text)
        room = self._head_cap - self._head_len
        if room > 0:
            self._head.append(text[:room])
            self._head_len += len(text[:room])
            text = text[room:]
        if not text or self._tail_cap <= 0:
            return
        self._tail.append(text)
        self._tail_len += len(text)
        # Drop whole chunks from the left, then trim the first one, so a flood
        # of small writes cannot grow the list without bound.
        while self._tail and self._tail_len - len(self._tail[0]) >= self._tail_cap:
            self._tail_len -= len(self._tail.pop(0))
        if self._tail_len > self._tail_cap:
            excess = self._tail_len - self._tail_cap
            self._tail[0] = self._tail[0][excess:]
            self._tail_len -= excess

    @property
    def dropped(self) -> int:
        return self.total - self._head_len - self._tail_len

    def render(self) -> str:
        head = "".join(self._head)
        tail = "".join(self._tail)
        return head + (_marker(self.dropped) if self.dropped else "") + tail


def _columnarize_list(items: Any, min_rows: int) -> Tuple[Any, bool]:
    if not isinstance(items, list) or len(items) < min_rows:
        return items, False
    first = items[0]
    if not isinstance(first, dict) or len(first) < 2:
        return items, False
    cols = list(first.keys())
    col_set = set(cols)
    if not all(isinstance(row, dict) and len(row) == len(cols) and set(row.keys()) == col_set for row in items[1:]):
        return items, False
    cand = {"$cols": cols, "$rows": [[row[c] for c in cols] for row in items]}
    raw_len = len(json.dumps(items, ensure_ascii=True, separators=(",", ":")))
    comp_len = len(json.dumps(cand, ensure_ascii=True, separators=(",", ":")))
    if comp_len < raw_len:
        return cand, True
    return items, False


def columnarize(value: Any, min_rows: int = 3) -> Tuple[Any, bool]:
    """Losslessly convert homogeneous lists of dicts into ``{"$cols": ..., "$rows": ...}``
    when doing so produces fewer JSON bytes. Returns ``(value, changed)``."""
    if isinstance(value, list):
        return _columnarize_list(value, min_rows)
    if isinstance(value, dict):
        if "$cols" in value and "$rows" in value:
            return value, False
        changed = False
        out: Dict[Any, Any] = {}
        for k, v in value.items():
            if isinstance(v, list):
                nv, c = _columnarize_list(v, min_rows)
                out[k] = nv
                if c:
                    changed = True
            else:
                out[k] = v
        return (out, True) if changed else (value, False)
    return value, False
