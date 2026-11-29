"""Deterministic fake and optional local ONNX BGE-M3 embedding adapters."""
from __future__ import annotations

import hashlib
import json
import re
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

from services.memory.errors import EmbeddingUnavailable
from services.memory.models import EmbeddingProfile, normalize_text


class EmbeddingAdapter(ABC):
    """An adapter is bound to one immutable profile for its entire lifetime."""

    profile: EmbeddingProfile

    @abstractmethod
    def embed(self, texts: Sequence[str]) -> np.ndarray:
        """Return a float32 matrix in the adapter's declared dimensions."""


class FakeEmbeddingAdapter(EmbeddingAdapter):
    """Stable hashed character features, with explicit synonym groups for tests.

    This is a deterministic test double, not evidence of real semantic quality.
    Synonym configuration participates in the immutable profile identity.

    Wiring contract (v2, fixes the golden empty-recall root cause): each
    feature kind hashes into its OWN disjoint index subspace, so a weighted
    n-gram can never collide with -- and cancel -- the synonym word signal.
    In v1 all kinds shared one signed 512-d space; a single cross-kind
    collision (up to +/-9) outweighed the +9 synonym signal and inverted
    rankings. Each v2 subspace keeps the full v1 width (default dimensions
    2048 = 4 x 512) so same-kind collision noise stays at the v1 floor.
    Canonical synonym words carry the dominant weight because they are this
    double's declared semantic signal; n-grams provide bounded lexical overlap.
    """

    _KINDS = ("word", "char", "bigram", "trigram")
    _KIND_WEIGHTS = {"word": 6.0, "char": 0.25, "bigram": 2.0, "trigram": 3.0}
    _SCHEME = "partitioned-signed-hash-v2"

    def __init__(self, *, dimensions: int = 2048, synonyms: Mapping[str, Sequence[str]] | None = None):
        if dimensions < 8:
            raise ValueError("fake embedding dimensions must be at least 8")
        groups = {
            normalize_text(canonical): tuple(normalize_text(term) for term in terms)
            for canonical, terms in sorted((synonyms or {}).items())
        }
        fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "dimensions": dimensions, "synonyms": groups,
                    "scheme": self._SCHEME, "weights": self._KIND_WEIGHTS,
                },
                ensure_ascii=False, sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()
        self._dimensions = dimensions
        self._groups = groups
        self._subspaces: dict[str, tuple[int, int]] = {}
        offset = 0
        for position, kind in enumerate(self._KINDS):
            size = dimensions // len(self._KINDS) + (1 if position < dimensions % len(self._KINDS) else 0)
            self._subspaces[kind] = (offset, size)
            offset += size
        self.profile = EmbeddingProfile(
            profile_id=EmbeddingProfile.derive_id(
                model="fake-hashed-char-ngram",
                model_revision=fingerprint,
                tokenizer_revision="fake-char-ngram-v2-partitioned",
                dimensions=dimensions,
            ),
            model="fake-hashed-char-ngram",
            model_revision=fingerprint,
            tokenizer_revision="fake-char-ngram-v2-partitioned",
            dimensions=dimensions,
        )

    def _canonicalize(self, text: str) -> str:
        normalized = normalize_text(text).lower()
        replacements = []
        for canonical, terms in self._groups.items():
            for term in {canonical.lower(), *(term.lower() for term in terms)}:
                replacements.append((term, canonical.lower()))
        for term, canonical in sorted(replacements, key=lambda item: len(item[0]), reverse=True):
            normalized = normalized.replace(term, f" {canonical} ")
        return normalized

    def _features(self, text: str) -> list[str]:
        features: list[str] = []
        for token in re.findall(r"[\u4e00-\u9fff]+|[a-z0-9_]+", self._canonicalize(text)):
            if re.fullmatch(r"[a-z0-9_]+", token):
                features.append("word:" + token)
                continue
            features.extend("char:" + char for char in token)
            features.extend("bigram:" + token[i:i + 2] for i in range(len(token) - 1))
            features.extend("trigram:" + token[i:i + 3] for i in range(len(token) - 2))
        return features

    def embed(self, texts: Sequence[str]) -> np.ndarray:
        matrix = np.zeros((len(texts), self._dimensions), dtype=np.float32)
        for row, text in enumerate(texts):
            for feature in self._features(text):
                kind = feature.split(":", 1)[0]
                digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
                offset, size = self._subspaces[kind]
                index = offset + int.from_bytes(digest[:7], "little") % size
                weight = self._KIND_WEIGHTS[kind]
                sign = 1.0 if digest[7] & 1 else -1.0
                matrix[row, index] += sign * weight
            norm = float(np.linalg.norm(matrix[row]))
            if norm:
                matrix[row] /= norm
        return matrix


