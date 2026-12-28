# SPDX-License-Identifier: Apache-2.0
"""Text embedding: the local model call behind every vector (athenaeum#3345).

:func:`embed_texts` turns texts into vectors with chromadb's default ONNX model
(``all-MiniLM-L6-v2``) and answers ``None`` when it cannot, so a caller degrades
instead of failing. :func:`default_embedder_id` names that model for vector cache
keys. :func:`disable_onnxruntime_telemetry` is the once-per-process guard the vector
backend in :mod:`athenaeum.search` also calls.

**Layering:** tier 3, provider group: computing an embedding is a model call.
Imports nothing from the package. ``chromadb`` and ``onnxruntime`` come with the
optional ``[vector]`` extra and are imported inside the functions that use them, so
importing this module costs nothing and needs neither.
"""

from __future__ import annotations

import functools
import os
import threading
from typing import Any

# Issue athenaeum#1899: onnxruntime ships with Microsoft's 1DS telemetry client
# enabled by default. On the operator host this produced two observed effects:
# outbound HTTP calls from athenaeum processes, and — the crashing one — at
# interpreter shutdown the telemetry client's own worker thread races the main
# thread's C++ `TelemetrySystem` teardown, locks an already-destroyed
# `std::recursive_mutex`, and the process dies with SIGABRT (exit 134) *after
# all Python work has already completed*. Two macOS crash reports carry the
# identical faulting stack on onnxruntime 1.29.0 and 1.30.0, so this is not a
# single-release regression. Any wrapper that reads the exit code (launchd,
# `timeout`, a lane's shell) then sees a finished run as failed.
#
# The primary fix is `ORT_DISABLE_TELEMETRY=1`, set in the package root
# (`athenaeum/__init__.py`) before anything can import onnxruntime. The call
# below is only a secondary guard: measured on 1.30.0, the client starts when
# the module loads and `disable_telemetry_events()` does NOT stop its uploads,
# so this call alone left the crash in place.
# True once we have tried to disable telemetry (even on failure) — see
# `disable_onnxruntime_telemetry`'s docstring for why this must run once,
# early, and tolerate every failure mode.
_ORT_TELEMETRY_DISABLED: bool = False


def disable_onnxruntime_telemetry() -> None:
    """Best-effort, once-per-process ``onnxruntime.disable_telemetry_events()`` (athenaeum#1899).

    **Secondary guard only.** This call does not stop the telemetry client's
    uploads, so it does not prevent the shutdown race on its own. The effective
    fix is ``ORT_DISABLE_TELEMETRY=1`` in the package root; see the module
    comment above. The premise below, that the client only starts at the first
    ``InferenceSession``, was measured to be wrong.

    **Why here, and why "once."** The crash this guards against is a race in
    onnxruntime's C++ telemetry worker thread at interpreter shutdown — it only
    exists once that thread has started, which happens when onnxruntime opens
    its first ``InferenceSession``, not at plain ``import onnxruntime`` (import
    alone starts no session, no thread). Neither does ``import chromadb``
    import onnxruntime on our behalf: chromadb defers that to its default
    embedding function, touched only on first embed/query.
    :meth:`athenaeum.search.VectorBackend._get_chromadb`
    is called at backend-open time, strictly before any embedding/query call
    can occur — so importing onnxruntime a little early, right here, and
    disabling its telemetry immediately, is the earliest point that is both
    reachable and guaranteed to land before the first inference. Guarded by
    :data:`_ORT_TELEMETRY_DISABLED` (mirroring the ``_EF``/``_EF_LOADED``
    memoized-once-per-process shape below in the embedding helpers section) so
    the import + call happens at most once per process rather than on every
    backend open.

    **Why tolerant of everything.** Wrapped in a bare ``except Exception`` —
    the same fallback posture as :func:`athenaeum.search.VectorBackend._embedding_function` —
    so a missing ``[vector]`` extra, a renamed/removed API in a future
    onnxruntime release, or any other import-time surprise never blocks the
    vector backend. Logged at DEBUG rather than WARNING: failure here only
    means the telemetry mitigation doesn't apply this run, not that anything
    the caller asked for failed.
    """
    global _ORT_TELEMETRY_DISABLED
    if _ORT_TELEMETRY_DISABLED:
        return
    _ORT_TELEMETRY_DISABLED = True
    try:
        import onnxruntime

        onnxruntime.disable_telemetry_events()
    except Exception as exc:  # noqa: BLE001 — best-effort mitigation, never fatal
        import logging

        logging.getLogger(__name__).debug(
            "search: onnxruntime telemetry disable skipped (%s: %s) — issue athenaeum#1899",
            type(exc).__name__,
            exc,
        )


