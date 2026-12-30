"""Guard rich-text spans while repairing a paragraph (#16).

BabelDOC 0.6.4 turns every style run that differs from the paragraph's base
style into a pair of `<style id='N'>` / `</style>` placeholders
(`ILTranslator.get_translate_input`, `disable_rich_text_translate=False`). A
model can keep the number of tags while moving them, so a count check alone
cannot protect a citation: the blue span may end up around translated prose
while the original number loses its colour.

This module keeps two kinds of runs:

* *protected* runs are citation-like text (numbers, bracketed references and
  figure/table/equation markers). Their exact source text must survive inside
  the same span, so a broken citation boundary is detectable.
* *preserved* runs are link-coloured runs or protected runs. They keep their
  style when the one repair pass simplifies the paragraph: only ordinary
  italic/bold/local styles are unwrapped into the paragraph's body style.

The module intentionally works on duck-typed BabelDOC placeholder objects so
it can be copied next to the runner and tested without importing BabelDOC.
"""

from __future__ import annotations

import copy
import re
import unicodedata
from typing import Any, Iterable


_STYLE_TAG_RE = re.compile(r"<style\b[^>]*>|</style\s*>", re.I)
_STYLE_OPEN_RE = re.compile(r"<style id='(?P<id>[^']+)'>", re.I)
_EMPTY_STYLE_RE = re.compile(r"(?P<open><style id='\d+'>)(?P<gap>\s*)</style>")
_PLAIN_STYLE_RE = re.compile(r"(?P<open><style id='\d+'>)(?P<body>[^<>]+)</style>")
_CJK_RE = re.compile(r"[\u3400-\u9fff]")
_NUMBER_RE = re.compile(r"^[\s\[\](){}0-9.,;:!?+\-\u2013\u2014/]+$")
_MARKER_RE = re.compile(
    r"^(?:refs?|references?|figs?|figures?|tables?|tabs?|eqs?|equations?|"
    r"secs?|sections?|chapters?|appendix|算法|图|表|式|第)\.?"
    r"\s*[\[(]?\s*[A-Za-z]?\d[\w.\-\u2013\u2014]*\s*[\])]?(?:\s*[节章])?$",
    re.I,
)


def _compact(text: Any) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(text or "")))


def _span_text(placeholder: Any) -> str:
    composition = getattr(placeholder, "composition", None)
    characters = getattr(composition, "pdf_character", ()) or ()
    return "".join(str(getattr(char, "char_unicode", "") or "") for char in characters)


def _span_instruction(placeholder: Any) -> str:
    composition = getattr(placeholder, "composition", None)
    style = getattr(composition, "pdf_style", None)
    state = getattr(style, "graphic_state", None)
    return str(getattr(state, "passthrough_per_char_instruction", "") or "")


def _rgb_from_instruction(instruction: str) -> tuple[float, float, float] | None:
    """Return the last fill colour in a BabelDOC graphic-state instruction."""
    tokens = str(instruction or "").split()
    colour: tuple[float, float, float] | None = None
    numbers: list[float] = []
    for token in tokens:
        try:
            numbers.append(float(token))
            continue
        except ValueError:
            pass
        operator = token.lower()
        if operator in {"rg", "g", "k"} and numbers:
            if operator == "rg" and len(numbers) >= 3:
                colour = (numbers[-3], numbers[-2], numbers[-1])
            elif operator == "g":
                colour = (numbers[-1], numbers[-1], numbers[-1])
            elif operator == "k" and len(numbers) >= 4:
                cyan, magenta, yellow, black = numbers[-4:]
                colour = (
                    (1.0 - cyan) * (1.0 - black),
                    (1.0 - magenta) * (1.0 - black),
                    (1.0 - yellow) * (1.0 - black),
                )
        numbers = []
    return colour


def is_link_style(instruction: str) -> bool:
    """Whether a style's fill colour is a hyperlink blue rather than body black."""
    colour = _rgb_from_instruction(instruction)
    if colour is None:
        return False
    red, green, blue = colour
    return blue >= 0.55 and blue - max(red, green) >= 0.25


def is_citation_text(text: Any) -> bool:
    """Numbers, bracketed references and figure/table/equation markers."""
    compact = _compact(text)
    if not compact or len(compact) > 40:
        return False
    return bool(_NUMBER_RE.fullmatch(compact) or _MARKER_RE.fullmatch(compact))


