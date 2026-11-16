# Office MCP 阅读线：Word 旁路与媒体容错 PRD

> **状态**：草案（目标态；未实施）  
> **范围**：`office_read_document` 的 Word sidecar、OOXML 媒体抽取  
> **原则**：工具名与入参不变。正文仍是 Markdown。坏掉的单个图片或图表不再把整次阅读打成 `isError`  
> **读者**：Office MCP 实现、middleware / scholar-kg  
> **契约**：[CHANGELOG_OFFICE_READ_SIDECAR_MEDIA.md](./CHANGELOG_OFFICE_READ_SIDECAR_MEDIA.md)  
> **设计**：[OFFICE_MCP_READ_SIDECAR_MEDIA_DESIGN.md](./OFFICE_MCP_READ_SIDECAR_MEDIA_DESIGN.md)  
> **上级**：[OFFICE_MCP_READ_EDIT_THREAD_PRD.md](./OFFICE_MCP_READ_EDIT_THREAD_PRD.md)（阅读线仍只出 MD，不回流 `elements[]`）

as-built 来自 2026-11-14 17:32–17:47 的 Office MCP 日志和当前源码。

---

## 1. 问题

三份 docx、三份 pptx 的 `POST /mcp/v1/` → `office_read_document` 都失败。DocumentServer 的 `docbuilder` 与旁路下载都是 HTTP 200。失败发生在 MCP 自己的后处理。

### 1.1 Word：旁路正文不是抽取 JSON

三份 docx 都停在 `builder_json_sidecar.py` 第 159 行，`Invalid sidecar JSON: Empty sidecar`。第 134 行（剥空白后没有字符）一次都没走到。下载到的 `structure.txt` 有正文，里面没有带 `pages` / `slides` / `layouts` / `sheets` / `document` / `body` / `extract_error` 的 JSON 对象。

两条代码同时造成这个结果：

1. Word 仍用 `builder.CreateFile("txt")` 再 `AddText(jsonStr)`。同一函数写明这台 DocumentServer 不能 `CreateFile("txt")`，且每次 `builder.*` 会清掉 JS 变量。pdf / pptx / xlsx 已改成把 JSON 写回打开的文件。`test_word_script_still_uses_createfile_txt` 把这条旧路径固定住了。
2. `office_read_document` 用的 `STRUCTURED_WORD_EXTRACT_BODY` 顶层只有 `sections` 和 `footnotes`。共享解析器不认这两个键。精细读脚本会写 `document` 和 `body`，阅读线没走那条脚本。

后两次 docx 的 `office_mcp_unavailable` 是调用方 `/health/live` 探针，Office MCP 收到的探针都是 200。不在本 PRD。

### 1.2 PPT：正文已经出来，抽媒体时整次失败

同步上限是 40 页（`OFFICE_READ_MAX_PAGES` 未覆盖默认值）。两份大 pptx 先返回 `Document exceeds the synchronous read limit`，此时还没拆源包。scholar-kg 带 `options.page_range` 再读，转换仍是 200，然后 `collect_package_media` 抛 `Bad magic number for file header`。约 1.3MB 的那份没碰到 40 页，第一次就在同一步失败。

`zipfile` 读的是源 pptx，不是 `structure.pptx`。中央目录里有该成员，本地文件头不是 `PK\x03\x04`。约 8.7MB 与约 1.3MB 的转换结果停在 chart 的 `.rels`；约 11.2MB 停在幻灯片 `blip` 指向的图片部件。一个成员坏掉，整次 `office_read_document` 变成 `isError`，已经解析出的页文本被丢掉。

抽取脚本只把图片、图表记成 `is_picture` / `is_chart`。`GetImage()` 只做有无判断。JSON 里没有图片字节，也没有图表序列。这是脚本的选择，不是 DocumentServer 拒绝导出。字节要靠随后的 `zipfile`。这一步今天没有按成员隔离错误。

调大 40 页上限只去掉前两份的第一次超限返回，随后仍撞上同一个坏成员。

### 1.3 图和正文对不上

只跳过坏成员、再把母版、备注、emf/wmf 和图表放进 `media[]`，正常的 `office_read_document` 仍会把图配错。原因是 Markdown 里的图片槽和 `media[]` 靠一条队列按位置硬套，再按 zip 部件名去重。

