# SPDX-License-Identifier: Apache-2.0
"""Typed-decision backend seam for Jev (TypeSafe AI) — issue athenaeum#1997.

**Why a separate seam, not a widened `athenaeum.provider` backend.** Jev's
published contract is three question types (Noul/Choice/Score), each
returning a *structured* answer with no free-text slot at all — the
opposite shape of `athenaeum.provider`'s text-backend Protocol, whose four call sites all
read a text answer via `response_text()` and JSON-extract it themselves.
Folding Jev behind that seam would mean either widening `LLMResponse` to
sometimes carry a non-text shape (defeating the point of a declared
contract — athenaeum#572) or templating Jev's structured answer back into
fake prose (reintroducing the unparseable-JSON failure class Jev is sold as
eliminating). See the athenaeum#1997 issue body's "Seam decision" section
for the full rejected-alternatives list, including why `"jev"` must stay out
of `athenaeum.provider.VALID_PROVIDERS` entirely (a text-call knob
misrouted to `"jev"` must be unconfigurable, not silently broken).

**Contract:** :class:`DecisionBackend` is a Protocol with one method,
`decide()`, returning a :class:`DecisionResult`. A call site that has a
genuinely typed question (its answer is a probability, a choice from a
fixed set, or a weighted score — never free text) resolves a provider via
:func:`resolve_decision_provider` and, when it resolves to `"jev"`, routes
through a `DecisionBackend` built by :func:`build_decision_client` instead
of (or alongside) the text-provider seam.

**Knob family:** `llm.decision_providers.<knob>` (yaml) — a mapping
`{provider: "none" | "jev", redact_outbound: bool}` — mirrored by
`ATHENAEUM_<KNOB>_DECISION_PROVIDER` (scalar `"none"`/`"jev"`, env > yaml >
default = `"none"`) and `ATHENAEUM_<KNOB>_DECISION_PROVIDER_REDACT_OUTBOUND`
(bool, same precedence, default `True` — issue athenaeum#3375: outbound
decision text is redacted unless the deployment explicitly sets `false`).
For the `resolve` knob these are
`ATHENAEUM_RESOLVE_DECISION_PROVIDER` and
`ATHENAEUM_RESOLVE_DECISION_PROVIDER_REDACT_OUTBOUND`. This deliberately
mirrors `athenaeum.provider.resolve_provider`'s env > yaml > default
precedence rather than inventing a new convention, but lives in its own
vocabulary (:data:`VALID_DECISION_PROVIDERS`) — never merged with
`athenaeum.provider.VALID_PROVIDERS`.

**Failure classes** (per the athenaeum#1997 issue body):

1. Missing credential at startup → :func:`preflight_decision_provider`
   returns a loud startup error naming the knob, mirroring
   `athenaeum.provider.preflight_provider`. No silent fallback to the text
   provider.
2. Transient Jev error (429/5xx/connection) → :class:`athenaeum._retry.TransientError`,
   retried by the caller via `with_retry`, exactly like every other backend
   (athenaeum#782).
3. Retries exhausted, or a response that cannot be coerced to the call
   site's required shape → the call site's own give-up path (for
   `resolutions.py`'s `resolve` knob, `_fallback()`) — never a crash, never
   a silently-wrong action.

**Layering:** L3 service, sibling to `athenaeum.provider` and
`athenaeum.outbound_pii`. Module scope imports only `athenaeum._retry` (L0).
The wire transport uses stdlib `urllib` behind an injectable `transport`
callable rather than adding a new HTTP dependency (`anthropic` is already
optional; `httpx` is not guaranteed) — tests monkeypatch the transport, no
network call is ever made in a test.

**Wire shape verification:** Noul and Choice were verified against the live
endpoint on 2026-10-11 (issue athenaeum#2054) with a single Noul plus
Choice call (HTTP 200, 627 ms, 347 input tokens). The old
published-description guess (``https://api.jev.ai/v1``, path ``/decide``)
does not resolve; the live API is ``https://api.typesafe.ai/v1/systemone``
with no sub-path. The Score shape (``score``/``confidence``/``legend``/
``probabilities``, criteria as a list of level labels) is taken from the
same issue's table but was NOT independently re-verified against a live
Score call while implementing this PR — same caveat class this section
previously carried for the whole module, now narrowed to Score only. The
translation is isolated in :meth:`JevDecisionBackend._build_payload` /
:meth:`JevDecisionBackend._parse_payload` so a future shape change can be
corrected in one place.

**Choice criteria shape (issue athenaeum#2060):** athenaeum#2054 got this
wrong — it sent `choice` criteria as a bare list, which the live API
rejects. The vendor quickstart's `choice` example sends `criteria` as a
`{label: description}` object (e.g. `{"positive": "happy or hopeful",
...}`). `_build_payload` now accepts either shape for `choice`: a
caller-supplied dict passes through unchanged, and a plain list of labels
is coerced to `{label: label}` so a caller that only has labels (such as
`resolutions.py`'s `_jev_criteria()`) still works unchanged. Both paths
were independently verified against the live endpoint on 2026-10-11 via
`scripts/jev_smoke.py --choice` (dict input, HTTP 200, 528 ms, 328 input
tokens) and a one-off list-input call (HTTP 200, 323 input tokens) made
while implementing this fix. `score` is unaffected — it still takes a
list of level labels, never a mapping.
"""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Literal, Protocol, runtime_checkable

