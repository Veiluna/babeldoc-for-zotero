"""Preserve text positions and copy/search mappings in generated PDFs."""

from __future__ import annotations

from bisect import bisect_left
import logging
import re
import struct
import unicodedata
from functools import wraps
from itertools import groupby, pairwise
from typing import Any


def subset_pdf_worker(pdf_path, output_path):
    """Spawn target for BabelDOC 0.6.4. No translator imports in this process."""
    try:
        import pymupdf

        with pymupdf.open(pdf_path) as doc:
            doc.subset_fonts(fallback=False)
            doc.save(output_path)
    except Exception:
        # Only the exit code goes back to the parent. It retains the
        # original PDF, timeout and existing recovery path.
        raise SystemExit(1) from None


def save_pdf_worker(pdf_path, output_path, garbage=1, deflate=True, clean=True,
                    deflate_fonts=True, linear=False):
    """Isolate cleaning and compression without reloading the translation stack."""
    try:
        import pymupdf

        with pymupdf.open(pdf_path) as doc:
            doc.save(output_path, garbage=garbage, deflate=deflate, clean=clean,
                     deflate_fonts=deflate_fonts, linear=linear)
    except Exception:
        raise SystemExit(1) from None


# Only the horizontal, absolute-position glyph packets emitted by BabelDOC's
# page writer. The font, size and optional colour instructions must match
# byte for byte. A separate Tm and Tj remain for every glyph.
_GLYPH_PACKET = re.compile(
    rb"^(q (?:(?P<paint>[\w/.+ -]{1,256})\n)?BT /[\w.+-]+ [\d.]+ Tf )"
    rb"1 0 0 1 -?\d+\.\d+ -?\d+\.\d+ Tm <(?:[0-9A-F]{2}){1,4}> Tj ET Q \n",
    re.MULTILINE,
)
_OTHER_CONTENT = re.compile(rb"[()%]|(?<!\S)(?:BI|Tr)(?!\S)")
_OPAQUE_STATE = re.compile(r"<<(?:/(?:Type/ExtGState|SA (?:true|false)|OPM [01]|SM [\d.]+|"
                           r"CA 1|ca 1|BM/Normal)\s*)+>>")
_COLOR_STATE = re.compile(rb"(?:(?:-?[\d.]+ |/[A-Za-z0-9_]+ |(?:[gGkKi]|rg|RG|cs|CS|gs|scn|SCN) )+)")


def _can_group_paint(paint, page):
    if not paint or re.fullmatch(rb"[0-9.gGkKrR -]+",paint):
        return True
    if page is None or not _COLOR_STATE.fullmatch(paint.rstrip()+b" "):
        return False
    for name in re.findall(rb"/(\w+)\s+gs\b",paint):
        try:
            doc = page.parent
            kind, value = doc.xref_get_key(page.xref, "Resources/ExtGState/"+name.decode("ascii"))
            if kind=="xref":
                value = doc.xref_object(int(value.split()[0]),compressed=True)
            if not _OPAQUE_STATE.fullmatch(value):
                return False
        except (ValueError, RuntimeError, TypeError, AttributeError):
            return False
    return True


def compact_variant_glyphs(stream: bytes, page=None) -> bytes:
    """Share a text object across consecutive glyphs on a generated layer.

    Never run on source PDF streams. Skip literal strings, comments, inline
    images and text rendering modes, including clipping. Keeping the original
    matrices avoids accumulated width errors and preserves selection geometry.
    """
    if not stream or b" Tj ET Q \n" not in stream or _OTHER_CONTENT.search(stream):
        return stream
    result = bytearray()
    cursor = end = 0
    previous = None
    safe = {}
    for match in _GLYPH_PACKET.finditer(stream):
        paint = match["paint"]
        if paint not in safe:
            safe[paint] = _can_group_paint(paint, page)
        if not safe[paint]:
            previous = None
            continue
        if previous == match[1] and end == match.start():
            result.extend(stream[cursor : end - len(b"ET Q \n")])
            cursor = match.end(1)
        previous = match[1]
        end = match.end()
    if not cursor:
        return stream
    result.extend(stream[cursor:])
    return bytes(result)