1. **带 `page_range` 的二次读取。** scholar-kg 在 40 页上限之后已经会这么调用。正文先按页切开，`collect_package_media` 仍从第 1 页扫到最后一页。`_attach_media` 用这一条队列填本次返回里的图片槽，所以第 41 页的第一张图拿到的是第 1 页的字节。队列里剩下的项全部追加到本次返回的最后一页。
2. **10 页及以上的 pptx。** 幻灯片部件按字符串排序，顺序是 `slide1`、`slide10`、`slide2`。Builder 的 `slide_index` 才是真实页序。会撞上 40 页上限的文件正好是这两种顺序分开的文件，图片队列跟着字符串顺序走。
3. **同一页上先有照片又有图表，或同一张 png 被多处引用。** `shape_kind` 把图表归成 `other`，阅读线不为图表生成图片槽。母版上的标志、多页引用的同一张 png、备注里的图各占队列里的一个位置，后面的幻灯片图片整体错位。常见的一页「一张照片加一个图表」无法在该图表处写下 `![chart](media/…)` 和它的表。
4. **图标和插入的 SVG。** `mc:AlternateContent` 把 emf 或 svg 与一份 png 回退存成两个部件。现在的遍历只在回退和首选是同一个部件名时丢掉回退。一个形状变成两条 `media[]`，该页下一张图被配到这份 png 回退上。
5. **组合里的图。** `GetAllShapes` 没有展开组合时，Markdown 里没有这些图片槽，zip 遍历仍把组合里的每个 `blip` 放进同一条队列。
6. **坏成员抛出的不是 `BadZipFile`。** `ZipFile.read` 在损坏的 deflate 流上抛 `zlib.error`，成员被截断时抛 `EOFError`，Deflate64 或强加密标志抛 `NotImplementedError`，加密成员抛 `RuntimeError`。只接住 `BadZipFile` 时，正文已经解析完，这样的 chart `.rels` 或图片部件仍会失败整次调用。图表缓存解析若让 `ParseError` 逃出，也不在 §4 的四种图表结果里。
7. **按 pptx 的方式写 Word 旁路。** `_docx_plain_text` 只拼接 `word/document.xml` 里的 `w:t`。DrawingML 形状把文本放在 `a:t`，解析器仍然看不到旁路。pptx 把十六进制按 4,000 字切开，xlsx 按 8,000 字切开；Word 这一段没有切开。阅读脚本会写出每个 run 的字体、字号和颜色，一份普通论文或合同的一次 `AddText` 放不下，十六进制被截断。
8. **常见的 docx 图。** 页眉页脚标志在 `word/header*.xml` 和 `word/footer*.xml`。遍历只打开 `word/document.xml`，而且只读 `default` 页眉页脚。表内图片在 `document.xml` 里，所以会进 `media[]`，但 `extractTable` 不生成图片槽。一个标志或表内图会把后面的图全部错位。首页或偶数页页眉里的 `w:sym` 也在这份没读的部件里。
9. **xlsx 里不是「第 1 张表上的 drawing1」。** `page` 用的是 drawing 文件序号，不是拥有该 drawing 的工作表。工作表页没有图片槽，所以第 1 张表上的第二份 drawing 被当成第 2 页。`place=chartsheet|header|sheet` 改不了这个序号。
10. **序列不是一层 `c:cat` / `c:val` 缓存的图表。** 数据透视图用 `c:multiLvlStrCache`。散点图和气泡图用 `c:xVal` / `c:yVal`。很多 Excel 图表的数字只在嵌入的工作簿里。原生图表没有 png。按「没有位图也没有序列」那一行，这张图会被丢掉，只留一条警告。
11. **外链图片（`TargetMode="External"`）。** Builder 仍会写出图片槽。包里没有这个部件，这个槽就会用掉下一张真实图片的字节。
12. **模板上的 emf 图标和照片共用 20 项、8MB。** 新增的母版、备注和图标占同一额度，没有规定幻灯片照片优先。被挤出并写进警告的是照片。

---

## 2. 目标与非目标

### 2.1 目标

