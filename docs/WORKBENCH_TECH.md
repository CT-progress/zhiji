# 知记工作台 · 技术基线

> 版本：v0.4（2026-12-13） · 与 `WORKBENCH_PRODUCT.md` 配套
> 当前进度：阶段 A/B 完成；阶段 C 的 ① 视频解析、② 笔记与待办、③ 知识库、④ 文档助手、⑤ 媒体工坊 MVP 已落地；v0.1.0 桌面 Web 发布候选验收已通过，Docker 真构建待 CI 收口。

## 技术栈

| 层 | 选型 | 当前实现 |
| --- | --- | --- |
| 后端 | **Python 3.12 + FastAPI** | `src/zhiji/web/app.py` 统一挂载原业务、笔记、知识库、文档与媒体路由 |
| ORM | **SQLAlchemy 2.x（声明式）** | `src/zhiji/storage/tables.py` 按工作区扩表，仓储层在 `storage/` |
| 数据库 | **SQLite（默认）/ PostgreSQL（可切）** | 本地默认 `data/zhiji.db` |
| 任务队列 | **进程内 `TaskWorker` + 知识库索引队列** | 媒体任务通过 `tasks` 表执行；知识库向量索引状态和批次暂存持久化到数据库，支持排队、进度查看和失败重试 |
| 前端 | **Vue 3 + Vite + Pinia** | `frontend/src/`；Bento 首页 + Dot Dock + 焦点工作区模式 |
| 静态托管 | **FastAPI 托管 `frontend/dist/`** | 开发时 Vite `:5173` 反代 FastAPI `:8000`，生产直接由 FastAPI 提供构建产物 |
| 构建与交付 | **Node 20 + Docker 多阶段 + GitHub Actions** | 镜像构建阶段执行 `npm ci` / `npm run build`，runtime 托管 Vue 产物；quickstart 同样自动构建前端 |
| 图标 | **lucide-vue-next** | 全站统一线性图标 |
| 转写 | **faster-whisper（可选 `asr` 依赖）** | 视频解析与媒体工坊字幕共用；未安装时字幕动作置灰或明确报错 |
| 媒体处理 | **PyAV** | 进程内探测、抽音轨、转码、裁剪；随 Python 依赖安装，不调用系统 FFmpeg |
| 知识检索 | **BM25 + 本地 Qwen3-Embedding-4B 向量 + RRF** | BM25 倒排和语义向量均保存在应用数据库；向量模型为可选本地依赖，失效时退回 BM25 |
| 凭据安全 | **AES-GCM 加密入库** | Key / Cookie 只存密文，界面只显掩码 |

## 模块边界

```text
frontend/                         # Vue 3 工作台
├── src/components/AppShell.vue   # Bento 首页 / 焦点模式 / 工作区切换
├── src/workspaces/               # ① Video / ② Notes / ③ Knowledge / ④ Docs / ⑤ Media
├── src/stores/                   # auth / ui / core
├── src/lib/api.js                # REST + SSE / AbortController
└── DESIGN.md                     # 视觉规范与验收记录

src/zhiji/
├── web/                          # FastAPI 入口与按工作区拆分的路由
│   ├── app.py                    # 原业务 API、SSE、静态资源托管
│   ├── notes_api.py              # ② /api/notes, /api/todos
│   ├── knowledge_api.py          # ③ /api/knowledge/*
│   ├── docs_api.py               # ④ /api/docs/*
│   └── media_api.py              # ⑤ /api/media/*
├── media_service.py              # PyAV 探测 / 转码 / 抽音轨 / 裁剪 / SRT
├── knowledge.py                  # 文本规范化、切片与检索辅助
├── knowledge_embedding.py        # 本地 Sentence Transformers 向量模型
├── platforms/                    # ① 平台适配器
├── llm/                          # OpenAI 兼容客户端
├── writer/                       # Markdown 幂等落盘
├── worker/                       # 长任务执行
├── security/                     # 凭据加解密
└── storage/                      # ORM 表、仓储与用户作用域
    ├── knowledge_repository.py
    ├── note_repository.py
    ├── doc_repository.py
    └── media_repository.py
```

工作区之间不直接互调。它们共享数据库、用户作用域、LLM 客户端与任务队列；简单 CRUD 和文本导入在请求内完成，耗时解析/媒体任务再进入 `TaskWorker`。

## v0.1.0 工程化与验收基线

2026-10-27 完成桌面 Web 发布候选验收，当前基线如下：

- 质量门禁：Ruff 通过；mypy 检查 63 个源文件无问题；pytest 为 429 passed / 1 skipped，唯一警告来自第三方 Starlette/httpx 弃用提示。
- 稳定性：双账号数据与文件作用域隔离 47/47；服务重启持久化 26/26；备份恢复 26/26；旧数据迁移可重复执行；全新安装首次使用闭环通过。
- 接口与体验：API 冒烟 13/13；桌面 UI 在 1440×900、1280×800 两档视口 65/65，覆盖空状态、长列表、超长标题、横向溢出、按钮遮挡、错误 Toast 与控制台异常。
- 发布阻塞修复：`POST /api/note/save` 在鉴权模式下只允许写入 `output/notes/{user_id}/` 或本人会话绑定文件，跨用户覆盖返回 404；文档创建时间改为作用域内单调递增，避免同一时钟刻度下排序不稳定。
- 交付工程：前端生产构建、Docker 多阶段前端构建、quickstart 自动构建和 CI 前端 job 均已补齐；本机因没有 Docker CLI，真实镜像 build / start / health 仍由 CI Docker job 验证。

