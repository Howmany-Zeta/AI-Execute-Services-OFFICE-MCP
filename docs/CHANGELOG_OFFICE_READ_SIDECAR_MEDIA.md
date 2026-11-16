# Changelog：`office_read_document` Word 旁路与媒体容错（给调用方）

> **Office MCP 本仓库不改 middleware / scholar-kg。** 请按本文改对 `office_read_document` 的解析。  
> 规格真源：[OFFICE_MCP_READ_SIDECAR_MEDIA_PRD.md](./OFFICE_MCP_READ_SIDECAR_MEDIA_PRD.md)  
> 阅读线基线（已落地）：[CHANGELOG_OFFICE_READ_DOCUMENT_MD.md](./CHANGELOG_OFFICE_READ_DOCUMENT_MD.md)  
> 状态：**草案，未落地**

`office_read_word` / `office_read_presentation` / `office_read_pdf` / `office_read_spreadsheet` 的 `units` / `block_index` / `shape_index` **不变**。不要把下面的字段套到编辑线上。

---

## 入参

无变化。

| 项 | 契约 |
|---|---|
| 工具名 | `office_read_document` |
| `source_path` / `source_url` / `content_base64` | 不变 |
| `format` | 仍只有 `markdown` / `plain` / `outline` |
| `options.accept` | 仍是 `application/json`（默认）、`text/markdown`、`text/plain`、`application/zip` |
| `options.page_range` | 仍是 1-based `[start, end]`。不带它且页数 > 40 时，仍 `isError`：`Document exceeds the synchronous read limit...` |
| `options.media_delivery` | 仍是 `fetch_token`（默认）或 `caller_bucket` |
| `OFFICE_READ_MAX_PAGES` | 默认仍是 40。本变更不靠调大它 |

---

## 错误语义

| 以前调用方会看到 | 以后 |
|---|---|
| docx：`isError`，`Invalid sidecar JSON: Empty sidecar` | 正常 docx 为 `success`，正文在 `markdown` |
| pptx/docx/xlsx：`isError`，`Bad magic number for file header`，以及成员读取时的 `zlib.error`、`EOFError`、`NotImplementedError`、`RuntimeError` | `success`。损坏的那个成员不出现。`_warnings` 里有一条可读说明，带异常名 |
| 页数超过 40 且未带 `page_range` | **不变**，仍是同步上限 `isError` |

`_warnings` 新增成员损坏时的形态（字符串，接在现有输出截断警告后面）：

```text
skipped media page=12 part=ppt/charts/_rels/chart1.xml.rels reason=bad local file header
```

`part` 取不到时改为 `rel=<关系 id>`。调用方把 `_warnings` 当诊断，不要当正文。

源文件整包都不是 zip 时，行为与今天相同：没有媒体，正文仍来自 DocumentServer。本变更只隔离**单个成员**读失败。

---

## `media[]`

原字段保留：`name`、`content_type`、`bytes`、`url`、`page`。

新增：

| 字段 | 类型 | 何时有 |
|---|---|---|
| `kind` | `"picture"` \| `"chart"` \| `"icon"` | 每一项都有。emf、wmf 为 `icon` |
| `place` | `"slide"` \| `"notes"` \| `"master"` \| `"layout"` \| `"document"` \| `"header"` \| `"footer"` \| `"sheet"` \| `"chartsheet"` | 每一项都有 |
| `table` | string，GitHub 风格 Markdown 表 | 仅 `kind=chart` 且图表序列可读。否则省略 |

emf、wmf 的 `content_type` 为 `image/emf`、`image/wmf`，`url` 或 zip 内字节是原件。母版和版式上的图只出现一次，`page` 为空。docx 的 `w:sym` 写在原位置，不单列 `media[]`。能映射时是 `✓（Wingdings）` 这种 `{字符}（{字体名}）`；不能映射时是 `〔Wingdings U+F0FC〕` 这种 `〔{字体名} U+{码点}〕`，码点为大写十六进制、至少四位。xlsx 图表工作表、VML、页眉图、工作表上的 OLE 和单元格图片与 drawing 上的对象一样返回。`page` 是拥有该对象的工作表序号：`drawing1.xml` 画在第 2 张表上时 `page` 为 2。

`url` 仍按 `media_delivery` 填 fetch token 或调用方桶路径。只有表、没有位图的图表：`url` 为 `""`，`bytes` 为 `0`，`content_type` 为 `text/markdown`，`table` 必有。

Markdown 里的图仍是：

```markdown
![chart](media/p12-chart1.png)
```

`media/<name>` 必须能在 `media[].name` 里找到。损坏或跳过的成员不要留 `![](media/...)`。

