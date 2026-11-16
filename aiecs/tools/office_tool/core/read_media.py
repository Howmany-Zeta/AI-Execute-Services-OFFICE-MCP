"""Extract OOXML images for office_read_document by relationship occurrence."""

from __future__ import annotations

import hashlib
import io
import logging
import re
import zipfile
import zlib
from dataclasses import dataclass, field
from typing import Any, Callable
from xml.etree import ElementTree as ET

from aiecs.tools.office_tool.core.storage.object_fetch import (
    build_bytes_fetch_url,
    mcp_public_base,
    register_fetch_bytes,
)
from aiecs.tools.office_tool.core.storage.backend import upload_to_storage
from aiecs.tools.office_tool.core.text_sanitize import has_visible_text, sanitize_text

logger = logging.getLogger(__name__)

IMAGE_EXTS = {"png", "jpeg", "jpg", "gif", "svg"}
ICON_EXTS = {"emf", "wmf"}
CONTENT_TYPES = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "svg": "image/svg+xml",
    "emf": "image/emf",
    "wmf": "image/wmf",
}

_NS = {
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "c": "http://schemas.openxmlformats.org/drawingml/2006/chart",
    "asvg": "http://schemas.microsoft.com/office/drawing/2016/SVG/main",
    "v": "urn:schemas-microsoft-com:vml",
    "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "p": "http://schemas.openxmlformats.org/presentationml/2006/main",
    "mc": "http://schemas.openxmlformats.org/markup-compatibility/2006",
    "draw": "urn:oasis:names:tc:opendocument:xmlns:drawing:1.0",
    "xlink": "http://www.w3.org/1999/xlink",
    "main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
}
_R_EMBED = f"{{{_NS['r']}}}embed"
_R_ID = f"{{{_NS['r']}}}id"
_W = _NS["w"]
_READ_ERRORS = (
    zipfile.BadZipFile,
    zlib.error,
    EOFError,
    NotImplementedError,
    RuntimeError,
)
_PHOTO_PLACES = frozenset({"slide", "sheet", "chartsheet", "document"})
_PAGE_SECTION_BREAKS = frozenset({
    "nextpage", "next_page", "next page", "oddpage", "odd_page", "odd page",
    "evenpage", "even_page", "even page",
})
_SYM_MAP = {
    ("wingdings", 0xFC): "✓",
    ("wingdings", 0x00FC): "✓",
}
_A1_RE = re.compile(
    r"(?:'((?:[^']|'')+)'|([A-Za-z0-9_\u4e00-\u9fff]+))!\$?([A-Z]+)\$?(\d+)(?:(?::\$?([A-Z]+)\$?(\d+)))?",
    re.I,
)
_REL_RE = re.compile(
    r'<Relationship[^>]+Id="([^"]+)"[^>]+Target="([^"]+)"[^>]*(?:TargetMode="([^"]+)")?',
    re.I,
)
_REL_RE_ALT = re.compile(
    r'<Relationship[^>]+Target="([^"]+)"[^>]+Id="([^"]+)"[^>]*(?:TargetMode="([^"]+)")?',
    re.I,
)


@dataclass
class Rel:
    target: str
    mode: str = "Internal"
    rel_type: str = ""


@dataclass
class MediaCandidate:
    kind: str
    alt: str
    page: int | None
    place: str = "document"
    rel_id: str = ""
    occurrence: int = 1
    source_part: str = ""
    part_name: str | None = None
    data: bytes | None = None
    ext: str = ""
    table: str | None = None
    content_type: str = ""
    skipped_reason: str | None = None


@dataclass
class MediaItem:
    name: str
    content_type: str
    data: bytes
    page: int | None
    alt: str
    url: str = ""
    staged: bool = True
    kind: str = "picture"
    place: str = "document"
    table: str | None = None
    part_name: str | None = None
    keys: list[tuple] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class BodyEvent:
    page: int | None
    place: str
    block_type: str
    text: str = ""
    alt: str = ""
    table: str | None = None
    media_key: tuple | None = None
    rows: list | None = None
    level: int | None = None


