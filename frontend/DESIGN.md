# Zhiji Workbench Design Spec (DESIGN.md)

## North Star

> Quiet, dense, dark workbench - tools first, chrome last.

This is not a landing page or marketing page. It is a daily-use operational tool for a solo knowledge worker. High information density but organized. Built for scanning, comparing, repeated action.

**Delivery scope:** Phase C is a desktop web workbench. A native mobile app and a
mobile-specific feature set are not deliverables. Existing narrow-window
fallbacks keep the interface usable when a desktop browser window is resized,
but they are not acceptance targets.

## Design Dials

- Audience: personal knowledge worker (single-user local tool)
- Page type: operational workbench (NOT landing page)
- Vibe: quiet, restrained, pragmatic, dense-but-organized
- DESIGN_VARIANCE: 5 / MOTION_INTENSITY: 3 / VISUAL_DENSITY: 5

---

## Color

Keep dark + green brand identity. 表面按「桌面隐喻」分层：容器必须比卡片更深，卡片才浮得起来。三强调色只做语义编码，不做装饰。

**表面阶梯（由深到浅）**

| Token | Value | Usage |
|---|---|---|
| --stage | #050506 | 画布 / 舞台最深层（媒体预览底） |
| --bg | #08090B | 页面底 |
| --sidebar | #0B0C0E | 导航轨、内层侧栏、待办轨道 |
| --panel | #121417 | 卡片 / 面板基色 |
| --input | #16181C | 输入控件底（配合 inset 内凹） |
| --surface | #181A1E | 交互表面、hover 态 |
| --surface-2 | #1F2227 | 二级悬浮、自绘下拉面板 |
| --border-soft | #1C1F24 | 弱分隔线 |
| --border | #2A2D33 | 常规边框 |
| --line-strong | rgba(255,255,255,0.12) | 需要显形的浮层边界 |

**文字三级**

| Token | Value | Usage |
|---|---|---|
| --text | #F2F3F4 | 主文字 |
| --muted | #A6ABB2 | 次文字、标签 |
| --faint | #767C85 | 弱化元信息 |

**三色语义**

| Token | Value | 语义 | 用在哪 |
|---|---|---|---|
| --accent | #37B394 | 主操作 / 进行中 | 主按钮、激活态、焦点环、品牌 |
| --gold | #E8B24B | 待处理 / 排队 | 待办未完成、队列、保存中 |
| --ember | #DE7040 | 需关注 / 逾期 | 逾期、重试中、需人工介入 |
| --info | #5b8def | 中性信息 | 提示、非状态性标注 |
| --danger | #ef4444 | 真正的错误 | 失败、删除 |
| --warn | = var(--gold) | 兼容别名 | 沿用旧变量名，自动跟随 gold |

Ban: purple gradients, glassmorphism, AI-default purple-blue gradients, single-hue monopoly, **decorative use of gold/ember**（三色必须承载状态语义）。

## Elevation & Motion

| Token | Value | Usage |
|---|---|---|
| --hi-edge | inset 0 1px 0 rgba(255,255,255,0.05) | 卡片顶部内高光 |
| --elev-1 | 0 1px 2px rgba(0,0,0,0.45) | 静置面板 |
| --elev-2 | 0 8px 24px -12px rgba(0,0,0,0.9), 0 2px 6px rgba(0,0,0,0.45) | hover / 抬升 |
| --elev-3 | 0 24px 60px -30px rgba(0,0,0,0.85), 0 2px 8px rgba(0,0,0,0.35) | 浮层、下拉、弹窗 |
| --btn-hi | inset 0 1px 0 rgba(255,255,255,0.10) | 按钮凸起高光 |
| --ease | cubic-bezier(0.16,1,0.3,1) | 全站统一缓动 |
| --t-fast / --t-norm / --t-slow | 0.14s / 0.22s / 0.34s + --ease | 三档时长 |

规则：**凸起用「渐变 + 内高光 + 外投影」，凹陷用「inset 阴影」**。两者必须成对出现，否则立体感不成立。

## Typography Scale

| Token | Size | Usage |
|---|---|---|
| --fs-2xl | 20px | page title (settings head, auth h1) |
| --fs-xl  | 17px | markdown h1, section headers |
| --fs-lg  | 15px | brand name, markdown h2, rail brand |
| --fs-base| 14px | body text, default |
| --fs-sm  | 13px | sidebar items, step text |
| --fs-xs  | 12px | labels, hints, meta |
| --fs-2xs | 11px | badges, micro labels |

