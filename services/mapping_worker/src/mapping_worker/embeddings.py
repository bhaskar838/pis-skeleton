"""Local text embeddings for classification (plan D5, P2-T4b, ADR-0060).

``BAAI/bge-small-en-v1.5`` (MIT, 384 dimensions) runs on the CPU with onnxruntime. It embeds metadata only: the CBM's
entities and a dataset's name and headers. No value of a cell is ever embedded, and nothing leaves the process.

* The model is pinned: one revision of the official repository, each file checked against its SHA-256. ``fetch``
  downloads it. The image runs ``fetch`` when it is built (the model is deployment-owned, plan §2), and the tests
  and the benchmark run it into a cache.
* ``Embedder`` tokenises (``tokenizers``), runs the ONNX graph and keeps the first token's vector (the model's CLS
  pooling), scaled to length 1, so a dot product is the cosine similarity.

Run ``python -m mapping_worker.embeddings [dir]`` to fetch the model into ``dir``, by default ``default_dir()``.
"""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import urllib.request
from collections.abc import Sequence
from pathlib import Path

import numpy as np
import numpy.typing as npt

MODEL = "BAAI/bge-small-en-v1.5"
REVISION = "5c38ec7c405ec4b44b94cc5a9bb96e735b38267a"
FILES = {  # path in the repository -> SHA-256
    "onnx/model.onnx": "828e1496d7fabb79cfa4dcd84fa38625c0d3d21da474a00f08db0f559940cf35",
    "tokenizer.json": "d241a60d5e8f04cc1b2b3e9ef7a4921b27bf526d9f6050ab90f9267a1f9e5c66",
}
DIMENSIONS = 384
MAX_TOKENS = 512  # the model's limit; a dataset's headers fit well within it
CACHE_ENV = "DCS_EMBEDDING_MODEL_DIR"  # where the model is; the image sets it
CHUNK = 1 << 20

Vectors = npt.NDArray[np.float32]


class ModelMissingError(RuntimeError):
    """The model's files are not where the worker was told to look, or do not match their checksums."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while block := f.read(CHUNK):
            digest.update(block)
    return digest.hexdigest()


def present(model_dir: Path) -> bool:
    """Every file is there with its pinned checksum."""
    return all(
        (model_dir / name).is_file() and _sha256(model_dir / name) == sha for name, sha in FILES.items()
    )


def fetch(model_dir: Path, base_url: str = "https://huggingface.co") -> Path:
    """Download the pinned files into ``model_dir`` (skipping those already there), each checked before it is moved
    into place. Raises ``ModelMissingError`` on a checksum mismatch."""
    for name, sha in FILES.items():
        target = model_dir / name
        if target.is_file() and _sha256(target) == sha:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        url = f"{base_url}/{MODEL}/resolve/{REVISION}/{name}"
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
            part = Path(tmp.name)
            try:
                with urllib.request.urlopen(url, timeout=60) as response:  # noqa: S310 (a fixed https URL)
                    while block := response.read(CHUNK):
                        tmp.write(block)
            except BaseException:
                tmp.close()
                part.unlink(missing_ok=True)
                raise
        if _sha256(part) != sha:
            part.unlink()
            raise ModelMissingError(f"{name}: the download does not match its pinned checksum")
        part.replace(target)
    return model_dir


def default_dir() -> Path:
    """``DCS_EMBEDDING_MODEL_DIR``, else a per-user cache (tests, the benchmark, a developer's machine)."""
    configured = os.environ.get(CACHE_ENV)
    if configured:
        return Path(configured)
    return Path.home() / ".cache" / "dcs" / "models" / f"bge-small-en-v1.5@{REVISION[:12]}"


class Embedder:
    """The model loaded once; ``embed`` is thread-safe (onnxruntime sessions are)."""

    def __init__(self, model_dir: Path, *, threads: int = 1) -> None:
        if not present(model_dir):
            raise ModelMissingError(f"the embedding model is not in {model_dir}")
        import onnxruntime as ort
        from tokenizers import Tokenizer

        options = ort.SessionOptions()
        options.intra_op_num_threads = threads
        options.inter_op_num_threads = 1
        self._session = ort.InferenceSession(
            str(model_dir / "onnx" / "model.onnx"), options, providers=["CPUExecutionProvider"]
        )
        self._inputs = {i.name for i in self._session.get_inputs()}
        tokenizer = Tokenizer.from_file(str(model_dir / "tokenizer.json"))
        tokenizer.enable_truncation(MAX_TOKENS)
        tokenizer.enable_padding()
        self._tokenizer = tokenizer

    def embed(self, texts: Sequence[str]) -> Vectors:
        """One unit-length row per text."""
        if not texts:
            return np.zeros((0, DIMENSIONS), dtype=np.float32)
        encoded = self._tokenizer.encode_batch(list(texts))
        feed = {
            "input_ids": np.array([e.ids for e in encoded], dtype=np.int64),
            "attention_mask": np.array([e.attention_mask for e in encoded], dtype=np.int64),
            "token_type_ids": np.array([e.type_ids for e in encoded], dtype=np.int64),
        }
        hidden = self._session.run(None, {k: v for k, v in feed.items() if k in self._inputs})[0]
        first = np.asarray(hidden, dtype=np.float32)[:, 0, :]
        norms = np.linalg.norm(first, axis=1, keepdims=True)
        return (first / np.maximum(norms, 1e-12)).astype(np.float32)


def main(argv: Sequence[str]) -> int:
    if len(argv) > 1:
        print("usage: python -m mapping_worker.embeddings [dir]", file=sys.stderr)
        return 2
    print(fetch(Path(argv[0]) if argv else default_dir()))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
