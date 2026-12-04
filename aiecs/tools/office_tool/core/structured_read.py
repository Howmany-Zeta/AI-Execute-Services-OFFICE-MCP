"""
format=structured dispatch for office_read_document.

Word / presentation: Document Builder sidecar.
PDF: Document AI online, then batch, then PDF_PAGE_EXTRACT_BODY, then isError.
"""

from __future__ import annotations

import asyncio
import io
import logging
import re
import uuid
from typing import Any, Optional

import httpx

from aiecs.clients.documentai_client import (
    BATCH_MAX_PAGES,
    DocumentAIError,
    DocumentAIOnlineLimitError,
    get_documentai_client,
    online_max_bytes,
)
from aiecs.clients.documentserver_client import DocumentServerClient
from aiecs.tools.office_tool.core.builder_json_sidecar import read_sidecar_json
from aiecs.tools.office_tool.core.categories import (
    STRUCTURED_BUILDER_PRESENTATION_EXTS,
    STRUCTURED_BUILDER_WORD_EXTS,
    STRUCTURED_DOCUMENT_AI_EXTS,
)
from aiecs.tools.office_tool.core.dai_batch import document_has_structure, process_pdf_batch
from aiecs.tools.office_tool.core.errors import err
from aiecs.tools.office_tool.core.pdf_pages import estimate_pdf_pages
from aiecs.tools.office_tool.core.storage import (
    ACCEPTED_SOURCE_PATH_FORMATS,
    SourceTooLargeError,
    download_object_bytes,
    stat_object_size,
)
from aiecs.tools.office_tool.pdf.parser.document import PDF_PAGE_EXTRACT_BODY, parse_document_json
from aiecs.tools.office_tool.pdf.parser.structured import (
    builder_pages_to_elements,
    layout_to_elements,
    pdf_page_count,
    pdf_title_from_elements,
    word_count_from_pdf_elements,
)
from aiecs.tools.office_tool.presentation.parser.structured import (
    STRUCTURED_PRESENTATION_EXTRACT_BODY,
    PresentationStructuredError,
    normalize_presentation_structured,
    presentation_title_from_elements,
    word_count_from_presentation,
)
from aiecs.tools.office_tool.word.parser.structured import (
    STRUCTURED_WORD_EXTRACT_BODY,
    normalize_word_structured,
    word_count_from_elements,
    word_page_count,
    word_title_from_elements,
)

logger = logging.getLogger(__name__)

# tools/call budget for Document AI batch LRO (parse jobs may poll longer).
_READ_BATCH_TIMEOUT_SEC = 600.0

INDEX_NOTE = (
    "index is logical order only, NOT for Builder GetElement(i). "
    "Use Search(text) or GetStyleName() for positioning in office_edit_document."
)


def uses_structured_builder(file_ext: str) -> bool:
    ext = (file_ext or "").lower().lstrip(".")
    return ext in STRUCTURED_BUILDER_WORD_EXTS or ext in STRUCTURED_BUILDER_PRESENTATION_EXTS


def uses_structured_document_ai(file_ext: str) -> bool:
    return (file_ext or "").lower().lstrip(".") in STRUCTURED_DOCUMENT_AI_EXTS


def _meta(
    *,
    source_path_format: str,
    storage_path: str,
    conversion_output_type: str,
) -> dict[str, Any]:
    meta = {
        "source_path_format": source_path_format,
        "accepted_source_path_formats": ACCEPTED_SOURCE_PATH_FORMATS,
        "conversion_output_type": conversion_output_type,
        "_note": INDEX_NOTE,
    }
    if storage_path:
        meta["source_path"] = storage_path
    return meta


async def read_word_structured(
    *,
    source_path: str | None,
    source_url: str | None,
    file_ext: str,
    storage_path: str,
    source_path_format: str,
    client: DocumentServerClient | None = None,
    fetch_url: str | None = None,
) -> dict[str, Any]:
    parsed, sidecar_err = await read_sidecar_json(
        source_path,
        source_url,
        file_ext,
        STRUCTURED_WORD_EXTRACT_BODY,
        client=client,
        fetch_url=fetch_url,
    )
    if sidecar_err:
        return err(sidecar_err)
    normalized = normalize_word_structured(parsed or {})
    elements = normalized["elements"]
    return {
        "title": word_title_from_elements(elements),
        "elements": elements,
        "word_count": word_count_from_elements(elements),
        "page_count": word_page_count(elements),
        **_meta(
            source_path_format=source_path_format,
            storage_path=storage_path,
            conversion_output_type="builder_json",
        ),
    }