Font stack: system-ui, "Segoe UI", "Microsoft YaHei", sans-serif.
Monospace: Consolas, "Courier New", monospace.
Letter-spacing: 0. No negative tracking.

## Spacing Scale (4px base)

| Token | Value | Usage |
|---|---|---|
| --sp-1 | 4px  | micro gaps, badge padding |
| --sp-2 | 8px  | button gaps, small padding |
| --sp-3 | 12px | card padding, item gaps |
| --sp-4 | 16px | section padding, card body |
| --sp-5 | 20px | topbar padding, section spacing |
| --sp-6 | 24px | hero margin, section gaps |
| --sp-8 | 32px | settings padding, large gaps |

## Radius

圆角分三档：微件 4/6，卡片 8/12，大面板 16。窄栏（<250px）内的卡片封顶 12px，避免显胖。

| Token | Value | Usage |
|---|---|---|
| --r-2xs | 3px | 进度条、微标签 |
| --r-xs | 4px | inline code, badges |
| --r-sm | 6px | small buttons, icon buttons |
| --r-md | 8px | inputs, 控件、次级卡片 |
| --r-lg | 12px | 工作区面板、浮层 |
| --r-xl | 16px | bento 瓦片、首页大卡 |

## Layout Constants

| Token | Value |
|---|---|
| --content-max | 820px |
| --topbar-h   | 52px |
| --drawer-w   | 280px |
| --dock-h     | 64px |

## Shell Architecture (Phase B · Direction 1)

Replaced the generic 3-column icon-rail + sidebar + main shell with a **bento home + dot dock + focus mode + slide-out drawer** layout.

### Home: Bento Grid
- **`.shell`** — full-height flex column (`shell-top` brand bar + `shell-main` content area).
- **`.shell-top`** — 52px brand bar: logo + health + user (home only, hidden in focus mode).
- **`.bento`** — CSS grid, 4 columns × 2 rows, grid-template-areas:
  `"video notes knowledge" / "video docs media"`. The video tile spans 2 rows; all five tiles are live and surface real stats or recent activity.
- **`.bento-tile`** — bordered panel tile, hover = accent border + surface bg, active press = slight scale.

### Navigation: Dot Dock
- **`.dock`** — bottom-center floating pill (`position:absolute; border-radius:999px`), always visible.
- **`.dock-btn`** — icon button, labels (`.dock-label`) expand on hover/active via `max-width` transition.
- Home button + 5 workspace dots + settings + logout, separated by `.dock-sep` dividers.

### Focus Mode
- Clicking a bento tile sets `ui.focus` to the workspace key; `shell-top` hides, workspace fills `.focus-stage` (absolute inset:0).
- **ESC** → `ui.goHome()` returns to bento.
- **Ctrl+K** → toggles conversation drawer (video workspace only).

### Conversation Drawer
- **`.conv-drawer`** — off-canvas left drawer (`position:absolute; transform:translateX(-100%)`), slides in with `.open` class.
- **`.drawer-scrim`** — semi-transparent overlay, click to close.
- Contains brand header, new-chat button, search, conversation list, model mini.

## Workspace 02: Notes & Todos (Phase C)

### Desktop: three-pane workbench
- **Library rail (`250px`)** — searchable note index grouped into pinned / all notes, with a compact new-note action and local-save footer.
- **Editor canvas (`minmax(0, 1fr)`)** — borderless writing surface between the two rails, with title, tags, plain-text body, character count, save state and timestamp.
- **Todo flow (`304px`)** — capture form (priority / due date / optional note link), completion progress, open/done groups and per-item delete.
- The three panels use the shared border, panel and surface tokens instead of nested cards. At `1100px` the side rails narrow to `220px / 270px`.

### Mobile: one-pane state machine
- Below `920px`, `.notes-ws[data-pane]` exposes one of three stacked views: `library`, `editor`, `todos`.
- A three-button mobile nav keeps counts visible. The default pane is the note library; selecting or creating a note transitions to the editor.
- All panes respect the dock safe area and never introduce horizontal scrolling.

### Interaction contract
- Notes autosave after `700ms`; `Ctrl+S` flushes immediately and `N` creates a note when focus is outside an input.
- Switching/deleting first flushes pending edits. Delete requires a second click with a visible `确认删除` label.
- Todos support priority, due-date urgency, note association, toggle completion and a live completion bar. Deleting a note keeps its todos and clears `note_id` via `SET NULL`.
- Save state uses the existing info / warn / accent colors. Toasts sit above the dock instead of covering it.