def compact_written_layer(pdf, number, boundary):
    """Only touch the single, newly allocated content stream of the current page."""
    page = pdf[number]
    refs = page.get_contents()
    if len(refs) == 1 and refs[0] >= boundary:
        data = pdf.xref_stream(refs[0])
        smaller = compact_variant_glyphs(data, page)
        if smaller != data:
            pdf.update_stream(refs[0], smaller)


def install_text_compaction(creator):
    """Apply the same optimization to freshly written mono and split layers.

    Capture the allocation boundary before the writer runs. A source stream,
    a shared resource or a multi-stream page is never eligible.
    """
    original = getattr(creator, "update_page_content_stream", None)
    if original is None or getattr(original, "_ztf_compact", False):
        return

    @wraps(original)
    def compact(self, check_font_exists, page, pdf, translation_config, *args, **kwargs):
        boundary = pdf.xref_length()
        result = original(self, check_font_exists, page, pdf, translation_config, *args, **kwargs)
        compact_written_layer(pdf, page.page_number, boundary)
        return result

    compact._ztf_compact = True
    creator.update_page_content_stream = compact


# TeX extensible fonts often give enlarged delimiters non-standard glyph names.
# Never derive a code from the font's name, a subset glyph id or its appearance.
_PAIRS = {b"paren": b"()", b"bracket": b"[]", b"brace": b"{}"}
_ENTRY = re.compile(
    rb"^\s*dup\s+([0-9]{1,3})\s+/(paren|bracket|brace)(left|right)(?:bigg?|Bigg?)\s+put\s*$",
    re.MULTILINE,
)
_ONE_BYTE = re.compile(rb"\b1\s+begincodespacerange\s+<00>\s+<[fF]{2}>\s+endcodespacerange\b")
_HEX = rb"<([0-9a-fA-F]{2})>"


def complete_delimiters(cmap: bytes, program: bytes) -> bytes:
    """Extend only simple one-byte CMaps with an explicit built-in encoding."""
    if not _ONE_BYTE.search(cmap) or b"usecmap" in cmap or cmap.count(b"endcmap") != 1:
        return cmap
    header = program.partition(b"eexec")[0]
    encoding = re.search(rb"/Encoding\s+256\s+array\b(.*?)\b(?:readonly\s+)?def\b", header, re.S)
    if not encoding:
        return cmap
    possible = {}
    for match in _ENTRY.finditer(encoding[1]):
        index = int(match[1])
        if index > 255 or index in possible:
            return cmap
        possible[index] = _PAIRS[match[2]][int(match[3] == b"right")]
    if not possible:
        return cmap

    occupied = set()
    for block in re.findall(rb"beginbfchar(.*?)endbfchar", cmap, re.S):
        occupied.update(int(code, 16) for code in re.findall(_HEX + rb"\s*<[^>]+>", block))
    for block in re.findall(rb"beginbfrange(.*?)endbfrange", cmap, re.S):
        for lo, hi in re.findall(_HEX + rb"\s*" + _HEX + rb"\s*(?:<[^>]+>|\[[^\]]*\])", block):
            occupied.update(range(int(lo, 16), int(hi, 16) + 1))
    missing = [b"<%02X> <%04X>" % (k, v) for k, v in sorted(possible.items()) if k not in occupied]
    if not missing:
        return cmap
    block = b"%d beginbfchar\n" % len(missing) + b"\n".join(missing) + b"\nendbfchar\n"
    return cmap.replace(b"endcmap", block + b"endcmap")