1. 可读的 docx，包括带 run 样式的长文档，`office_read_document` 返回成功 Markdown。旁路 JSON 写在 `w:t` 里、按块写完，并能被解析器接受。
2. pptx / docx / xlsx 的正文在 DocumentServer 已成功时保留。单个 OOXML 成员读失败时跳过该成员，调用仍成功，并在 `_warnings` 里写明页码与部件。读失败包括 `BadZipFile`、`zlib.error`、`EOFError`、`NotImplementedError`、`RuntimeError`。图表缓存的 `ParseError` 只跳过这一种来源，再试 §4 的下一种，不因此丢掉该成员。
3. 返回的每张图都落在它自己的页和形状位置上。`page_range`、10 页以上的幻灯片顺序、母版、备注、重复 png、图表、`AlternateContent` 的双部件、未展开的组合、docx 页眉页脚和表内图、xlsx 上不属于 drawing1 的图，以及 `TargetMode="External"` 的外链图，都不再靠一条全局队列或 drawing 文件序号去套图片槽。见 §4.2。
4. 图片、图表、emf/wmf 图标按业界阅读交法出站，见 §4.1 与 §5。Markdown 保持纯文本，只在页面位置写引用；字节在媒体清单里，用同一个文件名对齐。多层缓存、散点或气泡坐标、嵌入工作簿里的数字都算序列；有序列时表紧跟该图表，没有这些序列时不造表。额度不够时先留下幻灯片、工作表和正文上的照片。docx 的字体符号写进 Markdown 正文。
5. 工具名、`source_*`、`format`、`options.accept`、`options.page_range`、`options.media_delivery` 不变。40 页同步上限不变。

### 2.2 非目标

- 不修源包里损坏的 zip 成员，不重写客户文件。
- 不把 40 页上限调大，也不让 `page_range` 少转换整份幻灯片。
- 不改 `office_read_{category}` / `office_edit_*` / `office_execute_builder` 的出站。
- 不把阅读线改回 `elements[]`。
- 不改 scholar-kg 的 `/health/live` 超时。
- 不在 Builder 脚本里导出图片字节。媒体仍从源 OOXML 读取。
- 不在 Office MCP 里调用 OpenAI / Anthropic / Gemini。视觉说明和厂商图片块由调用方在交模型时生成。

---

## 3. Word 旁路

现状：`build_sidecar_extract_script` 对 docx 走 `CreateFile("txt")` + `SaveFile("txt", "structure.txt")`。

目标：JSON 写进当前打开的 docx，再 `SaveFile("docx", "structure.docx")`。包装仍用 `<<<OFFICE_SIDECAR>>>` / `<<<END_SIDECAR>>>`。docx 不走 pptx 或 xlsx 那条管道。

| | 写入 | 读取 | 分块 |
|---|---|---|---|
| pptx | 形状里的 `a:t` | 扫描 `a:t` | 4,000 个字符 |
| xlsx | 单元格 | 单元格文本 | 8,000 个字符 |
| docx | `word/document.xml` 的段落 `w:t` | `_docx_plain_text` 只拼接这些 `w:t` | 4,000 个字符 |

载荷只出现在 `w:t`。写进形状的 `a:t` 时，解析器得到空旁路。

JSON 在 Python 组脚本时还不存在。抽取脚本在 DocumentServer 上赋给 `jsonStr`，再在 JS 里编成十六进制。分块与 pptx 相同：循环里算出 4,000 个字符的子串，作为当次 `AddText` 的参数传进去，下一次 `builder.*` 之前完成这次写入。不把 JSON 写成 Python 侧的字符串字面量。

`_docx_plain_text` 按文档顺序拼接 `word/document.xml` 里的每一个 `w:t`，其中包括文档自己的段落。这一整段不是 JSON。两个标记之间的载荷，各块已经相邻、中间不加分隔符，才是完整 JSON，不能是被截断的前 4,000 个字符。

阅读线脚本维持 `sections` + `footnotes`。解析器在 `_SIDECAR_JSON_KEYS` 增加 `sections`，命中后仍把该对象交给 `normalize_word_structured`。`sections` 不是数组时维持今天的失败，文案不再叫 Empty sidecar。

`CreateFile("txt")` 从 docx 脚本中删除。`test_word_script_still_uses_createfile_txt` 改成断言 docx 脚本包含 sidecar 标记和 `SaveFile("docx"`，且不含 `CreateFile("txt")`。

---

## 4. 媒体

`collect_package_media` 里单次读取一个成员时，`BadZipFile`、`zlib.error`、`EOFError`、`NotImplementedError`、`RuntimeError` 只丢掉该成员。其余图片继续进 `media[]`。已经得到的页 Markdown 照常返回。图表缓存的 `ParseError` 不逃出，也不因此选择「只有位图」或「成员读不出」。它只放弃当前这一种来源，按下面的来源表继续试下一种。

