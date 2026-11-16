# Office MCP 阅读线：Word 旁路与媒体容错 — 技术设计

> **状态**：草案（未实施）  
> **规格**：[OFFICE_MCP_READ_SIDECAR_MEDIA_PRD.md](./OFFICE_MCP_READ_SIDECAR_MEDIA_PRD.md)  
> **契约**：[CHANGELOG_OFFICE_READ_SIDECAR_MEDIA.md](./CHANGELOG_OFFICE_READ_SIDECAR_MEDIA.md)  
> **读者**：实现 `office_read_document` 的人

本文只写怎么改代码。工具名、入参、40 页上限、编辑线出站都不改。

---

## 1. 落点

| 模块 | 改什么 |
|---|---|
| `core/builder_json_sidecar.py` | docx 旁路改写进当前文档的 `w:t`；`_SIDECAR_JSON_KEYS` 增加 `sections` |
| `core/read_media.py` | 按关系引用产出出现项；隔离成员读失败；图表 `table`；额度顺序 |
| `core/document_read.py` | 删掉全局队列。槽由出现项生成，不往 sidecar 锚点里填 |
| `core/read_markdown.py` | 没有 `media_name` 的图片块不写出；图表表紧跟该块 |
| `presentation/parser/structured.py` | `shape_kind` 对图表返回 `chart`。这不改 `slides.py` 的 `shape_index` |
| `word/parser/structured.py` | 不在 JS 里造没有关系 Id 的图片块。正文图的页用已有的 `page_breaks` |

图片字节仍然只从源 OOXML 读。Builder 脚本不导出字节，也不调用视觉模型。

---

## 2. Word 旁路

`build_sidecar_extract_script` 的 docx 分支今天是 `CreateFile("txt")` 加一次 `AddText(jsonStr)`，然后 `SaveFile("txt", "structure.txt")`。删掉这条分支。

docx 与 pptx、xlsx 共用前面的 `jsonStr` 和十六进制函数，然后写进**已经打开的文档**：

1. `Api.GetDocument()`，`Push` 一个新段落。
2. `sidecarPayload` 仍是 `<<<OFFICE_SIDECAR>>>` + `jsonStr` 的十六进制 + `<<<END_SIDECAR>>>`。这段在 DocumentServer 上算出来。Python 组脚本时还没有 JSON，不把 JSON 写成 Python 字面量。
3. 与 pptx 相同的循环：`_chunk = 4000`，`AddText(sidecarPayload.substring(ci, ci + _chunk))`。子串是当次 `AddText` 的参数。
4. `SaveFile("docx", "structure.docx")`，再 `CloseFile`。

不 `CreateFile("txt")`，不把载荷写进形状的 `a:t`。

读取侧 `_docx_plain_text` 保持不变：按文档顺序拼接 `word/document.xml` 里每一个 `w:t`，包括正文段落。这一整段不是 JSON。现有 `_parse_sidecar_json_text` 用两个标记切开，标记之间的十六进制按块相邻拼回。拼回结果才是 JSON。正文里的 `{` 留在标记外面。

`_SIDECAR_JSON_KEYS` 加上 `sections`。命中后仍交给 `normalize_word_structured`。`footnotes` 跟着这个对象走，不单独当键。`sections` 不是数组时维持失败，文案不再是 Empty sidecar。

`tests/office_mcp/core/test_builder_json_sidecar.py` 里 `test_word_script_still_uses_createfile_txt` 改成：脚本含标记和 `SaveFile("docx"`，含 `substring` 与 `4000`，不含 `CreateFile("txt")`。

---

## 3. 出现项

`read_media.py` 不再把媒体收成一条按部件名去重的队列。一次出现是：

```text
(source_part, rel_id, occurrence) → page, place, kind, target_part, table
```

`occurrence` 是该部件里同一 `rel_id` 的第几次，从 1 起。内部键带上 `source_part`，因为两份版式都可以是 `page` 为空、`place=layout`、`rId1`。`page` 不从文件名里的数字来，按 §3.2 赋值。

`MediaCandidate` 增加 `place`、`rel_id`、`occurrence`、`source_part`、`table`。`_dedupe_candidates` 不再按 `part_name` 丢掉出现项。字节去重见 §5.3。

### 3.1 读成员