def is_protected_span(text: Any, instruction: str = "") -> bool:
    """A link-coloured numeric span whose exact text must stay bound to it.

    Ordinary black numbers (table cells, list indices, page numbers) are not
    citations and must stay translatable; only a blue/number span is forced to
    keep its exact source text. A link span such as "Fig. 6" may legitimately
    become "图 6", so it is preserved during simplification but not forced
    verbatim.
    """
    compact = _compact(text)
    return (
        bool(compact)
        and is_link_style(instruction)
        and bool(_NUMBER_RE.fullmatch(compact))
    )


def is_preserved_span(text: Any, instruction: str = "") -> bool:
    """A span kept while simplifying ordinary local styles."""
    return is_protected_span(text, instruction) or is_link_style(instruction)


def _rich_placeholders(placeholders: Iterable[Any]) -> list[Any]:
    result = []
    for placeholder in placeholders or ():
        if hasattr(placeholder, "left_placeholder") and hasattr(
            placeholder, "right_placeholder"
        ):
            result.append(placeholder)
    return result


def protected_span_specs(placeholders: Iterable[Any]) -> list[dict[str, str]]:
    """Describe citation spans for output validation; empty when none exist."""
    specs: list[dict[str, str]] = []
    for placeholder in _rich_placeholders(placeholders):
        text = _span_text(placeholder)
        if not is_protected_span(text, _span_instruction(placeholder)):
            continue
        specs.append(
            {
                "open": str(getattr(placeholder, "left_placeholder", "") or ""),
                "close": str(getattr(placeholder, "right_placeholder", "") or ""),
                "text": text,
            }
        )
    return specs


def _normalized_span_text(text: str) -> str:
    return _compact(text)


def citation_span_issues(
    output: str, specs: Iterable[dict[str, str]]
) -> list[dict[str, Any]]:
    """Report citation spans whose text changed or now covers ordinary prose."""
    specs_by_open = {
        str(spec.get("open", "")): spec
        for spec in specs or ()
        if str(spec.get("open", ""))
    }
    if not specs_by_open:
        return []
    issues: list[dict[str, Any]] = []
    seen: set[str] = set()
    stack: list[tuple[str, int]] = []
    for match in _STYLE_TAG_RE.finditer(output or ""):
        token = match.group(0)
        if token.lower().startswith("</"):
            if not stack:
                continue
            opening, content_start = stack.pop()
            spec = specs_by_open.get(opening)
            if spec is None:
                continue
            seen.add(opening)
            actual = output[content_start:match.start()]
            if _normalized_span_text(actual) != _normalized_span_text(spec.get("text", "")):
                issues.append(
                    {
                        "token": opening,
                        "reason": "citation_span_changed",
                        "expected": spec.get("text", ""),
                        "actual": actual[:40],
                    }
                )
            elif _CJK_RE.search(actual):
                issues.append(
                    {
                        "token": opening,
                        "reason": "citation_span_changed",
                        "expected": spec.get("text", ""),
                        "actual": actual[:40],
                    }
                )
        else:
            opening = token
            # Preserve the canonical spelling when the source used spacing/case
            # variants that BabelDOC would not restore anyway.
            if opening not in specs_by_open:
                normalized = _STYLE_OPEN_RE.match(opening)
                if normalized is not None:
                    opening = f"<style id='{normalized.group('id')}'>"
            stack.append((opening, match.end()))
    for opening in specs_by_open:
        if opening not in seen:
            issues.append(
                {
                    "token": opening,
                    "reason": "citation_span_missing",
                    "expected": specs_by_open[opening].get("text", ""),
                }
            )
    return issues


