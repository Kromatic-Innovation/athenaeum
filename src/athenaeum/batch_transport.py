# SPDX-License-Identifier: Apache-2.0
"""Submit, poll and collect one Messages Batch API batch (athenaeum#3327).

The generic half of batch execution: any routine may hand :func:`execute_batch` a list
of :class:`BatchRequest` and read the answers back. What the nightly run batches, and
what it does with the results, is :mod:`athenaeum.batch`.

A caller that tracks spend passes its own reservation (:class:`SpendReservation`). The
estimate behind it stays with the caller, so nothing here reads a ledger.

**Layering:** tier 3, provider group.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, cast

from athenaeum._retry import with_retry
from athenaeum.models import BATCH_COUNT_KEYS, TokenUsage, cache_usage_counts

if TYPE_CHECKING:
    from athenaeum.provider import Anthropic, Request

log = logging.getLogger(__name__)

# Poll cadence for ``processing_status``. 30s keeps the nightly run
# responsive to the common fast-completion case without hammering the API;
# the timeout matches the Batch API's documented 24h processing ceiling.
BATCH_POLL_INTERVAL_SECONDS: float = 30.0
BATCH_POLL_TIMEOUT_SECONDS: float = 24 * 60 * 60.0

# Documented Messages Batch API submission limits (issue athenaeum#1144 AC7).
# A batch that breaches either is refused at ASSEMBLY with a clear, local
# error rather than being submitted and coming back as an opaque 400 — the
# refusal maps onto the same per-file failure path an unsubmittable batch
# already takes, so the raw files stay on disk and the next run retries them
# in smaller cohorts.
BATCH_MAX_REQUESTS: int = 100_000
BATCH_MAX_PAYLOAD_BYTES: int = 256 * 1024 * 1024


class BatchExecutionError(Exception):
    """A batch could not be submitted, polled to completion, or collected.

    Callers map this onto the per-file failure path for every file with a
    request in the affected batch (raw files stay on disk; next run
    retries them).

    *batch_id* is set when the API had already accepted the batch
    (athenaeum#4188): it is paid for, so its files are held for a later
    collect instead of being retried.
    """

    def __init__(
        self, message: str, *, batch_id: str = "", still_running: bool = False
    ) -> None:
        super().__init__(message)
        self.batch_id = batch_id
        #: athenaeum#4189: the poll answered; the batch just had not ended.
        self.still_running = still_running


@dataclass
class BatchRequest:
    """One Messages Batch API request: ``{custom_id, params}``."""

    custom_id: str
    params: dict[str, Any]


class SpendReservation(Protocol):
    """What the transport asks of a caller's spend reservation."""

    def reserve(
        self,
        *,
        batch_id: str,
        knob: str,
        requests: list[BatchRequest],
        orphan: dict[str, Any] | None = None,
    ) -> bool: ...

    def settle_measured(
        self,
        *,
        batch_id: str,
        knob: str,
        counts: list[dict[str, Any]],
        result_types: dict[str, int] | None = None,
    ) -> None: ...

    def settle_at_estimate(self, *, batch_id: str, knob: str, reason: str) -> None: ...


def book_batch(
    counts: list[dict[str, Any]],
    *,
    batch_id: str,
    knob: str,
    usage: TokenUsage | None,
    reservation: SpendReservation | None,
    result_types: dict[str, int],
) -> None:
    """Settle a batch's reservation, then book its cost into *usage*.

    The settlement is written first and carries the token counts, so a run
    killed before its spend-ledger row loses nothing (athenaeum#4188): see
    :func:`athenaeum.batch.reconcile_batch_spend`.
    """
    if reservation is not None:
        reservation.settle_measured(
            batch_id=batch_id, knob=knob, counts=counts, result_types=result_types
        )
    if usage is not None:
        usage.book_batch(batch_id, knob, counts)


@dataclass
class BatchOutcome:
    """What one :func:`execute_batch` call produced (issue athenaeum#1144 AC3).

    Three distinguishable shapes, and the caller MUST tell them apart:

    - **collected** — ``in_flight`` is ``False`` and ``results`` maps every
      ``custom_id`` to its ``Message`` (or ``None`` for a per-request
      ``errored`` / ``canceled`` / ``expired`` result). This is today's
      behaviour, byte-for-byte.
    - **in flight** — ``in_flight`` is ``True``: the run's wall-clock
      deadline arrived before the batch ended. ``results`` is empty and
      ``batch_id`` names the batch, which is still running server-side and
      already paid for. The batch is deliberately NOT cancelled.
    - **nothing submitted** — no requests were passed; ``batch_id`` is ``""``
      and ``results`` is empty.
    """

    batch_id: str = ""
    results: dict[str, Any] = field(default_factory=dict)
    in_flight: bool = False


def execute_batch(
    client: Anthropic,
    requests: list[BatchRequest],
    *,
    description: str,
    usage: TokenUsage | None = None,
    knob: str | None = None,
    sleep: Callable[[float], None] = time.sleep,
    poll_interval: float = BATCH_POLL_INTERVAL_SECONDS,
    timeout: float = BATCH_POLL_TIMEOUT_SECONDS,
    deadline: float | None = None,
    reservation: SpendReservation | None = None,
    on_submitted: Callable[[str], dict[str, Any] | None] | None = None,
) -> BatchOutcome:
    """Submit *requests*, poll to completion, return a :class:`BatchOutcome`.

    ``outcome.results`` maps ``{custom_id: Message}``. A ``None`` value marks
    a per-request ``errored`` / ``canceled`` /
    ``expired`` result — callers map those onto the existing per-file
    failure path. Token usage from succeeded results lands in *usage* via
    :meth:`TokenUsage.add_batch_tokens` (``api_calls`` attempts are counted
    at batch-assembly time by the caller, one per request — not here).

    *knob* (issue athenaeum#781) tags the model-knob for the WHOLE batch — every
    request in one ``execute_batch`` call shares the same knob (the tier-2
    classify batch and the tier-3 write batch are each submitted in their
    own call), unlike *model* which is read per-request from
    ``request.params["model"]`` because a batch can mix models.

    Raises :class:`BatchExecutionError` when the batch cannot be submitted,
    polled, or collected — transient errors that exhausted their retries
    AND non-transient ones (e.g. a 400 from a malformed payload) alike, so
    a whole-batch failure always reaches the callers' per-file failure
    path instead of escaping as a run-fatal traceback — or when the batch
    does not end within *timeout* (best-effort cancel on timeout).
    ``sleep`` is injectable so tests don't wait.

    *deadline* (issue athenaeum#1144) is the run's wall-clock deadline as an
    absolute :func:`time.monotonic` instant — ``RunContext.entity_deadline``
    when the athenaeum#440 entity share is armed, else ``RunContext.run_deadline``.
    When supplied, the poll loop stops at the EARLIER of batch-end or that
    deadline, and a deadline arriving first SPILLS: the batch is left running
    (**never** cancelled — it is already paid for server-side and is the whole
    point of the athenaeum#1138 handle) and an ``in_flight`` outcome carrying the
    batch id comes back instead of a raised
    :class:`BatchExecutionError`. ``None`` (every pre-athenaeum#1144 caller)
    preserves today's *timeout*-only semantics exactly.

    *on_submitted* (athenaeum#4188) is called with the batch id as soon as the
    API accepts the submit, before the reservation and the first poll, so the
    caller can record the batch durably. A failure after that point raises a
    :class:`BatchExecutionError` carrying the batch id. When the callback
    could not record the batch it returns what a later run needs to find it;
    the batch is then cancelled rather than polled, and the error carries no
    batch id (its files are reported failed). If the cancel fails too, the
    reservation record keeps the returned document.

    The deadline is converted ONCE at entry into a remaining-seconds budget
    and then measured against the same ``waited`` accumulator the *timeout*
    check already uses, rather than re-reading ``time.monotonic()`` each pass.
    That keeps both bounds on one clock — the injectable ``sleep`` — so a test
    can drive either path deterministically without waiting on real time
    (AC6).
    """
    if not requests:
        return BatchOutcome()

    payload = [{"custom_id": r.custom_id, "params": r.params} for r in requests]
    _refuse_oversized_batch(payload, description=description)
    try:
        batch = with_retry(
            lambda: client.messages.batches.create(
                requests=cast("list[Request]", payload)
            ),
            description=f"batch submit ({description})",
        )
    except Exception as exc:
        raise BatchExecutionError(
            f"batch submit failed ({description}): {exc}"
        ) from exc
    log.info(
        "Submitted batch %s: %d request(s) (%s)",
        batch.id,
        len(requests),
        description,
    )
    unrecorded = on_submitted(batch.id) if on_submitted is not None else None
    if unrecorded is not None:
        _abandon_unrecorded(
            client,
            batch.id,
            unrecorded,
            knob=knob or "",
            requests=requests,
            reservation=reservation,
        )
    # Issue athenaeum#1147: the submit is the moment the cost becomes committed
    # and unstoppable, so the reservation is written HERE — before the poll,
    # before any deadline spill, and before the tier-3 ceiling check that runs
    # after this call returns. Reserving after the poll would leave the very
    # window this ledger exists to cover uncovered.
    if reservation is not None:
        reservation.reserve(batch_id=batch.id, knob=knob or "", requests=requests)

    waited = 0.0
    # Remaining wall-clock budget for THIS poll, snapshotted at entry (see the
    # docstring). ``None`` when no deadline was supplied; clamped at 0 so an
    # already-expired deadline spills on the first pass instead of polling once.
    deadline_budget = (
        max(0.0, deadline - time.monotonic()) if deadline is not None else None
    )
    status = getattr(batch, "processing_status", "in_progress")
    while status != "ended":
        if deadline_budget is not None and waited >= deadline_budget:
            # Issue athenaeum#1144 AC3: do NOT cancel and do NOT raise. The batch is
            # committed server-side; cancelling would destroy work the caller
            # is about to persist a handle for.
            log.warning(
                "batch %s still in flight at the run deadline after %.0fs "
                "(%s) — leaving it running and spilling to a handle",
                batch.id,
                waited,
                description,
            )
            return BatchOutcome(batch_id=batch.id, in_flight=True)
        if waited >= timeout:
            try:
                client.messages.batches.cancel(batch.id)
            except Exception:  # noqa: BLE001 — cancel is best-effort
                log.warning("could not cancel timed-out batch %s", batch.id)
            raise BatchExecutionError(
                f"batch {batch.id} did not end within {timeout:.0f}s "
                f"({description})",
                batch_id=batch.id,
                still_running=True,
            )
        sleep(poll_interval)
        waited += poll_interval
        try:
            batch = with_retry(
                lambda: client.messages.batches.retrieve(batch.id),
                description=f"batch poll ({description})",
            )
        except Exception as exc:
            raise BatchExecutionError(
                f"batch poll failed ({description}): {exc}", batch_id=batch.id
            ) from exc
        status = getattr(batch, "processing_status", "in_progress")

    log.info("Batch %s ended after %.0fs (%s)", batch.id, waited, description)

    # Map each request's custom_id to its serving model-id so batch token
    # usage attributes per model (issue athenaeum#247). The model lives in each
    # request's params (``messages.create`` payload).
    model_by_cid: dict[str, str | None] = {
        r.custom_id: r.params.get("model") for r in requests
    }
    result_types: dict[str, int] = {}
    counts: list[dict[str, Any]] = []
    try:
        results = collect_batch_results(
            client,
            batch.id,
            model_by_cid,
            description=description,
            knob=knob,
            out_result_types=result_types,
            out_counts=counts,
        )
    except BatchExecutionError as exc:
        exc.batch_id = batch.id
        raise
    book_batch(
        counts,
        batch_id=batch.id,
        knob=knob or "",
        usage=usage,
        reservation=reservation,
        result_types=result_types,
    )

    return BatchOutcome(batch_id=batch.id, results=results)


_CUSTOM_ID = re.compile(r"^(t2|t3)-(\d+)(?:-([cm])\d+)?$")
_REQUEST_KINDS = {"t2": "classify", "c": "create", "m": "merge"}

#: The fault group of a batch whose every request errored alike.
_WHOLE_BATCH = "*"


def _kind_and_file(custom_id: str) -> tuple[str, str]:
    """The request kind and the file a batch's *custom_id* names."""
    match = _CUSTOM_ID.match(custom_id)
    if match is None:
        return "", custom_id
    return match[3] or match[1], match[2]


class BatchResults(dict[str, Any]):
    """``{custom_id: Message | None}``, with why each one without a message has none."""

    def __init__(self, results: Any = None) -> None:
        super().__init__(results or {})
        #: ``custom_id -> (provider error type or ``expired``/``canceled``, message)``;
        #: a copy keeps them.
        self.errors: dict[str, tuple[str, str]] = dict(
            getattr(results, "errors", {})
        )
        self._groups: dict[str, str] | None = None

    def fault_of(self, custom_id: str) -> str:
        """The group *custom_id*'s error is part of when it looks like no file's fault.

        That is when every request of the batch errored alike over two or more
        files, or else every request of its kind did: either points at the
        configuration or the provider. ``""`` otherwise. The groups are worked out
        at the first call, so ask only once the results are all in.
        """
        if self._groups is None:
            self._groups = self._fault_groups()
        return self._groups.get(custom_id, "")

    def requests(self) -> list[str]:
        """Every request this read knows of.

        A later read of a partly applied batch asks only for what is left, so a
        request already applied may be named by its error alone (athenaeum#4258).
        """
        return sorted(set(self) | set(self.errors))

    def _fault_groups(self) -> dict[str, str]:
        """``custom_id -> group`` for every request in a fault group (athenaeum#4258)."""

        def alike(custom_ids: list[str]) -> bool:
            return (
                len({_kind_and_file(cid)[1] for cid in custom_ids}) >= 2
                and all(cid in self.errors for cid in custom_ids)
                and len({self.errors[cid][0] for cid in custom_ids}) == 1
            )

        everything = self.requests()
        if alike(everything):
            return dict.fromkeys(everything, f"{id(self)}:{_WHOLE_BATCH}")
        kinds: dict[str, list[str]] = {}
        for cid in everything:
            kinds.setdefault(_kind_and_file(cid)[0], []).append(cid)
        return {
            cid: f"{id(self)}:{kind}"
            for kind, custom_ids in kinds.items()
            if alike(custom_ids)
            for cid in custom_ids
        }


def collect_batch_results(
    client: Anthropic,
    batch_id: str,
    model_by_cid: dict[str, str | None],
    *,
    description: str,
    usage: TokenUsage | None = None,
    knob: str | None = None,
    out_result_types: dict[str, int] | None = None,
    out_counts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Read an ENDED batch's results and book their token usage.

    Split out of :func:`execute_batch` (issue athenaeum#1145) so the
    across-run collect path books usage through the SAME code as the
    within-run one — including the athenaeum#247 per-model attribution, which is
    the reason *model_by_cid* is a parameter rather than being re-derived from
    the request payloads: a collecting run no longer has those payloads, only
    the models the athenaeum#1143 handle recorded at claim time.

    Token counts reach *usage* (and *out_counts*, one entry per serving model)
    only when every entry was read, so a stream that fails partway books
    nothing and a later read cannot count it twice (athenaeum#4188).

    Returns ``{custom_id: Message}``, with ``None`` for a per-request
    ``errored`` / ``canceled`` / ``expired`` result — the caller's existing
    per-file failure path. Raises :class:`BatchExecutionError` if the results
    cannot be read at all.
    """
    results = BatchResults({cid: None for cid in model_by_cid})
    by_model: dict[str | None, list[int]] = {}
    try:
        entries = with_retry(
            lambda: client.messages.batches.results(batch_id),
            description=f"batch results ({description})",
        )
        for entry in entries:
            result = entry.result
            rtype = result.type
            if result.type == "succeeded":
                message = result.message
                totals = by_model.setdefault(
                    model_by_cid.get(entry.custom_id), [0, 0, 0, 0]
                )
                for n, value in enumerate(cache_usage_counts(message)):
                    totals[n] += value
                results[entry.custom_id] = message
            else:
                # Issue athenaeum#1146: a per-request ``expired`` is the OPPOSITE
                # case from a batch-level "still in flight" — that request
                # never reached the model and is NOT billed, so it belongs on
                # the ordinary per-file failure path (raw stays, retried next
                # run), never on the keep-the-handle path. Counted by type so
                # the two can be told apart in the run summary rather than
                # only in log text.
                if rtype == "errored":
                    error = getattr(result, "error", None)
                    error = getattr(error, "error", None) or error
                    results.errors[entry.custom_id] = (
                        str(getattr(error, "type", None) or "unknown"),
                        str(getattr(error, "message", None) or ""),
                    )
                else:  # expired or canceled: the file waits for these too
                    results.errors[entry.custom_id] = (str(rtype), "")
                if out_result_types is not None and isinstance(rtype, str):
                    out_result_types[rtype] = out_result_types.get(rtype, 0) + 1
                log.warning(
                    "batch request %s ended %s (%s)",
                    entry.custom_id,
                    rtype,
                    description,
                )
    except Exception as exc:
        raise BatchExecutionError(
            f"batch results failed ({description}): {exc}"
        ) from exc
    faulted: dict[str, str] = {}
    for cid in results.requests():
        group = results.fault_of(cid)
        if group:
            faulted[group.partition(":")[2]] = results.errors[cid][0]
    for kind, error_type in sorted(faulted.items()):
        every = kind == _WHOLE_BATCH or all(
            _kind_and_file(cid)[0] == kind for cid in results.requests()
        )
        log.warning(
            "every %srequest of batch %s errored with %s (%s, model %s): taken as a "
            "configuration or provider fault, so a file not already failing on its "
            "own request waits and is not set aside",
            "" if every else _REQUEST_KINDS.get(kind, kind) + " ",
            batch_id,
            error_type,
            description,
            ", ".join(sorted({m for m in model_by_cid.values() if m})) or "unknown",
        )
    counts = [
        dict(zip(("model", *BATCH_COUNT_KEYS), (model, *totals)))
        for model, totals in by_model.items()
    ]
    if usage is not None:
        usage._add_counts(counts, knob or "")
    if out_counts is not None:
        out_counts.extend(counts)
    return results


def _abandon_unrecorded(
    client: Anthropic,
    batch_id: str,
    orphan: dict[str, Any],
    *,
    knob: str,
    requests: list[BatchRequest],
    reservation: SpendReservation | None,
) -> None:
    """Give up on a batch whose handle could not be written (athenaeum#4188).

    Polling it blind would leave paid work nothing can collect. Cancel it and
    close the reservation; if the cancel fails, the reservation record keeps
    *orphan* so a later run finds the batch and does not resubmit its files.
    Always raises :class:`BatchExecutionError`.
    """
    try:
        client.messages.batches.cancel(batch_id)
        cancelled = True
    except Exception as exc:  # noqa: BLE001 — reported in the error below
        log.error("could not cancel batch %s (%s: %s)", batch_id, type(exc).__name__, exc)
        cancelled = False
    recorded = False
    if reservation is not None:
        recorded = reservation.reserve(
            batch_id=batch_id,
            knob=knob,
            requests=requests,
            orphan=None if cancelled else orphan,
        )
        if cancelled:
            reservation.settle_at_estimate(
                batch_id=batch_id, knob=knob, reason="handle-write-failed-cancelled"
            )
    raise BatchExecutionError(
        f"the pending-batch handle for {batch_id} could not be written; "
        + (
            "the batch was cancelled"
            if cancelled
            else "the cancel failed, so a later run collects it from its reservation"
            if recorded
            else "the cancel and the reservation write failed, so nothing records "
            "it: its files are submitted again and its cost is not booked"
        )
    )


def _refuse_oversized_batch(
    payload: list[dict[str, Any]], *, description: str
) -> None:
    """Refuse a batch that breaches the documented API limits (AC7).

    The Batch API caps a submission at :data:`BATCH_MAX_REQUESTS` requests and
    :data:`BATCH_MAX_PAYLOAD_BYTES` of serialized payload. Breaching either
    returns a 400 whose text is about the wire format rather than about the
    cohort that produced it. Checking locally names the actual numbers, and
    raises the same :class:`BatchExecutionError` an unsubmittable batch
    already raises — so the caller's existing per-file failure path applies
    unchanged (raw files stay on disk, the next run retries them).
    """
    count = len(payload)
    if count > BATCH_MAX_REQUESTS:
        raise BatchExecutionError(
            f"batch refused before submit ({description}): {count} requests "
            f"exceeds the Batch API limit of {BATCH_MAX_REQUESTS}"
        )
    try:
        size = len(json.dumps(payload, default=str).encode("utf-8"))
    except (TypeError, ValueError):
        # A payload that cannot be serialized locally is not a size problem;
        # let the SDK produce its own error rather than inventing one here.
        return
    if size > BATCH_MAX_PAYLOAD_BYTES:
        raise BatchExecutionError(
            f"batch refused before submit ({description}): payload is "
            f"{size} bytes, exceeding the Batch API limit of "
            f"{BATCH_MAX_PAYLOAD_BYTES}"
        )


#: The names code outside the provider group uses.
__all__ = [
    "BatchExecutionError",
    "BatchOutcome",
    "BatchRequest",
    "BatchResults",
    "book_batch",
    "collect_batch_results",
    "execute_batch",
]
