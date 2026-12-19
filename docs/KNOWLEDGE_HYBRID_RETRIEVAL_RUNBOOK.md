# 知识库混合检索运行说明

## 本地向量模型

向量检索使用本地 `Qwen/Qwen3-Embedding-4B`，模型仓库版本固定为 `5cf2132`。运行环境需要安装可选依赖：

```powershell
pip install -e ".[embedding]"
hf download Qwen/Qwen3-Embedding-4B --revision 5cf2132
```

模型首次下载由操作者显式执行。应用只从 Hugging Face 本地缓存加载，不会在启动、导入或检索时联网下载。也可以将 `ZHIJI_EMBEDDING_MODEL` 设置为本地模型目录；自定义模型必须与已有索引使用同一个向量空间，变更后通过知识库检索区的“构建索引”生成新向量。

`ZHIJI_EMBEDDING_DEVICE` 可设置为 `cuda`、`cpu` 或 PyTorch 支持的设备标识；未设置时由 Sentence Transformers 自动选择。CPU 推理可能明显增加导入和检索耗时。Embedding 批处理大小为 8，向量会归一化后保存。

查询向量使用模型内置的 `query` prompt，资料向量使用不带 prompt 的编码方式。依赖包含 Transformers 4.51 或更高版本。

模型缺失或加载失败时，系统给出日志原因并继续使用 BM25；新资料仍可入库，不会把其它模型空间的向量误当作 Qwen 向量。

## Docker 部署

Docker 镜像默认不安装可选的语义向量依赖。要启用它，在 `.env` 中设置：

```env
ZHIJI_WITH_EMBEDDING=1
ZHIJI_EMBEDDING_DEVICE=cpu
```

Compose 会将依赖安装进镜像，并将 Hugging Face 缓存放在 `/app/.cache/huggingface` 的独立卷中。InstaBox 部署建议在 `docker-compose.instabox.yml` 的 `zhiji.volumes` 下增加持久映射 `- /data/zhiji/models:/app/.cache/huggingface`，并确保目录归 UID 10001 所有。

重建镜像后，先在应用容器中显式下载固定版本模型：

```bash
docker compose -f docker-compose.yml -f docker-compose.instabox.yml run --rm zhiji \
  python -c "from huggingface_hub import snapshot_download; snapshot_download(repo_id='Qwen/Qwen3-Embedding-4B', revision='5cf2132')"
```

模型权重保存在持久缓存目录，不打进镜像；这样更新应用镜像时不必重新下载权重。下载完成后启动服务，再到知识库「检索」区域点击「构建索引」。模型文件较大，CPU 推理也会较慢；请先确认服务器有足够磁盘空间。

## 构建向量索引

在“检索”区域点击“构建索引”，选择尚未完成向量索引的资料后启动任务。任务逐资料排队，页面底部的任务面板展示当前构建项、排队项和切片进度；关闭进度弹窗不会取消任务，前端每 10 秒刷新状态。任务按批次暂存向量，全部完成后才写入正式切片索引；失败的暂存数据保留，可通过任务重试接口续建。服务重启后，排队中的任务会重新入队；运行中断的任务可从页面重试。

BM25 倒排索引和语义向量共用切片标题路径及正文作为检索文本。来源结果仍返回原文正文偏移和 PDF 页码，标题路径只作为检索上下文，不改变阅读器定位偏移。

## 过滤与问答

检索和问答均支持标签、来源类型过滤。检索还可按 PDF、Markdown 和纯文本 MIME 类型过滤。开启“按需分析问题中的筛选条件”后，LLM 只尝试提取已存在的标签和允许的来源类型；置信度不足或调用失败时保留用户原条件，回退到原始问题检索。用户/资料库隔离始终在候选召回前生效。