async def read_presentation_structured(
    *,
    source_path: str | None,
    source_url: str | None,
    file_ext: str,
    storage_path: str,
    source_path_format: str,
    client: DocumentServerClient | None = None,
    fetch_url: str | None = None,
) -> dict[str, Any]:
    parsed, sidecar_err = await read_sidecar_json(
        source_path,
        source_url,
        file_ext,
        STRUCTURED_PRESENTATION_EXTRACT_BODY,
        client=client,
        fetch_url=fetch_url,
    )
    if sidecar_err:
        return err(sidecar_err)
    try:
        normalized = normalize_presentation_structured(parsed or {})
    except PresentationStructuredError as exc:
        return err(str(exc))
    elements = normalized["elements"]
    slides = normalized["slides"]
    return {
        "title": presentation_title_from_elements(elements),
        "elements": elements,
        "slides": slides,
        "word_count": word_count_from_presentation(elements),
        "page_count": len(slides),
        **_meta(
            source_path_format=source_path_format,
            storage_path=storage_path,
            conversion_output_type="builder_json",
        ),
    }


async def _load_pdf_bytes(path_val: str, fetch_url: str) -> tuple[bytes | None, int | None, str | None]:
    """Return (data, size, oversize_reason). oversize_reason set when over PARSE_MAX_SOURCE_BYTES."""
    max_bytes = online_max_bytes()
    try:
        if path_val.startswith("gs://") or path_val.startswith("s3://"):
            size = await stat_object_size(path_val)
            if size > max_bytes:
                return None, size, "oversize"
            data = await download_object_bytes(path_val, max_bytes)
            return data, size, None
        async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as http_client:
            response = await http_client.get(fetch_url)
            response.raise_for_status()
            data = response.content
        if len(data) > max_bytes:
            return None, len(data), "oversize"
        return data, len(data), None
    except SourceTooLargeError:
        return None, None, "oversize"
    except Exception as exc:
        return None, None, str(exc)


async def _pdf_builder_fallback(
    *,
    source_path: str | None,
    source_url: str | None,
    file_ext: str,
    storage_path: str,
    source_path_format: str,
    client: DocumentServerClient | None,
    fetch_url: str | None = None,
) -> dict[str, Any]:
    parsed, sidecar_err = await read_sidecar_json(
        source_path,
        source_url,
        file_ext,
        PDF_PAGE_EXTRACT_BODY,
        client=client,
        fetch_url=fetch_url,
    )
    if sidecar_err:
        return err(sidecar_err)
    pages = parse_document_json(parsed or {})
    elements = builder_pages_to_elements(pages)
    return {
        "title": pdf_title_from_elements(elements),
        "elements": elements,
        "word_count": word_count_from_pdf_elements(elements),
        "page_count": pdf_page_count(elements),
        **_meta(
            source_path_format=source_path_format,
            storage_path=storage_path,
            conversion_output_type="builder_json",
        ),
    }


def _pdf_layout_result(
    document: dict[str, Any],
    *,
    storage_path: str,
    source_path_format: str,
    document_ai_mode: str,
) -> dict[str, Any] | None:
    if not document_has_structure(document):
        return None
    elements = layout_to_elements(document)
    if not elements:
        return None
    return {
        "title": pdf_title_from_elements(elements),
        "elements": elements,
        "word_count": word_count_from_pdf_elements(elements),
        "page_count": pdf_page_count(elements),
        "document_ai_mode": document_ai_mode,
        **_meta(
            source_path_format=source_path_format,
            storage_path=storage_path,
            conversion_output_type="document_layout",
        ),
    }


async def _pdf_batch_document(path_val: str, data: bytes | None) -> dict[str, Any]:
    return await process_pdf_batch(
        source_path=path_val,
        data=data,
        work_id=f"read-{uuid.uuid4().hex}",
        timeout_sec=_READ_BATCH_TIMEOUT_SEC,
    )