from athenaeum._retry import TransientError
from athenaeum.killswitch import Aspect, require_enabled

log = logging.getLogger(__name__)

DecisionKind = Literal["noul", "choice", "score"]


@dataclass(frozen=True)
class DecisionResult:
    """A typed answer from a :class:`DecisionBackend`.

    Mirrors Jev's three response shapes (Noul/Choice/Score) in one
    dataclass rather than three, since every field is optional and a call
    site reads only the fields relevant to the `kind` it asked for:

    - ``noul`` (yes/no) populates ``probability`` only.
    - ``choice`` populates ``choice``, ``probabilities``, ``confidence``.
    - ``score`` populates ``score``, ``confidence``, ``legend``,
      ``probabilities``.

    ``input_tokens`` / ``output_tokens`` come from the response's top-level
    ``usage`` object (athenaeum#2054) and are populated for every kind.
    """

    choice: str | None = None
    probability: float | None = None
    probabilities: dict[str, float] | None = None
    confidence: float | None = None
    score: float | None = None
    legend: Any = None
    input_tokens: int | None = None
    output_tokens: int | None = None


@runtime_checkable
class DecisionBackend(Protocol):
    """The declared typed-decision backend contract (issue athenaeum#1997).

    One method: a call site asks a genuinely typed question (never one that
    could require free text — see `resolutions.py`'s exclusion of
    `propose_merge`/`freetext_edit`) and gets back a :class:`DecisionResult`.
    """

    def decide(
        self,
        *,
        question_id: str,
        kind: DecisionKind,
        instructions: str,
        state: str | dict[str, Any] | list[Any],
        criteria: dict[str, str] | list[str] | None = None,
    ) -> DecisionResult: ...


#: Decision-provider ids recognized by :func:`resolve_decision_provider`.
#: Deliberately a SEPARATE vocabulary from `athenaeum.provider.VALID_PROVIDERS`
#: — see this module's docstring, "Rejected alternative 3" in the athenaeum#1997
#: issue body.
VALID_DECISION_PROVIDERS: tuple[str, ...] = ("none", "jev")

#: Default decision-provider value when neither env nor yaml set one.
DEFAULT_DECISION_PROVIDER = "none"

#: Outbound decision text is redacted unless the deployment says otherwise
#: (issue athenaeum#3375).
DEFAULT_REDACT_OUTBOUND = True

_TRUTHY = frozenset(("true", "1", "yes"))
_FALSY = frozenset(("false", "0", "no"))


class DecisionProviderConfigError(ValueError):
    """Raised when a `llm.decision_providers.<knob>` knob is misconfigured."""


@dataclass(frozen=True)
class DecisionProviderConfig:
    """Resolved `llm.decision_providers.<knob>` mapping for one knob."""

    provider: str
    redact_outbound: bool