`_read_part` 和 `_parse_rels` 包一层。一次 `ZipFile.read` 抛出 `BadZipFile`、`zlib.error`、`EOFError`、`NotImplementedError`、`RuntimeError` 时，返回空并记一条跳过，不向外抛。

警告字符串：

```text
skipped media page=12 part=ppt/charts/_rels/chart1.xml.rels reason=bad local file header
skipped media page=12 rel=rId4 reason=zlib.error
```

`BadZipFile` 的原因固定写 `bad local file header`，其余写异常名。没有部件名时用 `rel=`。

`_parse_rels` 同时记下 `TargetMode`。`External` 不生成出现项，警告 `reason=external link`。它不占用下一条出现项的字节。

### 3.2 页码从哪来

幻灯片按 `sldIdLst` 的顺序访问，不把 `ppt/slides/slide*.xml` 排序后当作页序。文件名里的数字不是 `page`。包里还留着、但已经不在 `sldIdLst` 里的 `slide3.xml` 不是一页。

| 部件 | `place` | `page` |
|---|---|---|
| 幻灯片 | `slide` | `ppt/presentation.xml` 的 `sldIdLst` 里，该 `sldId` 的位置，从 1 起。关系目标才是 `slideN.xml`。删掉一页之后，`slide4.xml` 可以是第 3 页 |
| 备注 | `notes` | 哪张幻灯片的 `.rels` 用备注关系指向这份 `notesSlide`，页就是那张幻灯片的 `sldIdLst` 序号。不读备注文件名里的 N |
| 母版、版式 | `master`、`layout` | 空。各文件只走一次 |
| `word/document.xml` 里的图 | `document` | 包住该 `rel_id` 的那个 `w:r` 所在的页。见 §5 的 docx 规则。不是整份部件都算第 1 页 |
| 页眉页脚 | `header`、`footer` | 引用这份部件的那一节的起始页。不复制到节内每一页，也不占正文图的槽 |
| xlsx | `sheet`、`chartsheet` 或 `header` | 拥有它的工作表在 `xl/workbook.xml` 的 `<sheets>` 里的序号 |

幻灯片列表对不上关系目标时，不改用文件名充页码，这条出现项跳过并写警告。没有任何幻灯片的 `.rels` 指向一份备注时，同样跳过，不从 `notesSlideN.xml` 猜页。

xlsx 先读 `<sheets>`，再读每张表的关系，得到 `drawing`、`legacyDrawing`、`oleObjects`、背景 `picture`、图表工作表和 rich data 指向谁。`drawing1.xml` 被第 2 张表引用时 `page` 是 2。

### 3.3 一个形状一条

走 XML 时，`mc:AlternateContent` 算一次出现。优先 Choice 里的 svg 或 emf/wmf。该部件读失败才改用 Fallback 的 png。两个 `rel_id` 不各算一条。今天的 `seen_svg` 只在部件名相同时跳过，不够，删掉这个判断。

`TargetMode="External"` 已在 §3.1 排除。

一个 `grpSp` 只和同一页里几何相同的那个 sidecar 组合对应：`a:xfrm` 的偏移和尺寸等于该形状的 `x_emu`、`y_emu`、`width_emu`、`height_emu`。不按「第几个组合」去对。

该形状 `unexpanded_group` 为真时，只丢掉这一个 `grpSp` 的内层 `rel_id`，警告 `reason=unexpanded group`。同一页另一个已经展开的组合（sidecar 有 `children`，几何不同）仍为每个内层 `blip`、图表或图标生成自己的出现项。两个未展开组合的几何相同、分不清时，两个都丢掉并写 `reason=ambiguous group`，不改用顺序去猜。没有任何 sidecar 形状与这个 `xfrm` 相同的 `grpSp`，内层照常生成出现项，不丢掉。

emf、wmf 从 `blip`、`imagedata`、`svgBlip` 读取，`kind=icon`，`content_type` 为 `image/emf` 或 `image/wmf`，字节是原件。不再因为扩展名不在 `IMAGE_EXTS` 就丢掉。

---

## 4. 图表 `table`

不调用 `export_chart_or_icon`，也不再走 `_chart_package` 把整个 zip 送去光栅化。位图只来自图表关系里已经是图片的部件。没有这张位图时，该项没有图字节。

