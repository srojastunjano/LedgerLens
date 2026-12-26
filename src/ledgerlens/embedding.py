"""The local embedding model. Nothing leaves the machine except the one-time model download."""

import os
from pathlib import Path

import numpy as np

# Set before the libraries load: no telemetry from onnxruntime or the Hugging Face hub.
os.environ.setdefault("ORT_DISABLE_TELEMETRY", "1")
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")

MODEL = "BAAI/bge-small-en-v1.5"
LIMIT = 512  # tokens the model reads, including its two special tokens
CACHE_DIR = Path(__file__).resolve().parents[2] / "data" / "models"  # data/ is git-ignored


class Embedder:
    """fastembed's bge-small. For this model fastembed adds no prefix to queries or passages,
    but queries and passages go through its own query_embed and passage_embed all the same."""

    name = MODEL
    limit = LIMIT

    def __init__(self) -> None:
        from fastembed import TextEmbedding
        from tokenizers import Tokenizer

        try:  # no network when the model is already in the cache
            self._model = TextEmbedding(MODEL, cache_dir=str(CACHE_DIR), local_files_only=True)
        except Exception:
            self._model = TextEmbedding(MODEL, cache_dir=str(CACHE_DIR))
        # fastembed's own tokenizer silently truncates at the limit; this one does not.
        self._tokenizer = Tokenizer.from_file(str(self._model.model._model_dir / "tokenizer.json"))
        self._tokenizer.no_truncation()
        self._tokenizer.no_padding()

    def count(self, texts: list[str]) -> list[int]:
        """Tokens the model would read for each text, special tokens included, untruncated."""
        return [len(e.ids) for e in self._tokenizer.encode_batch(texts)]

    def embed(self, texts: list[str]) -> list[np.ndarray]:
        return list(self._model.passage_embed(texts, batch_size=32))

    def embed_query(self, text: str) -> np.ndarray:
        return next(iter(self._model.query_embed([text])))


_embedder: Embedder | None = None


def get_embedder() -> Embedder:
    global _embedder
    if _embedder is None:
        _embedder = Embedder()
    return _embedder