def complete_font(document, xref: int) -> int:
    if (
        document.xref_get_key(xref, "Subtype")[1] != "/Type1"
        or document.xref_get_key(xref, "Encoding")[0] != "null"
    ):
        return 0
    kind, ref = document.xref_get_key(xref, "ToUnicode")
    program_kind, program = document.xref_get_key(xref, "FontDescriptor/FontFile")
    if kind != "xref" or program_kind != "xref":
        return 0
    original = document.xref_stream(int(ref.split()[0]))
    raw = document.xref_stream(int(program.split()[0]))
    if not original or not raw:
        return 0
    revised = complete_delimiters(original, raw)
    if revised == original:
        return 0
    # The same source CMap can be shared with a differently encoded font.
    target = document.get_new_xref()
    document.update_object(target, "<<>>")
    document.update_stream(target, revised)
    document.xref_set_key(xref, "ToUnicode", f"{target} 0 R")
    inserted = revised[len(original.partition(b"endcmap")[0]) :]
    return int(inserted.split(None, 1)[0])


def repair_document(document) -> int:
    """Run on the final output before its existing save, including nested forms."""
    repaired = 0
    seen = set()
    for page in document:
        for xref, _, subtype, *_ in page.get_fonts():
            if not xref or subtype != "Type1" or xref in seen:
                continue
            seen.add(xref)
            try:
                repaired += complete_font(document, xref)
            except (RuntimeError, ValueError, IndexError, TypeError, KeyError):
                logging.getLogger(__name__).warning("math_text_font_skipped")
    return repaired


def _normalize_cjk_tounicode(data: bytes) -> bytes:
    """Patch single-character destinations in the backend's CMap records.

    Keep unrelated entries (including multi-character destinations) verbatim.
    This deliberately handles bfchar, scalar ranges and array ranges,
    rather than parsing arbitrary source-PDF CMaps.
    """

    def destination(value: bytes) -> bytes:
        # MuPDF also emits five-digit scalar values for supplementary glyphs.
        if len(value) == 5:
            code = int(value, 16)
            if 0x2F800 <= code <= 0x2FA1F:
                return unicodedata.normalize("NFD", chr(code)).encode("utf-16-be").hex().encode()
            return value
        if len(value) % 4:
            return value
        raw = bytes.fromhex(value.decode("ascii"))
        try:
            char = raw.decode("utf-16-be")
        except UnicodeDecodeError:
            return value
        if len(char) == 1 and (0xF900 <= ord(char) <= 0xFAFF or 0x2F800 <= ord(char) <= 0x2FA1F):
            return unicodedata.normalize("NFD", char).encode("utf-16-be").hex().encode()
        return value

    def block(match: re.Match[bytes]) -> bytes:
        kind, body = match.group("kind", "body")
        if kind == b"bfchar":
            changed = re.sub(
                rb"(?m)^(\s*<[0-9a-fA-F]+>\s*)<([0-9a-fA-F]+)>([ \t]*\r?$)",
                lambda entry: entry[1] + b"<" + destination(entry[2]) + b">" + entry[3],
                body,
            )
            return match[0].replace(body, changed, 1)

        def ranges(entry: re.Match[bytes]) -> list[bytes]:
            first, last, value, array = entry.group(1, 2, 3, 4)
            if array is not None:
                changed = re.sub(
                    rb"<([0-9a-fA-F]+)>",
                    lambda item: b"<" + destination(item[1]) + b">",
                    array,
                )
                return [entry[0].replace(array, changed, 1)]
            start, stop = int(first, 16), int(last, 16)
            # Generated Identity-H fonts use two-byte CIDs. Leave other forms alone.
            if len(first) != 4 or len(last) != 4 or (len(value) != 5 and len(value) % 4):
                return [entry[0]]
            base = int(value, 16)
            lines = []
            run = start
            for cid in range(start, stop + 1):
                original = f"{base + cid - start:0{len(value)}x}".encode()
                normalized = destination(original)
                if normalized.lower() == original.lower():
                    continue
                if run < cid:
                    lines.append(f"<{run:04x}><{cid - 1:04x}><{base + run - start:0{len(value)}x}>")
                lines.append(f"<{cid:04x}><{cid:04x}><{normalized.decode('ascii')}>")
                run = cid + 1
            if not lines:
                return [entry[0]]
            if run <= stop:
                lines.append(f"<{run:04x}><{stop:04x}><{base + run - start:0{len(value)}x}>")
            return [line.encode() for line in lines]

        records = []
        changed = False
        cursor = 0
        for entry in re.finditer(
            rb"<([0-9a-fA-F]+)>\s*<([0-9a-fA-F]+)>\s*"
            rb"(?:<([0-9a-fA-F]+)>|(\[(?:\s*<[0-9a-fA-F]+>)*\s*\]))",
            body,
        ):
            # Keep an unsupported block intact instead of dropping its contents.
            if body[cursor : entry.start()].strip():
                return match[0]
            rewritten = ranges(entry)
            records.extend(rewritten)
            changed |= rewritten != [entry[0]]
            cursor = entry.end()
        if not changed or body[cursor:].strip():
            return match[0]
        return b"\n".join(
            str(len(records[offset : offset + 100])).encode()
            + b" beginbfrange\n"
            + b"\n".join(records[offset : offset + 100])
            + b"\nendbfrange"
            for offset in range(0, len(records), 100)
        )

    return re.sub(
        rb"\d+ begin(?P<kind>bfchar|bfrange)\s*\n(?P<body>.*?)end(?P=kind)",
        block,
        data,
        flags=re.S,
    )