def place_continuation_commas(inputs, outputs, body_labels, *, allow_adjacent=True) -> int:
    """Move the leading punctuation of a continuation to the prior prose run.

    A sentence may cross a column *and* a page. In that case only the second
    boundary carries a sibling id. The adjacent-item rule is restricted to
    the main document queue, never a sparse list of repairs.
    """
    by_id = {str(item["id"]): item for item in inputs if "id" in item}
    translated = {
        str(item["id"]): item for item in outputs
        if isinstance(item, dict) and "id" in item and isinstance(item.get("output"), str)
        and not item.get("_ztf_deferred") and not item.get("_ztf_failed")
    }
    moved = 0
    for i, current in enumerate(inputs):
        tail = translated.get(str(current.get("id")))
        if not tail or current.get("layout_label") not in body_labels:
            continue
        match = re.match(
            r"""^\s*(?P<tag><style\s+id=(?:'\d+'|"\d+")>\s*)?(?P<mark>[,，。:：])\s*(?=[\u3400-\u9fff])""",
            tail["output"],
        )
        if not match:
            continue
        mark = {",": "，", ":": "："}.get(match["mark"], match["mark"])
        # A period or colon can move only across a confirmed two-way link.
        # Do not infer this from mere adjacency, or move the wrapper with it.
        linked_only = mark in "。：" or match["tag"]
        if current.get("continued_from") is not None:
            prior = by_id.get(str(current["continued_from"]))
            if not prior or prior.get("fragment_id") != current.get("fragment_id"):
                continue
            if linked_only and (not current.get("fragment_id") or
                                str(prior.get("continues_in")) != str(current.get("id"))):
                continue
        elif (not linked_only and allow_adjacent and i
              and re.match(r"^[a-z]", current.get("input") or "")
              and tail["output"][match.end():].startswith(("并", "但", "而", "且"))):
            prior = inputs[i - 1]
            if current.get("fragment_part") != "first":
                # When a column widens below a portrait there may be no
                # fragment link. Require evidence on both sides in the source.
                if (current.get("fragment_id") or prior.get("fragment_id")
                        or not re.match(r"^(?:for|of|and|but|with|from|through)\s", current["input"])
                        or not re.search(r"[a-z]{3,}\s*$", prior.get("input") or "")):
                    continue
        else:
            continue
        head = translated.get(str(prior.get("id")))
        if not head or head is tail or prior.get("layout_label") not in body_labels:
            continue
        text = head["output"].rstrip()
        if not re.search(r"[\u3400-\u9fff]", text) or text.endswith(tuple("。！？；.!?;")):
            continue
        if mark != "：" and text.endswith(("：", ":")):
            continue
        if mark != "，" and text.endswith(("，", ",", "、")):
            continue
        if not text.endswith(("，", ",", "：", ":")):
            head["output"] = text + mark
        tail["output"] = (match["tag"] or "") + tail["output"][match.end():]
        moved += 1
    return moved


def prune_empty_styles(translate_input: Any) -> Any:
    """Drop backend wrappers around word gaps before counting/sending tokens.

    Some publishers encode each space in its own font. A normal prose line
    then carries dozens of meaningless markup pairs. Only consume exact,
    unique BabelDOC placeholders, keeping whitespace and real styles intact.
    """
    text = getattr(translate_input, "unicode", None)
    if not isinstance(text, str) or not _EMPTY_STYLE_RE.search(text):
        return translate_input
    placeholders = getattr(translate_input, "placeholders", ()) or ()
    reserved = getattr(translate_input, "original_placeholder_tokens", {}) or {}
    removable = {
        obj.left_placeholder for obj in _rich_placeholders(placeholders)
        if obj.right_placeholder == "</style>"
        and obj.left_placeholder not in reserved
        and not _span_text(obj).strip()
        and text.count(obj.left_placeholder) == 1
    }
    removed = set()

    def unwrap(match):
        if match["open"] not in removable:
            return match[0]
        removed.add(match["open"])
        return match["gap"]

    clean = _EMPTY_STYLE_RE.sub(unwrap, text)
    if not removed:
        return translate_input
    result = copy.copy(translate_input)
    result.unicode = clean
    result.placeholders = [p for p in placeholders if getattr(p, "left_placeholder", None) not in removed]
    return result


def _plain_black(instructions: str) -> bool:
    """Accept only explicit, default black fill and stroke, with no other operators."""
    states = {}
    numbers = []
    # BabelDOC may defer materializing the paint instructions until str().
    for token in str(instructions or "").split():
        if token in ("g", "G", "rg", "RG", "k", "K"):
            key = token.lower()
            if len(numbers) != {"g": 1, "rg": 3, "k": 4}[key]:
                return False
            states[token.islower()] = numbers
            numbers = []
        elif re.fullmatch(r"(?:\d+(?:\.\d*)?|\.\d+)", token):
            numbers.append(float(token))
        else:
            return False
    return not numbers and all(c in ([0], [0,0,0], [0,0,0,1]) for c in states.values())


