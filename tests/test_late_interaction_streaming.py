from __future__ import annotations

import hashlib
from argparse import Namespace
from typing import Any

import numpy as np
import pytest
import torch

from hakari_bench import evaluation
from hakari_bench.evaluation import (
    LoadedIrDataset,
    TaskEvaluation,
    evaluate_late_interaction_task,
)
from hakari_bench.results import _late_interaction_config_from_args

DIM = 4
BYTES_PER_TOKEN = DIM * 4


class WordTokenLateInteractionModel:
    """One token per word, with small integer values so MaxSim sums are exact."""

    def __init__(self, *, as_torch_bf16: bool = False) -> None:
        self.document_calls: list[list[str]] = []
        self.query_calls: list[list[str]] = []
        self.as_torch_bf16 = as_torch_bf16

    def _vector(self, word: str) -> list[float]:
        digest = hashlib.sha256(word.encode()).digest()
        return [float(byte % 7 - 3) for byte in digest[:DIM]]

    def encode(self, sentences: list[str], *, is_query: bool, **kwargs: Any) -> list[Any]:
        del kwargs
        (self.query_calls if is_query else self.document_calls).append(list(sentences))
        embeddings = [np.array([self._vector(word) for word in text.split()], dtype=np.float32) for text in sentences]
        if self.as_torch_bf16:
            return [torch.from_numpy(embedding).to(torch.bfloat16) for embedding in embeddings]
        return embeddings


def _dataset(*, candidates: bool = True) -> LoadedIrDataset:
    words = [f"w{index}" for index in range(17)]
    corpus: dict[str, str] = {}
    for index in range(21):
        length = 1 + (index * 5) % 13
        corpus[f"d{index:02d}"] = " ".join(words[(index * 3 + step) % len(words)] for step in range(length))
    # Exact ties across chunk boundaries: identical text under ids that do not follow corpus order.
    corpus["z-tie"] = corpus["d04"]
    corpus["a-tie"] = corpus["d04"]
    queries = {f"q{index}": f"w{index} w{index + 4} w{(index * 7) % 17}" for index in range(7)}
    corpus_ids = list(corpus)
    qrels = {query_id: {corpus_ids[(index * 4) % len(corpus_ids)], "d04"} for index, query_id in enumerate(queries)}
    candidate_ids = {
        query_id: ["z-tie", "missing", "a-tie", "a-tie", *corpus_ids[index : index + 6]]
        for index, query_id in enumerate(queries)
    }
    candidate_ids["q6"] = ["missing"]
    return LoadedIrDataset(
        queries=queries,
        corpus=corpus,
        qrels=qrels,
        candidates=candidate_ids if candidates else None,
        evaluator_name="ToyData_test",
    )


def _truncate_variant(dim: int) -> dict[str, Any]:
    return {
        "name": f"truncate_dim_{dim}",
        "transform": {
            "type": "pipeline",
            "steps": [{"type": "truncate", "algorithm": "leading_dims", "parameters": {"dim": dim}}],
        },
    }


def _evaluate(model: Any, dataset: LoadedIrDataset, **kwargs: Any) -> TaskEvaluation:
    parameters: dict[str, Any] = {
        "batch_size": 4,
        "show_progress": False,
        "query_prompt": None,
        "corpus_prompt": None,
        "query_prompt_name": None,
        "corpus_prompt_name": None,
        "device": "cpu",
        "exact_doc_batch_size": 5,
        "exact_query_batch_size": 3,
        "rerank_top_n": 5,
        "candidate_ranking_name": "bm25",
    }
    parameters.update(kwargs)
    return evaluate_late_interaction_task(model=model, dataset=dataset, **parameters)


def _without_timing(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _without_timing(item)
            for key, item in value.items()
            if key not in {"timing", "corpus_streaming", "generated_at_utc"} and not key.endswith("seconds")
        }
    if isinstance(value, list):
        return [_without_timing(item) for item in value]
    return value


def _comparable(result: TaskEvaluation) -> dict[str, Any]:
    return _without_timing(
        {
            "metrics": result.metrics,
            "embedding_evaluations": result.embedding_evaluations,
            "rerank_metrics": result.rerank_metrics,
            "reranking_evaluations": result.reranking_evaluations,
            "rerank_aggregate_metric_value": result.rerank_aggregate_metric_value,
            "top_rankings": result.top_rankings,
        }
    )


@pytest.mark.parametrize("budget_tokens", [1, 9, 60, 200, 100_000])
@pytest.mark.parametrize("candidates", [True, False])
def test_streamed_corpus_matches_in_memory_results(budget_tokens: int, candidates: bool) -> None:
    dataset = _dataset(candidates=candidates)
    variants = [_truncate_variant(2), _truncate_variant(DIM), _truncate_variant(3)]
    expected = _evaluate(WordTokenLateInteractionModel(), dataset, embedding_variants=variants)

    actual = _evaluate(
        WordTokenLateInteractionModel(),
        dataset,
        embedding_variants=variants,
        exact_max_corpus_embedding_bytes=budget_tokens * BYTES_PER_TOKEN,
    )

    assert _comparable(actual) == _comparable(expected)
    assert [item["name"] for item in actual.embedding_evaluations] == ["base", "truncate_dim_2", "truncate_dim_3"]


def test_streamed_corpus_matches_in_memory_results_for_bfloat16_tensors() -> None:
    dataset = _dataset()
    expected = _evaluate(WordTokenLateInteractionModel(as_torch_bf16=True), dataset)

    actual = _evaluate(
        WordTokenLateInteractionModel(as_torch_bf16=True),
        dataset,
        exact_max_corpus_embedding_bytes=400,
    )

    assert _comparable(actual) == _comparable(expected)


