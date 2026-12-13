"""Optional local embedding backend for the knowledge index."""

from __future__ import annotations

import os
import threading
from collections.abc import Sequence

MODEL_ID = "Qwen/Qwen3-Embedding-4B"
MODEL_REVISION = "5cf2132"
MODEL_ENV = "ZHIJI_EMBEDDING_MODEL"
DEVICE_ENV = "ZHIJI_EMBEDDING_DEVICE"

_model = None
_model_lock = threading.Lock()


class EmbeddingUnavailable(RuntimeError):
    """Raised when the optional local embedding runtime is unavailable."""


def model_id() -> str:
    return os.getenv(MODEL_ENV, MODEL_ID).strip() or MODEL_ID


def encode_texts(texts: Sequence[str], *, is_query: bool = False) -> list[list[float]]:
    """Encode a batch using a cached Sentence Transformers model instance."""

    global _model
    values = [str(text or "") for text in texts]
    if not values:
        return []
    if _model is None:
        with _model_lock:
            if _model is None:
                try:
                    from sentence_transformers import SentenceTransformer
                except ImportError as exc:
                    raise EmbeddingUnavailable(
                        "The local embedding runtime is missing; install zhiji[embedding]."
                    ) from exc
                try:
                    _model = SentenceTransformer(
                        model_id(),
                        trust_remote_code=True,
                        revision=MODEL_REVISION if model_id() == MODEL_ID else None,
                        local_files_only=True,
                        device=os.getenv(DEVICE_ENV) or None,
                    )
                except Exception as exc:  # noqa: BLE001
                    raise EmbeddingUnavailable(
                        f"Unable to load local embedding model {model_id()}: {exc}"
                    ) from exc
    try:
        result = _model.encode(
            values,
            batch_size=8,
            convert_to_numpy=True,
            normalize_embeddings=True,
            show_progress_bar=False,
            **({"prompt_name": "query"} if is_query else {}),
        )
    except Exception as exc:  # noqa: BLE001
        raise EmbeddingUnavailable(f"Local embedding failed: {exc}") from exc
    return [[float(value) for value in row] for row in result]
