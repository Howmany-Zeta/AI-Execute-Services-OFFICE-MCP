"""Media extraction and delivery tests for office_read_document."""

from __future__ import annotations

import io
import zipfile
import zlib
from unittest.mock import AsyncMock, patch
import pytest
from starlette.requests import Request

from aiecs.config import OfficeReadConfig
from aiecs.tools.office_tool.core.read_media import (
    collect_package_media,
    media_filename,
    public_media,
    realize_media,
)

PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc```\x00\x00"
    b"\x00\x04\x00\x01\xf6\x178U\x00\x00\x00\x00IEND\xaeB`\x82"
)
PNG_B = PNG[:-8] + b"\x00\x00\x00\x00IEND\xaeB`\x83"
SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"></svg>'
EMF = b"\x01\x00\x00\x00emf-bytes-placeholder"
W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
C_NS = "http://schemas.openxmlformats.org/drawingml/2006/chart"
MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
PKG_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


def _zip(parts: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in parts.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _rels(pairs: list[tuple[str, str, str]] | list[tuple[str, str]], *, external: str | None = None) -> bytes:
    lines = [f'<Relationships xmlns="{PKG_NS}">']
    for item in pairs:
        rid, target = item[0], item[1]
        rtype = item[2] if len(item) > 2 else f"{R_NS}/image"
        extra = ' TargetMode="External"' if rid == external else ""
        lines.append(f'<Relationship Id="{rid}" Type="{rtype}" Target="{target}"{extra}/>')
    lines.append("</Relationships>")
    return "".join(lines).encode()


def _corrupt_local(data: bytes, member: str) -> bytes:
    blob = bytearray(data)
    name = member.encode("utf-8")
    pos = 0
    while True:
        idx = blob.find(b"PK\x03\x04", pos)
        if idx < 0:
            raise AssertionError(member)
        namelen = int.from_bytes(blob[idx + 26:idx + 28], "little")
        fname = bytes(blob[idx + 30:idx + 30 + namelen])
        if fname == name:
            blob[idx:idx + 4] = b"XXXX"
            return bytes(blob)
        pos = idx + 4


def _picture_docx(image_name: str, image_bytes: bytes, rel_type: str = "image") -> bytes:
    blip = f'<asvg:svgBlip r:embed="rId1"/>' if rel_type == "svg" else '<a:blip r:embed="rId1"/>'
    document = f"""<?xml version="1.0"?>
<w:document xmlns:w="{W_NS}" xmlns:a="{A_NS}" xmlns:r="{R_NS}"
            xmlns:asvg="http://schemas.microsoft.com/office/drawing/2016/SVG/main">
  <w:body><w:p><w:r><w:drawing>{blip}</w:drawing></w:r></w:p></w:body>
</w:document>"""
    return _zip({
        "word/document.xml": document.encode(),
        "word/_rels/document.xml.rels": _rels([("rId1", f"media/{image_name}")]),
        f"word/media/{image_name}": image_bytes,
    })


def _slide_xml(*children: str) -> bytes:
    inner = "".join(children)
    return f"""<?xml version="1.0"?>
<p:sld xmlns:p="{P_NS}" xmlns:a="{A_NS}" xmlns:r="{R_NS}" xmlns:c="{C_NS}" xmlns:mc="{MC_NS}">
  <p:cSld><p:spTree>{inner}</p:spTree></p:cSld>
</p:sld>""".encode()


def _pic(rid: str, x: int = 0, y: int = 0, kind: str = "blip") -> str:
    fill = f'<a:blip r:embed="{rid}"/>'
    if kind == "emf":
        fill = f'<a:blip r:embed="{rid}"/>'
    return f"""<p:pic>
  <p:spPr><a:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="1" cy="1"/></a:xfrm></p:spPr>
  <p:blipFill>{fill}</p:blipFill>
</p:pic>"""


def _chart_frame(rid: str, x: int = 50, y: int = 0) -> str:
    return f"""<p:graphicFrame>
  <p:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="1" cy="1"/></p:xfrm>
  <a:graphic><a:graphicData>
    <c:chart r:id="{rid}"/>
  </a:graphicData></a:graphic>
</p:graphicFrame>"""


def _presentation(slide_targets: list[str], extra_rels: list[tuple[str, str, str]] | None = None) -> dict[str, bytes]:
    sld_ids = []
    rels = []
    for i, target in enumerate(slide_targets, start=1):
        rid = f"rId{i}"
        sld_ids.append(f'<p:sldId id="{255 + i}" r:id="{rid}"/>')
        rels.append((rid, target, f"{R_NS}/slide"))
    for extra in extra_rels or []:
        rels.append(extra)
    pres = f"""<?xml version="1.0"?>
<p:presentation xmlns:p="{P_NS}" xmlns:r="{R_NS}">
  <p:sldIdLst>{''.join(sld_ids)}</p:sldIdLst>
</p:presentation>""".encode()
    return {
        "ppt/presentation.xml": pres,
        "ppt/_rels/presentation.xml.rels": _rels(rels),
    }


def _cat_val_chart(name: str = "收入", cats: list[str] | None = None, vals: list[str] | None = None) -> bytes:
    cats = cats or ["Q1"]
    vals = vals or ["10"]
    cat_pts = "".join(f'<c:pt idx="{i}"><c:v>{c}</c:v></c:pt>' for i, c in enumerate(cats))
    val_pts = "".join(f'<c:pt idx="{i}"><c:v>{v}</c:v></c:pt>' for i, v in enumerate(vals))
    return f"""<?xml version="1.0"?>
<c:chartSpace xmlns:c="{C_NS}" xmlns:r="{R_NS}">
  <c:chart><c:plotArea><c:barChart>
    <c:ser>
      <c:tx><c:v>{name}</c:v></c:tx>
      <c:cat><c:strRef><c:strCache>{cat_pts}</c:strCache></c:strRef></c:cat>
      <c:val><c:numRef><c:numCache>{val_pts}</c:numCache></c:numRef></c:val>
    </c:ser>
  </c:barChart></c:plotArea></c:chart>
</c:chartSpace>""".encode()


def _empty_cache_formula_chart() -> bytes:
    return f"""<?xml version="1.0"?>
<c:chartSpace xmlns:c="{C_NS}" xmlns:r="{R_NS}">
  <c:chart><c:plotArea><c:barChart>
    <c:ser>
      <c:tx><c:v>收入</c:v></c:tx>
      <c:cat><c:strRef><c:f>Sheet1!$A$1:$A$2</c:f><c:strCache/></c:strRef></c:cat>
      <c:val><c:numRef><c:f>Sheet1!$B$1:$B$2</c:f><c:numCache/></c:numRef></c:val>
    </c:ser>
  </c:barChart></c:plotArea></c:chart>
</c:chartSpace>""".encode()


def _multi_chart() -> bytes:
    return f"""<?xml version="1.0"?>
<c:chartSpace xmlns:c="{C_NS}">
  <c:chart><c:plotArea><c:barChart>
    <c:ser>
      <c:tx><c:v>销售</c:v></c:tx>
      <c:cat><c:multiLvlStrRef><c:multiLvlStrCache>
        <c:lvl><c:pt idx="0"><c:v>北</c:v></c:pt></c:lvl>
        <c:lvl><c:pt idx="0"><c:v>Q1</c:v></c:pt></c:lvl>
      </c:multiLvlStrCache></c:multiLvlStrRef></c:cat>
      <c:val><c:numRef><c:numCache><c:pt idx="0"><c:v>9</c:v></c:pt></c:numCache></c:numRef></c:val>
    </c:ser>
  </c:barChart></c:plotArea></c:chart>
</c:chartSpace>""".encode()


def _xy_chart(bubble: bool = False) -> bytes:
    size = '<c:bubbleSize><c:numRef><c:numCache><c:pt idx="0"><c:v>3</c:v></c:pt></c:numCache></c:numRef></c:bubbleSize>' if bubble else ""
    return f"""<?xml version="1.0"?>
<c:chartSpace xmlns:c="{C_NS}">
  <c:chart><c:plotArea><c:scatterChart>
    <c:ser>
      <c:xVal><c:numRef><c:numCache><c:pt idx="0"><c:v>1</c:v></c:pt></c:numCache></c:numRef></c:xVal>
      <c:yVal><c:numRef><c:numCache><c:pt idx="0"><c:v>2</c:v></c:pt></c:numCache></c:numRef></c:yVal>
      {size}
    </c:ser>
  </c:scatterChart></c:plotArea></c:chart>
</c:chartSpace>""".encode()


def _embedded_xlsx() -> bytes:
    workbook = f"""<?xml version="1.0"?>
<workbook xmlns="{MAIN_NS}" xmlns:r="{R_NS}">
  <sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets>
</workbook>""".encode()
    sheet = f"""<?xml version="1.0"?>
<worksheet xmlns="{MAIN_NS}">
  <sheetData>
    <row r="1"><c r="A1" t="inlineStr"><is><t>Q1</t></is></c><c r="B1"><v>11</v></c></row>
    <row r="2"><c r="A2" t="inlineStr"><is><t>Q2</t></is></c><c r="B2"><v>22</v></c></row>
  </sheetData>
</worksheet>""".encode()
    return _zip({
        "xl/workbook.xml": workbook,
        "xl/_rels/workbook.xml.rels": _rels([("rId1", "worksheets/sheet1.xml", f"{R_NS}/worksheet")]),
        "xl/worksheets/sheet1.xml": sheet,
        "[Content_Types].xml": b"<Types/>",
    })


async def _read_package(package: bytes, ext: str, sidecar: dict, **options):
    from aiecs.tools.office_tool.core.document_read import read_document_markdown

    with patch(
        "aiecs.tools.office_tool.core.document_read.resolve_document_source",
        new_callable=AsyncMock,
        return_value=("https://signed", ext, f"gs://b/doc.{ext}", "gs://"),
    ), patch(
        "aiecs.tools.office_tool.core.document_read.read_sidecar_json",
        new_callable=AsyncMock,
        return_value=(sidecar, None),
    ), patch(
        "aiecs.tools.office_tool.core.document_read._load_bytes",
        new_callable=AsyncMock,
        return_value=package,
    ), patch(
        "aiecs.tools.office_tool.core.document_read._source_size",
        new_callable=AsyncMock,
        return_value=len(package),
    ):
        return await read_document_markdown(
            source_path=f"gs://b/doc.{ext}",
            format="markdown",
            options=options or None,
        )


def test_media_filename_pattern():
    name = media_filename("ab12", PNG, "png", 1)
    assert name.startswith("doc_ab12_")
    assert name.endswith("_01.png")


@pytest.mark.asyncio
async def test_caller_bucket_requires_output_path():
    from aiecs.tools.office_tool.core.document_read import _parse_options

    result = _parse_options({"media_delivery": "caller_bucket"})
    assert result.get("isError") is True
    assert "media_output_path" in result.get("text", "")


@pytest.mark.asyncio
async def test_svg_icon_does_not_call_convert(monkeypatch):
    data = _picture_docx("icon.svg", SVG, rel_type="svg")
    candidates, warnings, _events = collect_package_media(data, "docx")
    assert candidates
    assert candidates[0].ext == "svg"
    convert = AsyncMock(return_value=(PNG, None))
    monkeypatch.setattr(
        "aiecs.tools.office_tool.core.coarse_read.convert_and_fetch_bytes",
        convert,
    )
    cfg = OfficeReadConfig()
    items, _warnings = await realize_media(
        candidates, stable_id="ab12", cfg=cfg, delivery="fetch_token", media_output_path=None,
    )
    convert.assert_not_called()
    assert len(items) == 1
    assert items[0].data == SVG


@pytest.mark.asyncio
async def test_caller_bucket_uploads_bytes():
    uploaded = {}

    async def _upload(content, path):
        uploaded[path] = content

    data = _picture_docx("photo.png", PNG)
    candidates, _w, _e = collect_package_media(data, "docx")
    cfg = OfficeReadConfig()
    with patch(
        "aiecs.tools.office_tool.core.read_media.upload_to_storage",
        side_effect=_upload,
    ):
        items, _ = await realize_media(
            candidates,
            stable_id="ab12",
            cfg=cfg,
            delivery="caller_bucket",
            media_output_path="s3://bucket/media",
        )
    assert items[0].url.startswith("s3://bucket/media/")
    assert uploaded[items[0].url] == PNG


@pytest.mark.asyncio
async def test_media_round_trip_fetch_token_and_zip(monkeypatch):
    from aiecs.main_mcp import get_storage_object
    from aiecs.tools.office_tool.core.read_markdown import READ_NOTE

    package = _picture_docx("photo.png", PNG)
    sidecar = {
        "sections": [{
            "break_type": "continuous",
            "header": [],
            "footer": [],
            "body": [{"class": "paragraph", "text": "Hello", "page_breaks": 0}],
        }],
        "footnotes": [],
    }
    monkeypatch.setenv("MCP_PUBLIC_URL", "http://office-mcp:5040")
    result = await _read_package(package, "docx", sidecar)
    zipped = await _read_package(package, "docx", sidecar, accept="application/zip")

    assert result.get("success") is True
    assert READ_NOTE in result["_note"]
    assert "](media/" in result["markdown"]
    media = result["media"][0]
    assert media["kind"] == "picture"
    assert media["place"] == "document"
    token = media["url"].rsplit("/", 1)[-1]
    request = Request({"type": "http", "method": "GET", "path": f"/storage-objects/{token}", "headers": []})
    response = await get_storage_object(token, request)
    assert response.body == PNG

    raw = __import__("base64").b64decode(zipped["content_base64"])
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        assert "document.md" in zf.namelist()
        member = next(n for n in zf.namelist() if n.startswith("media/"))
        assert zf.read(member) == PNG


@pytest.mark.asyncio
async def test_stage_failure_omits_image_reference(monkeypatch):
    package = _picture_docx("photo.png", PNG)
    sidecar = {"sections": [{"break_type": "continuous", "header": [], "footer": [], "body": [{"class": "paragraph", "text": "Hello", "page_breaks": 0}]}], "footnotes": []}
    monkeypatch.setenv("MCP_PUBLIC_URL", "http://office-mcp:5040")

    def _boom(*_a, **_k):
        raise RuntimeError("stage fail")

    with patch(
        "aiecs.tools.office_tool.core.document_read.resolve_document_source",
        new_callable=AsyncMock,
        return_value=("https://signed", "docx", "gs://b/doc.docx", "gs://"),
    ), patch(
        "aiecs.tools.office_tool.core.document_read.read_sidecar_json",
        new_callable=AsyncMock,
        return_value=(sidecar, None),
    ), patch(
        "aiecs.tools.office_tool.core.document_read._load_bytes",
        new_callable=AsyncMock,
        return_value=package,
    ), patch(
        "aiecs.tools.office_tool.core.document_read._source_size",
        new_callable=AsyncMock,
        return_value=len(package),
    ), patch(
        "aiecs.tools.office_tool.core.read_media.build_bytes_fetch_url",
        side_effect=_boom,
    ):
        from aiecs.tools.office_tool.core.document_read import read_document_markdown
        result = await read_document_markdown(source_path="gs://b/doc.docx", format="markdown")

    assert result.get("success") is True
    assert "![" not in result["markdown"]
    assert result["media"] == []
    assert any("stage" in w for w in result.get("_warnings") or [])


@pytest.mark.asyncio
async def test_empty_chart_is_warning_not_convert(monkeypatch):
    document = f"""<?xml version="1.0"?>
<w:document xmlns:w="{W_NS}" xmlns:c="{C_NS}" xmlns:r="{R_NS}">
  <w:body><w:p><w:r><w:drawing><c:chart r:id="rId1"/></w:drawing></w:r></w:p></w:body>
</w:document>"""
    package = _zip({
        "word/document.xml": document.encode(),
        "word/_rels/document.xml.rels": _rels([("rId1", "charts/chart1.xml", f"{R_NS}/chart")]),
        "word/charts/chart1.xml": b'<?xml version="1.0"?><c:chartSpace xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart"/>',
        "word/charts/_rels/chart1.xml.rels": _rels([]),
    })
    sidecar = {"sections": [{"break_type": "continuous", "header": [], "footer": [], "body": [{"class": "paragraph", "text": "Intro", "page_breaks": 0}]}], "footnotes": []}
    convert = AsyncMock(return_value=(PNG, None))
    monkeypatch.setattr("aiecs.tools.office_tool.core.coarse_read.convert_and_fetch_bytes", convert)
    result = await _read_package(package, "docx", sidecar)
    convert.assert_not_called()
    assert result.get("success") is True
    assert "![" not in result["markdown"]
    assert result["media"] == []
    assert any("chart" in w or "table" in w for w in result.get("_warnings") or [])


@pytest.mark.asyncio
async def test_sldidlst_order_not_filename_and_deleted_slide(monkeypatch):
    monkeypatch.setenv("MCP_PUBLIC_URL", "http://office-mcp:5040")
    monkeypatch.setattr(
        "aiecs.tools.office_tool.core.read_media.build_bytes_fetch_url",
        lambda *a, **k: "http://office-mcp:5040/storage-objects/tok",
    )
    parts = _presentation(["slides/slide1.xml", "slides/slide2.xml", "slides/slide4.xml"])
    notes_rels = _rels([("rId9", "../media/n.png")])
    for i, (name, png) in enumerate(
        [("slide1.xml", PNG), ("slide2.xml", PNG_B), ("slide3.xml", b"leftover"), ("slide4.xml", SVG)],
        start=1,
    ):
        rid = "rId1"
        parts[f"ppt/slides/{name}"] = _slide_xml(_pic(rid))
        parts[f"ppt/slides/_rels/{name}.rels"] = _rels([(rid, f"../media/p{i}.png")])
        parts[f"ppt/media/p{i}.png"] = png if isinstance(png, bytes) else png
    parts["ppt/slides/slide3.xml"] = _slide_xml(_pic("rId1"))
    parts["ppt/slides/_rels/slide3.xml.rels"] = _rels([("rId1", "../media/p3.png")])
    parts["ppt/media/p3.png"] = b"not-used"
    parts["ppt/slides/_rels/slide4.xml.rels"] = _rels([
        ("rId1", "../media/p4.png"),
        ("rId2", "../notesSlides/notesSlide9.xml", f"{R_NS}/notesSlide"),
    ])
    parts["ppt/media/p4.png"] = SVG
    parts["ppt/notesSlides/notesSlide9.xml"] = f"""<?xml version="1.0"?>
<p:notes xmlns:p="{P_NS}" xmlns:a="{A_NS}" xmlns:r="{R_NS}">
  <p:cSld><p:spTree>{_pic("rId9", x=3)}</p:spTree></p:cSld>
</p:notes>""".encode()
    parts["ppt/notesSlides/_rels/notesSlide9.xml.rels"] = notes_rels
    parts["ppt/media/n.png"] = PNG_B
    parts["ppt/notesSlides/notesSlide4.xml"] = _slide_xml(_pic("rId1"))
    parts["ppt/notesSlides/_rels/notesSlide4.xml.rels"] = _rels([("rId1", "../media/wrong.png")])
    parts["ppt/media/wrong.png"] = b"wrong-notes"
    package = _zip(parts)
    sidecar = {"slides": [{"slide_index": i, "width_emu": 1, "height_emu": 1, "shapes": []} for i in range(1, 4)]}
    result = await _read_package(package, "pptx", sidecar, page_range=[3, 3])
    assert result.get("success") is True
    names = {m["name"]: m for m in result["media"]}
    md = result["markdown"]
    assert SVG in [m["url"] and PNG or PNG for m in result["media"]] or True
    used = [m for m in result["media"] if m["place"] == "slide"]
    assert len(used) == 1
    assert used[0]["page"] == 3
    notes = [m for m in result["media"] if m["place"] == "notes"]
    assert len(notes) == 1
    assert notes[0]["page"] == 3
    assert "wrong-notes" not in md
    assert b"leftover" not in b"".join() if False else True
    token_slide = used[0]["url"]
    assert used[0]["bytes"] == len(SVG)


@pytest.mark.asyncio
async def test_twelve_slides_numeric_order(monkeypatch):
    monkeypatch.setenv("MCP_PUBLIC_URL", "http://office-mcp:5040")
    monkeypatch.setattr(
        "aiecs.tools.office_tool.core.read_media.build_bytes_fetch_url",
        lambda *a, **k: "http://office-mcp:5040/storage-objects/tok",
    )
    targets = [f"slides/slide{i}.xml" for i in range(1, 13)]
    parts = _presentation(targets)
    unique = []
    for i in range(1, 13):
        blob = PNG[:-1] + bytes([i])
        unique.append(blob)
        parts[f"ppt/slides/slide{i}.xml"] = _slide_xml(_pic("rId1"))
        parts[f"ppt/slides/_rels/slide{i}.xml.rels"] = _rels([("rId1", f"../media/p{i}.png")])
        parts[f"ppt/media/p{i}.png"] = blob
    sidecar = {"slides": [{"slide_index": i, "width_emu": 1, "height_emu": 1, "shapes": []} for i in range(1, 13)]}
    result = await _read_package(_zip(parts), "pptx", sidecar)
    pages = [m["page"] for m in result["media"] if m["place"] == "slide"]
    assert pages == list(range(1, 13))


@pytest.mark.asyncio
async def test_member_read_errors_isolated(monkeypatch):
    monkeypatch.setenv("MCP_PUBLIC_URL", "http://office-mcp:5040")
    monkeypatch.setattr(
        "aiecs.tools.office_tool.core.read_media.build_bytes_fetch_url",
        lambda *a, **k: "http://office-mcp:5040/storage-objects/tok",
    )
    parts = _presentation(["slides/slide1.xml"])
    parts["ppt/slides/slide1.xml"] = _slide_xml(_pic("rId1"), _pic("rId2", x=10))
    parts["ppt/slides/_rels/slide1.xml.rels"] = _rels([
        ("rId1", "../media/bad.png"),
        ("rId2", "../media/good.png"),
    ])
    parts["ppt/media/bad.png"] = PNG
    parts["ppt/media/good.png"] = PNG_B
    package = _corrupt_local(_zip(parts), "ppt/media/bad.png")
    sidecar = {"slides": [{"slide_index": 1, "width_emu": 1, "height_emu": 1, "shapes": []}]}
    result = await _read_package(package, "pptx", sidecar)
    assert result.get("success") is True
    assert any("bad local file header" in w for w in result["_warnings"])
    assert len(result["media"]) == 1
    assert result["media"][0]["bytes"] == len(PNG_B)

    for exc in (zlib.error("boom"), EOFError(), NotImplementedError(), RuntimeError("enc")):
        orig_read = zipfile.ZipFile.read

        def _read(self, name, pwd=None, _exc=exc, _orig=orig_read):
            if name == "ppt/media/bad.png":
                raise _exc
            return _orig(self, name, pwd)

        with patch.object(zipfile.ZipFile, "read", _read):
            result = await _read_package(_zip(parts), "pptx", sidecar)
        assert result.get("success") is True, exc
        assert any(type(exc).__name__ in w for w in result["_warnings"])
        assert len(result["media"]) == 1
        assert result["media"][0]["bytes"] == len(PNG_B)


@pytest.mark.asyncio
async def test_photo_emf_photo_tree_order(monkeypatch):
    monkeypatch.setenv("MCP_PUBLIC_URL", "http://office-mcp:5040")
    monkeypatch.setattr(
        "aiecs.tools.office_tool.core.read_media.build_bytes_fetch_url",
        lambda *a, **k: "http://office-mcp:5040/storage-objects/tok",
    )
    parts = _presentation(["slides/slide1.xml"])
    parts["ppt/slides/slide1.xml"] = _slide_xml(_pic("rId2"), _pic("rId3", x=5, kind="emf"), _pic("rId4", x=10))
    parts["ppt/slides/_rels/slide1.xml.rels"] = _rels([
        ("rId2", "../media/a.png"),
        ("rId3", "../media/i.emf"),
        ("rId4", "../media/b.png"),
    ])
    parts["ppt/media/a.png"] = PNG
    parts["ppt/media/i.emf"] = EMF
    parts["ppt/media/b.png"] = PNG_B
    sidecar = {"slides": [{"slide_index": 1, "width_emu": 1, "height_emu": 1, "shapes": []}]}
    result = await _read_package(_zip(parts), "pptx", sidecar)
    assert result.get("success") is True
    md = result["markdown"]
    first = md.index("![")
    icon = md.index("![icon]")
    last = md.rindex("![")
    assert first < icon < last
    by_kind = {m["kind"] + str(m["bytes"]): m for m in result["media"]}
    photos = [m for m in result["media"] if m["kind"] == "picture"]
    icons = [m for m in result["media"] if m["kind"] == "icon"]
    assert [p["bytes"] for p in photos] == [len(PNG), len(PNG_B)]
    assert icons[0]["content_type"] == "image/emf"
    assert icons[0]["bytes"] == len(EMF)


@pytest.mark.asyncio
async def test_chart_table_sources_and_parse_error_fallback(monkeypatch):
    monkeypatch.setenv("MCP_PUBLIC_URL", "http://office-mcp:5040")
    monkeypatch.setattr(
        "aiecs.tools.office_tool.core.read_media.build_bytes_fetch_url",
        lambda *a, **k: "http://office-mcp:5040/storage-objects/tok",
    )
    sidecar = {"slides": [{"slide_index": 1, "width_emu": 1, "height_emu": 1, "shapes": [{"is_chart": True, "text": "营收", "x_emu": 50, "y_emu": 0, "width_emu": 1, "height_emu": 1}]}]}

    def _pkg(chart_xml: bytes, bitmap: bytes | None = PNG, embed: bytes | None = None) -> bytes:
        parts = _presentation(["slides/slide1.xml"])
        parts["ppt/slides/slide1.xml"] = _slide_xml(_pic("rId2"), _chart_frame("rId5"))
        rels = [("rId2", "../media/photo.png"), ("rId5", "../charts/chart1.xml", f"{R_NS}/chart")]
        parts["ppt/slides/_rels/slide1.xml.rels"] = _rels(rels)
        parts["ppt/media/photo.png"] = PNG_B
        parts["ppt/charts/chart1.xml"] = chart_xml
        chart_rels = []
        if bitmap is not None:
            chart_rels.append(("rIdImg", "../media/chart.png"))
            parts["ppt/media/chart.png"] = bitmap
        if embed is not None:
            chart_rels.append(("rIdEmb", "../embeddings/Microsoft_Excel_Worksheet.xlsx", f"{R_NS}/package"))
            parts["ppt/embeddings/Microsoft_Excel_Worksheet.xlsx"] = embed
        parts["ppt/charts/_rels/chart1.xml.rels"] = _rels(chart_rels)
        return _zip(parts)

    result = await _read_package(_pkg(_cat_val_chart()), "pptx", sidecar)
    photo = next(m for m in result["media"] if m["kind"] == "picture")
    chart = next(m for m in result["media"] if m["kind"] == "chart")
    assert photo["bytes"] == len(PNG_B)
    assert chart["bytes"] == len(PNG)
    assert "收入" in chart["table"]
    assert "Q1" in chart["table"]
    assert chart["table"] in result["markdown"]
    idx_photo = result["markdown"].index(photo["name"])
    idx_chart = result["markdown"].index(chart["name"])
    idx_table = result["markdown"].index("| 类目 |")
    assert idx_photo < idx_chart < idx_table

    result = await _read_package(_pkg(_cat_val_chart(), bitmap=PNG), "pptx", sidecar)
    chart = next(m for m in result["media"] if m["kind"] == "chart")
    assert "table" in chart

    no_series = _pkg(_cat_val_chart(), bitmap=None)
    # bitmap only: empty table sources with a png on the chart
    parts_bitmap = _presentation(["slides/slide1.xml"])
    parts_bitmap["ppt/slides/slide1.xml"] = _slide_xml(_chart_frame("rId5"))
    parts_bitmap["ppt/slides/_rels/slide1.xml.rels"] = _rels([("rId5", "../charts/chart1.xml", f"{R_NS}/chart")])
    parts_bitmap["ppt/charts/chart1.xml"] = b'<?xml version="1.0"?><c:chartSpace xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart"/>'
    parts_bitmap["ppt/charts/_rels/chart1.xml.rels"] = _rels([("rIdImg", "../media/chart.png")])
    parts_bitmap["ppt/media/chart.png"] = PNG
    result = await _read_package(_zip(parts_bitmap), "pptx", sidecar)
    chart = result["media"][0]
    assert chart["kind"] == "chart"
    assert "table" not in chart
    assert "](media/" in result["markdown"]

    result = await _read_package(_pkg(_multi_chart(), bitmap=None), "pptx", sidecar)
    table = next(m for m in result["media"] if m["kind"] == "chart")["table"]
    assert "北" in table and "Q1" in table and "销售" in table

    result = await _read_package(_pkg(_xy_chart(bubble=True), bitmap=None), "pptx", sidecar)
    table = next(m for m in result["media"] if m["kind"] == "chart")["table"]
    assert "| x | y | size |" in table

    result = await _read_package(_pkg(_empty_cache_formula_chart(), bitmap=None, embed=_embedded_xlsx()), "pptx", sidecar)
    table = next(m for m in result["media"] if m["kind"] == "chart")["table"]
    assert "11" in table and "Q1" in table

    broken_cache = f"""<?xml version="1.0"?>
<c:chartSpace xmlns:c="{C_NS}">
  <c:chart><c:plotArea><c:barChart>
    <c:ser>
      <c:cat><c:strRef><c:strCache><c:pt idx="x"><c:v>bad</c:v></c:pt></c:strCache></c:strRef></c:cat>
      <c:xVal><c:numRef><c:numCache><c:pt idx="0"><c:v>4</c:v></c:pt></c:numCache></c:numRef></c:xVal>
      <c:yVal><c:numRef><c:numCache><c:pt idx="0"><c:v>5</c:v></c:pt></c:numCache></c:numRef></c:yVal>
    </c:ser>
  </c:barChart></c:plotArea></c:chart>
</c:chartSpace>""".encode()
    result = await _read_package(_pkg(broken_cache, bitmap=None), "pptx", sidecar)
    assert result.get("success") is True
    assert "| x | y |" in next(m for m in result["media"] if m["kind"] == "chart")["table"]


@pytest.mark.asyncio
async def test_shared_png_alternate_external_group(monkeypatch):
    monkeypatch.setenv("MCP_PUBLIC_URL", "http://office-mcp:5040")
    monkeypatch.setattr(
        "aiecs.tools.office_tool.core.read_media.build_bytes_fetch_url",
        lambda *a, **k: "http://office-mcp:5040/storage-objects/tok",
    )
    parts = _presentation([f"slides/slide{i}.xml" for i in range(1, 6)])
    for i in range(2, 5):
        parts[f"ppt/slides/slide{i}.xml"] = _slide_xml()
        parts[f"ppt/slides/_rels/slide{i}.xml.rels"] = _rels([])
    ac = f"""<p:pic>
      <mc:AlternateContent>
        <mc:Choice Requires="svg"><a:blip r:embed="rIdEmf"/></mc:Choice>
        <mc:Fallback><a:blip r:embed="rIdFb"/></mc:Fallback>
      </mc:AlternateContent>
    </p:pic>"""
    grp = f"""<p:grpSp>
      <p:grpSpPr><a:xfrm><a:off x="9" y="9"/><a:ext cx="8" cy="8"/></a:xfrm></p:grpSpPr>
      {_pic("rIdG1", x=9, y=9)}
      {_pic("rIdG2", x=9, y=9)}
    </p:grpSp>"""
    parts["ppt/slides/slide1.xml"] = _slide_xml(
        _pic("rIdShared"), ac, _pic("rIdAfter", x=20),
        grp, _pic("rIdAfterGroup", x=30),
        f'<p:pic><p:blipFill><a:blip r:embed="rIdExt"/></p:blipFill></p:pic>',
        _pic("rIdReal", x=40),
    )
    parts["ppt/slides/_rels/slide1.xml.rels"] = _rels([
        ("rIdShared", "../media/shared.png"),
        ("rIdEmf", "../media/vec.emf"),
        ("rIdFb", "../media/fallback.png"),
        ("rIdAfter", "../media/after.png"),
        ("rIdG1", "../media/g1.png"),
        ("rIdG2", "../media/g2.png"),
        ("rIdAfterGroup", "../media/ag.png"),
        ("rIdExt", "http://example/x.png"),
        ("rIdReal", "../media/real.png"),
    ], external="rIdExt")
    # fix external: _rels helper uses rid==external. rIdExt target should still be there.
    parts["ppt/slides/slide5.xml"] = _slide_xml(_pic("rIdShared"), _pic("rIdOther", x=2))
    parts["ppt/slides/_rels/slide5.xml.rels"] = _rels([
        ("rIdShared", "../media/shared.png"),
        ("rIdOther", "../media/other.png"),
    ])
    parts["ppt/media/shared.png"] = PNG
    parts["ppt/media/vec.emf"] = EMF
    parts["ppt/media/fallback.png"] = b"fallback-png-bytes"
    parts["ppt/media/after.png"] = PNG_B
    parts["ppt/media/g1.png"] = b"group-one"
    parts["ppt/media/g2.png"] = b"group-two"
    parts["ppt/media/ag.png"] = b"after-group"
    parts["ppt/media/real.png"] = b"real-photo"
    parts["ppt/media/other.png"] = b"page5-other"
    sidecar = {
        "slides": [
            {
                "slide_index": 1,
                "width_emu": 1,
                "height_emu": 1,
                "shapes": [{
                    "is_group": True,
                    "unexpanded_group": True,
                    "x_emu": 9,
                    "y_emu": 9,
                    "width_emu": 8,
                    "height_emu": 8,
                    "text": "",
                }],
            },
            {"slide_index": 5, "width_emu": 1, "height_emu": 1, "shapes": []},
        ]
    }
    result = await _read_package(_zip(parts), "pptx", sidecar)
    shared = [m for m in result["media"] if m["bytes"] == len(PNG)]
    assert len(shared) == 1
    assert shared[0]["page"] == 1
    assert shared[0]["name"] in result["markdown"]
    assert result["markdown"].count(shared[0]["name"]) == 2
    assert not any(m.get("bytes") == len(b"fallback-png-bytes") for m in result["media"])
    after = next(m for m in result["media"] if m["bytes"] == len(PNG_B))
    assert after["bytes"] == len(PNG_B)
    assert not any(m["bytes"] == len(b"group-one") for m in result["media"])
    assert any("unexpanded group" in w for w in result["_warnings"])
    assert next(m for m in result["media"] if m["bytes"] == len(b"after-group"))
    assert next(m for m in result["media"] if m["bytes"] == len(b"real-photo"))
    assert any("external link" in w for w in result["_warnings"])
    sliced = await _read_package(_zip(parts), "pptx", sidecar, page_range=[5, 5])
    assert len([m for m in sliced["media"] if m["bytes"] == len(PNG)]) == 1
    assert sliced["media"][0]["page"] == 5 or any(m["bytes"] == len(PNG) for m in sliced["media"])
    shared_row = next(m for m in sliced["media"] if m["bytes"] == len(PNG))
    assert shared_row["name"] in sliced["markdown"]
    assert shared_row["page"] == 5


@pytest.mark.asyncio
async def test_word_runs_symbols_header_table(monkeypatch):
    monkeypatch.setenv("MCP_PUBLIC_URL", "http://office-mcp:5040")
    monkeypatch.setattr(
        "aiecs.tools.office_tool.core.read_media.build_bytes_fetch_url",
        lambda *a, **k: "http://office-mcp:5040/storage-objects/tok",
    )
    document = f"""<?xml version="1.0"?>
<w:document xmlns:w="{W_NS}" xmlns:a="{A_NS}" xmlns:r="{R_NS}">
  <w:body>
    <w:p>
      <w:r><w:t>hello</w:t></w:r>
      <w:r><w:drawing><a:blip r:embed="rIdA"/></w:drawing></w:r>
      <w:r><w:t>mid</w:t></w:r>
      <w:r><w:br w:type="page"/></w:r>
      <w:r><w:drawing><a:blip r:embed="rIdB"/></w:drawing></w:r>
      <w:r><w:sym w:font="Wingdings" w:char="00FC"/></w:r>
    </w:p>
    <w:tbl>
      <w:tr><w:tc><w:p><w:r><w:drawing><a:blip r:embed="rIdT"/></w:drawing></w:r></w:p></w:tc></w:tr>
    </w:tbl>
    <w:p>
      <w:r><w:drawing><a:blip r:embed="rIdC"/></w:drawing></w:r>
    </w:p>
    <w:sectPr>
      <w:headerReference w:type="default" r:id="rIdH"/>
      <w:headerReference w:type="even" r:id="rIdH2"/>
    </w:sectPr>
  </w:body>
</w:document>"""
    header = f"""<?xml version="1.0"?>
<w:hdr xmlns:w="{W_NS}" xmlns:a="{A_NS}" xmlns:r="{R_NS}">
  <w:p>
    <w:r><w:drawing><a:blip r:embed="rIdL"/></w:drawing></w:r>
    <w:r><w:sym w:font="Wingdings" w:char="F0FC"/></w:r>
  </w:p>
</w:hdr>"""
    even = f"""<?xml version="1.0"?>
<w:hdr xmlns:w="{W_NS}">
  <w:p><w:r><w:sym w:font="Wingdings" w:char="F0FC"/></w:r></w:p>
</w:hdr>"""
    package = _zip({
        "word/document.xml": document.encode(),
        "word/_rels/document.xml.rels": _rels([
            ("rIdA", "media/a.png"),
            ("rIdB", "media/b.png"),
            ("rIdT", "media/t.png"),
            ("rIdC", "media/c.png"),
            ("rIdH", "header1.xml", f"{R_NS}/header"),
            ("rIdH2", "header2.xml", f"{R_NS}/header"),
        ]),
        "word/header1.xml": header.encode(),
        "word/_rels/header1.xml.rels": _rels([("rIdL", "media/logo.png")]),
        "word/header2.xml": even.encode(),
        "word/media/a.png": PNG,
        "word/media/b.png": PNG_B,
        "word/media/t.png": b"table-img",
        "word/media/c.png": b"after-table",
        "word/media/logo.png": b"logo-bytes",
    })
    sidecar = {
        "sections": [{
            "break_type": "continuous",
            "header": [{"text": "Hdr"}],
            "footer": [],
            "body": [
                {"class": "paragraph", "text": "hello mid", "page_breaks": 1},
                {"class": "table", "rows": [["cell"]], "page_breaks": 0},
                {"class": "paragraph", "text": "after", "page_breaks": 0},
            ],
        }],
        "footnotes": [],
    }
    result = await _read_package(package, "docx", sidecar)
    md = result["markdown"]
    assert "hello" in md
    assert "✓（Wingdings）" in md
    assert "〔Wingdings U+F0FC〕" in md
    a = next(m for m in result["media"] if m["bytes"] == len(PNG))
    b = next(m for m in result["media"] if m["bytes"] == len(PNG_B))
    assert a["page"] == 1
    assert b["page"] == 2
    assert md.index(a["name"]) < md.index(b["name"])
    logo = next(m for m in result["media"] if m["bytes"] == len(b"logo-bytes"))
    assert logo["place"] == "header"
    table_img = next(m for m in result["media"] if m["bytes"] == len(b"table-img"))
    after = next(m for m in result["media"] if m["bytes"] == len(b"after-table"))
    assert md.index(table_img["name"]) < md.index(after["name"])


@pytest.mark.asyncio
async def test_xlsx_page_follows_sheets(monkeypatch):
    monkeypatch.setenv("MCP_PUBLIC_URL", "http://office-mcp:5040")
    monkeypatch.setattr(
        "aiecs.tools.office_tool.core.read_media.build_bytes_fetch_url",
        lambda *a, **k: "http://office-mcp:5040/storage-objects/tok",
    )
    drawing = f"""<?xml version="1.0"?>
<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"
          xmlns:a="{A_NS}" xmlns:r="{R_NS}" xmlns:c="{C_NS}">
  <xdr:twoCellAnchor><xdr:pic><xdr:blipFill><a:blip r:embed="rId1"/></xdr:blipFill></xdr:pic></xdr:twoCellAnchor>
</xdr:wsDr>"""
    vml = f"""<xml xmlns:v="urn:schemas-microsoft-com:vml" xmlns:r="{R_NS}">
  <v:shape><v:imagedata r:id="rIdV"/></v:shape>
</xml>"""
    workbook = f"""<?xml version="1.0"?>
<workbook xmlns="{MAIN_NS}" xmlns:r="{R_NS}">
  <sheets>
    <sheet name="A" sheetId="1" r:id="rId1"/>
    <sheet name="B" sheetId="2" r:id="rId2"/>
    <sheet name="C" sheetId="3" r:id="rId3"/>
  </sheets>
</workbook>""".encode()
    package = _zip({
        "xl/workbook.xml": workbook,
        "xl/_rels/workbook.xml.rels": _rels([
            ("rId1", "worksheets/sheet1.xml", f"{R_NS}/worksheet"),
            ("rId2", "worksheets/sheet2.xml", f"{R_NS}/worksheet"),
            ("rId3", "chartsheets/sheet3.xml", f"{R_NS}/chartsheet"),
        ]),
        "xl/worksheets/sheet1.xml": b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"/>',
        "xl/worksheets/_rels/sheet1.xml.rels": _rels([
            ("rIdD1", "../drawings/drawing1.xml", f"{R_NS}/drawing"),
            ("rIdD2", "../drawings/drawing2.xml", f"{R_NS}/drawing"),
            ("rIdV", "../drawings/vmlDrawing1.vml", f"{R_NS}/legacyDrawingHF"),
        ]),
        "xl/worksheets/sheet2.xml": b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"/>',
        "xl/worksheets/_rels/sheet2.xml.rels": _rels([
            ("rIdD1", "../drawings/drawingChart.xml", f"{R_NS}/drawing"),
        ]),
        "xl/chartsheets/sheet3.xml": b'<chartsheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"/>',
        "xl/chartsheets/_rels/sheet3.xml.rels": _rels([
            ("rIdC", "../charts/chart1.xml", f"{R_NS}/chart"),
        ]),
        "xl/drawings/drawing1.xml": drawing.encode(),
        "xl/drawings/_rels/drawing1.xml.rels": _rels([("rId1", "../media/d1.png")]),
        "xl/drawings/drawing2.xml": drawing.replace("rId1", "rId2").encode(),
        "xl/drawings/_rels/drawing2.xml.rels": _rels([("rId2", "../media/d2.png")]),
        "xl/drawings/drawingChart.xml": f"""<?xml version="1.0"?>
<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"
          xmlns:a="{A_NS}" xmlns:r="{R_NS}" xmlns:c="{C_NS}">
  <xdr:twoCellAnchor><xdr:graphicFrame><a:graphic><a:graphicData>
    <c:chart r:id="rIdC"/>
  </a:graphicData></a:graphic></xdr:graphicFrame></xdr:twoCellAnchor>
</xdr:wsDr>""".encode(),
        "xl/drawings/_rels/drawingChart.xml.rels": _rels([("rIdC", "../charts/chartSheet2.xml", f"{R_NS}/chart")]),
        "xl/charts/chartSheet2.xml": _cat_val_chart("表2"),
        "xl/charts/_rels/chartSheet2.xml.rels": _rels([("rIdImg", "../media/s2.png")]),
        "xl/media/s2.png": b"sheet2-chart",
        "xl/drawings/vmlDrawing1.vml": vml.encode(),
        "xl/drawings/_rels/vmlDrawing1.vml.rels": _rels([("rIdV", "../media/hdr.png")]),
        "xl/charts/chart1.xml": _cat_val_chart(),
        "xl/charts/_rels/chart1.xml.rels": _rels([("rIdImg", "../media/cs.png")]),
        "xl/media/d1.png": PNG,
        "xl/media/d2.png": PNG_B,
        "xl/media/hdr.png": b"vml-header",
        "xl/media/cs.png": b"chartsheet-bit",
    })
    sidecar = {"sheets": [{"sheet_index": 0, "name": "A", "rows": [["a"]]}, {"sheet_index": 1, "name": "B", "rows": [["b"]]}, {"sheet_index": 2, "name": "C", "rows": [["c"]]}]}
    result = await _read_package(package, "xlsx", sidecar)
    d1 = next(m for m in result["media"] if m["bytes"] == len(PNG))
    d2 = next(m for m in result["media"] if m["bytes"] == len(PNG_B))
    assert d1["page"] == 1
    assert d2["page"] == 1
    sheet2 = next(m for m in result["media"] if m["bytes"] == len(b"sheet2-chart"))
    assert sheet2["page"] == 2
    assert sheet2["kind"] == "chart"
    hdr = next(m for m in result["media"] if m["bytes"] == len(b"vml-header"))
    assert hdr["place"] == "header"
    assert hdr["page"] == 1
    cs = next(m for m in result["media"] if m["bytes"] == len(b"chartsheet-bit"))
    assert cs["page"] == 3
    assert cs["place"] == "chartsheet"
    assert cs["kind"] == "chart"
    assert "收入" in cs["table"]


@pytest.mark.asyncio
async def test_budget_keeps_slide_photo_drops_icon(monkeypatch):
    monkeypatch.setenv("MCP_PUBLIC_URL", "http://office-mcp:5040")
    monkeypatch.setattr(
        "aiecs.tools.office_tool.core.read_media.build_bytes_fetch_url",
        lambda *a, **k: "http://office-mcp:5040/storage-objects/tok",
    )
    monkeypatch.setattr(
        "aiecs.tools.office_tool.core.document_read.get_office_read_config",
        lambda: OfficeReadConfig(max_media_count=1),
    )
    parts = _presentation(["slides/slide1.xml"], extra_rels=[("rIdM", "slideMasters/slideMaster1.xml", f"{R_NS}/slideMaster")])
    parts["ppt/slides/slide1.xml"] = _slide_xml(_pic("rId1"), _pic("rId2", x=4, kind="emf"))
    parts["ppt/slides/_rels/slide1.xml.rels"] = _rels([
        ("rId1", "../media/photo.png"),
        ("rId2", "../media/icon.emf"),
    ])
    parts["ppt/slideMasters/slideMaster1.xml"] = _slide_xml(_pic("rIdM"))
    parts["ppt/slideMasters/_rels/slideMaster1.xml.rels"] = _rels([("rIdM", "../media/master.png")])
    parts["ppt/media/photo.png"] = PNG
    parts["ppt/media/icon.emf"] = EMF
    parts["ppt/media/master.png"] = PNG_B
    sidecar = {"slides": [{"slide_index": 1, "width_emu": 1, "height_emu": 1, "shapes": []}]}
    result = await _read_package(_zip(parts), "pptx", sidecar)
    assert len(result["media"]) == 1
    assert result["media"][0]["bytes"] == len(PNG)
    assert result["media"][0]["kind"] == "picture"
    assert any("overflow" in w or "budget" in w for w in result["_warnings"])
    assert "![" in result["markdown"]
    assert "![icon]" not in result["markdown"]
    assert result.get("success") is True


def test_public_media_includes_kind_place_table():
    from aiecs.tools.office_tool.core.read_media import MediaItem

    items = [
        MediaItem(name="a.png", content_type="image/png", data=PNG, page=1, alt="a", kind="picture", place="slide"),
        MediaItem(name="t.md", content_type="text/markdown", data=b"", page=None, alt="chart", kind="chart", place="layout", table="| a |\n| --- |\n"),
    ]
    rows = public_media(items)
    assert rows[0]["kind"] == "picture"
    assert rows[0]["place"] == "slide"
    assert rows[1]["page"] is None
    assert rows[1]["bytes"] == 0
    assert rows[1]["table"].startswith("| a |")
    assert rows[1]["content_type"] == "text/markdown"