async def read_pdf_structured(
    *,
    source_path: str | None,
    source_url: str | None,
    file_ext: str,
    fetch_url: str,
    storage_path: str,
    source_path_format: str,
    client: DocumentServerClient | None = None,
) -> dict[str, Any]:
    path_val = (source_path or "").strip()
    builder_kw = dict(
        source_path=source_path,
        source_url=source_url,
        file_ext=file_ext,
        storage_path=storage_path,
        source_path_format=source_path_format,
        client=client,
        fetch_url=fetch_url,
    )

    async def _builder() -> dict[str, Any]:
        return await _pdf_builder_fallback(**builder_kw)

    data, _size, load_err = await _load_pdf_bytes(path_val, fetch_url)
    if load_err == "oversize":
        return await _builder()
    if load_err:
        return err(load_err)
    if data is None:
        return err("Failed to load PDF bytes")

    pages_est = estimate_pdf_pages(data)
    if pages_est is not None and pages_est > BATCH_MAX_PAGES:
        return await _builder()

    try:
        from aiecs.config import get_documentai_config

        if not get_documentai_config().is_configured():
            return err("DOCUMENT_AI_PROJECT and DOCUMENT_AI_PROCESSOR_ID are required")
        document = await get_documentai_client().process_pdf_online(raw_bytes=data)
    except DocumentAIOnlineLimitError:
        try:
            document = await _pdf_batch_document(path_val, data)
        except Exception:
            logger.exception("PDF structured Document AI batch fallback failed")
            return await _builder()
        batched = _pdf_layout_result(
            document,
            storage_path=storage_path,
            source_path_format=source_path_format,
            document_ai_mode="batch",
        )
        return batched if batched is not None else await _builder()
    except DocumentAIError as exc:
        return err(str(exc))
    except Exception as exc:
        logger.exception("PDF structured Document AI failed")
        return err(str(exc))

    online = _pdf_layout_result(
        document,
        storage_path=storage_path,
        source_path_format=source_path_format,
        document_ai_mode="online",
    )
    if online is not None:
        return online
    try:
        document = await _pdf_batch_document(path_val, data)
    except Exception:
        logger.exception("PDF structured Document AI batch fallback failed")
        return await _builder()
    batched = _pdf_layout_result(
        document,
        storage_path=storage_path,
        source_path_format=source_path_format,
        document_ai_mode="batch",
    )
    return batched if batched is not None else await _builder()


def _dai_page_start(block: dict[str, Any]) -> int | None:
    span = block.get("pageSpan") or block.get("page_span") or {}
    if not isinstance(span, dict):
        return None
    start = span.get("pageStart", span.get("page_start"))
    if start is None:
        return None
    try:
        return int(start)
    except (TypeError, ValueError):
        return None


def _document_has_page_start(document: dict[str, Any] | None) -> bool:
    data = document if isinstance(document, dict) else {}
    layout = data.get("documentLayout") or data.get("document_layout") or data
    blocks = layout.get("blocks") if isinstance(layout, dict) else []

    def walk(block: Any) -> bool:
        if not isinstance(block, dict):
            return False
        if _dai_page_start(block) is not None:
            return True
        text_block = block.get("textBlock") or block.get("text_block")
        if isinstance(text_block, dict) and walk(text_block):
            return True
        for key in ("blocks",):
            for child in block.get(key) or []:
                if walk(child):
                    return True
        return False

    return any(walk(block) for block in blocks or [])


def layout_to_md_elements(document: dict[str, Any] | None) -> tuple[list[dict[str, Any]], bool]:
    """layout_to_elements plus a flag: True only when some block has integer pageStart."""
    elements = [dict(el) for el in layout_to_elements(document)]
    has_start = _document_has_page_start(document)
    if not has_start:
        for element in elements:
            element.pop("page", None)
    return elements, has_start


# Document AI online rejects a PDF above this page count. The processor
# currently says 30; a later 400 is only the fallback when this count is wrong.
ONLINE_PAGE_CAP = 30
_GOT_PAGES = re.compile(r"\bgot\s+(\d+)\b", re.IGNORECASE)