### Added components
- **Note index row**: sequence number + title/excerpt, selected and pinned states.
- **Save status**: dot + text state machine (`保存中` / `有未保存修改` / `所有修改已保存`).
- **Tag chip**: compact removable token; enter or blur commits the tag input.
- **Two-step delete action**: idle icon expands into a danger confirmation label.
- **Todo row**: checkbox, priority dot, due label, linked-note jump and hover-only delete.
- **Todo progress bar**: thin accent track above the open/done list.

## Component Inventory

- **Bento tile**: bordered panel, icon + label + sub + body (live stats or recent activity), hover = accent border
- **Dock button**: pill icon button, label expands on hover/active, active = accent-soft bg
- **Workspace focus stage**: full-viewport workspace surface with a consistent back action and dock access
- **Conversation drawer**: off-canvas left panel, brand + new-chat + search + conv-list + model mini
- **Workspace topbar**: back button + drawer toggle + title + model select
- **Platform card**: grid card, border + surface bg, active = accent border + accent-soft bg
- **Note card**: bordered surface, panel header bar, markdown body, muted path footer
- **Message**: avatar + bubble, user right-aligned surface-2, assistant full-width
- **Composer**: input border container + accent send button, focus = accent border
- **Form field**: label + input, focus = accent border
- **Settings nav**: left rail of icon+label items, active = surface bg (full-screen overlay)
- **Badge**: pill, accent-soft bg + accent text, variants: info/warn/danger
- **Toast**: bottom-center, surface-2 bg, border

---

## B2 验收记录（2026-10-27 · Direction 1 重构）

Playwright + Chrome（1280×800）截图验收，均通过：

- **Bento 首页渲染**：5 个 bento-tile 正确铺满 grid-template-areas，视频瓦片跨 2 行。shell-top 品牌栏可见。
- **Dot dock**：7 个 dock-btn（首页 + 5 工作区 + 设置），底部居中浮动胶囊，hover 展开 label。
- **焦点模式切换**：点击视频瓦片 → 进入 `.focus-stage` 全屏模式，ws-main + ws-topbar + conv-drawer 正确渲染。shell-top 隐藏。
- **会话抽屉**：顶栏 Menu 按钮 / Ctrl+K → `.conv-drawer.open` 从左侧滑入，`.drawer-scrim` 遮罩点击可关闭。
- **ESC 返回首页**：按 Escape → 回到 bento 首页，shell-top 重新可见。
- **无横向溢出**：`body.scrollWidth === body.clientWidth`（1280 = 1280）。
- **控制台零报错**。

关键修复：之前 `App.vue` 导入的是 `components/AppShell.vue`（旧 rail 布局），而新 bento shell 误放在 `src/AppShell.vue`（根级，未被引用），导致 UI「跟没改一样」。已将新版覆盖到 `components/AppShell.vue` 并删除根级副本。同时 `style.css` 完全重写——移除旧 `.app`/`.rail`/`.sidebar`/`.menu-btn`/`.workspace`/`.placeholder-page` 规则，新增 `.shell`/`.shell-top`/`.bento`/`.dock`/`.focus-stage`/`.conv-drawer`/`.focus-placeholder` 等完整样式。

截图存档：`shot_home.png` / `shot_video_focus.png` / `shot_drawer_open.png` / `shot_after_esc.png`。
设计判断方法参考 design-taste-frontend 的 dial（DESIGN_VARIANCE 5 / MOTION_INTENSITY 3 / VISUAL_DENSITY 5），调性锚点见开头 North Star。

---

## C2 验收记录（2026-10-27 · 工作区② 笔记与待办）

Playwright + Edge（1280×800 / 390×844）截图验收，均通过：

- **桌面三栏**：笔记索引 `250px` / 编辑器自适应 / 待办流 `304px`，边框、间距与保存状态正常。
- **移动三页签**：笔记 / 编辑 / 待办单页切换，默认进入笔记列表，选中笔记后进入编辑器；无横向溢出。
- **笔记 CRUD**：新建、标题/正文/标签输入、700ms 自动保存、`Ctrl+S` 手动保存、置顶、两段式删除均通过。
- **待办 CRUD**：创建（优先级 / 截止日期 / 关联笔记）、完成切换、进度条更新、删除均通过；删除笔记后关联待办保留并断开 `note_id`。
- **快捷操作**：`N` 新建仅在非输入焦点生效；切换或删除前会先 flush 未落盘内容。
- **控制台与布局**：零报错；桌面和移动均无横向滚动；Toast 位于 Dock 上方，不遮挡操作区。
- **构建**：`npm run build` 通过，1585 modules transformed，CSS 42.68 kB，JS 147.14 kB（2.19s）。