def test_streamed_corpus_encodes_whole_batches_longest_first_and_stays_within_budget() -> None:
    dataset = _dataset()
    model = WordTokenLateInteractionModel()
    budget = 80 * BYTES_PER_TOKEN

    result = _evaluate(model, dataset, exact_max_corpus_embedding_bytes=budget)

    texts = list(dataset.corpus.values())
    expected_order = sorted(texts, key=len, reverse=True)
    # The same batches an in-memory run forms after sorting by length.
    assert model.document_calls == [expected_order[start : start + 4] for start in range(0, len(texts), 4)]
    streaming = result.embedding_evaluations[0]["index"]["corpus_streaming"]
    assert streaming["max_corpus_embedding_bytes"] == budget
    assert 1 < streaming["chunk_count"] <= len(model.document_calls)
    assert 0 < streaming["peak_corpus_embedding_bytes"] <= budget
    assert result.embedding_conversion["docs"]["text_count"] == len(texts)


def test_streamed_corpus_stays_within_budget_when_long_documents_are_truncated() -> None:
    class TruncatingModel(WordTokenLateInteractionModel):
        def encode(self, sentences: list[str], *, is_query: bool, **kwargs: Any) -> list[Any]:
            return [embedding[:6] for embedding in super().encode(sentences, is_query=is_query, **kwargs)]

    dataset = _dataset()
    budget = 50 * BYTES_PER_TOKEN

    result = _evaluate(TruncatingModel(), dataset, exact_max_corpus_embedding_bytes=budget)

    assert result.embedding_evaluations[0]["index"]["corpus_streaming"]["peak_corpus_embedding_bytes"] <= budget


def test_streamed_corpus_holds_one_batch_when_budget_is_smaller_than_a_batch(
    caplog: pytest.LogCaptureFixture,
) -> None:
    dataset = _dataset()
    model = WordTokenLateInteractionModel()

    result = _evaluate(model, dataset, exact_max_corpus_embedding_bytes=1)

    streaming = result.embedding_evaluations[0]["index"]["corpus_streaming"]
    assert streaming["chunk_count"] == len(model.document_calls)
    assert "exceeds the corpus embedding memory budget" in caplog.text


def test_streamed_corpus_rejects_non_positive_budget() -> None:
    with pytest.raises(ValueError, match="memory budget must be positive"):
        _evaluate(WordTokenLateInteractionModel(), _dataset(), exact_max_corpus_embedding_bytes=0)


def test_streamed_corpus_rejects_variants_that_need_the_whole_corpus() -> None:
    variant = {
        "name": "int8",
        "transform": {"type": "pipeline", "steps": [{"type": "quantize", "parameters": {"precision": "int8"}}]},
    }

    with pytest.raises(ValueError, match="only truncate"):
        _evaluate(
            WordTokenLateInteractionModel(),
            _dataset(),
            embedding_variants=[variant],
            exact_max_corpus_embedding_bytes=1_000,
        )


def test_in_memory_results_do_not_record_streaming_metadata() -> None:
    result = _evaluate(WordTokenLateInteractionModel(), _dataset())

    assert "corpus_streaming" not in result.embedding_evaluations[0]["index"]


def _config_args(**overrides: Any) -> Namespace:
    parameters: dict[str, Any] = {
        "late_interaction_exact_doc_batch_size": 128,
        "late_interaction_exact_query_batch_size": 8,
    }
    parameters.update(overrides)
    return Namespace(**parameters)


def test_result_config_records_corpus_memory_budget_only_when_set() -> None:
    default = _late_interaction_config_from_args(_config_args(late_interaction_exact_max_corpus_memory_gib=None))
    streamed = _late_interaction_config_from_args(_config_args(late_interaction_exact_max_corpus_memory_gib=1.5))

    assert default["exact"] == {"doc_batch_size": 128, "query_batch_size": 8}
    assert streamed["exact"] == {"doc_batch_size": 128, "query_batch_size": 8, "max_corpus_memory_gib": 1.5}
    assert _late_interaction_config_from_args(_config_args())["exact"] == default["exact"]


@pytest.mark.parametrize("max_cells", [1, 7, 60, 500])
def test_exact_maxsim_splits_long_documents_without_changing_scores(
    monkeypatch: pytest.MonkeyPatch, max_cells: int
) -> None:
    generator = torch.Generator().manual_seed(0)

    def vectors(length: int) -> torch.Tensor:
        return torch.randint(-3, 4, (length, DIM), generator=generator).float()

    queries = [vectors(length) for length in (3, 1, 5)]
    documents = [vectors(length) for length in (11, 2, 29, 1)]
    expected = evaluation._exact_maxsim_scores_for_queries(queries, documents)

    cells: list[int] = []
    einsum = torch.einsum

    def recording_einsum(equation: str, *operands: torch.Tensor) -> torch.Tensor:
        result = einsum(equation, *operands)
        cells.append(result.numel())
        return result

    monkeypatch.setattr(evaluation, "MAXSIM_MAX_SIMILARITY_CELLS", max_cells)
    monkeypatch.setattr(torch, "einsum", recording_einsum)

    actual = evaluation._exact_maxsim_scores_for_queries(queries, documents)

    assert torch.equal(actual, expected)
    # One document token against every padded query token of every pair is the smallest step.
    smallest_step = len(documents) * len(queries) * 5
    assert max(cells) <= max(max_cells, smallest_step)
    assert len(cells) > 1