def source_page_count(data: bytes) -> int | None:
    """Real page count. strict reader sees object streams; a broken xref fails immediately."""
    try:
        from pypdf import PdfReader

        count = len(PdfReader(io.BytesIO(data), strict=True).pages)
    except Exception:
        count = 0
    if count > 0:
        return count
    return estimate_pdf_pages(data)


def _reported_page_count(exc: BaseException) -> int | None:
    match = _GOT_PAGES.search(str(exc))
    if not match:
        return None
    got = int(match.group(1))
    return got if got > 1 else None


def extract_pdf_subset(data: bytes, page_indexes_0: list[int]) -> bytes:
    """Slice pages. strict so a broken xref fails instead of repairing for hours."""
    from pypdf import PdfReader, PdfWriter

    reader = PdfReader(io.BytesIO(data), strict=True)
    writer = PdfWriter()
    for index in page_indexes_0:
        if 0 <= index < len(reader.pages):
            writer.add_page(reader.pages[index])
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


async def _subset_or_err(data: bytes, indexes_0: list[int]) -> bytes | dict[str, Any]:
    try:
        return await asyncio.to_thread(extract_pdf_subset, data, indexes_0)
    except Exception as exc:
        logger.warning("PDF page split failed: %s", exc)
        return err("PDF could not be split for Document AI")


def _md_pages_from_layout(document: dict[str, Any], *, index_base: int) -> list:
    """One online Document AI layout → markdown pages. pageStart is 1-based in the submitted PDF."""
    from aiecs.tools.office_tool.core.read_markdown import MdPage, element_to_block

    elements, has_start = layout_to_md_elements(document)
    if not has_start:
        blocks = []
        for element in elements:
            block = element_to_block(element)
            if block:
                blocks.append(block)
        return [MdPage(page=None, blocks=blocks, show_marker=False)]
    by_page: dict[int, list[dict[str, Any]]] = {}
    for element in elements:
        k = element.get("page")
        if isinstance(k, int) and k >= 1:
            by_page.setdefault(index_base + k - 1, []).append(element)
    result = []
    for n in sorted(by_page):
        blocks = []
        for element in by_page[n]:
            block = element_to_block(element)
            if block:
                blocks.append(block)
        result.append(MdPage(page=n, blocks=blocks))
    return result or [MdPage(page=index_base, blocks=[])]


def _layout_pages_for_indexes(document: dict[str, Any], indexes_0: list[int]) -> list:
    """Map one online response onto the source pages that were submitted, in order."""
    from aiecs.tools.office_tool.core.read_markdown import MdPage, element_to_block

    elements, has_start = layout_to_md_elements(document)
    if not has_start or not indexes_0:
        return _md_pages_from_layout(document, index_base=(indexes_0[0] + 1) if indexes_0 else 1)
    by_page: dict[int, list[dict[str, Any]]] = {}
    for element in elements:
        k = element.get("page")
        if isinstance(k, int) and 1 <= k <= len(indexes_0):
            by_page.setdefault(indexes_0[k - 1] + 1, []).append(element)
    result = []
    for n in sorted(by_page):
        blocks = []
        for element in by_page[n]:
            block = element_to_block(element)
            if block:
                blocks.append(block)
        result.append(MdPage(page=n, blocks=blocks))
    return result or [MdPage(page=indexes_0[0] + 1, blocks=[])]


def _is_err(result: Any) -> bool:
    return isinstance(result, dict) and bool(result.get("isError"))


def _indexes_for_one_retry(
    indexes_0: list[int],
    payload: bytes | None,
    exc: BaseException,
) -> list[int]:
    """Pages to submit after one page-limit rejection. Empty when there is nothing to cut."""
    got = _reported_page_count(exc)
    if payload is not None or not indexes_0:
        indexes = list(range(got)) if got else list(indexes_0)
    else:
        indexes = list(indexes_0)
    if len(indexes) <= 1:
        return []
    return indexes