def resolve_decision_provider(config: dict[str, Any] | None, knob: str) -> DecisionProviderConfig:
    """Resolve the decision-provider mapping for *knob* (issue athenaeum#1997).

    Precedence (env > yaml > default), resolved independently per field:

    - ``provider``: ``ATHENAEUM_<KNOB>_DECISION_PROVIDER`` env (scalar
      ``"none"``/``"jev"``) > yaml ``llm.decision_providers.<knob>.provider``
      > ``"none"``.
    - ``redact_outbound``: ``ATHENAEUM_<KNOB>_DECISION_PROVIDER_REDACT_OUTBOUND``
      env (bool) > yaml ``llm.decision_providers.<knob>.redact_outbound`` >
      ``True`` (issue athenaeum#3375: redaction is the default; an explicit
      ``false`` is the only way to send decision text unredacted).

    An unrecognized ``provider`` value raises :class:`DecisionProviderConfigError`
    naming the knob — loud, mirroring
    :func:`athenaeum.provider.resolve_provider`'s existing behavior for its
    own (separate) provider vocabulary.
    """
    env_provider_var = f"ATHENAEUM_{knob.upper()}_DECISION_PROVIDER"
    env_redact_var = f"ATHENAEUM_{knob.upper()}_DECISION_PROVIDER_REDACT_OUTBOUND"

    yaml_provider: str | None = None
    yaml_redact: bool | None = None
    if isinstance(config, dict):
        llm_cfg = config.get("llm")
        if isinstance(llm_cfg, dict):
            dp_cfg = llm_cfg.get("decision_providers")
            if isinstance(dp_cfg, dict):
                knob_cfg = dp_cfg.get(knob)
                if isinstance(knob_cfg, dict):
                    raw_provider = knob_cfg.get("provider")
                    if isinstance(raw_provider, str) and raw_provider.strip():
                        yaml_provider = raw_provider.strip()
                    raw_redact = knob_cfg.get("redact_outbound")
                    if isinstance(raw_redact, bool):
                        yaml_redact = raw_redact

    raw_env_provider = os.environ.get(env_provider_var)
    if raw_env_provider is not None and raw_env_provider.strip():
        provider = raw_env_provider.strip().lower()
        provider_source = f"env {env_provider_var}"
    elif yaml_provider is not None:
        provider = yaml_provider.lower()
        provider_source = f"yaml llm.decision_providers.{knob}.provider"
    else:
        provider = DEFAULT_DECISION_PROVIDER
        provider_source = "default"

    if provider not in VALID_DECISION_PROVIDERS:
        raise DecisionProviderConfigError(
            f"unknown decision provider {provider!r} for knob {knob!r} "
            f"(from {provider_source}); valid values are: "
            f"{', '.join(VALID_DECISION_PROVIDERS)}"
        )

    raw_env_redact = os.environ.get(env_redact_var)
    if raw_env_redact is not None and raw_env_redact.strip():
        token = raw_env_redact.strip().lower()
        if token in _TRUTHY:
            redact_outbound = True
        elif token in _FALSY:
            redact_outbound = False
        else:
            # Fail closed (athenaeum#3478): an unrecognised value must not
            # silently turn redaction off.
            raise DecisionProviderConfigError(
                f"{env_redact_var}={raw_env_redact!r} is not a recognised value; "
                "use true/1/yes to redact outbound text or false/0/no to send it "
                "unredacted (or unset it for the default, redact)"
            )
    elif yaml_redact is not None:
        redact_outbound = yaml_redact
    else:
        redact_outbound = DEFAULT_REDACT_OUTBOUND

    return DecisionProviderConfig(provider=provider, redact_outbound=redact_outbound)


def preflight_decision_provider(provider: str) -> str | None:
    """Return a startup error message if *provider* cannot run, else ``None``.

    Issue athenaeum#1997, mirrors :func:`athenaeum.provider.preflight_provider`'s
    "fail loudly at startup, never silently fall back" contract. Only
    ``"jev"`` has a precondition today: a reachable credential
    (``JEV_API_KEY``). Checks presence only — never logs the value.
    """
    if provider == "jev" and not os.environ.get("JEV_API_KEY"):
        return (
            "jev decision provider selected but JEV_API_KEY is not set. "
            "The decision provider is explicit -- there is no silent "
            "fallback to the text provider."
        )
    return None


#: Injectable HTTP transport: (url, body, headers, timeout) -> raw response
#: bytes. Tests monkeypatch this so no real network call is ever made.
Transport = Callable[[str, bytes, dict[str, str], float], bytes]


def _default_transport(url: str, body: bytes, headers: dict[str, str], timeout: float) -> bytes:
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


#: Live endpoint, verified 2026-10-11 (issue athenaeum#2054). ``JEV_BASE_URL``
#: overrides this when the ``base_url`` constructor argument is not given
#: explicitly. No ``/decide`` (or other) sub-path — the endpoint itself is
#: the call target.
DEFAULT_JEV_BASE_URL = "https://api.typesafe.ai/v1/systemone"
DEFAULT_JEV_TIMEOUT = 30.0

#: The only model id the live API accepts today (athenaeum#2054).
_JEV_MODEL = "jev-latest"