跳过时追加一条 `_warnings` 字符串，至少包含：页码、部件名、异常名。没有部件名时写关系 id。`BadZipFile` 的原因写 `bad local file header`。

图表：

| 源包里有什么 | Markdown | `media[]` |
|---|---|---|
| 位图和序列都可读 | `![说明](media/<file>)`，下一段是同一张表 | `kind=chart`，`url` 或 zip 内字节，必有 `table` |
| 只有序列，没有位图 | 不写图引用，该位置只有表 | `kind=chart`，无图字节，必有 `table` |
| 只有位图，序列读不出 | `![说明](media/<file>)`，不写表 | `kind=chart`，有图，无 `table` |
| 成员读不出，或来源表里每种来源都没有数字且没有位图 | 不留悬空 `![](media/…)` | 不出现该成员；走 `_warnings` |

`media[].table` 是契约，不是实现细节。它是 GitHub 风格 Markdown 表，按下面的顺序取第一种非空来源。不调用 DocumentServer 再光栅化整包，也不编造数字。`_chart_package` 今天会把整个 zip 再读一遍；成员损坏时这条路径不再执行。

| 来源 | `table` |
|---|---|
| 一层 `c:cat` / `c:val` 缓存有点 | 第一列是类目，后面每列一个系列。表头用系列名，没有名字时用 `系列1`、`系列2` |
| `c:multiLvlStrCache` 有点 | 多层类目从左到右各一列，然后是系列值 |
| `c:xVal` / `c:yVal` 有点 | 列是 `x`、`y`。气泡图再加一列 `size` |
| 上面三种都空或缺失，嵌入工作簿里有该序列公式指向的单元格 | 只取 `c:numRef` 或 `c:strRef` 里 `c:f` 指向的单元格，按同样的列生成表。不倒出整张工作表 |
| 缓存为空，工作簿也没有数字，或工作簿成员读失败 | 没有 `table`。有位图走「只有位图」；没有位图走「成员读不出」 |

某一种缓存的 `ParseError` 只跳过这一种来源，再试下一种。四种结果之外不另成 `isError`。原生图表没有 png、但上表前四行有数字时，走「只有序列，没有位图」。

图片是 `![说明](media/<file>)`，`kind=picture`，写在该图在页面上的位置。Markdown 里每个 `media/<file>` 都有对应的 `media[]` 项。对不上的引用不写出。

坏成员不能失败整次调用。额度仍是 20 项、合计 8MB。超出时先舍弃母版、版式、页眉、页脚、备注和 emf/wmf 图标，并写入 `_warnings`。幻灯片、工作表和正文上的照片留到最后才舍弃。只有表、没有位图的图表不占字节额度。不失败整次调用。

### 4.1 补进返回的对象

今天这些对象不进 `media[]` 或正文。本 PRD 要求返回给调用方。

| 对象 | 从哪里取 | 怎样返回 |
|---|---|---|
| emf、wmf 图标 | 幻灯片、备注、母版、版式、docx 正文、xlsx 绘图和下面的非 drawing 关系里，`blip` / `imagedata` / `svgBlip` 指向的 `.emf`、`.wmf` | `media[]`，`kind=icon`。`content_type` 为 `image/emf` 或 `image/wmf`，字节是原件。Markdown 用 `![icon](media/<file>)` 指向该文件 |
| pptx 备注里的图 | `ppt/notesSlides/notesSlide*.xml` 及其 `.rels` | 与幻灯片图相同，`place=notes`，`page` 为对应幻灯片页码 |
| pptx 母版和版式里的图 | `ppt/slideMasters/slideMaster*.xml`、`ppt/slideLayouts/slideLayout*.xml` 及其 `.rels` | 只返回一次，不按每一页复制。`place` 为 `master` 或 `layout`，`page` 为空。Markdown 不在每页重复这张图 |
| docx 字体符号 | 正文、脚注，以及 `default`、`first`、`even` 三种页眉页脚里的 `w:sym`，还有 sidecar 纯文本里没有写出来的 Symbol / Wingdings 符号 | 写在原 run 的位置，不另起一行，不进 `media[]`。能映射时写 `{字符}（{字体名}）`，例如 `✓（Wingdings）`。不能映射时写 `〔{字体名} U+{码点}〕`，码点为大写十六进制，至少四位，例如 `〔Wingdings U+F0FC〕` |
| xlsx 没有画在 `xl/drawings/drawing*.xml` 上的对象 | 图表工作表 `xl/chartsheets/`；VML `xl/drawings/vmlDrawing*.vml`（含页眉页脚图）；工作表关系里的 `legacyDrawing`、`oleObjects`、背景 `picture`；单元格图片所在的 rich data 关系 | 图片、emf/wmf 按上表进 `media[]`。图表走本节的图表两份。`place` 取 `chartsheet`、`header`、`sheet` 之一。`page` 仍是拥有它的工作表序号，见 §4.2 |

