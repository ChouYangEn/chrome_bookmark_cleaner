"""Bookmark -> feature vector (Agent C).

Feature blocks (concatenated, columns named in ``feature_names``):

* one block per schema dimension: multi-hot over the dimension's categories,
  scaled by ``weight / sqrt(len(categories))`` so dimensions with many
  categories don't dominate. Multi-valued dims (JSON list) set several bits,
  each scaled by an extra ``1/sqrt(m)`` so the block norm stays comparable.
  Values that are not a known category are ignored; untagged -> zeros.
* optional folder block: multi-hot over every prefix of the folder path
  ("Bar", "Bar/Dev", "Bar/Dev/Python"), L2-normalised, x ``folder_weight``.
  Prefixes give sibling folders partial similarity.
* optional embedding block: LLM embedding of "title url folder",
  L2-normalised, x ``embed_weight``. Skipped if the client returns None.
"""
from __future__ import annotations

import json
import math

import numpy as np

_EMBED_CACHE: dict[str, list[float]] = {}


def parse_values(raw) -> list[str]:
    """Tag value -> list of category names (handles JSON-list strings)."""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return [str(v) for v in raw if v not in (None, "")]
    s = str(raw).strip()
    if not s:
        return []
    if s.startswith("["):
        try:
            v = json.loads(s)
            if isinstance(v, list):
                return [str(x) for x in v if x not in (None, "")]
        except ValueError:
            pass
    return [s]


def _tag_value(tag):
    """Accept either {value: ...} dicts (tags.get_tags format) or bare values."""
    if isinstance(tag, dict):
        return tag.get("value")
    return tag


def folder_prefixes(folder: str | None) -> list[str]:
    parts = [p for p in (folder or "").split("/") if p.strip()]
    return ["/".join(parts[: i + 1]) for i in range(len(parts))]


def _row_get(row, key):
    try:
        return row[key]
    except (KeyError, IndexError):
        return None


def build_matrix(rows, tags, schema, use_embeddings=False, client=None, *,
                 dims=None, weights=None, include_folder=False,
                 folder_weight=0.7, embed_weight=0.7, info=None):
    """Build the feature matrix.

    rows    : iterable of mappings with at least id, url, title, folder
    tags    : {bookmark_id: {dim_key: {"value": ...} | value}}
    schema  : schema dict (dimensions with key/categories/weight)
    dims    : optional list of dim keys to include (default: all)
    weights : optional {dim_key: weight} overrides
    info    : optional dict filled with diagnostics (e.g. "embeddings": bool)

    Returns (X: np.ndarray [n, f], bookmark_ids: list[int], feature_names: list[str]).
    """
    rows = list(rows)
    ids = [int(_row_get(r, "id")) for r in rows]
    n = len(rows)
    weights = weights or {}
    info = info if info is not None else {}
    blocks: list[np.ndarray] = []
    names: list[str] = []

    for d in schema.get("dimensions", []):
        key = d["key"]
        if dims is not None and key not in dims:
            continue
        cats = [c["name"] for c in d.get("categories", [])]
        if not cats:
            continue
        w = float(weights.get(key, d.get("weight", 1.0)) or 0.0)
        if w <= 0:
            continue
        index = {c: i for i, c in enumerate(cats)}
        scale = w / math.sqrt(len(cats))
        B = np.zeros((n, len(cats)))
        for r, bid in enumerate(ids):
            vals = [v for v in parse_values(_tag_value((tags.get(bid) or {}).get(key)))
                    if v in index]
            if not vals:
                continue
            vals = list(dict.fromkeys(vals))
            s = scale / math.sqrt(len(vals))
            for v in vals:
                B[r, index[v]] = s
        blocks.append(B)
        names.extend(f"{key}={c}" for c in cats)
    info["n_tag_features"] = len(names)

    if include_folder:
        vocab: dict[str, int] = {}
        per_row = []
        for r in rows:
            pref = folder_prefixes(_row_get(r, "folder"))
            per_row.append(pref)
            for p in pref:
                vocab.setdefault(p, len(vocab))
        if vocab:
            B = np.zeros((n, len(vocab)))
            for i, pref in enumerate(per_row):
                for p in pref:
                    B[i, vocab[p]] = 1.0
            norms = np.linalg.norm(B, axis=1, keepdims=True)
            norms[norms == 0] = 1.0
            blocks.append(B / norms * folder_weight)
            names.extend(f"folder={p}" for p in vocab)

    info["embeddings"] = False
    if use_embeddings and client is not None and n:
        E = _embed(rows, client, info)
        if E is not None:
            norms = np.linalg.norm(E, axis=1, keepdims=True)
            norms[norms == 0] = 1.0
            blocks.append(E / norms * embed_weight)
            names.extend(f"emb{i}" for i in range(E.shape[1]))
            info["embeddings"] = True

    X = np.hstack(blocks) if blocks else np.zeros((n, 0))
    return X, ids, names


def embed_text(row) -> str:
    return " ".join(str(_row_get(row, k) or "") for k in ("title", "url", "folder")).strip()


def _embed(rows, client, info):
    texts = [embed_text(r) for r in rows]
    missing = list(dict.fromkeys(t for t in texts if t not in _EMBED_CACHE))
    try:
        for i in range(0, len(missing), 64):
            chunk = missing[i:i + 64]
            vecs = client.embed(chunk)
            if vecs is None or len(vecs) != len(chunk):
                info["embed_error"] = "此 LLM 後端不支援 embedding"
                return None
            for t, v in zip(chunk, vecs):
                _EMBED_CACHE[t] = list(v)
    except Exception as e:  # network errors etc. -> just skip embeddings
        info["embed_error"] = f"embedding 失敗：{e}"
        return None
    vecs = [_EMBED_CACHE[t] for t in texts]
    dim = len(vecs[0]) if vecs else 0
    if not dim or any(len(v) != dim for v in vecs):
        info["embed_error"] = "embedding 維度不一致"
        return None
    return np.asarray(vecs, dtype=float)
