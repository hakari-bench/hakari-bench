"""Native SentenceTransformers ``MultiVectorEncoder`` with host-side embeddings.

For large multi-vector checkpoints: each batch is moved to host memory as soon as
it is encoded, in the checkpoint's precision, so accelerator memory does not grow
with the number of documents. Requires sentence-transformers >=6; the import is
lazy so installations using the supported ST5 baseline can import other examples.
"""
from __future__ import annotations

from typing import Any, cast

from hakari_bench.models import ModelLoadConfig, resolve_torch_dtype


class HostMultiVectorBackend:
    def __init__(self, config: ModelLoadConfig) -> None:
        # ST6-only class; the supported ST5 baseline used for type checking lacks it.
        from sentence_transformers import MultiVectorEncoder  # ty: ignore[unresolved-import]

        self.model = MultiVectorEncoder(
            config.model_name_or_path,
            revision=config.model_revision,
            device=config.device,
            model_kwargs={
                "dtype": resolve_torch_dtype(config.dtype),
                "attn_implementation": config.attn_implementation,
            },
        )
        transformer = cast(Any, self.model[0])
        if config.max_seq_length is not None:
            # A checkpoint may disable truncation, so setting the length alone would not apply it.
            transformer.max_seq_length = config.max_seq_length
            text_kwargs = {**transformer.processing_kwargs.get("text", {}), "truncation": True}
            transformer.processing_kwargs = {**transformer.processing_kwargs, "text": text_kwargs}
        self.max_seq_length = getattr(transformer, "max_seq_length", None)
        self.query_prefix = self.model.prompts.get("query", "")
        self.document_prefix = self.model.prompts.get("document", "")
        self.do_query_expansion = False
        self.attend_to_expansion_tokens = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self.model, name)

    def encode(
        self, sentences: list[str], *, is_query: bool,
        batch_size: int = 8, show_progress_bar: bool = False, **kwargs: Any,
    ) -> Any:
        method = self.model.encode_query if is_query else self.model.encode_document
        # Batch in the same longest-first order SentenceTransformers uses internally.
        order = sorted(range(len(sentences)), key=lambda index: -self.model._input_length(sentences[index]))
        embeddings: list[Any] = [None] * len(sentences)
        for start in range(0, len(order), batch_size):
            indices = order[start : start + batch_size]
            # Declare the modality: a bare media URL in a text corpus must not be fetched as media.
            batch = method(
                [{"text": sentences[index]} for index in indices], batch_size=batch_size,
                show_progress_bar=show_progress_bar, convert_to_numpy=False, **kwargs,
            )
            for index, embedding in zip(indices, batch, strict=True):
                embeddings[index] = embedding.detach().to("cpu")
        return embeddings

    def metadata(self) -> dict[str, Any]:
        return {
            "backend_library": "sentence-transformers",
            "encoder_class": "MultiVectorEncoder",
            "embedding_storage": "host memory in the checkpoint precision",
        }


def load_model(config: ModelLoadConfig) -> HostMultiVectorBackend:
    return HostMultiVectorBackend(config)
