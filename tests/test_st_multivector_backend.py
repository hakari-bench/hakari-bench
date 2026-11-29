from types import SimpleNamespace

import pytest
import torch

from examples.custom_backends.st_multivector import HostMultiVectorBackend


def _backend(calls: list) -> HostMultiVectorBackend:
    def encoder(role: str):
        def encode(sentences, **kwargs):
            calls.append((role, list(sentences), kwargs))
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