截图存档：`shot_notes_desktop_final.png` / `shot_notes_mobile_final.png` / `shot_notes_desktop_todos.png` / `shot_notes_mobile_todos.png`。

---

## Workspace 03: Knowledge Base (Phase C)

### Desktop: archive / paper / retrieval rail
- **Library and document rail** — numbered libraries, per-library document index, import affordance and global stats. The left rail is an archive rather than a card list.
- **Reading canvas** — full source text rendered as a paper-like surface, with document metadata, reading progress, retrieval-hit highlighting and chunk navigation.
- **Retrieval rail** — full-text search, cited snippets and a streaming answer track. It can collapse to give the source document the full canvas.
- Search and answers can be scoped to the current library or all libraries. Clicking a result, source card or inline citation opens the original document at the matched range.

### Mobile: three-page state machine
- Below `920px`, the workspace exposes `资料库 / 阅读 / 检索问答` as three full-width tabs. Selecting a result transitions to the reader; `Alt+1/2/3` switches pages.
- The retrieval rail becomes a dedicated page instead of a squeezed side panel. All pages respect the dock safe area.

### Interaction contract
- Import supports TXT, Markdown, CSV, JSON and HTML with file picker or drag-and-drop; unsupported PDF/Office files return an explicit message.
- Library creation and two-step deletion use the same quiet affordance pattern as notes. Document rename and deletion live in the reader header.
- Search highlights the matched source range; citations use `[n]` tokens and source cards as two routes back to the source.
- Questions stream through SSE with a visible stop action. The retrieval threshold prevents unrelated questions from silently becoming model calls.
- `/` focuses search; `Ctrl+Enter` submits a question; all libraries, documents and chunks are isolated by user scope.

### Retrieval and storage
- Tables: `knowledge_libraries`, `knowledge_documents`, `knowledge_chunks`.
- Indexing uses Chinese bigram tokenization plus a deterministic hash-vector blend, with a relevance cutoff.
- The API exposes library/document CRUD, text import, scoped search, stats and SSE question answering.

## C3 验收记录（2026-10-27 · 工作区③ 知识库）

- **后端测试**：知识库、笔记、鉴权门禁与跨用户隔离共 `28 passed`；Ruff `All checks passed!`。
- **前端构建**：`npm run build` 通过，1586 modules transformed，CSS 68.78 kB，JS 178.95 kB（1.89s）。
- **首页入口**：知识库已从占位瓦片切换为真实统计入口，显示资料库、资料、切片与字符数。
- **响应式空状态**：已在本地服务中检查知识库空状态和三页签布局，资料库与资料索引分区正常，无卡片平铺回归。
- **服务**：当前代码已由 FastAPI 在 `http://127.0.0.1:8000` 托管。
- **截图存档**：`shot_knowledge_home_desktop.png`（当前为窄屏响应式截图，文件名沿用验收记录）。

---

## Workspace 04: Documents (Phase C)

### Desktop: register / paper / co-writing rail
- **Document register (`272px`)** — numbered document flow with title / body search, source marker, character count and local save state. The archive status strip summarizes documents, sourced drafts, characters and today's updates.
- **Writing canvas (`minmax(0, 1fr)`)** — warm-paper editing surface on a dark workbench shell. Horizontal ruling, a red binding margin, crop corners, page number and `DRAFT · 独立文档 / 取自笔记 / 取自知识库` metadata make it read as a working sheet rather than a generic textarea card.
- **Co-writing console (`320px`)** — a numbered action rail for summarize / ask / continue / polish, an operation-specific instruction block, a streaming result surface and explicit write-back controls. Results never overwrite text without a user action.

### Mobile: three-page state machine
- Below `920px`, the workspace exposes `文档 / 编辑 / AI` as three full-width pages. Selecting a document transitions to the editor; `Alt+1/2/3` switches pages directly.
- The register, paper canvas and AI rail each occupy the full content width instead of compressing into unreadable columns. All pages respect the dock safe area.