`table` 是 GitHub 风格 Markdown。按顺序取第一种非空来源。某一种的 `ParseError` 只跳过这一种，再试下一种，不抛出，也不直接落到「只有位图」或「成员读不出」。

| 顺序 | 来源 | 列 |
|---|---|---|
| 1 | `c:cat` / `c:val` 的缓存有点 | 类目，然后每个系列。表头用系列名，没有则 `系列1` |
| 2 | `c:multiLvlStrCache` 有点 | 多层类目从左到右，然后系列值 |
| 3 | `c:xVal` / `c:yVal` 有点 | `x`、`y`。存在 `c:bubbleSize` 时再加 `size` |
| 4 | 嵌入工作簿 | 只取该系列 `c:numRef` 或 `c:strRef` 里 `c:f` 指向的单元格。不读整张表 |

工作簿成员读失败算第 4 种为空，按 §3.1 隔离，不失败整次调用。四种都空：有位图则只有图、没有 `table`；没有位图则不出现，只留警告。

---

## 5. 挂接

`document_read._attach_media` 删除。sidecar 形状没有 `rel_id`，不能当槽，也不能按 XML 顺序分列去填。照片列、图表列、图标列都不做。

一次出现生成一个 Markdown 块。这个块的字节、`kind`、`table` 和 `page` 就是这一次 `(page, place, rel_id, occurrence)`。`picture`、`chart`、`icon` 用同一条路径。沿部件树往下走，见到一个 `blip`、图表或 emf/wmf 就在这个节点生成块，不先收成照片列表再往锚点里填。

一页上先是照片 `rId2`，再是 emf `rId3`，再是照片 `rId4`：三个块按这个顺序写出，`rId4` 的字节是它自己的部件，不是 `rId2`。emf 写成 `![icon](media/…)`。没有「图标列表」，也没有因为没人接住而被丢掉的剩余项。

块插在拥有这个 `rel_id` 的 XML 节点上：

- 幻灯片和备注：这一页的块顺序就是部件树的前序。走到一个形状时，先写与它 `xfrm` 相同的 sidecar 文字（标题、正文，或图表形状上的字），再写这个节点自己的图片、图标或图表块。图表块的下一段是它的 `table`。文字因此留在这张图的旁边，而不是另排成一条流。页用 §3.2 的 `sldIdLst` 或备注关系，不用文件名。`shape_kind` 返回 `chart` 只为了留下这些字，不把该形状当成槽。
- docx：从 `w:body` 按文档顺序走 `w:p` 和 `w:r`。图的节点是包住这个 `rel_id` 的那个 `w:drawing` 或 `w:pict`，它属于某一个 `w:r`。块就插在这个 run 上，夹在前后文字 run 中间，不放到下一段。页是走到这个 run 为止的分页数，算法与 `normalize_word_structured` 的 `page_breaks` 相同。同一段里两个 `rel_id` 是两次出现，都在这一段；段内分页落在两者之间时，后一个用新的页。表内图在包住该 `rel_id` 的那个单元格的 run 上。
- 页眉页脚：插在该页眉或页脚块上，不进正文。
- xlsx：加到 `<sheets>` 序号对应的那一页末尾。同一张表上的两份 drawing 都在这一页，因为两份关系都属于这张表，不是因为它们在 XML 里排第几。

外链和未展开组合不生成块。sidecar 里多出来的图片形状不写 `![](media/…)`。没有任何出现项被追加到最后一页。

`shape_kind` 对 `is_chart` 返回 `chart`，这样阅读线不会把它收成 `other` 后丢掉旁边的文字。图表的图和表仍来自图表元素自己的 `rel_id`，不来自这个返回值。`office_read_presentation` 的 `shape_index` 在 `slides.py`，这次返回值不改它。

`read_document_markdown` 仍先解析 sidecar，再 `apply_page_slice`。超限且没有 `page_range` 时返回原来的同步上限错误。`collect_package_media` 可以扫整包。写块之前再裁剪：`slide` 和 `notes` 的 `page` 必须落在本次闭区间内；`master` 和 `layout` 只在不带 `page_range` 或范围起点为 1 时各出现一次。区间外的出现项不写引用，也不进本次 `media[]`。

`block_to_md`：`media_name` 为空则返回空串。有 `table` 时紧跟这个块的下一段。只有表时不写图片引用。`plain` 去掉图片标记、保留表的单元格文本。`outline` 仍只出标题。