def _retained_gids(program: bytes):
    """Read the surviving TrueType outlines of a subset with retained glyph IDs."""
    if len(program) < 12 or program[:4] != b"\x00\x01\x00\x00":
        return None
    count = int.from_bytes(program[4:6], "big")
    if not 0 < count <= 256 or 12+16*count > len(program):
        return None
    tables = {}
    for name, _, start, length in struct.iter_unpack(">4sIII", program[12:12+16*count]):
        if start+length > len(program) or name in tables:
            return None
        tables[name] = memoryview(program)[start:start+length]
    if (not {b"loca",b"glyf",b"head",b"maxp"} <= tables.keys()
            or len(tables[b"head"]) < 54 or len(tables[b"maxp"]) < 6):
        return None
    form = int.from_bytes(tables[b"head"][50:52], "big")
    size = int.from_bytes(tables[b"maxp"][4:6], "big")
    offsets = tables[b"loca"]
    if form not in (0,1) or not size or len(offsets) != (size+1)*(4 if form else 2):
        return None
    limit = len(tables[b"glyf"])
    ids = set()
    positions = (x[0] for x in struct.iter_unpack(">I" if form else ">H", offsets))
    for gid,(left,right) in enumerate(pairwise(positions)):
        if left > right or right*(1 if form else 2) > limit:
            return None
        if right > left:
            ids.add(gid)
    return ids or None


def _used_in(gids, first, last):
    if not 0 <= first <= last < 65536:
        raise ValueError("invalid_cid_range")
    index = bisect_left(gids,first)
    return index < len(gids) and gids[index] <= last


def _subset_unicode(data: bytes, gids):
    """Copy whole original mappings, including arrays and multi-scalar values."""
    def block(match):
        count,kind,body = match.groups()
        rows = body.strip().splitlines()
        if len(rows) != int(count):
            raise ValueError("invalid_cmap_length")
        chosen = []
        for row in rows:
            m = re.fullmatch(rb"\s*<([0-9a-fA-F]{4})>\s*<([0-9a-fA-F]{4})>\s*"
                             rb"(?:<[0-9a-fA-F]+>|\[[^\[\]]+\])\s*",row) if kind==b"bfrange" else (
                re.fullmatch(rb"\s*<([0-9a-fA-F]{4})>\s*<[0-9a-fA-F]+>\s*",row))
            if not m:
                raise ValueError("unsupported_cmap")
            if _used_in(gids,int(m[1],16),int(m[2 if kind==b"bfrange" else 1],16)):
                chosen.append(row)
        if not chosen:
            return b""
        return (str(len(chosen)).encode()+b" begin"+kind+b"\n"+b"\n".join(chosen)+b"\nend"+kind)
    try:
        return re.sub(rb"(\d+) begin(bfchar|bfrange)\s*\n(.*?)end\2",block,data,flags=re.S)
    except ValueError:
        return data