def _local(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _part_ext(name: str) -> str:
    tail = name.rsplit(".", 1)
    return tail[1].lower() if len(tail) == 2 else ""


def _skip_reason(exc: BaseException) -> str:
    if isinstance(exc, zipfile.BadZipFile):
        return "bad local file header"
    return type(exc).__name__


def _warn_skip(warnings: list[str], page: int | None, reason: str, part: str | None = None, rel: str | None = None) -> None:
    page_s = "" if page is None else str(page)
    if part:
        warnings.append(f"skipped media page={page_s} part={part} reason={reason}")
    else:
        warnings.append(f"skipped media page={page_s} rel={rel or ''} reason={reason}")


def _rels_for(part: str) -> str:
    if "/" not in part:
        return f"_rels/{part}.rels"
    directory, name = part.rsplit("/", 1)
    return f"{directory}/_rels/{name}.rels"


def _resolve_target(base_part: str, target: str) -> str:
    if target.startswith("/"):
        return target.lstrip("/")
    base_dir = base_part.rsplit("/", 1)[0] if "/" in base_part else ""
    parts = [p for p in (base_dir.split("/") if base_dir else []) + target.split("/") if p and p != "."]
    resolved: list[str] = []
    for part in parts:
        if part == "..":
            if resolved:
                resolved.pop()
        else:
            resolved.append(part)
    return "/".join(resolved)


def _read_part(
    zf: zipfile.ZipFile,
    name: str,
    *,
    page: int | None = None,
    warnings: list[str] | None = None,
    rel: str | None = None,
) -> bytes | None:
    try:
        names = zf.namelist()
        if name in names:
            return zf.read(name)
        lower = {n.lower(): n for n in names}
        real = lower.get(name.lower())
        return zf.read(real) if real else None
    except _READ_ERRORS as exc:
        if warnings is not None:
            _warn_skip(warnings, page, _skip_reason(exc), part=name if name else None, rel=rel)
        return None


def _parse_rels(
    zf: zipfile.ZipFile,
    rels_name: str,
    *,
    page: int | None = None,
    warnings: list[str] | None = None,
) -> dict[str, Rel]:
    raw = _read_part(zf, rels_name, page=page, warnings=warnings)
    if not raw:
        return {}
    mapping: dict[str, Rel] = {}
    try:
        root = ET.fromstring(raw)
        for el in root.iter():
            if _local(el.tag) != "Relationship":
                continue
            rid = el.get("Id")
            target = el.get("Target")
            if not rid or not target:
                continue
            mapping[rid] = Rel(
                target=target,
                mode=el.get("TargetMode") or "Internal",
                rel_type=el.get("Type") or "",
            )
        if mapping:
            return mapping
    except ET.ParseError:
        pass
    text = raw.decode("utf-8", errors="ignore")
    for match in _REL_RE.finditer(text):
        mapping[match.group(1)] = Rel(target=match.group(2), mode=match.group(3) or "Internal")
    if not mapping:
        for match in _REL_RE_ALT.finditer(text):
            mapping[match.group(2)] = Rel(target=match.group(1), mode=match.group(3) or "Internal")
    return mapping


def _md_table(headers: list[str], rows: list[list[str]]) -> str | None:
    if not headers or not rows:
        return None
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for row in rows:
        padded = list(row) + [""] * (len(headers) - len(row))
        lines.append("| " + " | ".join(padded[:len(headers)]) + " |")
    return "\n".join(lines) + "\n"


def _child(elem: ET.Element, name: str) -> ET.Element | None:
    for child in elem:
        if _local(child.tag) == name:
            return child
    return None


def _pts(cache: ET.Element | None) -> dict[int, str]:
    out: dict[int, str] = {}
    if cache is None:
        return out
    for pt in cache.iter():
        if _local(pt.tag) != "pt":
            continue
        try:
            idx = int(pt.get("idx") or 0)
        except ValueError:
            raise ET.ParseError("invalid chart point index")
        value = ""
        for child in pt:
            if _local(child.tag) == "v":
                value = child.text or ""
        out[idx] = value
    return out


def _cache_pts(parent: ET.Element | None, *path: str) -> dict[int, str]:
    node = parent
    for name in path:
        if node is None:
            return {}
        node = _child(node, name)
    if node is None:
        return {}
    for cache_name in ("numCache", "strCache", "numLit", "strLit"):
        cache = _child(node, cache_name)
        if cache is not None:
            pts = _pts(cache)
            if pts:
                return pts
    return {}


def _ser_name(ser: ET.Element, index: int) -> str:
    tx = _child(ser, "tx")
    if tx is not None:
        direct = _child(tx, "v")
        if direct is not None and (direct.text or "").strip():
            return direct.text or f"系列{index}"
        pts = _cache_pts(tx, "strRef")
        if not pts:
            pts = _cache_pts(tx)
        if pts:
            return pts[min(pts)]
    return f"系列{index}"


def _ser_formula(ser: ET.Element, ref_tag: str) -> str | None:
    node = _child(ser, ref_tag)
    if node is None:
        return None
    for ref_name in ("numRef", "strRef", "multiLvlStrRef"):
        ref = _child(node, ref_name)
        if ref is None:
            continue
        formula = _child(ref, "f")
        if formula is not None and (formula.text or "").strip():
            return formula.text.strip()
    return None


def _table_cat_val(series: list[ET.Element]) -> str | None:
    headers = ["类目"]
    cat_pts: dict[int, str] = {}
    val_cols: list[dict[int, str]] = []
    for index, ser in enumerate(series, start=1):
        cat = _cache_pts(ser, "cat") or _cache_pts(_child(ser, "cat"), "strRef") or _cache_pts(_child(ser, "cat"), "numRef")
        val = _cache_pts(ser, "val") or _cache_pts(_child(ser, "val"), "numRef")
        if not cat or not val:
            continue
        cat_pts = cat_pts or cat
        headers.append(_ser_name(ser, index))
        val_cols.append(val)
    if not val_cols or not cat_pts:
        return None
    indexes = sorted(set(cat_pts) | {idx for col in val_cols for idx in col})
    if not indexes:
        return None
    rows = [[cat_pts.get(idx, "")] + [col.get(idx, "") for col in val_cols] for idx in indexes]
    return _md_table(headers, rows)


def _table_multi(series: list[ET.Element]) -> str | None:
    levels: list[dict[int, str]] = []
    val_cols: list[dict[int, str]] = []
    headers: list[str] = []
    for index, ser in enumerate(series, start=1):
        cat = _child(ser, "cat")
        cache = None
        if cat is not None:
            ref = _child(cat, "multiLvlStrRef") or cat
            cache = _child(ref, "multiLvlStrCache")
        if cache is not None:
            lvls = [child for child in cache if _local(child.tag) == "lvl"]
            if lvls and not levels:
                levels = [_pts(lvl) for lvl in lvls]
        val = _cache_pts(ser, "val") or _cache_pts(_child(ser, "val"), "numRef")
        if not val and not (cache is not None and _pts(cache)):
            continue
        headers.append(_ser_name(ser, index))
        val_cols.append(val)
    if not levels or not any(_pts_has(level) for level in levels):
        return None
    if not val_cols:
        return None
    indexes = sorted(set().union(*[level.keys() for level in levels], *[col.keys() for col in val_cols]))
    if not indexes:
        return None
    col_headers = [f"类目{i}" for i in range(1, len(levels) + 1)] + headers
    rows = [[level.get(idx, "") for level in levels] + [col.get(idx, "") for col in val_cols] for idx in indexes]
    return _md_table(col_headers, rows)


def _pts_has(pts: dict[int, str]) -> bool:
    return bool(pts)


def _table_xy(series: list[ET.Element]) -> str | None:
    rows: list[list[str]] = []
    has_size = False
    for ser in series:
        x_pts = _cache_pts(ser, "xVal") or _cache_pts(_child(ser, "xVal"), "numRef")
        y_pts = _cache_pts(ser, "yVal") or _cache_pts(_child(ser, "yVal"), "numRef")
        size_pts = _cache_pts(ser, "bubbleSize") or _cache_pts(_child(ser, "bubbleSize"), "numRef")
        if not x_pts and not y_pts:
            continue
        if size_pts:
            has_size = True
        indexes = sorted(set(x_pts) | set(y_pts) | set(size_pts))
        for idx in indexes:
            row = [x_pts.get(idx, ""), y_pts.get(idx, "")]
            if size_pts:
                row.append(size_pts.get(idx, ""))
            rows.append(row)
    if not rows:
        return None
    headers = ["x", "y"] + (["size"] if has_size else [])
    if has_size:
        for row in rows:
            while len(row) < 3:
                row.append("")
    return _md_table(headers, rows)


def _col_index(letters: str) -> int:
    n = 0
    for ch in letters.upper():
        n = n * 26 + (ord(ch) - 64)
    return n


def _sheet_cells(wb: zipfile.ZipFile, sheet_name: str) -> dict[tuple[int, int], str]:
    wb_xml = _read_part(wb, "xl/workbook.xml")
    if not wb_xml:
        return {}
    try:
        root = ET.fromstring(wb_xml)
    except ET.ParseError:
        return {}
    rels = _parse_rels(wb, "xl/_rels/workbook.xml.rels")
    sheet_part = None
    for el in root.iter():
        if _local(el.tag) != "sheet":
            continue
        if (el.get("name") or "") != sheet_name:
            continue
        rid = el.get(_R_ID)
        rel = rels.get(rid or "")
        if rel:
            sheet_part = _resolve_target("xl/workbook.xml", rel.target)
        break
    if not sheet_part:
        return {}
    xml = _read_part(wb, sheet_part)
    if not xml:
        return {}
    shared: list[str] = []
    sst = _read_part(wb, "xl/sharedStrings.xml")
    if sst:
        try:
            sst_root = ET.fromstring(sst)
            for si in sst_root:
                if _local(si.tag) != "si":
                    continue
                texts = [node.text or "" for node in si.iter() if _local(node.tag) == "t"]
                shared.append("".join(texts))
        except ET.ParseError:
            pass
    cells: dict[tuple[int, int], str] = {}
    try:
        sheet_root = ET.fromstring(xml)
    except ET.ParseError:
        return {}
    for cell in sheet_root.iter():
        if _local(cell.tag) != "c":
            continue
        ref = cell.get("r") or ""
        match = re.match(r"([A-Z]+)(\d+)", ref, re.I)
        if not match:
            continue
        col = _col_index(match.group(1))
        row = int(match.group(2))
        kind = cell.get("t")
        value = ""
        v = _child(cell, "v")
        if v is not None:
            value = v.text or ""
        if kind == "s":
            try:
                value = shared[int(value)]
            except (ValueError, IndexError):
                pass
        elif kind == "inlineStr":
            value = "".join(node.text or "" for node in cell.iter() if _local(node.tag) == "t")
        cells[(row, col)] = value
    return cells


def _formula_values(wb: zipfile.ZipFile, formula: str) -> list[str]:
    match = _A1_RE.search(formula.replace("$", ""))
    if not match:
        return []
    sheet = (match.group(1) or match.group(2) or "").replace("''", "'")
    c1, r1 = match.group(3), int(match.group(4))
    c2 = match.group(5) or c1
    r2 = int(match.group(6) or r1)
    cells = _sheet_cells(wb, sheet)
    values: list[str] = []
    col_start, col_end = _col_index(c1), _col_index(c2)
    row_start, row_end = min(r1, r2), max(r1, r2)
    if col_start == col_end:
        for row in range(row_start, row_end + 1):
            values.append(cells.get((row, col_start), ""))
    elif row_start == row_end:
        for col in range(min(col_start, col_end), max(col_start, col_end) + 1):
            values.append(cells.get((row_start, col), ""))
    else:
        for row in range(row_start, row_end + 1):
            values.append(cells.get((row, col_start), ""))
    return values


def _table_workbook(
    series: list[ET.Element],
    zf: zipfile.ZipFile,
    chart_part: str,
    chart_rels: dict[str, Rel],
    page: int | None,
    warnings: list[str],
) -> str | None:
    embedded = None
    for rel in chart_rels.values():
        if (rel.mode or "").lower() == "external":
            continue
        part = _resolve_target(chart_part, rel.target)
        if not (part.endswith(".xlsx") or "/embeddings/" in part):
            continue
        data = _read_part(zf, part, page=page, warnings=warnings)
        if not data:
            continue
        try:
            embedded = zipfile.ZipFile(io.BytesIO(data))
            break
        except zipfile.BadZipFile as exc:
            _warn_skip(warnings, page, _skip_reason(exc), part=part)
            return None
    if embedded is None:
        return None
    cat_vals: list[str] = []
    headers = ["类目"]
    value_cols: list[list[str]] = []
    xy_mode = False
    x_vals: list[str] = []
    y_vals: list[str] = []
    size_vals: list[str] = []
    for index, ser in enumerate(series, start=1):
        x_f = _ser_formula(ser, "xVal")
        y_f = _ser_formula(ser, "yVal")
        if x_f or y_f:
            xy_mode = True
            if x_f:
                x_vals = _formula_values(embedded, x_f) or x_vals
            if y_f:
                y_vals = _formula_values(embedded, y_f) or y_vals
            size_f = _ser_formula(ser, "bubbleSize")
            if size_f:
                size_vals = _formula_values(embedded, size_f)
            continue
        cat_f = _ser_formula(ser, "cat")
        val_f = _ser_formula(ser, "val")
        if cat_f and not cat_vals:
            cat_vals = _formula_values(embedded, cat_f)
        if not val_f:
            continue
        headers.append(_ser_name(ser, index))
        value_cols.append(_formula_values(embedded, val_f))
    if xy_mode:
        n = max(len(x_vals), len(y_vals), len(size_vals))
        if n == 0:
            return None
        rows = []
        for i in range(n):
            row = [x_vals[i] if i < len(x_vals) else "", y_vals[i] if i < len(y_vals) else ""]
            if size_vals:
                row.append(size_vals[i] if i < len(size_vals) else "")
            rows.append(row)
        headers_xy = ["x", "y"] + (["size"] if size_vals else [])
        return _md_table(headers_xy, rows)
    if not value_cols or not any(value_cols):
        return None
    n = max([len(cat_vals)] + [len(col) for col in value_cols])
    if n == 0:
        return None
    rows = []
    for i in range(n):
        rows.append(
            [cat_vals[i] if i < len(cat_vals) else ""]
            + [col[i] if i < len(col) else "" for col in value_cols]
        )
    return _md_table(headers, rows)


def _chart_table(
    zf: zipfile.ZipFile,
    chart_xml: bytes,
    chart_part: str,
    chart_rels: dict[str, Rel],
    page: int | None,
    warnings: list[str],
) -> str | None:
    try:
        root = ET.fromstring(chart_xml)
    except ET.ParseError:
        return None
    series = [node for node in root.iter() if _local(node.tag) == "ser"]
    if not series:
        return None
    extractors: list[Callable[[], str | None]] = [
        lambda: _table_cat_val(series),
        lambda: _table_multi(series),
        lambda: _table_xy(series),
        lambda: _table_workbook(series, zf, chart_part, chart_rels, page, warnings),
    ]
    for extractor in extractors:
        try:
            table = extractor()
        except ET.ParseError:
            continue
        if table:
            return table
    return None


def _xfrm_of(elem: ET.Element) -> tuple[int, int, int, int] | None:
    xfrm = None
    if _local(elem.tag) == "xfrm":
        xfrm = elem
    if xfrm is None:
        for child in elem:
            loc = _local(child.tag)
            if loc == "xfrm":
                xfrm = child
                break
            if loc in {"spPr", "grpSpPr"}:
                for grand in child:
                    if _local(grand.tag) == "xfrm":
                        xfrm = grand
                        break
            if xfrm is not None:
                break
    if xfrm is None:
        return None

    def _int(node: ET.Element | None, attr: str) -> int:
        if node is None:
            return 0
        try:
            return int(node.get(attr) or 0)
        except ValueError:
            return 0

    off = ext = None
    for child in xfrm:
        loc = _local(child.tag)
        if loc == "off":
            off = child
        elif loc == "ext":
            ext = child
    return (_int(off, "x"), _int(off, "y"), _int(ext, "cx"), _int(ext, "cy"))


def _shape_xfrm(shape: dict[str, Any]) -> tuple[int, int, int, int]:
    def _num(key: str) -> int:
        try:
            return int(shape.get(key) or 0)
        except (TypeError, ValueError):
            return 0

    return (_num("x_emu"), _num("y_emu"), _num("width_emu"), _num("height_emu"))


def _iter_sidecar_shapes(shapes: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []

    def walk(node: Any) -> None:
        if not isinstance(node, dict):
            return
        out.append(node)
        for child in node.get("children") or []:
            walk(child)

    if isinstance(shapes, list):
        for shape in shapes:
            walk(shape)
    return out


def _format_sym(el: ET.Element) -> str:
    font = el.get(f"{{{_W}}}font") or el.get("font") or ""
    char = el.get(f"{{{_W}}}char") or el.get("char") or "0"
    try:
        code = int(char, 16)
    except ValueError:
        code = 0
    mapped = _SYM_MAP.get((font.strip().lower(), code))
    if mapped:
        return f"{mapped}（{font}）"
    return f"〔{font} U+{code:04X}〕"


class Collector:
    def __init__(self, zf: zipfile.ZipFile, sidecar: dict[str, Any] | None = None):
        self.zf = zf
        self.sidecar = sidecar or {}
        self.candidates: list[MediaCandidate] = []
        self.warnings: list[str] = []
        self.events: list[BodyEvent] = []
        self._occ: dict[tuple[str, str], int] = {}
        self._pending_text: list[str] = []
        self._page: int | None = None
        self._place = "document"
        self._source_part = ""
        self._sidecar_unused: list[dict[str, Any]] = []
        self._unexp_xfrm: dict[tuple[int, int, int, int], int] = {}

    def _next_occ(self, source_part: str, rel_id: str) -> int:
        key = (source_part, rel_id)
        self._occ[key] = self._occ.get(key, 0) + 1
        return self._occ[key]

    def _flush_text(self) -> None:
        text = "".join(self._pending_text)
        self._pending_text = []
        if has_visible_text(text):
            self.events.append(BodyEvent(self._page, self._place, "paragraph", text=text))

    def emit_text(self, text: str) -> None:
        if has_visible_text(text):
            self._flush_text()
            self.events.append(BodyEvent(self._page, self._place, "paragraph", text=text))

    def _media_event(self, cand: MediaCandidate) -> None:
        self._flush_text()
        self.candidates.append(cand)
        self.events.append(BodyEvent(
            cand.page,
            cand.place,
            "image",
            alt=cand.alt,
            table=cand.table,
            media_key=(cand.source_part, cand.rel_id, cand.occurrence),
        ))

    def _external(self, rid: str) -> bool:
        _warn_skip(self.warnings, self._page, "external link", rel=rid)
        return True

    def _load_rel(self, rels: dict[str, Rel], rid: str, base_part: str) -> tuple[str, Rel] | None:
        rel = rels.get(rid)
        if not rel:
            return None
        if (rel.mode or "").lower() == "external":
            self._external(rid)
            return None
        return _resolve_target(base_part, rel.target), rel

    def _image_kind(self, ext: str, from_svg: bool) -> str:
        if ext in ICON_EXTS or from_svg or ext == "svg":
            return "icon"
        return "picture"

    def add_blip(
        self,
        rels: dict[str, Rel],
        rid: str,
        base_part: str,
        *,
        from_svg: bool = False,
        alt: str | None = None,
    ) -> MediaCandidate | None:
        loaded = self._load_rel(rels, rid, base_part)
        if loaded is None:
            return None
        part, _rel = loaded
        occ = self._next_occ(self._source_part, rid)
        data = _read_part(self.zf, part, page=self._page, warnings=self.warnings, rel=rid)
        if data is None:
            return None
        ext = _part_ext(part)
        kind = self._image_kind(ext, from_svg)
        if kind == "picture" and ext not in IMAGE_EXTS and ext not in ICON_EXTS:
            return None
        ctype = CONTENT_TYPES.get("jpg" if ext == "jpeg" else ext, "application/octet-stream")
        cand = MediaCandidate(
            kind=kind,
            alt=alt or ("icon" if kind == "icon" else "image"),
            page=self._page,
            place=self._place,
            rel_id=rid,
            occurrence=occ,
            source_part=self._source_part,
            part_name=part,
            data=data,
            ext=ext,
            content_type=ctype,
        )
        self._media_event(cand)
        return cand

    def add_chart(self, rels: dict[str, Rel], rid: str, base_part: str) -> MediaCandidate | None:
        loaded = self._load_rel(rels, rid, base_part)
        if loaded is None:
            return None
        chart_part, _rel = loaded
        occ = self._next_occ(self._source_part, rid)
        chart_xml = _read_part(self.zf, chart_part, page=self._page, warnings=self.warnings, rel=rid)
        chart_rels = _parse_rels(self.zf, _rels_for(chart_part), page=self._page, warnings=self.warnings)
        bitmap = None
        bitmap_part = None
        bitmap_ext = ""
        if chart_xml is not None:
            for cred, crel in chart_rels.items():
                if (crel.mode or "").lower() == "external":
                    continue
                part = _resolve_target(chart_part, crel.target)
                ext = _part_ext(part)
                if ext not in IMAGE_EXTS or ext == "svg":
                    continue
                data = _read_part(self.zf, part, page=self._page, warnings=self.warnings, rel=cred)
                if data:
                    bitmap = data
                    bitmap_part = part
                    bitmap_ext = ext
                    break
        table = _chart_table(self.zf, chart_xml, chart_part, chart_rels, self._page, self.warnings) if chart_xml else None
        if bitmap is None and not table:
            _warn_skip(self.warnings, self._page, "no chart bitmap or table", part=chart_part, rel=rid)
            return None
        cand = MediaCandidate(
            kind="chart",
            alt="chart",
            page=self._page,
            place=self._place,
            rel_id=rid,
            occurrence=occ,
            source_part=self._source_part,
            part_name=bitmap_part or chart_part,
            data=bitmap,
            ext=bitmap_ext,
            table=table,
            content_type=CONTENT_TYPES.get(bitmap_ext, "text/markdown") if bitmap else "text/markdown",
        )
        self._media_event(cand)
        return cand

    def _choice_rids(self, elem: ET.Element) -> list[tuple[str, bool]]:
        out: list[tuple[str, bool]] = []
        for node in elem.iter():
            loc = _local(node.tag)
            rid = node.get(_R_EMBED) or node.get("embed")
            if loc in {"svgBlip", "blip"} and rid:
                out.append((rid, loc == "svgBlip" or node.tag.startswith(f"{{{_NS['asvg']}")))
            if loc == "imagedata":
                rid = node.get(_R_ID) or node.get("id")
                if rid:
                    out.append((rid, False))
        return out

    def _preferred_alternate(self, elem: ET.Element, rels: dict[str, Rel], base_part: str) -> tuple[str, bool] | None:
        choice = fallback = None
        for child in elem:
            loc = _local(child.tag)
            if loc == "Choice" and choice is None:
                choice = child
            elif loc == "Fallback":
                fallback = child
        def pick(node: ET.Element | None, prefer_vector: bool) -> tuple[str, bool] | None:
            if node is None:
                return None
            found = self._choice_rids(node)
            if prefer_vector:
                for rid, is_svg in found:
                    loaded = self._load_rel(rels, rid, base_part)
                    if loaded is None:
                        continue
                    part, _rel = loaded
                    ext = _part_ext(part)
                    if ext in ICON_EXTS or ext == "svg" or is_svg:
                        data = _read_part(self.zf, part, page=self._page, warnings=self.warnings, rel=rid)
                        if data is not None:
                            return rid, True
                return None
            for rid, is_svg in found:
                loaded = self._load_rel(rels, rid, base_part)
                if loaded is None:
                    continue
                part, _rel = loaded
                data = _read_part(self.zf, part, page=self._page, warnings=self.warnings, rel=rid)
                if data is not None:
                    return rid, is_svg or _part_ext(part) in ICON_EXTS or _part_ext(part) == "svg"
            return None

        preferred = pick(choice, True)
        if preferred:
            return preferred
        preferred = pick(choice, False)
        if preferred:
            return preferred
        return pick(fallback, False)

    def _match_sidecar_text(self, xfrm: tuple[int, int, int, int] | None) -> None:
        if xfrm is None:
            return
        for shape in list(self._sidecar_unused):
            if _shape_xfrm(shape) != xfrm:
                continue
            self._sidecar_unused.remove(shape)
            from aiecs.tools.office_tool.presentation.parser.structured import shape_kind, _shape_text
            kind = shape_kind(shape)
            if kind == "picture":
                text = _shape_text(shape, kind)
                if has_visible_text(text) and text not in {"image", "photo", "icon"}:
                    self.emit_text(text)
                return
            text = _shape_text(shape, kind)
            if kind == "other" and (shape.get("is_table") or str(shape.get("class_type") or "") == "table"):
                rows = shape.get("rows")
                if isinstance(rows, list) and rows:
                    self._flush_text()
                    self.events.append(BodyEvent(self._page, self._place, "table", rows=rows))
                    return
            if has_visible_text(text):
                self.emit_text(text)
            return

    def _group_drop_reason(self, xfrm: tuple[int, int, int, int] | None) -> str | None:
        if xfrm is None:
            return None
        count = self._unexp_xfrm.get(xfrm, 0)
        if count >= 2:
            return "ambiguous group"
        if count == 1:
            return "unexpanded group"
        return None

    def walk_drawing(self, elem: ET.Element, rels: dict[str, Rel], base_part: str, skip_inner: bool = False) -> None:
        loc = _local(elem.tag)
        if loc == "AlternateContent":
            if skip_inner:
                return
            preferred = self._preferred_alternate(elem, rels, base_part)
            xfrm = _xfrm_of(elem)
            self._match_sidecar_text(xfrm)
            if preferred:
                rid, is_svg = preferred
                self.add_blip(rels, rid, base_part, from_svg=is_svg)
            return
        if loc == "grpSp":
            xfrm = _xfrm_of(elem)
            self._match_sidecar_text(xfrm)
            reason = self._group_drop_reason(xfrm)
            if reason:
                _warn_skip(self.warnings, self._page, reason, part=self._source_part)
                for child in elem:
                    self.walk_drawing(child, rels, base_part, skip_inner=True)
                return
            for child in elem:
                self.walk_drawing(child, rels, base_part, skip_inner=skip_inner)
            return
        if skip_inner and loc in {"blip", "svgBlip", "imagedata", "chart"}:
            return
        if loc == "graphicFrame" or loc == "sp" or loc == "pic" or loc == "cxnSp":
            self._match_sidecar_text(_xfrm_of(elem))
        if loc == "chart":
            rid = elem.get(_R_ID) or elem.get("id")
            if rid and not skip_inner:
                self.add_chart(rels, rid, base_part)
                return
            if rid:
                return
        if loc == "svgBlip" or (elem.tag.startswith("{") and _NS["asvg"] in elem.tag and loc.lower().endswith("svgblip")):
            if not skip_inner:
                rid = elem.get(_R_EMBED) or elem.get("embed")
                if rid:
                    self.add_blip(rels, rid, base_part, from_svg=True)
            return
        if loc == "blip":
            if not skip_inner:
                rid = elem.get(_R_EMBED) or elem.get("embed")
                if rid:
                    self.add_blip(rels, rid, base_part)
            return
        if loc == "imagedata":
            if not skip_inner:
                rid = elem.get(_R_ID) or elem.get("id")
                if rid:
                    self.add_blip(rels, rid, base_part)
            return
        if loc == "image" and elem.tag.startswith(f"{{{_NS['draw']}"):
            href = elem.get(f"{{{_NS['xlink']}}}href") or elem.get("href")
            if href and not skip_inner:
                part = href.lstrip("./")
                occ = self._next_occ(self._source_part, part)
                data = _read_part(self.zf, part, page=self._page, warnings=self.warnings)
                ext = _part_ext(part)
                if data and (ext in IMAGE_EXTS or ext in ICON_EXTS):
                    cand = MediaCandidate(
                        kind="icon" if ext in ICON_EXTS or ext == "svg" else "picture",
                        alt="image",
                        page=self._page,
                        place=self._place,
                        rel_id=part,
                        occurrence=occ,
                        source_part=self._source_part,
                        part_name=part,
                        data=data,
                        ext=ext,
                        content_type=CONTENT_TYPES.get(ext, "application/octet-stream"),
                    )
                    self._media_event(cand)
            return
        for child in list(elem):
            self.walk_drawing(child, rels, base_part, skip_inner=skip_inner)

    def walk_part(self, part: str, page: int | None, place: str, sidecar_shapes: list[dict[str, Any]] | None = None) -> None:
        self._page = page
        self._place = place
        self._source_part = part
        self._pending_text = []
        self._sidecar_unused = list(sidecar_shapes or [])
        self._unexp_xfrm = {}
        for shape in self._sidecar_unused:
            children = shape.get("children")
            expanded = isinstance(children, list) and len(children) > 0
            unexpanded = bool(shape.get("unexpanded_group")) or (
                (shape.get("is_group") or str(shape.get("class_type") or "").lower() in {"group", "groupshape", "grpsp"})
                and not expanded
            )
            if unexpanded:
                key = _shape_xfrm(shape)
                self._unexp_xfrm[key] = self._unexp_xfrm.get(key, 0) + 1
        xml = _read_part(self.zf, part, page=page, warnings=self.warnings)
        if xml is None:
            return
        rels = _parse_rels(self.zf, _rels_for(part), page=page, warnings=self.warnings)
        try:
            root = ET.fromstring(xml)
        except ET.ParseError:
            return
        self.walk_drawing(root, rels, part)
        self._flush_text()


def _sld_id_list(coll: Collector) -> list[str]:
    xml = _read_part(coll.zf, "ppt/presentation.xml", warnings=coll.warnings)
    if not xml:
        return []
    rels = _parse_rels(coll.zf, "ppt/_rels/presentation.xml.rels", warnings=coll.warnings)
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return []
    slides: list[str] = []
    for el in root.iter():
        if _local(el.tag) != "sldId":
            continue
        rid = el.get(_R_ID)
        if not rid:
            _warn_skip(coll.warnings, None, "unmatched slide relationship", part="ppt/presentation.xml")
            continue
        rel = rels.get(rid)
        if not rel:
            _warn_skip(coll.warnings, None, "unmatched slide relationship", rel=rid)
            continue
        slides.append(_resolve_target("ppt/presentation.xml", rel.target))
    return slides


def _collect_pptx(coll: Collector) -> None:
    slides = _sld_id_list(coll)
    sidecar_slides = {
        int(slide.get("slide_index") or 0): slide
        for slide in (coll.sidecar.get("slides") or [])
        if isinstance(slide, dict)
    }
    notes_page: dict[str, int] = {}
    for index, slide_part in enumerate(slides, start=1):
        rels = _parse_rels(coll.zf, _rels_for(slide_part), page=index, warnings=coll.warnings)
        for rel in rels.values():
            target = _resolve_target(slide_part, rel.target)
            if "notesSlide" in target or "/notesSlides/" in target:
                notes_page[target] = index
        sidecar = sidecar_slides.get(index) or {}
        coll.walk_part(slide_part, index, "slide", _iter_sidecar_shapes(sidecar.get("shapes") or []))
    names = set(coll.zf.namelist())
    for notes_part, page in notes_page.items():
        if notes_part in names:
            coll.walk_part(notes_part, page, "notes")
    for name in names:
        if re.fullmatch(r"ppt/notesSlides/notesSlide\d+\.xml", name) and name not in notes_page:
            _warn_skip(coll.warnings, None, "unmatched notes relationship", part=name)
        if re.fullmatch(r"ppt/slideMasters/slideMaster\d+\.xml", name):
            coll.walk_part(name, None, "master")
        if re.fullmatch(r"ppt/slideLayouts/slideLayout\d+\.xml", name):
            coll.walk_part(name, None, "layout")


def _is_page_section_break(val: str) -> bool:
    compact = val.lower().replace("_", " ").replace("-", " ")
    compact = " ".join(compact.split())
    return compact.replace(" ", "") in {"nextpage", "oddpage", "evenpage"} or compact in _PAGE_SECTION_BREAKS


def _w_attr(el: ET.Element, name: str) -> str:
    return el.get(f"{{{_W}}}{name}") or el.get(name) or ""


def _iter_runs(elem: ET.Element):
    for node in elem:
        loc = _local(node.tag)
        if loc == "r":
            yield node
        elif loc in {"hyperlink", "sdt", "ins", "del", "smartTag"}:
            yield from _iter_runs(node)
        elif loc == "tbl":
            continue


def _run_has_page_break_before_drawing(run: ET.Element) -> tuple[bool, bool]:
    before = after = False
    seen_media = False
    for child in run:
        loc = _local(child.tag)
        is_break = loc == "lastRenderedPageBreak" or (loc == "br" and _w_attr(child, "type") == "page")
        is_media = loc in {"drawing", "pict", "object"}
        if is_break and not seen_media:
            before = True
        elif is_break and seen_media:
            after = True
        if is_media:
            seen_media = True
    return before, after


def _paragraph_page_break_before(p: ET.Element) -> bool:
    ppr = _child(p, "pPr")
    if ppr is None:
        return False
    return _child(ppr, "pageBreakBefore") is not None


def _sect_pr(elem: ET.Element) -> ET.Element | None:
    if _local(elem.tag) == "sectPr":
        return elem
    ppr = _child(elem, "pPr")
    if ppr is not None:
        return _child(ppr, "sectPr")
    return None


def _walk_word_run_media(coll: Collector, run: ET.Element, rels: dict[str, Rel], base_part: str) -> None:
    for child in run:
        loc = _local(child.tag)
        if loc in {"drawing", "pict", "object"}:
            coll.walk_drawing(child, rels, base_part)


def _consume_run_text(coll: Collector, run: ET.Element) -> None:
    run_text_parts: list[str] = []
    for child in run:
        loc = _local(child.tag)
        if loc == "t":
            run_text_parts.append(child.text or "")
        elif loc == "tab":
            run_text_parts.append("\t")
        elif loc == "sym":
            font = (child.get(f"{{{_W}}}font") or child.get("font") or "").strip().lower()
            try:
                code = int(child.get(f"{{{_W}}}char") or child.get("char") or "0", 16)
            except ValueError:
                code = 0
            mapped = _SYM_MAP.get((font, code))
            already = "".join(run_text_parts)
            if mapped and mapped in already:
                continue
            run_text_parts.append(_format_sym(child))
    if run_text_parts:
        coll._pending_text.append("".join(run_text_parts))


def _walk_word_part_runs(coll: Collector, part: str, page: int | None, place: str) -> None:
    xml = _read_part(coll.zf, part, page=page, warnings=coll.warnings)
    if xml is None:
        return
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return
    rels = _parse_rels(coll.zf, _rels_for(part), page=page, warnings=coll.warnings)
    coll._page = page
    coll._place = place
    coll._source_part = part
    for run in root.iter():
        if _local(run.tag) != "r":
            continue
        _consume_run_text(coll, run)
        _walk_word_run_media(coll, run, rels, part)
    coll._flush_text()


def _collect_word(coll: Collector) -> None:
    part = "word/document.xml"
    xml = _read_part(coll.zf, part, warnings=coll.warnings)
    if xml is None:
        return
    rels = _parse_rels(coll.zf, "word/_rels/document.xml.rels", warnings=coll.warnings)
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return
    body = None
    for child in root:
        if _local(child.tag) == "body":
            body = child
            break
    if body is None:
        body = root
    coll._source_part = part
    coll._place = "document"
    page = 1
    section_index = 0
    section_start = 1
    header_jobs: list[tuple[str, str, int]] = []
    seen_hf: set[str] = set()

    def register_sect(sect: ET.Element, start_page: int) -> None:
        for el in sect:
            loc = _local(el.tag)
            rid = el.get(_R_ID)
            if loc == "headerReference" and rid:
                loaded = rels.get(rid)
                if loaded:
                    header_jobs.append((_resolve_target(part, loaded.target), "header", start_page))
            if loc == "footerReference" and rid:
                loaded = rels.get(rid)
                if loaded:
                    header_jobs.append((_resolve_target(part, loaded.target), "footer", start_page))

    for child in list(body):
        loc = _local(child.tag)
        if loc == "sectPr":
            register_sect(child, section_start)
            continue
        if loc not in {"p", "tbl"}:
            continue
        coll._page = page
        coll._place = "document"
        if loc == "p" and _paragraph_page_break_before(child):
            page += 1
            coll._page = page
        if loc == "tbl":
            for run in child.iter():
                if _local(run.tag) != "r":
                    continue
                before, after = _run_has_page_break_before_drawing(run)
                if before:
                    page += 1
                    coll._page = page
                _consume_run_text(coll, run)
                _walk_word_run_media(coll, run, rels, part)
                if after:
                    page += 1
                    coll._page = page
            coll._flush_text()
        else:
            for run in _iter_runs(child):
                before, after = _run_has_page_break_before_drawing(run)
                if before:
                    page += 1
                    coll._page = page
                _consume_run_text(coll, run)
                _walk_word_run_media(coll, run, rels, part)
                if after:
                    page += 1
                    coll._page = page
            coll._flush_text()
        sect = _sect_pr(child)
        if sect is not None:
            register_sect(sect, section_start)
            stype = ""
            typ = _child(sect, "type")
            if typ is not None:
                stype = _w_attr(typ, "val")
            if section_index > 0 and _is_page_section_break(stype):
                page += 1
            section_index += 1
            section_start = page
    coll._flush_text()
    for hf_part, place, start_page in header_jobs:
        if hf_part in seen_hf:
            continue
        seen_hf.add(hf_part)
        _walk_word_part_runs(coll, hf_part, start_page, place)
    for name in coll.zf.namelist():
        if name in seen_hf:
            continue
        if re.match(r"word/(header|footer)\d+\.xml", name):
            place = "header" if "header" in name else "footer"
            seen_hf.add(name)
            _walk_word_part_runs(coll, name, 1, place)
        elif name in {"word/footnotes.xml", "word/endnotes.xml"}:
            _walk_word_part_runs(coll, name, 1, "document")


def _sheet_place(rel: Rel, target: str) -> str:
    rtype = (rel.rel_type or "").lower()
    if "legacyDrawingHF".lower() in rtype or "header" in rtype:
        return "header"
    if "chartsheet" in rtype or "chartsheets/" in target:
        return "chartsheet"
    return "sheet"


def _collect_xlsx(coll: Collector) -> None:
    xml = _read_part(coll.zf, "xl/workbook.xml", warnings=coll.warnings)
    if xml is None:
        return
    rels = _parse_rels(coll.zf, "xl/_rels/workbook.xml.rels", warnings=coll.warnings)
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return
    sheets: list[tuple[int, str, str]] = []
    index = 0
    for el in root.iter():
        if _local(el.tag) != "sheet":
            continue
        index += 1
        rid = el.get(_R_ID)
        rel = rels.get(rid or "")
        if not rel:
            continue
        part = _resolve_target("xl/workbook.xml", rel.target)
        place = "chartsheet" if "chartsheets/" in part else "sheet"
        sheets.append((index, part, place))
    for page, sheet_part, sheet_place in sheets:
        sheet_rels = _parse_rels(coll.zf, _rels_for(sheet_part), page=page, warnings=coll.warnings)
        for rid, rel in sheet_rels.items():
            if (rel.mode or "").lower() == "external":
                _warn_skip(coll.warnings, page, "external link", rel=rid)
                continue
            target = _resolve_target(sheet_part, rel.target)
            rtype = (rel.rel_type or "").lower()
            interesting = any(token in rtype or token in target.lower() for token in (
                "drawing", "legacy", "ole", "picture", "chart", "richdata", "rdrichvalue", "vml",
            ))
            if not interesting:
                continue
            place = _sheet_place(rel, target)
            if place == "sheet":
                place = sheet_place
            if _part_ext(target) in IMAGE_EXTS | ICON_EXTS:
                coll._page = page
                coll._place = place
                coll._source_part = sheet_part
                coll.add_blip({rid: rel}, rid, sheet_part)
                continue
            if "/charts/" in target or rtype.rstrip("/").endswith("chart"):
                coll._page = page
                coll._place = place
                coll._source_part = sheet_part
                coll.add_chart({rid: rel}, rid, sheet_part)
                continue
            coll.walk_part(target, page, place)


def collect_package_media(
    data: bytes,
    file_ext: str,
    sidecar: dict[str, Any] | None = None,
) -> tuple[list[MediaCandidate], list[str], list[BodyEvent]]:
    ext = (file_ext or "").lower().lstrip(".")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return [], [], []
    coll = Collector(zf, sidecar)
    names = zf.namelist()
    if ext in {"docx", "docm", "dotx"} or "word/document.xml" in names:
        _collect_word(coll)
    elif ext in {"pptx", "pptm", "ppsx"} or any(n.startswith("ppt/slides/slide") for n in names):
        _collect_pptx(coll)
    elif ext in {"xlsx", "xlsm"} or any(n.startswith("xl/") for n in names):
        _collect_xlsx(coll)
    elif ext in {"odt", "odp"} or "content.xml" in names:
        coll.walk_part("content.xml", 1, "document")
    return coll.candidates, coll.warnings, coll.events


def filter_media_for_range(
    candidates: list[MediaCandidate],
    events: list[BodyEvent],
    page_range: tuple[int, int] | None,
) -> tuple[list[MediaCandidate], list[BodyEvent]]:
    if not page_range:
        return candidates, events
    start, end = page_range

    def keep_place(place: str, page: int | None) -> bool:
        if place in {"master", "layout"}:
            return start == 1
        if place in {"slide", "notes"}:
            return page is not None and start <= page <= end
        return page is None or start <= page <= end

    cands = [c for c in candidates if keep_place(c.place, c.page)]
    evs = [e for e in events if keep_place(e.place, e.page)]
    return cands, evs


def media_filename(stable_id: str, data: bytes, ext: str, seq: int) -> str:
    digest = hashlib.sha256(data).hexdigest()[:8]
    allowed = IMAGE_EXTS | ICON_EXTS | {"md"}
    safe_ext = ext if ext in allowed else "png"
    if safe_ext == "jpeg":
        safe_ext = "jpg"
    return f"doc_{stable_id}_{digest}_{seq:02d}.{safe_ext}"


def _guess_ext(data: bytes, hinted: str) -> str:
    if hinted in IMAGE_EXTS or hinted in ICON_EXTS:
        return "jpg" if hinted == "jpeg" else hinted
    if not data:
        return "md"
    if data.startswith(b"\x89PNG"):
        return "png"
    if data.startswith(b"\xff\xd8"):
        return "jpg"
    if data.startswith(b"GIF8"):
        return "gif"
    if b"<svg" in data[:200].lower():
        return "svg"
    if hinted == "emf":
        return "emf"
    if hinted == "wmf":
        return "wmf"
    return "png"


def _priority(candidate: MediaCandidate) -> int:
    if candidate.kind == "picture" and candidate.place in _PHOTO_PLACES:
        return 0
    if candidate.kind == "chart" and candidate.data and candidate.place in _PHOTO_PLACES:
        return 1
    if candidate.kind == "chart" and candidate.table and not candidate.data:
        return 2
    return 3


def _group_key(candidate: MediaCandidate) -> str:
    if candidate.part_name:
        return candidate.part_name
    return f"{candidate.source_part}:{candidate.rel_id}:{candidate.occurrence}"


async def realize_media(
    candidates: list[MediaCandidate],
    *,
    stable_id: str,
    cfg,
    delivery: str,
    media_output_path: str | None,
    client=None,
) -> tuple[list[MediaItem], list[str]]:
    warnings: list[str] = []
    groups: dict[str, list[MediaCandidate]] = {}
    order: list[str] = []
    for candidate in candidates:
        key = _group_key(candidate)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(candidate)

    ranked = sorted(order, key=lambda key: min(_priority(c) for c in groups[key]))
    kept: list[MediaItem] = []
    used_bytes = 0
    seq = 1
    kept_keys: set[str] = set()

    for key in ranked:
        members = groups[key]
        sample = members[0]
        data = sample.data or b""
        table_only = sample.kind == "chart" and not data and bool(sample.table)
        size = 0 if table_only else len(data)
        if len(kept) >= cfg.max_media_count or (size and used_bytes + size > cfg.max_media_bytes):
            for member in members:
                member.skipped_reason = "overflow"
                _warn_skip(warnings, member.page, "overflow", part=member.part_name, rel=member.rel_id)
            continue
        if not table_only and not data:
            continue
        ext = _guess_ext(data, sample.ext) if data else "md"
        name = media_filename(stable_id, data or sample.table.encode("utf-8"), ext, seq)
        seq += 1
        used_bytes += size
        pages = [m.page for m in members if m.page is not None]
        page = min(pages) if pages else None
        place = sample.place
        if pages:
            place = next(m.place for m in members if m.page == page)
        item = MediaItem(
            name=name,
            content_type="text/markdown" if table_only else (sample.content_type or CONTENT_TYPES.get(ext, "application/octet-stream")),
            data=data,
            page=page,
            alt=sample.alt,
            kind=sample.kind,
            place=place,
            table=next((m.table for m in members if m.table), None),
            part_name=sample.part_name,
            keys=[(m.source_part, m.rel_id, m.occurrence) for m in members],
        )
        if table_only:
            item.url = ""
            item.staged = True
        kept.append(item)
        kept_keys.add(key)

    if any(c.skipped_reason == "overflow" for c in candidates):
        warnings.append("media budget exceeded; extra images omitted from media[]")

    to_stage = [item for item in kept if item.data]
    if delivery == "caller_bucket":
        prefix = (media_output_path or "").rstrip("/")
        for item in to_stage:
            dest = f"{prefix}/{item.name}"
            try:
                await upload_to_storage(item.data, dest)
                item.url = dest
            except Exception as exc:
                warnings.append(f"failed to upload {item.name}")
                logger.warning("caller_bucket upload failed: %s", exc)
                item.staged = False
    else:
        base = mcp_public_base()
        if not base and to_stage:
            warnings.append("MCP_PUBLIC_URL is not set; media[].url is empty")
        for item in to_stage:
            try:
                if base:
                    item.url = build_bytes_fetch_url(item.data, item.name.rsplit(".", 1)[-1], cfg.media_ttl_sec)
                else:
                    register_fetch_bytes(item.data, item.content_type, cfg.media_ttl_sec)
            except Exception as exc:
                item.staged = False
                warnings.append(f"failed to stage {item.name}")
                logger.warning("fetch_token stage failed: %s", exc)

    return [item for item in kept if item.staged], warnings


def public_media(items: list[MediaItem]) -> list[dict[str, Any]]:
    rows = []
    for item in items:
        if not item.staged:
            continue
        row: dict[str, Any] = {
            "name": item.name,
            "content_type": item.content_type,
            "bytes": len(item.data),
            "url": item.url,
            "page": item.page,
            "kind": item.kind,
            "place": item.place,
        }
        if item.table:
            row["table"] = item.table
        rows.append(row)
    return rows


def bind_media_names(pages, items: list[MediaItem]) -> None:
    from aiecs.tools.office_tool.core.read_markdown import MdBlock

    lookup = {key: item for item in items if item.staged for key in item.keys}
    for page in pages:
        for block in page.blocks:
            if not isinstance(block, MdBlock) or not block.media_key:
                continue
            item = lookup.get(block.media_key)
            if item is None:
                block.media_name = None
                continue
            if item.data:
                block.media_name = item.name
                block.alt = block.alt or item.alt or item.kind
            else:
                block.media_name = None
            if item.table:
                block.table = item.table


def _event_to_block(event: BodyEvent):
    from aiecs.tools.office_tool.core.read_markdown import MdBlock, element_to_block

    if event.block_type == "image":
        return MdBlock(
            type="image",
            alt=event.alt or "image",
            text=event.alt or "",
            table=event.table,
            media_key=event.media_key,
        )
    if event.block_type == "table" and event.rows:
        return MdBlock(type="table", rows=event.rows)
    return element_to_block({"type": event.block_type, "text": event.text, "level": event.level})


def apply_events_to_pages(pages, events: list[BodyEvent], file_ext: str):
    from aiecs.tools.office_tool.core.read_markdown import MdPage

    ext = (file_ext or "").lower().lstrip(".")
    if ext in {"xlsx", "xlsm"}:
        by_page: dict[int | None, list[BodyEvent]] = {}
        for event in events:
            by_page.setdefault(event.page, []).append(event)
        for page in pages:
            for event in by_page.get(page.page, []):
                block = _event_to_block(event)
                if block:
                    page.blocks.append(block)
        return pages

    if ext in {"pptx", "pptm", "ppsx"}:
        grouped: dict[int | None, list[BodyEvent]] = {}
        order: list[int | None] = []
        for event in events:
            if event.page not in grouped:
                grouped[event.page] = []
                order.append(event.page)
            grouped[event.page].append(event)
        built: list[MdPage] = []
        for page_no in order:
            blocks = []
            for event in grouped[page_no]:
                block = _event_to_block(event)
                if block:
                    blocks.append(block)
            built.append(MdPage(page=page_no, blocks=blocks, show_marker=page_no is not None))
        return built or pages

    by_page = {}
    for event in events:
        by_page.setdefault(event.page, []).append(event)
    existing = {page.page: page for page in pages}
    page_nos = sorted({p for p in list(existing) + list(by_page) if p is not None})
    out: list = []
    for page_no in page_nos:
        page = existing.get(page_no) or MdPage(page=page_no, blocks=[])
        headers = [b for b in page.blocks if b.type == "header"]
        footers = [b for b in page.blocks if b.type == "footer"]
        footnotes = [b for b in page.blocks if b.type == "footnote"]
        body_blocks = []
        header_media = []
        footer_media = []
        for event in by_page.get(page_no, []):
            block = _event_to_block(event)
            if not block:
                continue
            if event.place == "header":
                header_media.append(block)
            elif event.place == "footer":
                footer_media.append(block)
            else:
                body_blocks.append(block)
        sidecar_body = [b for b in page.blocks if b.type not in {"header", "footer", "footnote", "image"}]
        if body_blocks:
            text_from_xml = any(b.type != "image" for b in body_blocks)
            if not text_from_xml and sidecar_body:
                merged = []
                si = 0
                for block in body_blocks:
                    if block.type == "image" and si < len(sidecar_body):
                        merged.append(sidecar_body[si])
                        si += 1
                    merged.append(block)
                while si < len(sidecar_body):
                    merged.append(sidecar_body[si])
                    si += 1
                body_blocks = merged
        else:
            body_blocks = sidecar_body
        page.blocks = headers + header_media + body_blocks + footer_media + footers + footnotes
        out.append(page)
    for page_no, event_list in by_page.items():
        if page_no is None:
            blocks = [_event_to_block(e) for e in event_list]
            blocks = [b for b in blocks if b]
            if blocks:
                out.append(MdPage(page=None, blocks=blocks, show_marker=False))
    return out or pages
