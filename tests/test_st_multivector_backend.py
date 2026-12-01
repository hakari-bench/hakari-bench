from types import SimpleNamespace

import pytest
import sentence_transformers
import torch

from examples.custom_backends.st_multivector import HostMultiVectorBackend, load_model
from hakari_bench.models import ModelLoadConfig


def _backend(calls: list) -> HostMultiVectorBackend:
    def encoder(role: str):
        def encode(inputs, **kwargs):
            assert all(set(item) == {"text"} for item in inputs)
            sentences = [item["text"] for item in inputs]
            calls.append((role, sentences, kwargs))
            return [torch.full((len(sentence), 2), float(len(sentence)), dtype=torch.bfloat16) for sentence in sentences]

        return encode

    backend = object.__new__(HostMultiVectorBackend)
    backend.model = SimpleNamespace(
        encode_query=encoder("query"),
        encode_document=encoder("document"),
        _input_length=len,
    )
    return backend


@pytest.mark.parametrize("is_query", [True, False])
def test_host_backend_encodes_length_ordered_batches_and_restores_input_order(is_query: bool) -> None:
    calls: list = []
    sentences = ["a", "abcde", "abc", "abcd", "ab"]

    result = _backend(calls).encode(sentences, is_query=is_query, batch_size=2)

    role = "query" if is_query else "document"
    options = {"batch_size": 2, "show_progress_bar": False, "convert_to_numpy": False}
    assert calls == [
        (role, ["abcde", "abcd"], options),
        (role, ["abc", "ab"], options),
        (role, ["a"], options),
    ]
    assert [embedding.shape[0] for embedding in result] == [1, 5, 3, 4, 2]
    assert all(embedding.dtype == torch.bfloat16 and embedding.device.type == "cpu" for embedding in result)


def test_host_backend_forwards_prompt_options() -> None:
    calls: list = []

    _backend(calls).encode(["a"], is_query=True, batch_size=4, prompt_name="query_video")

    assert calls[0][2]["prompt_name"] == "query_video"


@pytest.mark.parametrize("is_query", [True, False])
def test_host_backend_declares_media_like_strings_as_text(is_query: bool) -> None:
    calls: list = []
    url = "http://www.youtube.com/watch?v=abc"

    # The fake encoder rejects anything but explicit text inputs, which stops a bare URL
    # from being detected as a video.
    _backend(calls).encode([url], is_query=is_query, batch_size=1)

    assert calls[0][1] == [url]


class _FakeTransformer:
    def __init__(self) -> None:
        self.max_seq_length = 262_144
        self.processing_kwargs = {"text": {"truncation": False}, "image": {"size": 1}}


class _FakeMultiVectorEncoder:
    def __init__(self, *args: object, **kwargs: object) -> None:
        self.transformer = _FakeTransformer()
        self.prompts: dict[str, str] = {}

    def __getitem__(self, index: int) -> _FakeTransformer:
        assert index == 0
        return self.transformer


@pytest.mark.parametrize(
    ("max_seq_length", "expected_length", "expected_truncation"),
    [(None, 262_144, False), (32_768, 32_768, True)],
)
def test_host_backend_truncates_only_when_a_max_length_is_requested(
    monkeypatch: pytest.MonkeyPatch,
    max_seq_length: int | None,
    expected_length: int,
    expected_truncation: bool,
) -> None:
    monkeypatch.setattr(sentence_transformers, "MultiVectorEncoder", _FakeMultiVectorEncoder, raising=False)

    backend = load_model(ModelLoadConfig(model_name_or_path="org/model", max_seq_length=max_seq_length))

    assert backend.max_seq_length == expected_length
    assert backend.model[0].max_seq_length == expected_length
    assert backend.model[0].processing_kwargs == {"text": {"truncation": expected_truncation}, "image": {"size": 1}}