### Interaction contract
- Autosave runs after `700ms`; `Ctrl+S` flushes immediately. A local version counter and serialized save promise prevent stale requests from overwriting newer edits.
- New drafts can start blank or copy content from a note / knowledge document. Source metadata remains visible, but later edits do not mutate the source.
- AI requests send the current in-memory draft rather than waiting for autosave. Polish prioritizes the current textarea selection.
- Streaming exposes stop, retry and copy; write-back choices are insert at cursor, replace selection, or replace the full document. Full replacement uses a second confirmation state.
- `/` focuses document search; `Ctrl+Enter` executes the active AI action; delete and full replacement both use two-step confirmation.
- Markdown and plain-text export download directly from `/api/docs/{id}/export`; all queries and exports are user-scoped.

### Data and API
- Table: `documents` with `title`, `content`, `format`, `source_type`, `source_id`, timestamps and `user_id`.
- REST: document CRUD, search, stats, source options and export; SSE: `/api/docs/{id}/assist/stream`.
- Current boundary: single-document MVP only. Batch operations, complex format conversion and `doc_jobs` asynchronous processing are intentionally deferred.

## C4 验收记录（2026-10-27 · 工作区④ 文档助手）

- **后端测试**：文档、笔记、知识库、跨用户隔离与鉴权门禁共 `35 passed`；Ruff `All checks passed!`。
- **前端构建**：`npm run build` 通过，1589 modules transformed，CSS 101.21 kB，JS 206.99 kB（1.78s）。
- **浏览器闭环**：新建空白文档、标题 / 正文输入、700ms 自动保存、`Ctrl+S`、刷新后读回、从笔记取材、AI 总结、插入光标、复制结果和 Markdown 附件下载均通过。
- **首页入口**：文档瓦片已从 soon 状态切换为真实统计入口，显示文档数、取材数、字符数与今日更新数。
- **响应式布局**：窄屏下三页签 `文档 / 编辑 / AI` 均可用，无横向溢出；桌面实现登记册 / 纸面 / 协作轨三栏结构。
- **服务**：最新代码由 FastAPI 在 `http://127.0.0.1:8000` 托管。

---

## Workspace 05: Media Workbench (Phase C)

### Desktop: index / preview / processing track
- **Media library (`272px`)** — type filters, quick search, source rows with
  thumbnail or format glyph, media metadata, upload entry and two-step deletion.
  The rail remains an index rather than a gallery of cards.
- **Preview canvas (`minmax(0, 1fr)`)** — a dark inspection stage for image,
  audio and video sources, with dimensions/duration/codec metadata, inline
  rename, replace, download and direct processing entry points.
- **Processing and artifacts rail (`340px`)** — numbered actions for audio
  extraction, MP4 transcode, trim and optional subtitle generation; live task
  progress with cancellation; artifact preview/download; task history.
- Processing actions disable themselves when the selected media type cannot
  support the operation, and expose the reason instead of failing after submit.
- Drag-and-drop and the upload panel support single-file image, audio and video
  ingestion, with progress, duplicate-safe storage names and a 512 MiB limit.

### Interaction contract
- Selecting a media row updates the center stage without navigating away.
  `Ctrl/Cmd+K` keeps the workspace shortcut slot available for command search;
  `/` focuses library search when focus is outside an input.
- Trim uses explicit start/end seconds and validates them against the probed
  duration. Transcode produces H.264/AAC MP4. Audio extraction produces MP3.
- Long-running work is submitted to the shared task queue and polled without
  blocking the rest of the workbench. Failed tasks preserve a readable error in
  history and do not leave phantom artifacts in the rail.
- Source and artifact URLs are user-scoped. Preview and download responses use
  inline/attachment dispositions with UTF-8 filenames.

### Data and processing boundary
- Tables: `media_items` and `media_artifacts`; asynchronous jobs reuse the
  existing `tasks` table rather than introducing a parallel job system.
- Files live under `data/media/<scope>/<media-id>/`. Metadata records the
  original name, media type, MIME type, size, checksum and probe result.
- PyAV performs probing, audio extraction, MP4 transcode and trimming in
  process. No system FFmpeg executable is required. Optional `asr` dependencies
  enable faster-whisper subtitle generation.
- Current boundary: single-file source processing. Timeline editing, multi-track
  composition and batch queues are intentionally deferred.

## C5 验收记录（2026-10-27 · 工作区⑤ 媒体工坊）