`public_media` 增加 `kind`、`place`、`table`。只有表的图表：`url` 为 `""`，`bytes` 为 0，`content_type` 为 `text/markdown`，`table` 必有。母版和版式的 `page` 为 `null`。

### 5.3 同一部件多页引用

同一个 `target_part` 在 `media[]` 里只存一条，多次出现共用 `name`。这一条的 `page` 和 `place` 只记录本次实际挂上的出现项里页码最小的那一次；页码为空的只在没有任何有页码的出现项时使用。第 1 页和第 5 页共用一张 png、两次都在本次响应里时，`page` 是 1。这不是第 5 页那次出现的位置。第 5 页的使用是 `[Page 5]` 里的 `![说明](media/同一个文件名)`。

按 `media[].page` 落在请求区间内来筛行时，必须保留被本次 Markdown 引用的那一条。区间含第 5 页时，不能因为 `page` 写成了 1 就把这条丢掉，否则第 5 页的引用没有字节。`page_range` 为 `[41, 80]` 且第 1 页不在本次响应里时，最小页改记本次挂上的那一页，不用第 1 页。调用方按 Markdown 里的出现顺序展开图，不用 `media[].page` 代替第 5 页上的那一次引用。

### 5.1 字体符号

`w:sym` 不进 `media[]`。扫描的是 OOXML，不是 sidecar 字符串：`word/document.xml`、脚注，以及 `default`、`first`、`even` 三种页眉页脚部件里的 `w:sym`。`GetText` 没有写出的复选框仍然在这些元素里，必须插入。能映射的写成 `{字符}（{字体名}）`，例如 `✓（Wingdings）`。不能映射的写成 `〔{字体名} U+{码点}〕`，码点为大写十六进制、至少四位。插在包住这个 `w:sym` 的那个 `w:r` 上，不另起一行，也不放到下一个 run。只在这个 run 的 sidecar 文本里已经有同一个字符时不写第二次。

### 5.2 额度

仍是 20 项、合计 8MB。`realize_media` 不再按扫描顺序碰到上限就停。先留下幻灯片、工作表、正文上的照片，再留这些位置上的图表位图，然后才是备注、图标、母版、版式、页眉页脚。只有表的图表不占字节，占 1 项，排在照片后面被舍弃。舍弃的写进 `_warnings`，调用仍成功。

---

## 6. 不改

- `office_read_presentation` 的 `shape_index`，以及 `office_read_{category}` / `office_edit_*` / `office_execute_builder`。
- `OFFICE_READ_MAX_PAGES` 和 `page_range` 的入参形状。超限文案不变。
- 不修客户 zip，不重写源文件。
- 不把阅读线改回 `elements[]`。
- scholar-kg 的健康检查超时。

---

## 7. 测试

对照 PRD §7。下表是不能被「只检查成员是否出现」放过的几条。

| PRD | 断言 |
|---|---|
| 1、2 | docx 脚本分块写入 `w:t`；标记之间是完整 JSON；只有 `sections` 的对象被接受 |
| 3、4 | 删掉第 3 页后，`sldIdLst` 第 3 位是 `slide4.xml`。`page_range` `[3, 3]` 挂的是这份部件里的 `rel_id`，不挂残留的 `slide3.xml`。该页备注图来自这张幻灯片 `.rels` 指向的备注，不是 `notesSlide4.xml` 这个文件名 |
| 5、15 | 五种成员读异常都是 `success` + 警告，同页其它图仍是自己的 `rel_id` |
| 6、7、10、18 | 一页上两张照片中间夹一个 emf：三块按树顺序，各用自己的 `rel_id`。emf 写出 `![icon](media/…)`。`table` 来源顺序与空缓存走 `c:f` |
| 8、13、14、19 | 第 1 页和第 5 页共用一张 png：`media[]` 一条，`page` 为 1，第 5 页 Markdown 仍引用这个 `name`。按区间筛行时这条不能被丢掉。未展开组合按 `xfrm` 丢掉，回退和外链不生成下一条的字节 |
| 11、16、17、20 | 一段里两个图、中间还有文字：各在自己的 `w:r` 上，页跟走到该 run 的分页数。`GetText` 没写出的 `w:sym` 仍从 XML 插入。xlsx `page` 跟 `<sheets>`。额度先丢掉图标 |