def prune_default_styles(translate_input: Any) -> Any:
    """Drop wrappers that reselect the paragraph face, size and black ink.

    A link can leave a sequence of colour operators ending in black on the
    *next* run. Keep the link and all actual formatting. Preserve the original
    input for rollback and do not renumber the remaining placeholders.
    """
    text = getattr(translate_input, "unicode", None)
    base = getattr(translate_input, "base_style", None)
    font = getattr(base, "font_id", None)
    size = getattr(base, "font_size", None)
    if not text or not font or not size or "<style " not in text:
        return translate_input
    state = getattr(base, "graphic_state", None)
    if not _plain_black(getattr(state, "passthrough_per_char_instruction", "") or ""):
        return translate_input
    reserved = getattr(translate_input, "original_placeholder_tokens", {}) or {}
    candidates = {}
    for p in _rich_placeholders(translate_input.placeholders):
        style = getattr(p.composition, "pdf_style", None)
        value = _span_text(p)
        if (getattr(style, "font_id", None) == font
                and abs((getattr(style, "font_size", 0) or 0) - size) < .01
                and p.right_placeholder == "</style>" and p.left_placeholder not in reserved
                and value.strip() and not is_citation_text(value)
                and _plain_black(_span_instruction(p)) and text.count(p.left_placeholder) == 1):
            candidates[p.left_placeholder] = _compact(value)
    if not candidates:
        return translate_input
    removed = set()

    def unwrap(match):
        if candidates.get(match["open"]) != _compact(match["body"]):
            return match[0]
        removed.add(match["open"])
        return match["body"]

    clean = _PLAIN_STYLE_RE.sub(unwrap, text)
    if not removed:
        return translate_input
    result = copy.copy(translate_input)
    result.unicode = clean
    result.placeholders = [p for p in translate_input.placeholders if getattr(p, "left_placeholder", None) not in removed]
    return result


def simplify_rich_text_source(
    source: str, placeholders: Iterable[Any]
) -> tuple[str, list[Any], dict[str, int]]:
    """Unwrap ordinary local styles, keeping citation and formula spans.

    Returns the simplified text, the placeholders that remain (formula
    placeholders and preserved rich-text spans), and a small report.
    """
    placeholders = list(placeholders or ())
    rich_by_open = {
        str(getattr(placeholder, "left_placeholder", "") or ""): placeholder
        for placeholder in _rich_placeholders(placeholders)
    }
    kept_rich: set[int] = set()
    parts: list[str] = []
    stack: list[bool] = []
    position = 0
    removed = 0
    kept = 0
    for match in _STYLE_TAG_RE.finditer(source or ""):
        token = match.group(0)
        parts.append(source[position:match.start()])
        position = match.end()
        if token.lower().startswith("</"):
            if stack:
                keep = stack.pop()
            else:
                keep = True
            if keep:
                kept += 1
                parts.append(token)
            else:
                removed += 1
            continue
        placeholder = rich_by_open.get(token)
        keep = True
        if placeholder is not None:
            keep = is_preserved_span(
                _span_text(placeholder), _span_instruction(placeholder)
            )
            if keep:
                kept_rich.add(id(placeholder))
        stack.append(keep)
        if keep:
            kept += 1
            parts.append(token)
        else:
            removed += 1
    parts.append(source[position:])
    kept_placeholders = [
        placeholder
        for placeholder in placeholders
        if id(placeholder) in kept_rich
        or not (
            hasattr(placeholder, "left_placeholder")
            and hasattr(placeholder, "right_placeholder")
        )
    ]
    return "".join(parts), kept_placeholders, {
        "removed_style_tags": removed,
        "kept_style_tags": kept,
        "kept_placeholders": len(kept_placeholders),
    }


def style_related_issue(checks: Any) -> bool:
    """Whether a failed main-pass output may improve with simplified styles."""
    if not isinstance(checks, dict):
        return False
    if checks.get("apply_error") or checks.get("restore_failed"):
        return True
    issues = checks.get("placeholder_issues") or []
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        reason = str(issue.get("reason", ""))
        token = str(issue.get("token", "")).strip().lower()
        if reason in {
            "citation_span_changed",
            "citation_span_missing",
            "unexpected_style_tag",
            "unsupported_style_opener",
            "formula_nesting_changed",
        }:
            return True
        if token.startswith("<style") or token.startswith("</style"):
            return True
    return False