def _subset_widths(data: str, gids):
    """Keep exact width runs and original precision. Unknown syntax is unchanged."""
    if not data.startswith("[") or not data.endswith("]"):
        return data
    body = data[1:-1].strip()
    rule = re.compile(r"(\d+)\s*(?:\[([\d.\s+-]+)\]|(\d+)\s+[-+]?(?:\d+(?:\.\d*)?|\.\d+))")
    selected = []
    position = 0
    try:
        while position<len(body):
            item=rule.match(body,position)
            if not item:
                return data
            first=int(item[1])
            last=int(item[3]) if item[3] else first+len(item[2].split())-1
            if _used_in(gids,first,last):
                selected.append(item[0])
            position=item.end()
            while position<len(body) and body[position].isspace():
                position+=1
    except ValueError:
        return data
    return "["+" ".join(selected)+"]" if selected else data


def compact_font_tables(document, roots):
    """Prune metadata only for the writer's known subset Identity-H fonts.

    The subsetter keeps glyph indices stable. Retain all nonempty outlines,
    all painted or invisible text IDs (including spaces), and the low byte
    range. Leave original shared objects untouched by allocating new tables.
    """
    if not roots or getattr(document, "is_repaired", False):
        return 0
    used = None
    changed = 0
    for root in sorted(roots):
        try:
            get = document.xref_get_key
            if (get(root,"Encoding") != ("name","/Identity-H")
                    or not re.match(r"^/[A-Z]{6}\+", get(root,"BaseFont")[1])):
                continue
            match = re.fullmatch(r"\[\s*(\d+)\s+0\s+R\s*\]",get(root,"DescendantFonts")[1])
            if not match:
                continue
            cid = int(match[1])
            if (get(cid,"Subtype") != ("name","/CIDFontType2")
                    or get(cid,"CIDToGIDMap") not in (("null","null"),("name","/Identity"))):
                continue
            ck,cv = get(root,"ToUnicode")
            fk,fv = get(cid,"FontDescriptor/FontFile2")
            if ck!="xref" or fk!="xref":
                continue
            cmap = int(cv.split()[0])
            if get(cmap,"UseCMap")[0]!="null":
                continue
            data = document.xref_stream(cmap)
            if not data or len(data)<32*1024 or b"usecmap" in data:
                continue
            live = _retained_gids(document.xref_stream(int(fv.split()[0])))
            if not live:
                continue
            if used is None:
                observed = set(range(256))
                for page in document:
                    observed.update(g for span in page.get_texttrace()
                                for _,g,_,_ in span["chars"] if g>=0)
                used = observed
            gids = sorted(used|live)
            reduced = _subset_unicode(data,gids)
            wk,wv = get(cid,"W")
            widths = (document.xref_object(int(wv.split()[0]),compressed=True)
                      if wk=="xref" else wv)
            small = _subset_widths(widths,gids) if len(widths)>8192 else widths
            if len(reduced)+2048>=len(data) and len(small)+2048>=len(widths):
                continue
            if len(reduced)<len(data):
                target = document.get_new_xref()
                document.update_object(target,"<<>>")
                document.update_stream(target,reduced)
                document.xref_set_key(root,"ToUnicode",f"{target} 0 R")
            if len(small)<len(widths):
                copy_id = document.get_new_xref()
                document.update_object(copy_id,document.xref_object(cid))
                document.xref_set_key(copy_id,"W",small)
                document.xref_set_key(root,"DescendantFonts",f"[{copy_id} 0 R]")
            changed += 1
        except (TypeError, ValueError, IndexError, RuntimeError, OverflowError, AttributeError):
            continue
    return changed