`media[]` 因此增加 `place`：`slide`、`notes`、`master`、`layout`、`header`、`footer`、`chartsheet`、`sheet`、`document`。原来只来自幻灯片、正文或 drawing 的项，`place` 分别为 `slide`、`document`、`sheet`。

emf/wmf 成员本地头损坏时，与其它坏成员一样跳过并写 `_warnings`，不把整次调用打成 `isError`。

### 4.2 按关系引用对齐

一次出现的身份只有一个：幻灯片、工作表或正文顺序中的 `(page, place, rel_id, occurrence)`。

- `page`：幻灯片按文件名里的数字，与 Builder 的 `slide_index` 相同。`slide2` 在 `slide10` 前面。xlsx 取工作表关系里拥有该对象的表在工作簿页序中的序号。`drawing2.xml` 画在第 1 张表上时 `page` 是 1；`drawing1.xml` 画在第 2 张表上时 `page` 是 2。不用文件名里的 N。
- `place`：`slide`、`notes`、`master`、`layout`、`header`、`footer`、`chartsheet`、`sheet`、`document`。
- `rel_id`：该部件 `.rels` 里的关系 Id。
- `occurrence`：同一部件里同一 `rel_id` 的第几次出现，从 1 起。

Markdown 槽只接受这个键上的字节。禁止按队列位置配对，禁止按 zip 部件名折叠后再按位置重配。部件名相同只决定字节去重：多个键可以共用一个 `media[].name`，槽的数量不因此减少。对不上的引用不写出，剩余项不追加到最后一页。

图表槽的键是图表元素自己的 `rel_id`。`shape_kind` 必须发出这个槽；表只挂在这个键上，不挂到旁边的照片上。

带 `options.page_range` 时可以扫描整包，但本次只挂接 `page` 落在该闭区间内、且 `place` 为 `slide` 或 `notes` 的键。区间外的出现不写引用，也不进入本次 `media[]`。母版和版式不占用幻灯片槽；只在范围起点为 1，或不带 `page_range` 时，以 `place=master` 或 `layout` 出现一次。

同一 zip 部件被多页引用时，字节只存一条 `media[]`。每一页仍用自己的键写 `![说明](media/同一个文件名)`。

图表槽的 `kind=chart`。同一页上的照片仍是照片自己的键。表紧跟该图表的引用。备注图的 `place=notes`，不填幻灯片正文的键。emf/wmf 占它自己的 `kind=icon` 键。

一个形状只产生一条媒体。`mc:AlternateContent` 的 emf 或 svg 与 png 回退是两个 `rel_id`、一次出现：只保留首选的那个键；首选读不出时才改用 png 的 `rel_id`。回退不单独成键。

组合展开后，组内每个 `blip` 是自己的 `(rel_id, occurrence)`。`GetAllShapes` 没有展开时，这些 `rel_id` 不进入其它键；这一组跳过并写 `_warnings`。

docx 同时读取 `word/header*.xml` 和 `word/footer*.xml` 的 `default`、`first`、`even`。这些标志的 `place` 为 `header` 或 `footer`，不占用正文图片槽。`extractTable` 在表的位置为表内图片生成图片槽；表内图只填这些槽，不把后面的正文图错位。

工作表页要有与该键对应的图片槽或图表槽。`place` 不能代替 `page`。

`TargetMode="External"` 的 `rel_id` 不生成键，不写 `![](media/…)`，也不占用下一个键的字节。`_warnings` 写明该关系是外部链接。

---

## 5. 交给模型

Docling、Unstructured、LlamaParse 以及今天的 `office_read_document` 都是这个形状。本 PRD 把它写成阅读线的出站要求，并写明调用方怎样把它送进模型。Office MCP 只产出下面的两份数据，不调用模型。

### 5.1 Markdown 与媒体清单