async def _submit_online_indexes(
    data: bytes,
    indexes_0: list[int],
    *,
    payload: bytes | None = None,
    allow_page_split: bool = True,
) -> dict[str, Any] | list:
    """One online call for these source pages. A page-limit 400 may slice and retry once."""
    if not indexes_0 and payload is None:
        return []
    if payload is not None:
        raw = payload
    else:
        raw = await _subset_or_err(data, indexes_0)
        if _is_err(raw):
            return raw
    try:
        document = await get_documentai_client().process_pdf_online(raw_bytes=raw)
    except DocumentAIOnlineLimitError as exc:
        if not allow_page_split:
            return err(str(exc))
        indexes = _indexes_for_one_retry(indexes_0, payload, exc)
        if not indexes:
            return err(str(exc))
        logger.warning("Document AI page limit on %s pages; splitting once", len(indexes))
        if len(indexes) > ONLINE_PAGE_CAP:
            return await _submit_page_chunks(data, indexes, allow_page_split=False)
        mid = len(indexes) // 2
        return await _submit_page_chunks(
            data,
            indexes,
            allow_page_split=False,
            chunk_size=mid,
        )
    except DocumentAIError as exc:
        return err(str(exc))
    except Exception as exc:
        logger.exception("PDF reading-line Document AI failed")
        return err(str(exc))
    return _layout_pages_for_indexes(document, indexes_0)


async def _pdf_online_once(data: bytes, page_range: tuple[int, int] | None) -> dict[str, Any] | list:
    """Document AI online for this PDF or caller page_range. No batch retry.

    At most ONLINE_PAGE_CAP source pages go out in one call. A smaller file is
    submitted whole. A caller page_range is split only inside that range.
    """
    from aiecs.config import get_documentai_config

    if not get_documentai_config().is_configured():
        return err("DOCUMENT_AI_PROJECT and DOCUMENT_AI_PROCESSOR_ID are required")
    count = await asyncio.to_thread(source_page_count, data)
    if page_range is None:
        if not count or count <= ONLINE_PAGE_CAP:
            if not count:
                return await _submit_online_indexes(data, [], payload=data)
            return await _submit_online_indexes(data, list(range(count)), payload=data)
        indexes = list(range(count))
    else:
        start, end = page_range
        if count is not None:
            end = min(end, count)
        if end < start:
            from aiecs.tools.office_tool.core.read_markdown import MdPage

            return [MdPage(page=start, blocks=[])]
        indexes = list(range(start - 1, end))
    return await _submit_page_chunks(data, indexes)


async def _submit_page_chunks(
    data: bytes,
    indexes: list[int],
    *,
    allow_page_split: bool = True,
    chunk_size: int = ONLINE_PAGE_CAP,
) -> dict[str, Any] | list:
    pages: list = []
    for offset in range(0, len(indexes), chunk_size):
        piece = await _submit_online_indexes(
            data,
            indexes[offset:offset + chunk_size],
            allow_page_split=allow_page_split,
        )
        if _is_err(piece):
            return piece
        pages.extend(piece)
    return pages