class OnnxBgeM3EmbeddingAdapter(EmbeddingAdapter):
    """Local CPU ONNX adapter using CLS pooling and optional L2 normalization.

    Model/tokenizer bytes are hashed in place. Nothing is downloaded, copied,
    or redistributed by this adapter.
    """

    def __init__(
        self,
        model_path: str | Path,
        tokenizer_path: str | Path,
        *,
        dimensions: int = 1024,
        model_revision: str | None = None,
        tokenizer_revision: str | None = None,
        normalization: str = "l2",
    ):
        try:
            import onnxruntime as ort
            from tokenizers import Tokenizer
        except ImportError as exc:
            raise EmbeddingUnavailable(
                "ONNX inference requires a temporary environment with numpy, onnxruntime and tokenizers"
            ) from exc

        self._model_path = Path(model_path)
        self._tokenizer_path = Path(tokenizer_path)
        if not self._model_path.is_file() or not self._tokenizer_path.is_file():
            raise EmbeddingUnavailable("BGE-M3 model_int8.onnx or tokenizer.json is unavailable")
        model_revision = model_revision or self._file_sha256(self._model_path)
        tokenizer_revision = tokenizer_revision or self._file_sha256(self._tokenizer_path)
        self.profile = EmbeddingProfile(
            profile_id=EmbeddingProfile.derive_id(
                model="bge-m3",
                model_revision=model_revision,
                tokenizer_revision=tokenizer_revision,
                dimensions=dimensions,
                normalization=normalization,
            ),
            model="bge-m3",
            model_revision=model_revision,
            tokenizer_revision=tokenizer_revision,
            dimensions=dimensions,
            normalization=normalization,  # type: ignore[arg-type]
        )
        try:
            self._tokenizer = Tokenizer.from_file(str(self._tokenizer_path))
            self._tokenizer.no_padding()
            self._tokenizer.enable_truncation(max_length=8192)
            self._session = ort.InferenceSession(str(self._model_path), providers=["CPUExecutionProvider"])
        except Exception as exc:
            raise EmbeddingUnavailable(f"failed to load local BGE-M3 ONNX artifacts: {exc}") from exc

    @classmethod
    def from_model_dir(cls, directory: str | Path, **kwargs: Any) -> "OnnxBgeM3EmbeddingAdapter":
        """Resolve the official bge-m3-int8 layout: onnx/model_int8.onnx + tokenizer.json.

        Deployment sets ATLAS_EMBEDDING_MODEL_DIR to the bge-m3-int8 directory;
        composition (main agent) decides when to load it. Nothing is downloaded.
        """
        directory = Path(directory)
        return cls(directory / "onnx" / "model_int8.onnx", directory / "tokenizer.json", **kwargs)

    @staticmethod
    def _file_sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def embed(self, texts: Sequence[str]) -> np.ndarray:
        if not texts:
            return np.empty((0, self.profile.dimensions), dtype=np.float32)
        try:
            encodings = [self._tokenizer.encode(normalize_text(text)) for text in texts]
            width = max(len(item.ids) for item in encodings)
            if width == 0:
                raise ValueError("tokenizer produced an empty sequence")
            pad_id = self._tokenizer.token_to_id("<pad>")
            if pad_id is None:
                pad_id = self._tokenizer.token_to_id("[PAD]")
            if pad_id is None:
                pad_id = 0
            input_ids = np.full((len(encodings), width), pad_id, dtype=np.int64)
            attention_mask = np.zeros((len(encodings), width), dtype=np.int64)
            token_type_ids = np.zeros((len(encodings), width), dtype=np.int64)
            for index, encoding in enumerate(encodings):
                length = len(encoding.ids)
                input_ids[index, :length] = encoding.ids
                attention_mask[index, :length] = encoding.attention_mask
                token_type_ids[index, :length] = encoding.type_ids
            available = {
                "input_ids": input_ids,
                "attention_mask": attention_mask,
                "token_type_ids": token_type_ids,
            }
            inputs = {item.name: available[item.name] for item in self._session.get_inputs() if item.name in available}
            missing = {item.name for item in self._session.get_inputs()} - inputs.keys()
            if missing:
                raise ValueError(f"unsupported required ONNX inputs: {sorted(missing)}")
            outputs = self._session.run(None, inputs)
            names = [item.name for item in self._session.get_outputs()]
            output_index = names.index("sentence_embedding") if "sentence_embedding" in names else 0
            matrix = np.asarray(outputs[output_index], dtype=np.float32)
            if matrix.ndim == 3:
                matrix = matrix[:, 0, :]
            if matrix.ndim != 2 or matrix.shape != (len(texts), self.profile.dimensions):
                raise ValueError(f"unexpected ONNX output shape: {matrix.shape}")
            if self.profile.normalization == "l2":
                norms = np.linalg.norm(matrix, axis=1, keepdims=True)
                matrix = matrix / np.maximum(norms, np.finfo(np.float32).eps)
            if not np.isfinite(matrix).all():
                raise ValueError("ONNX output contains non-finite values")
            return matrix
        except Exception as exc:
            raise EmbeddingUnavailable(f"BGE-M3 ONNX inference failed: {exc}") from exc