def reproduce_generated_cmaps(doc: Any, resources: Any = None) -> Any:
    """Repair copy/search text for the generated fonts in mono and split PDFs."""
    from babeldoc.assets.embedding_assets_metadata import FONT_NAMES

    if resources is None:
        repair_document(doc)
    seen = set()
    replacements = {}
    for page in doc:
        for font in page.get_fonts():
            if font[0] in seen or (resources is not None and font[4] not in resources):
                continue
            name = re.sub(r"^[A-Z]{6}\+", "", font[3])
            if font[1] != "ttf" or name not in FONT_NAMES or ".ttf" not in font[4]:
                continue
            seen.add(font[0])
            kind, value = doc.xref_get_key(font[0], "ToUnicode")
            if kind != "xref":
                continue
            xref = int(value.split()[0])
            if xref not in replacements:
                original = doc.xref_stream(xref)
                normalized = _normalize_cjk_tounicode(original)
                target = xref
                if normalized != original:
                    if resources is not None:
                        # A split document may share this map with the source side.
                        target = doc.get_new_xref()
                        doc.update_object(target, "<<>>")
                    doc.update_stream(target, normalized)
                replacements[xref] = target
            if replacements[xref] != xref:
                doc.xref_set_key(font[0], "ToUnicode", f"{replacements[xref]} 0 R")
    if resources is None:
        # Monolingual files already have subset programs. Split layers
        # are subset later and call this only after copying those programs.
        compact_font_tables(doc,seen)
    return doc


def _numeric(part):
    char = getattr(part, "pdf_character", None)
    value = getattr(char, "char_unicode", None)
    return bool(
        value
        and len(value) == 1
        and value in "0123456789,."
        and getattr(char, "box", None)
        and not getattr(char, "vertical", False)
    )


def _number_order(parts):
    """Recognize compact numbers, leaving all digits and their drawing order intact."""
    chars = [p.pdf_character for p in parts]
    if len(chars) < 3 or not any(c.char_unicode in ",." for c in chars):
        return parts
    size = getattr(getattr(chars[0], "pdf_style", None), "font_size", None)
    if not size or size <= 0:
        return parts
    rows = []
    for i, char in enumerate(chars):
        b = char.box
        font = getattr(getattr(char, "pdf_style", None), "font_size", None)
        if (
            not font
            or abs(font - size) > 0.15 * size
            or None in (b.x, b.x2, b.y)
            or b.x2 <= b.x
            or getattr(char, "xobj_id", None) != getattr(chars[0], "xobj_id", None)
        ):
            return parts
        for row in rows:
            if abs(chars[row[0]].box.y - b.y) < 0.18 * size:
                row.append(i)
                break
        else:
            if len(rows) == 2:
                return parts
            rows.append([i])
    ordered = []
    for row in rows:
        row.sort(key=lambda i: chars[i].box.x)
        text = "".join(chars[i].char_unicode for i in row)
        if not re.fullmatch(r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?", text):
            return parts
        if any(
            not -0.09 * size <= chars[j].box.x - chars[i].box.x2 <= 0.20 * size for i, j in pairwise(row)
        ):
            return parts
        ordered.extend(row)
    # An exponent, a second equation or interleaved columns are not a number.
    if [i for i in ordered if chars[i].char_unicode.isdigit()] != [
        i for i, c in enumerate(chars) if c.char_unicode.isdigit()
    ]:
        return parts
    return [parts[i] for i in ordered]


def order_separators(compositions) -> int:
    """Reinsert separators painted by a different font before render IDs are assigned."""
    moved = offset = 0
    for numeric, group in groupby(compositions, _numeric):
        items = list(group)
        if numeric and 3 <= len(items) <= 32:
            ordered = _number_order(items)
            if ordered is not items:
                moved += sum(
                    a is not b and a.pdf_character.char_unicode in ",."
                    for a, b in zip(items, ordered, strict=True)
                )
                compositions[offset : offset + len(items)] = ordered
        offset += len(items)
    return moved
