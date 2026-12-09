"""The embedding model (ADR-0060): pinned files, fetched and checked; unit-length vectors on the CPU."""

from __future__ import annotations

import hashlib
import http.server
import threading
import urllib.error
from collections.abc import Iterator
from pathlib import Path

import numpy as np
import pytest

from mapping_worker import embeddings

PREFIX = f"/{embeddings.MODEL}/resolve/{embeddings.REVISION}/"


class Hub:
    """A local stand-in for the model repository."""

    def __init__(self) -> None:
        self.files = {"onnx/model.onnx": b"graph", "tokenizer.json": b"{}"}
        self.asked: list[str] = []
        hub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                hub.asked.append(self.path)
                body = hub.files.get(self.path.removeprefix(PREFIX))
                if body is None:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: object) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"


@pytest.fixture
def hub(monkeypatch: pytest.MonkeyPatch) -> Iterator[Hub]:
    found = Hub()
    pins = {name: hashlib.sha256(data).hexdigest() for name, data in found.files.items()}
    monkeypatch.setattr(embeddings, "FILES", pins)
    thread = threading.Thread(target=found.server.serve_forever, daemon=True)
    thread.start()
    yield found
    found.server.shutdown()
    found.server.server_close()


def files(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


def test_the_pinned_files_are_fetched_once(hub: Hub, tmp_path: Path) -> None:
    assert not embeddings.present(tmp_path)
    assert embeddings.fetch(tmp_path, hub.url) == tmp_path
    assert embeddings.present(tmp_path)
    assert files(tmp_path) == ["onnx/model.onnx", "tokenizer.json"]
    assert sorted(hub.asked) == [PREFIX + "onnx/model.onnx", PREFIX + "tokenizer.json"]
    embeddings.fetch(tmp_path, hub.url)
    assert len(hub.asked) == 2  # nothing fetched again


def test_a_file_that_does_not_match_its_pin_is_not_kept(hub: Hub, tmp_path: Path) -> None:
    hub.files["tokenizer.json"] = b'{"changed": true}'
    with pytest.raises(embeddings.ModelMissingError, match=r"tokenizer\.json"):
        embeddings.fetch(tmp_path, hub.url)
    assert files(tmp_path) == ["onnx/model.onnx"]  # no partial or unchecked file
    assert not embeddings.present(tmp_path)


def test_a_failed_download_leaves_nothing(hub: Hub, tmp_path: Path) -> None:
    del hub.files["onnx/model.onnx"]
    with pytest.raises(urllib.error.HTTPError):
        embeddings.fetch(tmp_path, hub.url)
    assert files(tmp_path) == []


def test_the_model_is_where_the_image_says(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(embeddings.CACHE_ENV, str(tmp_path))
    assert embeddings.default_dir() == tmp_path
    monkeypatch.delenv(embeddings.CACHE_ENV)
    cached = embeddings.default_dir()
    assert (
        cached.parent == Path.home() / ".cache" / "dcs" / "models" and embeddings.REVISION[:12] in cached.name
    )


def test_the_command_fetches(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fetched: list[Path] = []

    def fetch(model_dir: Path) -> Path:
        fetched.append(model_dir)
        return model_dir

    monkeypatch.setattr(embeddings, "fetch", fetch)
    monkeypatch.setenv(embeddings.CACHE_ENV, str(tmp_path / "default"))
    assert embeddings.main([str(tmp_path / "chosen")]) == 0
    assert embeddings.main([]) == 0
    assert embeddings.main(["a", "b"]) == 2
    assert fetched == [tmp_path / "chosen", tmp_path / "default"]


def test_no_model_no_embedder(tmp_path: Path) -> None:
    with pytest.raises(embeddings.ModelMissingError, match=str(tmp_path).replace("\\", "\\\\")):
        embeddings.Embedder(tmp_path)


@pytest.fixture(scope="module")
def embedder(model_dir: Path) -> embeddings.Embedder:
    return embeddings.Embedder(model_dir)


def test_vectors_have_unit_length(embedder: embeddings.Embedder) -> None:
    vectors = embedder.embed(["Member ID", "Invoice total, due date and the customer's name"])
    assert vectors.shape == (2, embeddings.DIMENSIONS) and vectors.dtype == np.float32
    assert np.allclose(np.linalg.norm(vectors, axis=1), 1.0, atol=1e-5)
    assert embedder.embed([]).shape == (0, embeddings.DIMENSIONS)


def test_meaning_decides_closeness(embedder: embeddings.Embedder) -> None:
    gym, members, invoices = embedder.embed(["gym members", "a list of the club's members", "sales invoices"])
    assert float(gym @ members) > float(gym @ invoices)