async def read_pdf_markdown(
    *,
    source_path: str | None,
    source_url: str | None,
    file_ext: str,
    fetch_url: str,
    client: DocumentServerClient | None,
    data: bytes,
    page_range: tuple[int, int] | None,
    max_pages: int,
) -> dict[str, Any] | list:
    """DS-first per-page Markdown. Sidecar failure and short pages use Document AI online."""
    from aiecs.config import get_documentai_config
    from aiecs.tools.office_tool.core.read_markdown import MdPage, element_to_block, page_visible_chars, pdf_page_to_blocks

    parsed, sidecar_err = await read_sidecar_json(
        source_path,
        source_url,
        file_ext,
        PDF_PAGE_EXTRACT_BODY,
        client=client,
        fetch_url=fetch_url,
    )
    if sidecar_err:
        logger.warning("PDF sidecar failed; Document AI online once: %s", sidecar_err)
        return await _pdf_online_once(data, page_range)
    pages = parse_document_json(parsed or {})
    if page_range:
        start, end = page_range
        in_range = [p for p in pages if start <= int(p.get("page_index", 0)) + 1 <= end]
    else:
        in_range = pages
        if len(pages) > max_pages:
            return err(
                "Document exceeds the synchronous page limit. "
                "Pass options.page_range to continue with office_read_document."
            )

    short: list[dict[str, Any]] = []
    readable_indexes: set[int] = set()
    for page in in_range:
        if page_visible_chars(page) < 40:
            short.append(page)
        else:
            readable_indexes.add(int(page.get("page_index", 0)))

    dai_by_page: dict[int, list[dict[str, Any]]] = {}
    dai_ready: dict[int, MdPage] = {}
    dai_unmarked: list[dict[str, Any]] = []

    if short:
        dai_cfg = get_documentai_config()
        if not dai_cfg.is_configured():
            return err("DOCUMENT_AI_PROJECT and DOCUMENT_AI_PROCESSOR_ID are required")
        short_indexes = [int(p.get("page_index", 0)) for p in short]
        if len(short) > ONLINE_PAGE_CAP:
            covered: list = []
            for offset in range(0, len(short_indexes), ONLINE_PAGE_CAP):
                piece = await _submit_online_indexes(
                    data, short_indexes[offset:offset + ONLINE_PAGE_CAP]
                )
                if _is_err(piece):
                    return piece
                covered.extend(piece)
            for md_page in covered:
                if md_page.page is None:
                    continue
                dai_ready[md_page.page] = md_page
        else:
            if len(short) == len(in_range):
                subset = data
            else:
                subset = await _subset_or_err(data, short_indexes)
                if _is_err(subset):
                    return subset
            try:
                document = await get_documentai_client().process_pdf_online(raw_bytes=subset)
            except DocumentAIError as exc:
                return err(str(exc))
            except Exception as exc:
                logger.exception("PDF reading-line Document AI failed")
                return err(str(exc))
            elements, has_start = layout_to_md_elements(document)
            if len(short) == 1 and not has_start:
                dai_by_page[short_indexes[0] + 1] = elements
            elif has_start:
                for element in elements:
                    k = element.get("page")
                    if isinstance(k, int) and 1 <= k <= len(short):
                        orig = short_indexes[k - 1] + 1
                        dai_by_page.setdefault(orig, []).append({**element, "page": orig})
            else:
                dai_unmarked = elements

    result: list[MdPage] = []
    unmarked_emitted = False
    for page in in_range:
        index = int(page.get("page_index", 0))
        n = index + 1
        if index in readable_indexes:
            result.append(MdPage(page=n, blocks=pdf_page_to_blocks(page)))
            continue
        if n in dai_ready:
            result.append(dai_ready[n])
            continue
        if dai_unmarked and not unmarked_emitted:
            blocks = []
            for element in dai_unmarked:
                block = element_to_block(element)
                if block:
                    blocks.append(block)
            result.append(MdPage(page=None, blocks=blocks, show_marker=False))
            unmarked_emitted = True
            continue
        elements = dai_by_page.get(n) or []
        blocks = []
        for element in elements:
            block = element_to_block(element)
            if block:
                blocks.append(block)
        result.append(MdPage(page=n, blocks=blocks))
    return result


async def structured_read_legacy(
    *,
    file_ext: str,
    fetch_url: str,
    storage_path: str,
    source_path_format: str,
    source_path: str | None,
    source_url: str | None,
    client: Optional[DocumentServerClient] = None,
) -> dict[str, Any] | None:
    """
    Return structured payload for covered extensions, else None (caller uses Conversion).
    """
    ext = (file_ext or "").lower().lstrip(".")
    if ext in STRUCTURED_BUILDER_WORD_EXTS:
        return await read_word_structured(
            source_path=source_path,
            source_url=source_url,
            file_ext=ext,
            storage_path=storage_path,
            source_path_format=source_path_format,
            client=client,
            fetch_url=fetch_url,
        )
    if ext in STRUCTURED_BUILDER_PRESENTATION_EXTS:
        return await read_presentation_structured(
            source_path=source_path,
            source_url=source_url,
            file_ext=ext,
            storage_path=storage_path,
            source_path_format=source_path_format,
            client=client,
            fetch_url=fetch_url,
        )
    if ext in STRUCTURED_DOCUMENT_AI_EXTS:
        return await read_pdf_structured(
            source_path=source_path,
            source_url=source_url,
            file_ext=ext,
            fetch_url=fetch_url,
            storage_path=storage_path,
            source_path_format=source_path_format,
            client=client,
        )
    return None