完整证据见 `docs/RELEASE_ACCEPTANCE.md`。

## 当前已实现的工作区

### ① 视频解析
- 原多平台抓取、转写、笔记生成、SSE 对话迁入 Vue 工作区。
- 保留会话抽屉、模型选择、任务状态与设置入口。

### ② 笔记与待办
- 笔记 CRUD、标签、置顶、700ms 自动保存、`Ctrl+S` 手动保存。
- 待办 CRUD、优先级、截止日期、关联笔记、完成进度、两段式删除。
- 提醒、日历、习惯打卡已实现：提醒按 `scheduled_at` 复用任务表，日历聚合笔记 / 待办的提醒时间，习惯打卡按日计算连续天数。

### ③ 知识库
- 资料库与资料 CRUD；TXT、Markdown、CSV、JSON、HTML 导入。
- 按段落/句末边界切片，保留原文偏移，支持命中回跳与高亮。
- BM25 与语义向量分别召回，再以 RRF 融合；向量模型不可用时退回 BM25。
- 原文阅读、检索轨道、引用片段、SSE 资料问答与停止生成。
- 资料库、资料、切片全部按 `user_id` 隔离，跨用户统一返回 404。
- PDF / Office 已接入解析器：二进制文档提取为纯文本与 Markdown 并建立索引（见 `src/zhiji/docparse.py`）。

### ④ 文档助手
- 单文档 CRUD、标题 / 正文编辑、700ms 自动保存、`Ctrl+S` 立即保存与版本号防竞态。
- 新建文档可直接从笔记或知识库资料复制正文，来源类型和来源 ID 随文档保留。
- 文档列表支持标题 / 正文搜索、字符统计、今日更新与素材数统计。
- 总结 / 问答 / 续写 / 润色通过 SSE 流式返回；请求发送浏览器中的最新草稿，不等待自动保存。
- 润色优先使用编辑器当前选区；AI 结果不会自动覆盖正文，由用户选择插入、替换选区、替换全文或复制。
- Markdown / 纯文本下载由后端生成附件；所有文档、来源查询与导出均按 `user_id` 隔离。
- 批量处理与复杂格式转换已实现：批量转换走 `POST /api/docs/batch` 异步任务（`doc_jobs`）。

### ⑤ 媒体工坊
- 图片、音频、视频通过 raw body 上传，默认单文件上限 512 MiB；不引入 `python-multipart`。
- 上传时流式落盘并计算 SHA-256，再用 PyAV 探测类型、时长、尺寸与音视频编码；原文件名不会直接进入磁盘路径。
- 桌面工作区采用「媒体库索引 / 预览工作台 / 处理与产物轨道」三栏布局；支持整页拖拽、多文件顺序上传、真实进度、搜索、类型筛选、重命名与两段式删除。
- 处理动作包括提取音轨、转码 MP4、裁剪片段与生成 SRT 字幕，均提交到现有 `tasks` 表并异步执行；任务可查询进度、取消并保留历史。
- 产物写入 `media_artifacts`，支持在线预览、原文件下载与两段式删除；素材和产物查询全部按用户作用域隔离。
- PyAV 随项目依赖安装，不要求系统 FFmpeg；`faster-whisper` 仍是可选能力，仅在生成字幕时需要。
- 批量转码、灰度 / 旋转 / 缩放滤镜与 webm 导出已实现；云端导出（如直接上传对象存储）仍待补。

## 长任务怎么持久化

- 提交时往 `tasks` 表写一行（`status=PENDING`，`payload_json` 记参数），返回 `task_id`。
- worker 取走 → `status=RUNNING` → 进度回写 `progress`。
- 完成写 `status=SUCCEEDED` + `result_json`；失败写 `status=FAILED` + `error`。
- 页面可关闭，回来按 `task_id` 查状态与产物；进程重启后恢复扫描 RUNNING 任务。
- 媒体工坊与文档批处理均已走这条队列；知识库批量 / 二进制解析同样复用同一机制。当前单文档 SSE 协作不占任务队列。

## 实时怎么推

- 视频问答、知识库资料问答、文档 AI 协作使用 **SSE**。
- 知识库问答与文档协作在前端使用 `AbortController`；客户端断开后服务端取消后台生成线程。
- 长任务进度继续走轮询 `GET /api/tasks/{id}`，不引入 WebSocket。

## 数据放哪

- 结构化数据、笔记全文、知识库原文与切片、文档正文 → SQLite。
- BM25 词项 → `knowledge_postings`；本地模型向量 → `knowledge_chunks.embedding_json`，不上传第三方向量服务。
- 向量构建任务与暂存批次 → `knowledge_index_builds` / `knowledge_staged_embeddings`，支持任务进度和失败重试。
- 凭据密文 → `llm_credentials` / `platform_credentials`。
- 配置 → `config/zhiji.json` + `app_settings`。
- 媒体原件与产物 → `data/media/<user-scope>/<media-id>/`，数据库只保存相对路径与 SHA-256。

## 降级原则

- LLM 不可用时：笔记生成、资料问答与文档 AI 协作停用，但文档 CRUD、自动保存、取材、导出以及知识库导入 / 阅读 / 检索仍可用。
- 平台不可用时：只影响对应平台的视频解析，不影响本地笔记与知识库。
- 未安装 Whisper 可选依赖时：只影响字幕生成，上传、预览、抽音轨、转码、裁剪和下载仍可用。
