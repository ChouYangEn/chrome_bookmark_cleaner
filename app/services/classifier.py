"""Build LLM prompts for a schema dimension, call the LLM, parse its answer."""
import json
import re

SYSTEM_PROMPT = ("你是書籤分類助手。只根據提供的資訊與分類標準作答，"
                 "只輸出一個 JSON 物件，不要任何其他文字。")


def _cat_names(dimension):
    return [c["name"] for c in dimension.get("categories", [])]


def build_prompt(dimension, bookmark, page_summary=None) -> str:
    """bookmark: mapping with title/url/folder (sqlite Row or dict)."""
    def g(k):
        try:
            v = bookmark[k]
        except (KeyError, IndexError):
            v = None
        return (v or "").strip() if isinstance(v, str) else (v or "")

    multi = bool(dimension.get("multi"))
    if page_summary is None:
        page_summary = g("page_summary") or None
    lines = [f"問題：{dimension['question']}"]
    if dimension.get("description"):
        lines.append(f"整體判斷準則：{dimension['description']}")
    lines.append("")
    lines.append("可選分類（名稱: 判斷標準）：")
    for c in dimension.get("categories", []):
        crit = (c.get("criteria") or "").strip()
        lines.append(f"- {c['name']}: {crit}" if crit else f"- {c['name']}")
    lines.append("")
    lines.append("書籤資訊：")
    lines.append(f"標題：{g('title') or '(無)'}")
    lines.append(f"網址：{g('url')}")
    if g("folder"):
        lines.append(f"資料夾：{g('folder')}（使用者自己放的資料夾，是很強的線索）")
    if page_summary:
        lines.append(f"網頁摘要：{str(page_summary)[:800]}")
    lines.append("")
    if multi:
        lines.append("可以選擇一個或多個符合的分類。")
        lines.append('請只輸出 JSON：{"value": ["分類名稱", ...], "confidence": 0到1之間的數字}')
    else:
        lines.append("請只選擇一個最符合的分類。")
        lines.append('請只輸出 JSON：{"value": "分類名稱", "confidence": 0到1之間的數字}')
    lines.append("分類名稱必須完全使用上面列出的名稱。")
    return "\n".join(lines)


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", str(s)).casefold()


def match_category(raw, names):
    """Fuzzy-match a raw string to one of names; None if unknown/ambiguous."""
    if raw is None:
        return None
    raw = str(raw).strip().strip("\"'「」『』`").strip()
    if not raw:
        return None
    if raw in names:
        return raw
    n = _norm(raw)
    for name in names:
        if _norm(name) == n:
            return name
    # substring either way; prefer the longest matching name, reject ties
    cands = [name for name in names if _norm(name) and (_norm(name) in n or n in _norm(name))]
    if not cands:
        return None
    cands.sort(key=lambda x: len(_norm(x)), reverse=True)
    if len(cands) > 1 and len(_norm(cands[0])) == len(_norm(cands[1])):
        return None
    return cands[0]


def _extract_json(text: str):
    """Find the first JSON object in text (handles ```json fences and junk)."""
    if not text:
        return None
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    candidates = []
    for m in re.finditer(r"```(?:json)?\s*(.*?)```", text, flags=re.S):
        candidates.append(m.group(1))
    candidates.append(text)
    for chunk in candidates:
        start = chunk.find("{")
        while start != -1:
            depth = 0
            in_str = False
            esc = False
            for i in range(start, len(chunk)):
                ch = chunk[i]
                if in_str:
                    if esc:
                        esc = False
                    elif ch == "\\":
                        esc = True
                    elif ch == '"':
                        in_str = False
                elif ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        frag = chunk[start:i + 1]
                        for attempt in (frag, frag.replace("'", '"')):
                            try:
                                obj = json.loads(attempt)
                                if isinstance(obj, dict):
                                    return obj
                            except ValueError:
                                pass
                        break
            start = chunk.find("{", start + 1)
    return None


def parse_answer(text, dimension):
    """Return (value, confidence). value is a category name, or a list of names
    for multi dimensions. (None, None) when nothing valid can be extracted."""
    names = _cat_names(dimension)
    multi = bool(dimension.get("multi"))
    obj = _extract_json(text or "")
    conf = None
    if obj is not None:
        raw = obj.get("value", obj.get("category", obj.get("answer")))
        c = obj.get("confidence")
        try:
            conf = max(0.0, min(1.0, float(c))) if c is not None else None
        except (TypeError, ValueError):
            conf = None
    else:
        raw = (text or "").strip()
        if not raw:
            return None, None
        # bare answer: try the whole text, then each line
        if not multi:
            v = match_category(raw, names)
            if v is None:
                for line in raw.splitlines():
                    v = match_category(line, names)
                    if v:
                        break
            return (v, None) if v else (None, None)
        raw = re.split(r"[,，、\n]", raw)

    if multi:
        items = raw if isinstance(raw, list) else ([] if raw is None else re.split(r"[,，、]", str(raw)))
        out = []
        for it in items:
            v = match_category(it, names)
            if v and v not in out:
                out.append(v)
        if not out:
            return None, None
        out.sort(key=names.index)
        return out, conf
    if isinstance(raw, list):
        raw = raw[0] if raw else None
    v = match_category(raw, names)
    if v is None:
        return None, None
    return v, conf


def classify(client, dimension, bookmark, page_summary=None, *, raise_errors=False):
    """Ask the LLM. Returns (value, confidence) or (None, None).
    LLM errors propagate when raise_errors=True (used by the job runner)."""
    from app.llm.base import LLMError
    prompt = build_prompt(dimension, bookmark, page_summary)
    try:
        # No max_tokens here: the client uses its source's setting (default 8192) because
        # thinking models spend 1500-3500 tokens before answering (INTEGRATION_GUIDE 2.2).
        text = client.complete(prompt, system=SYSTEM_PROMPT, temperature=0.0)
    except LLMError:
        if raise_errors:
            raise
        return None, None
    return parse_answer(text, dimension)