Markdown 保持纯文本。图片写成 `![说明](media/图名.png)`，放在它在页面上的位置。图片字节、base64 都不写进 Markdown。

同一份结果另带 `media[]`。清单项的 `name` 与 Markdown 里的 `media/图名` 是同一个文件名。每一项带 `content_type`、`page`，以及地址或字节里的一种：

| `options.accept` | 地址或字节 |
|---|---|
| `application/json`（默认） | `url`（`fetch_token` 或 `caller_bucket`）。响应里不放图片 base64 |
| `application/zip` | `media/<name>` 文件本体。`document.md` 仍只用引用 |

`text/markdown` 只有引用字符串，没有清单。需要把图交给模型时，调用方用 `application/json` 或 `application/zip`。

### 5.2 调用方展开

调用方把每张图展开成厂商的图片块，插在前后文之间，按 Markdown 里的出现顺序。不把所有图堆在末尾。

| 厂商 | 图片块 |
|---|---|
| OpenAI | `image_url` |
| Anthropic | image block |
| Gemini | `inline_data` |

Base64 只放在图片块里。`markdown` 字符串保持纯文本。

纯文本模型不收图片。调用方把 `![说明](media/…)` 换成一句说明；该位置下面已有数据表时，用这张表代替图片，不再另写说明。

### 5.3 图表两份

图表交两份。一份是光栅图，给视觉模型看版式。一份是紧挨着图引用的 Markdown 表，数据来自图表自己的序列。

序列读得出来时，数字以 `table` 为准。调用方把表留在文本里，不要求模型从光栅图里认数字。

序列读不出来时，Office MCP 不写 `table`，也不编说明。调用方才用视觉模型看这张光栅图，写一句说明代替表格。有序列时不走这一步。

没有光栅图、只有序列时，只交表。序列是否存在按 §4 的 `table` 来源表判断。缓存为空且嵌入工作簿有数字时仍交表。这些都没有、也没有光栅图时，该图表不出现，只留 §4 的 `_warnings`。

---

## 6. 契约

对外字段级改动见 [CHANGELOG_OFFICE_READ_SIDECAR_MEDIA.md](./CHANGELOG_OFFICE_READ_SIDECAR_MEDIA.md)。摘要：

| 不变 | 变 |
|---|---|
| 工具名、入参、`format`、`accept`、`page_range`、40 页上限 | docx 成功返回 `markdown`，不再因 Empty sidecar 失败 |
| `markdown` 纯文本 + `media[]` 同名对齐 + `[Page N]` | 图按页和形状对齐，不再用全局队列。有序列的图表带 `table` |
| 编辑线工具 | 坏 zip 成员：`success` + `_warnings`，不再 `isError: Bad magic number` |
| `fetch_token` / `caller_bucket` | 悬空图片引用不再出现 |

内部 sidecar 键是实现契约，不对调用方暴露。调用方读 `markdown` 和 `media`，按 §5.2 展开后交给模型。

---

## 7. 验收