class JevDecisionBackend:
    """:class:`DecisionBackend` over Jev's HTTP API (issue athenaeum#1997).

    Noul/Choice wire shape verified against the live endpoint; Score is not
    — see this module's docstring "Wire shape verification" (issue
    athenaeum#2054).
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float = DEFAULT_JEV_TIMEOUT,
        transport: Transport = _default_transport,
    ) -> None:
        self._api_key = api_key if api_key is not None else os.environ.get("JEV_API_KEY", "")
        resolved_base_url = (
            base_url
            if base_url is not None
            else os.environ.get("JEV_BASE_URL", DEFAULT_JEV_BASE_URL)
        )
        if not resolved_base_url.lower().startswith("https://"):
            raise DecisionProviderConfigError(
                f"Jev base URL {resolved_base_url!r} must use https; an http:// "
                "endpoint would send the JEV_API_KEY bearer token and decision "
                "text in the clear"
            )
        self._base_url = resolved_base_url.rstrip("/")
        self._timeout = timeout
        self._transport = transport

    def _build_payload(
        self,
        *,
        question_id: str,
        kind: DecisionKind,
        instructions: str,
        state: str | dict[str, Any] | list[Any],
        criteria: dict[str, str] | list[str] | None,
    ) -> dict[str, Any]:
        question: dict[str, Any] = {
            "type": kind,
            "instructions": instructions,
        }
        # Noul questions must carry no `criteria` key at all (athenaeum#2054
        # acceptance criteria) -- the live API rejects it. Score sends the
        # list of level labels through unchanged. Choice requires a
        # `{label: description}` mapping (athenaeum#2060) -- the live API
        # rejects a bare list -- so a plain list of labels is coerced into a
        # mapping of each label to itself; a caller-supplied dict passes
        # through untouched.
        if kind == "choice" and criteria is not None and not isinstance(criteria, dict):
            # `scripts/eval_jev_claim_kind.py` (athenaeum#1998) and
            # `scripts/eval_jev_comparator.py` (athenaeum#2008) carried a
            # caller-side workaround for this same bare-list bug before this
            # fix landed. Remove the workaround from each script once its PR
            # is on develop and this coercion is in place -- see
            # athenaeum#2060.
            criteria = {label: label for label in criteria}
        if kind != "noul" and criteria is not None:
            question["criteria"] = criteria
        return {
            "model": _JEV_MODEL,
            "state": state,
            "questions": {question_id: question},
        }

    def _parse_payload(self, data: dict[str, Any], *, question_id: str) -> DecisionResult:
        answers = data.get("answers")
        if not isinstance(answers, dict):
            raise ValueError(f"jev: response has no 'answers' object: {data!r}")
        answer = answers.get(question_id)
        if not isinstance(answer, dict):
            raise ValueError(f"jev: no answer for question_id {question_id!r}: {data!r}")

        usage = data.get("usage")
        input_tokens = usage.get("input_tokens") if isinstance(usage, dict) else None
        output_tokens = usage.get("output_tokens") if isinstance(usage, dict) else None

        return DecisionResult(
            choice=answer.get("choice"),
            probability=answer.get("noul"),
            probabilities=answer.get("probabilities"),
            confidence=answer.get("confidence"),
            score=answer.get("score"),
            legend=answer.get("legend"),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )

    def decide(
        self,
        *,
        question_id: str,
        kind: DecisionKind,
        instructions: str,
        state: str | dict[str, Any] | list[Any],
        criteria: dict[str, str] | list[str] | None = None,
    ) -> DecisionResult:
        payload = self._build_payload(
            question_id=question_id,
            kind=kind,
            instructions=instructions,
            state=state,
            criteria=criteria,
        )
        body = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self._api_key}",
        }
        try:
            raw = self._transport(self._base_url, body, headers, self._timeout)
        except urllib.error.HTTPError as exc:
            if exc.code == 429 or exc.code >= 500:
                raise TransientError(f"jev http {exc.code}") from exc
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise TransientError(f"jev transport error: {exc}") from exc

        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError, UnicodeDecodeError) as exc:
            raise ValueError(f"jev: unparseable response: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError(f"jev: response is not a JSON object: {data!r}")
        return self._parse_payload(data, question_id=question_id)


def build_decision_client(
    provider_config: DecisionProviderConfig,
    *,
    aspect: Aspect,
) -> DecisionBackend | None:
    """Construct the :class:`DecisionBackend` named by *provider_config*, or
    ``None`` for ``"none"``.

    *aspect* is the kill-switch aspect the caller is acting under; a disabled
    aspect raises :class:`athenaeum.killswitch.DisabledError` before anything
    is constructed.

    Call :func:`preflight_decision_provider` BEFORE this — this function
    does not itself check credential presence; it only constructs.
    """
    require_enabled(aspect)
    if provider_config.provider == "jev":
        return JevDecisionBackend()
    return None


__all__ = [
    "DecisionKind",
    "DecisionResult",
    "DecisionBackend",
    "VALID_DECISION_PROVIDERS",
    "DEFAULT_DECISION_PROVIDER",
    "DecisionProviderConfigError",
    "DecisionProviderConfig",
    "resolve_decision_provider",
    "preflight_decision_provider",
    "Transport",
    "DEFAULT_JEV_BASE_URL",
    "DEFAULT_JEV_TIMEOUT",
    "JevDecisionBackend",
    "build_decision_client",
]