一个形状只对应一条媒体。`AlternateContent` 的 png 回退不单独占一条，除非 emf 或 svg 读不出。未展开组合里的图不配到组合后面的照片上。docx 页眉页脚标志和表内图不占用后面的正文图。xlsx 的 `page` 是拥有该图的工作表序号，不是 drawing 文件序号。`TargetMode="External"` 不占下一条图片的字节。

`table` 按这个顺序取第一种非空来源：一层 `c:cat` / `c:val`（类目列加系列列）、`c:multiLvlStrCache`（多层类目从左到右各一列，再加系列列）、`c:xVal` / `c:yVal`（列 `x`、`y`，气泡图再加 `size`）、嵌入工作簿里 `c:numRef` 或 `c:strRef` 的 `c:f` 指向的单元格。不倒出整张工作表。某一种缓存的 `ParseError` 只跳过这一种，再试下一种。缓存为空但公式指向的单元格有数字时仍有 `table`。都没有时省略 `table`。没有 png 但有表时，只交 `table`。20 项、8MB 不够时，先舍弃母版、版式、页眉页脚、备注和 emf/wmf；幻灯片、工作表和正文上的照片最后才舍弃。

图和正文按一次出现的 `(page, place, rel_id, occurrence)` 对齐，不按全局队列，也不按 zip 部件名折叠后重配。`page_range` 可以扫描整包，但只挂接区间内的 `slide` 和 `notes`。区间外的图不出现，也不追加到本次最后一页。同一 zip 部件被多次引用时，`media[]` 只存一条字节，每一次出现仍写自己的引用。母版和版式不占用幻灯片槽，只出现在范围起点为 1 或不带 `page_range` 的响应里。图表的引用和 `table` 挂在图表自己的 `rel_id` 上。

图表序列可读时，这张表紧跟在图引用后面，单独成段。序列读不出时没有 `table`，也不要在 `markdown` 里补一句猜测。`plain` 格式去掉图标记，保留表的单元格文本。`outline` 仍只出标题，不含图和表。

`application/zip` 里 `document.md` 用同一份 Markdown；`media/` 下放位图。纯表图表不在 `media/` 里放文件，表只在 `document.md` 中。

示例：

```json
{
  "success": true,
  "title": "…",
  "markdown": "[Page 12]\n![chart](media/p12-chart1.png)\n\n| 季度 | 收入 |\n| --- | --- |\n| Q1 | 10 |\n",
  "page_count": 80,
  "media": [
    {
      "name": "p12-chart1.png",
      "kind": "chart",
      "content_type": "image/png",
      "bytes": 12034,
      "url": "http://aiecs-office-mcp:5040/storage-objects/…",
      "page": 12,
      "table": "| 季度 | 收入 |\n| --- | --- |\n| Q1 | 10 |\n"
    }
  ],
  "_warnings": [
    "skipped media page=14 part=ppt/media/image8.png reason=bad local file header"
  ],
  "_note": "For model reading only. Do not pass any index, page marker, or media URL to office_edit_*."
}
```

`markdown` 保持纯文本。图片只在它出现的位置写 `![说明](media/<name>)`。字节不要写进这串文本。`media[].name` 与这个文件名对齐，并带 `content_type`、`page`。JSON 响应用 `url` 作地址；`application/zip` 用 `media/<name>` 的文件字节。两处不要同时再塞一份 base64 进 `markdown`。

交给模型时，由调用方按 Markdown 出现顺序把每张图展开成图片块，插在前后文之间，不要把所有图堆在末尾。OpenAI 用 `image_url`，Anthropic 用 image block，Gemini 用 `inline_data`。Base64 只放在图片块里。

纯文本模型不收图片。把链接换成一句说明；下面已有数据表时用表，不再另写说明。

图表交两份：光栅图看版式，紧挨着的 `table` 是序列数字。有 `table` 时不要让模型从图片里认数字。没有 `table` 时，才用视觉模型看这张光栅图，写一句说明代替表格。Office MCP 不调用该视觉模型。

---

## 调用方不必改的假设

- 成功体仍是 `markdown`（`format=plain` 时为 `text`）+ `page_count` + `media` + `_note`。
- 页界仍是单独一行 `[Page N]`。
- 阅读结果的下标、页标、`media[].url` 仍然不能传给 `office_edit_*`。
- 分段阅读仍是对同一个 `office_read_document` 传 `options.page_range`，不要改走 `office_parse_document`。

旧客户端忽略未知的 `kind` / `table` 即可继续读 `markdown` 和 `url`。要展示图表数字的客户端读 `table`，没有该字段就只显示图或跳过。