# Module-level memoized chromadb embedding function instance.  Loaded lazily
# so the module can be imported when chromadb is absent (it is an optional
# ``[vector]`` dependency).  When chromadb is not installed this stays ``None``
# and all callers gracefully degrade.
_EF: Any | None = None
_EF_LOADED: bool = False  # True once we have tried to load (even if None)

# Issue athenaeum#1032: one-time WARNING flag for ``embed_texts`` returning ``None``.
# Separate from ``_EF_LOADED`` above — ``_get_ef`` only fails once (init is
# memoized), but ``embed_texts`` can also return ``None`` on a per-call embedding
# failure (``ef`` initialized fine, the call itself raised) even after ``_get_ef``
# has already succeeded once, so it needs its own one-time guard.
_EMBED_TEXTS_NONE_WARNED: bool = False

#: Threads one embedding call may use. The embedder runs in the background on a
#: machine someone is working on, so it takes a few cores, not all of them.
_EMBED_THREADS = 2


def _kept_model(base: type) -> Any:
    """An instance of chromadb's model class *base*, held to :data:`_EMBED_THREADS`."""

    class _Kept(base):
        @functools.cached_property
        def model(self) -> Any:
            options = self.ort.SessionOptions()
            options.log_severity_level = 3
            options.graph_optimization_level = self.ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            options.intra_op_num_threads = _EMBED_THREADS
            options.inter_op_num_threads = 1
            return self.ort.InferenceSession(
                os.path.join(self.DOWNLOAD_PATH, self.EXTRACTED_FOLDER_NAME, "model.onnx"),
                # As chromadb chooses: everything available except CoreML.
                providers=[
                    p for p in self.ort.get_available_providers() if p != "CoreMLExecutionProvider"
                ],
                sess_options=options,
            )

    return _Kept()


def _pad_to_longest(model: Any, texts: list[str]) -> None:
    """Pad *texts* to the longest of them, not to the model's 256 tokens.

    chromadb pads every text to 256, so a page name costs as much as a page.
    Padding is masked out of the vector, which differs only in float rounding.
    """
    if not texts or not hasattr(type(model), "tokenizer"):
        return
    model._download_model_if_not_exists()
    tokenizer = model.tokenizer
    tokenizer.no_padding()
    longest = max(len(encoded.ids) for encoded in tokenizer.encode_batch(list(texts)))
    tokenizer.enable_padding(pad_id=0, pad_token="[PAD]", length=longest)


class _KeptEmbedder:
    """chromadb's default model, loaded once and used by one call at a time.

    ``DefaultEmbeddingFunction`` builds a new tokenizer and ONNX session on every
    call (athenaeum#4190). This keeps one instance of the same model class, so the
    vectors are the same. The class is looked up on every call, as chromadb does,
    so a replaced class is picked up.
    """

    def __init__(self, module: Any) -> None:
        self._module = module
        self._built: tuple[type, Any] | None = None
        # The first call builds the session and tokenizer lazily, unguarded.
        self._lock = threading.Lock()

    def __call__(self, texts: list[str]) -> Any:
        with self._lock:
            base = self._module.ONNXMiniLM_L6_V2
            if self._built is None or self._built[0] is not base:
                self._built = (base, _kept_model(base))
            model = self._built[1]
            _pad_to_longest(model, texts)
            return model(texts)


