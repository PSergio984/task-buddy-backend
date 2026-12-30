"""Tests for local embedding model loading (app/knowledge/embeddings.py)."""

import sys
import types

import pytest

import app.knowledge.embeddings as embeddings_module


@pytest.fixture
def mock_embedder() -> None:
    """Disable conftest's autouse stub so this test calls the real get_embedder."""


def test_get_embedder_disables_hub_kernels(monkeypatch: pytest.MonkeyPatch) -> None:
    """Local SentenceTransformer load disables transformers Hub kernels."""
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    class _FakeSentenceTransformer:
        def __init__(self, *args: object, **kwargs: object) -> None:
            calls.append((args, kwargs))

    fake_module = types.ModuleType("sentence_transformers")
    fake_module.SentenceTransformer = _FakeSentenceTransformer  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sentence_transformers", fake_module)
    monkeypatch.setattr(embeddings_module, "_EMBEDDER", None)

    embeddings_module.get_embedder()

    assert calls == [
        (
            (embeddings_module.EMBEDDING_MODEL,),
            {"model_kwargs": {"use_kernels": False}},
        )
    ]