- **交付范围**：以桌面 Web 工作台三栏闭环为准；窄屏切换仅作为浏览器窗口缩窄时的兜底，不属于本阶段验收项。
- **后端测试**：媒体 API 与处理服务 `11 passed`；全仓测试 `424 passed, 1 skipped`。
- **静态检查**：`ruff check src tests` 通过。
- **前端构建**：`npm run build` 通过，1589 modules transformed，CSS 132.48 kB，JS 237.23 kB。
- **媒体闭环**：图片/音频/视频上传与预览、音轨提取、MP4 转码、视频裁剪、任务进度与取消、产物播放/下载、历史记录与能力置灰均已验证。
- **数据隔离**：素材、产物、任务与文件路径均按用户作用域隔离；删除素材会级联清理产物记录和存储目录。
- **清理结果**：本轮 3 个测试素材与 3 个测试产物已删除，临时 `.media-smoke` 文件已移除，媒体统计恢复为空。
- **服务**：最新代码由 FastAPI 在 `http://127.0.0.1:8000` 托管。

## P4 验收记录（2026-11-01 · Kestrel 视觉换血）

参考对象：Kestrel Dashboard（暗色分类看板）。**只迁移视觉语言，不迁移布局范式与技术栈**——保留 Vue 3 + 单文件 CSS，保留顶栏 + dock + 全屏三栏，保留 14px 操作台密度。

### 决策记录
- **技术栈**：不上 React + Tailwind。现有 token 体系完整，换 `:root` 一处全站生效，无需重写组件。
- **强调色**：三色全上，但只做语义分层（teal 主操作 / gold 待处理 / ember 需关注），禁止装饰性使用。`--warn` 并入 gold，`--danger` 只留给真正的错误。
- **密度**：保持 14px 基准与现有行高，不采用参考稿的 15px + 大留白 + 50px 标题。
- **布局**：保持 topbar + dock，不引入 240px 常驻侧栏。

### 实施内容
1. **表面阶梯重排**：`stage #050506 → bg #08090B → sidebar #0B0C0E → panel #121417 → input #16181C → surface #181A1E → surface-2 #1F2227`。底色较 P2.6 再压深 6 个亮度单位，卡片与桌面差值拉大。
2. **主色迁移**：`#10a37f → #37B394`，全量替换 52 处 `rgba(16,163,127)` 硬编码（`style.css` 47 处 + `DocsWorkspace.vue` + `AppSelect.vue`），零残留。
3. **三色语义落地**：`--gold #E8B24B`、`--ember #DE7040` 新增；`--warn` 改为 gold 别名；原 `#f59e0b` 4 处同步替换；优先级 dot 由「蓝/金/灰」改为「金/中性/灰」亮度梯度。
4. **高度体系**：阴影改双段式（近距硬影 + 远距软影），`--elev-2` 用于 hover 抬升，`--elev-3` 用于浮层。
5. **缓动统一**：`--ease: cubic-bezier(0.16,1,0.3,1)`，三档时长 0.14/0.22/0.34s 全部挂载该曲线。
6. **圆角分层**：新增 `--r-xl 16px` 给 bento 瓦片，工作区面板保持 12px。
7. **凸凹成对**：面板 = 顶光渐变 + `--hi-edge` + `--elev-1`；输入控件 = `inset 0 1px 3px rgba(0,0,0,0.5)` 内凹；两者互为参照才成立体感。
8. **收束细节**：顶栏底部 1px 渐变描边（teal→gold→透明）；dock 激活项内描边；`media-canvas` 压到 `--stage`；滚动条适配新底色；`:focus-visible` 统一 teal 环。

### 验收结果
- `npm run build`：1592 modules，CSS **161.89 kB**，JS 285.35 kB。
- Token 断言：`--bg #08090B` / `--panel #121417` / `--accent #37B394` / `--gold #E8B24B` / `--ember #DE7040` / `--warn = gold` / `--ease cubic-bezier(.16,1,.3,1)` / `--r-xl 16px` 全部生效。
- 立体感断言：bento 瓦片 `border-radius 16px` + 内高光 + `elev-1`；工作区面板 12px + 顶光；待办条目 `rgb(18,20,23)`；输入框 `inset` 阴影。
- 浮层：下拉面板 `border-radius 12px`、`shadow 0 24px 60px -30px`、底色 `rgb(32,36,42)`。
- 四工作区布局回归：notes `236/10/644/10/348`、knowledge `248/10/660/10/320`、docs `248/10/668/10/320`、media `248/10/668/10/320`，拖拽全部生效，`overflowX = 0`。
- 控制台零报错。

### 未做（有意）
- 参考稿的 240px 常驻侧栏、50px 级 h1、gap 26 松留白：与操作台定位冲突，会砍掉约 1/3 可视行数。
- 首页 hero + points 条结构：仅取 1px 渐变描边手法，不做整块 hero。