def _kept_embedder(embedding_functions: Any) -> Any:
    """The embedder to memoize; a chromadb laid out differently gets its default."""
    try:
        from chromadb.utils.embedding_functions import onnx_mini_lm_l6_v2 as minilm

        minilm.ONNXMiniLM_L6_V2
    except (ImportError, AttributeError):
        return embedding_functions.DefaultEmbeddingFunction()
    return _KeptEmbedder(minilm)


def _get_ef() -> Any | None:
    """Return the memoized embedding function (chromadb's default model), or None."""
    global _EF, _EF_LOADED
    if _EF_LOADED:
        return _EF
    try:
        from chromadb.utils import embedding_functions

        _EF = _kept_embedder(embedding_functions)
    except Exception as exc:  # noqa: BLE001 — ImportError, any chromadb init error: degrade to None
        _EF = None
        # Issue athenaeum#1032: one-time WARNING (the ``_EF_LOADED`` memo above already
        # guarantees this branch runs at most once per process) naming the
        # exception class/message — the coarse embedding-fallback path used to
        # degrade completely silently, making athenaeum#1005's over-cluster diagnosis
        # unfalsifiable from run artifacts.
        import logging

        logging.getLogger(__name__).warning(
            "search: chromadb embedding function failed to initialize (%s: %s) — "
            "embed_texts will return None for the rest of this process; callers "
            "needing vectors (e.g. wiki-page dedup clustering) fall back to the "
            "fallback-hashing embedder to produce them (issue athenaeum#1032)",
            type(exc).__name__,
            exc,
        )
    _EF_LOADED = True
    return _EF


def embed_texts(texts: list[str]) -> list[list[float]] | None:
    """Embed a list of texts using chromadb's default EF.

    Returns a list of float vectors (one per input string), or ``None`` when
    chromadb is not installed or the embedding call fails.  This function is
    the injectable default used by :func:`athenaeum.fingerprint.find_resolved_record`
    for the embedding similarity strategy.  Tests MUST inject a stub embedder —
    never rely on real chromadb in the test suite.
    """
    ef = _get_ef()
    if ef is None:
        _warn_embed_texts_none_once()
        return None
    try:
        result = ef(texts)
        # chromadb EF returns a list-like of list-likes; normalise to list[list[float]]
        return [list(map(float, vec)) for vec in result]
    except Exception as exc:  # noqa: BLE001 — embedding call failure: degrade to None (caller falls back)
        _warn_embed_texts_none_once(exc)
        return None


def default_embedder_id() -> str:
    """Identity of the embedder behind :func:`embed_texts`, for vector cache keys.

    The default is the chromadb ONNX MiniLM function, identified by the installed
    chromadb version (a model swap ships with a version bump).
    """
    try:
        from importlib.metadata import version

        return f"chromadb-default:{version('chromadb')}"
    except Exception:  # noqa: BLE001 - metadata lookup is best-effort
        return "chromadb-default:unknown"


def _warn_embed_texts_none_once(exc: BaseException | None = None) -> None:
    """One-time WARNING (issue athenaeum#1032) when ``embed_texts`` returns ``None``.

    Fires at most once per process regardless of which of the two ``None``
    paths above triggered it (no ``ef`` available vs. the embedding call
    itself raising) — matching the memoized-failure shape ``_get_ef`` already
    uses, so a hot loop of failing calls does not spam the log.
    """
    global _EMBED_TEXTS_NONE_WARNED
    if _EMBED_TEXTS_NONE_WARNED:
        return
    _EMBED_TEXTS_NONE_WARNED = True
    import logging

    if exc is None:
        logging.getLogger(__name__).warning(
            "search: embed_texts has no embedding function available; callers "
            "needing vectors (e.g. wiki-page dedup clustering) fall back to the "
            "fallback-hashing embedder to produce them (issue athenaeum#1032)"
        )
    else:
        logging.getLogger(__name__).warning(
            "search: embed_texts call failed (%s: %s); callers needing vectors "
            "(e.g. wiki-page dedup clustering) fall back to the fallback-hashing "
            "embedder to produce them (issue athenaeum#1032)",
            type(exc).__name__,
            exc,
        )


#: The names code outside the provider group uses.
__all__ = [
    "default_embedder_id",
    "disable_onnxruntime_telemetry",
    "embed_texts",
]