1. 一份带 run 字体、字号和颜色、旁路十六进制长于 4,000 字的 docx：`docbuilder` 200，下载的是 `structure.docx`，载荷在 `word/document.xml` 的 `w:t` 里而不是 `a:t`。两个标记之间、各块不加分隔符拼成的字符串是完整 JSON；文档自己的段落不在这段里。响应 `success` 且 `markdown` 含正文。脚本在 DocumentServer 上从 `jsonStr` 分块调用 `AddText`，无 `CreateFile("txt")`，也不把 JSON 写成 Python 字面量。
2. 旁路文本只有 `{ "sections": [], "footnotes": [] }` 时，解析器收下该对象，不报 Empty sidecar。
3. 一份页数大于 40 的 pptx：第 1 页和第 41 页各有一张不同的图，母版另有标志。不带 `page_range` 仍返回同步上限错误。`page_range` 为 `[41, 80]` 时，本次图片引用对应第 41 页那条 `(page, place, rel_id, occurrence)` 的字节，不是第 1 页的图，也不是母版标志。第 1–40 页的图不出现在本次 `markdown` 或 `media[]`，也不追加到本次最后一页。只按页过滤、仍按队列填槽的实现不能通过。
4. 一份至少 12 页、每页各一张不同的图的 pptx：`media[].page` 的顺序是 1、2、…、10、11、12，不是 `slide1`、`slide10`、`slide2` 的字符串序。
5. 源包里某一个 chart `.rels` 或图片部件本地头损坏：响应 `success`，损坏成员不在 `media[]`，`_warnings` 含该部件，其它页文本仍在，同页其它图仍在自己的槽上。
6. 一页上先有一张照片、后有一个序列可读的图表：照片引用的字节是照片那条 `rel_id` 的字节，图表引用和紧跟的表挂在图表自己的 `rel_id` 上。照片的字节不是图表的字节。`markdown` 中没有这些图的 base64。没有图表槽、把表放在照片下面的实现不能通过。
7. 图表只有位图、序列读不出：该项没有 `table`，`markdown` 在该图表位置只有图引用。
8. 同一张 png 出现在第 1 页和第 5 页，第 5 页在它后面还有另一张图：两条引用使用同一个 `media[].name`，第 5 页后一张图仍是它自己的字节。母版标志和备注图不占用这两页的图片槽。
9. `application/json` 的 `media[]` 用 `url` 对齐 `media/<file>`，并带 `content_type`、`page` 与 `place`。`application/zip` 里同一文件名的字节在 `media/` 下。
10. 一份 pptx 的幻灯片上有 emf 图标和一张照片，备注里有另一张 png，母版或版式里有 png：四项都在，`kind` / `place` 分别为 `icon`+`slide`、`picture`+`slide`、`picture`+`notes`、`picture`+`master` 或 `layout`。四个 `name` 各对上自己的字节。母版图只出现一次，且不替换该页照片。只检查「是否出现在 `media[]`」、不检查字节归属的实现不能通过。
11. 一份 docx 正文含可映射的 Wingdings `w:sym`，页眉含一个不能映射的 `w:sym`：Markdown 在原位置分别是 `✓（Wingdings）` 这种 `{字符}（{字体名}）`，以及 `〔Wingdings U+F0FC〕` 这种 `〔{字体名} U+{码点}〕`。没有对应图片文件。
12. 一份 xlsx 的图表在图表工作表上，另一张图只在 `vmlDrawing` 或页眉关系里：图表按 §4 交光栅图和序列表（序列可读时），那张图在 `media[]` 且 `place` 不是依赖 `drawing*.xml` 才存在。
13. 一个形状的 `mc:AlternateContent` 同时有 svg 或 emf 与 png 回退，后面还有另一张照片：该形状只占一条 `media[]`，内容是 svg 或 emf；下一张照片仍是自己的字节，不是 png 回退。
14. 一个未展开的组合里有两张图，组合后面还有一张照片：组合内的图不写进这张照片的槽。照片仍是自己的字节。`_warnings` 写明该组合未展开。
15. 图表 `.rels` 或图片部件触发 `zlib.error`、`EOFError`、`NotImplementedError` 或 `RuntimeError`：响应 `success`，该成员不在 `media[]`，`_warnings` 含异常名，其余页文本仍在。某一种图表缓存抛 `ParseError` 时同样 `success`。若下一种来源有数字，`table` 来自那一种，而不是直接变成「只有位图」或「成员读不出」。
16. 一份 docx 的首页页眉有标志，表内有一张图，表后还有一张正文图：正文图是它自己的字节。标志的 `place` 为 `header`，表内图落在表的位置。偶数页页眉里的 `w:sym` 出现在 Markdown 中。
17. 一份 xlsx 的第 1 张表有 `drawing1` 和 `drawing2`，第 2 张表的图表来自 `drawing1`：前两张的 `page` 都是 1，第 2 张表上的图表 `page` 是 2。`place` 不能把这个 2 改成别的数。
18. 一张没有 png 的原生图表：序列只在 `c:multiLvlStrCache` 或 `c:xVal` / `c:yVal` 时，该位置有 §4 规定列的 `table`。缓存为空、数字只在嵌入工作簿时同样有 `table`。缓存为空且工作簿没有数字时，没有 `table`，只留 `_warnings`。三种情况都不是 `isError`。
19. 一张 `TargetMode="External"` 的图后面紧跟一张包内照片：外链不出现在 `media[]`，照片仍是自己的字节。`_warnings` 写明外部链接。
20. 一份模板的母版 emf 图标已超过 20 项或 8MB，幻灯片上另有照片：照片仍在 `media[]`。被 `_warnings` 标成超出额度的是图标、母版或备注，不是这些照片。
21. `office_read_presentation` 的 `shape_index` 出站与本次改动前一致。
