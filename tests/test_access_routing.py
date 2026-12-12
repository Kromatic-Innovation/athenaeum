# SPDX-License-Identifier: Apache-2.0
"""Filing a note with the submitter's rights (athenaeum#3299)."""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

import athenaeum.access as access
from athenaeum.access import Channel, FilingRecord, Right, compile_policy
from athenaeum.access.vocab import Reason
from athenaeum.routing import Confirmation, FilingResult, Suggestion, file_note

SRC = Path(__file__).resolve().parent.parent / "src" / "athenaeum"
UNIVERSE = ("api", "claude-cli", "local")


def _policy() -> Any:
    return compile_policy(
        {
            "version": 2,
            "operator": "person:ada",
            "stores": {
                "marketing": {
                    "scope": "shared",
                    "location": "stores/marketing",
                    "llm": ["api", "claude-cli"],
                    "auto_file_for": ["group:marketing"],
                },
                "hr": {
                    "scope": "shared",
                    "location": "stores/hr",
                    "llm": ["local"],
                    "auto_file_for": ["group:marketing"],
                },
                "site": {
                    "scope": "shared",
                    "location": "stores/site",
                    "publishing": True,
                    "auto_file_for": ["group:marketing"],
                },
                "wiki": {"scope": "shared", "location": "stores/wiki"},
                "ideas": {"scope": "shared", "location": "stores/ideas", "propose": False},
            },
            "roles": {
                "reader": ["read"],
                "contributor": ["read", "propose"],
                "editor": ["read", "propose", "write"],
            },
            "grants": [
                {"to": "group:marketing", "role": "editor", "on": ["marketing", "site"]},
                {"to": "group:marketing", "role": "contributor", "on": ["wiki"]},
                {"to": "group:marketing", "role": "reader", "on": ["ideas"]},
                {"to": "group:marketing", "rights": ["propose"], "on": ["ideas"]},
                {"to": "group:hr", "role": "editor", "on": ["hr"]},
                {"to": "person:pat", "role": "contributor", "on": ["hr"]},
                {"to": "person:rae", "role": "reader", "on": ["hr"]},
                {"to": "person:rae", "role": "editor", "on": ["marketing"]},
            ],
        }
    )


def _record(who: str = "person:mia", **over: Any) -> FilingRecord:
    base: dict[str, Any] = {"submitter": who, "groups": ("marketing",)}
    return FilingRecord(**{**base, **over})


@dataclass
class _Sink:
    accepted: list[str] = field(default_factory=list)
    proposed: list[str] = field(default_factory=list)
    suggested: list[tuple[str | None, Suggestion]] = field(default_factory=list)

    def accept(self, store: str, note: str, ctx: Any) -> None:
        self.accepted.append(store)

    def propose(self, store: str, note: str, ctx: Any) -> None:
        self.proposed.append(store)

    def suggest(self, submitter: str | None, suggestion: Suggestion) -> None:
        self.suggested.append((submitter, suggestion))


class _Classifier:
    """Records the providers it was offered, answers a fixed set of stores."""

    def __init__(self, *stores: str) -> None:
        self.stores = stores
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, note: str, providers: tuple[str, ...]) -> list[str]:
        self.calls.append(providers)
        return list(self.stores)


def _file(
    classifier: _Classifier, record: FilingRecord | None = None, **kw: Any
) -> tuple[FilingResult, _Sink]:
    sink = _Sink()
    result = file_note(
        record or _record(),
        "a note",
        policy=kw.pop("policy", _policy()),
        universe=UNIVERSE,
        classify=classifier,
        sink=sink,
        **kw,
    )
    return result, sink


# --- filing_context ---------------------------------------------------------------


def test_filing_context_is_capped_at_write_and_propose() -> None:
    ctx = access.filing_context(_record(), "marketing", policy=_policy())
    assert ctx.rights == {Right.WRITE, Right.PROPOSE}
    assert Right.READ not in ctx.rights and Right.APPROVE not in ctx.rights
    assert ctx.auto_file and not ctx.publishing and ctx.can_read


def test_filing_context_carries_replayed() -> None:
    live = access.filing_context(_record(), "marketing", policy=_policy())
    again = access.filing_context(_record(replayed=True), "marketing", policy=_policy())
    assert (live.replayed, again.replayed) == (False, True)


def test_filing_context_reevaluates_against_the_current_policy() -> None:
    record = _record()
    before = access.filing_context(record, "marketing", policy=_policy())
    assert before.can_write
    stricter = compile_policy({"version": 2, "operator": "person:ada", "stores": {"marketing": {}}})
    after = access.filing_context(record, "marketing", policy=stricter)
    assert after.rights == frozenset() and after.reason is Reason.NO_GRANT


def test_filing_context_never_lends_an_act() -> None:
    steward = compile_policy(
        {
            "version": 2,
            "operator": "person:ada",
            "stores": {"s": {}},
            "grants": [{"to": "person:mia", "rights": ["read", "approve", "write"], "on": "s"}],
        }
    )
    ctx = access.filing_context(FilingRecord("person:mia"), "s", policy=steward)
    assert ctx.rights == {Right.WRITE}


# --- acceptance criteria ----------------------------------------------------------


def test_a_marketers_hr_note_never_lands_in_hr_as_accepted() -> None:
    result, sink = _file(_Classifier("hr", "marketing"))
    assert "hr" not in result.accepted and "hr" not in sink.accepted
    assert "hr" not in result.proposed
    assert all(s.store != "hr" for s in result.suggestions)  # not even shown
    assert result.accepted == ("marketing",)


def test_hr_stays_out_even_when_the_store_lists_the_marketer_for_auto_filing() -> None:
    # hr's auto_file_for names group:marketing (see _policy), but marketing holds no write there.
    result, _ = _file(_Classifier("hr"))
    assert result.accepted == () and result.proposed == ()


def test_a_propose_only_hr_submitter_files_a_proposal_not_an_acceptance() -> None:
    result, sink = _file(_Classifier("hr"), _record("person:pat", groups=()))
    assert result.accepted == () and result.proposed == ("hr",)
    assert sink.proposed == ["hr"] and sink.accepted == []


def test_a_note_never_reaches_a_provider_outside_a_candidate_stores_list() -> None:
    classifier = _Classifier("marketing")
    result, _ = _file(classifier)
    assert classifier.calls == [("api", "claude-cli")]
    # a submitter who can also write to hr (llm: local only) leaves no common provider
    both = _record("person:mia", groups=("marketing", "hr"))
    classifier = _Classifier("marketing", "hr")
    result, _ = _file(classifier, both)
    assert classifier.calls == [()]
    assert result.rules_only


def test_every_offered_provider_is_in_every_writable_stores_list() -> None:
    policy = _policy()
    for groups in [("marketing",), ("hr",), ("marketing", "hr"), ()]:
        record = _record(groups=groups)
        classifier = _Classifier("marketing")
        file_note(record, "n", policy=policy, universe=UNIVERSE, classify=classifier)
        if not classifier.calls:
            continue
        for store, block in policy.stores.items():
            ctx = access.filing_context(record, store, policy=policy)
            if (ctx.rights or ctx.can_read) and "llm" in block:
                assert set(classifier.calls[0]) <= set(block["llm"]), (groups, store)


def test_a_leaver_files_nothing() -> None:
    classifier = _Classifier("marketing", "wiki")
    for leaver in (
        _record(active=False),
        _record(known=False, groups=()),
        _record(groups=()),
        FilingRecord(None, known=False, active=False),
    ):
        result, sink = _file(classifier, leaver)
        assert result.refused
        assert not (result.accepted or result.proposed or result.suggestions)
        assert not (sink.accepted or sink.proposed or sink.suggested)
    assert classifier.calls == []  # not even classified


# --- flow -------------------------------------------------------------------------


def test_the_note_lands_in_the_submitters_intake_first() -> None:
    result, _ = _file(_Classifier("marketing"))
    assert result.intake == "intake:person:mia"


def test_a_writable_store_that_does_not_list_the_submitter_is_only_suggested() -> None:
    policy = compile_policy(
        {
            "version": 2,
            "stores": {"notes": {"auto_file_for": ["person:other"]}},
            "grants": [{"to": "person:mia", "rights": ["write"], "on": "notes"}],
        }
    )
    result, sink = _file(_Classifier("notes"), FilingRecord("person:mia"), policy=policy)
    assert result.accepted == ()
    assert [s.store for s in result.suggestions] == ["notes"]
    assert sink.suggested[0][0] == "person:mia"


def test_a_publishing_store_is_never_filed_automatically() -> None:
    result, _ = _file(_Classifier("site"))
    assert result.accepted == ()
    (suggestion,) = result.suggestions
    assert suggestion.store == "site" and suggestion.needs_local_confirmation


@pytest.mark.parametrize(
    ("channel", "accepted"),
    [
        (Channel.CLI, True),
        (Channel.STDIO, True),
        (Channel.HAND_EDIT, True),
        (Channel.HTTP, False),
        (Channel.ARRIVAL, False),
        (Channel.FILE_DROP, False),
    ],
)
def test_a_publishing_store_is_confirmed_only_through_a_local_channel(
    channel: Channel, accepted: bool
) -> None:
    result, _ = _file(_Classifier("site"), confirmed={"site": Confirmation(channel, "person:mia")})
    assert (result.accepted == ("site",)) is accepted
    assert (result.suggestions == ()) is accepted


def test_a_scheduled_run_cannot_confirm_a_publishing_store_on_its_own() -> None:
    for conf in (
        Confirmation(Channel.SCHEDULED, None),
        Confirmation(Channel.SCHEDULED, "person:mia"),
        Confirmation(Channel.SCHEDULED, None, replays_hand_edit=True),
    ):
        result, _ = _file(_Classifier("site"), confirmed={"site": conf})
        assert result.accepted == (), conf


def test_a_scheduled_replay_of_a_recorded_hand_edit_confirmation_counts() -> None:
    conf = Confirmation(Channel.SCHEDULED, "person:mia", replays_hand_edit=True)
    result, _ = _file(_Classifier("site"), confirmed={"site": conf})
    assert result.accepted == ("site",)


def test_the_confirming_actor_must_be_the_submitter_or_the_operator() -> None:
    for actor, ok in (("person:mia", True), ("person:ada", True), ("person:eve", False)):
        conf = Confirmation(Channel.CLI, actor)
        result, _ = _file(_Classifier("site"), confirmed={"site": conf})
        assert (result.accepted == ("site",)) is ok, actor


def test_a_store_the_submitter_can_only_read_limits_the_providers_offered() -> None:
    # rae reads hr (llm: local) and writes marketing (llm: api, claude-cli): no common provider
    classifier = _Classifier("marketing", "hr")
    rae = _record("person:rae", groups=())
    result, _ = _file(classifier, rae)
    assert classifier.calls == [()]
    assert result.rules_only and result.accepted == ()  # not in auto_file_for
    assert {s.store for s in result.suggestions} == {"marketing", "hr"}


def test_a_candidate_whose_list_excludes_an_offered_provider_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import athenaeum.routing as routing

    real = routing.access.allowed_providers
    calls: list[tuple[str, ...]] = []

    def lax(*stores: str, **kw: Any) -> tuple[str, ...]:
        calls.append(stores)
        # the first (intersection) call wrongly lets every provider through
        return tuple(kw["universe"]) if len(calls) == 1 else real(*stores, **kw)

    monkeypatch.setattr(routing.access, "allowed_providers", lax)
    rae = _record("person:rae", groups=())
    result, sink = _file(_Classifier("hr"), rae)
    assert result.providers == UNIVERSE
    assert not (result.accepted or result.proposed or result.suggestions)
    assert not (sink.accepted or sink.proposed or sink.suggested)


def test_confirmation_never_gives_a_right_the_submitter_lacks() -> None:
    result, _ = _file(
        _Classifier("wiki"), confirmed={"wiki": Confirmation(Channel.CLI, "person:mia")}
    )
    assert result.accepted == () and result.proposed == ("wiki",)


def test_a_store_with_proposals_off_gives_a_suggestion_when_readable() -> None:
    result, _ = _file(_Classifier("ideas"))
    assert result.proposed == ()
    assert [s.store for s in result.suggestions] == ["ideas"]


def test_an_unknown_candidate_is_ignored() -> None:
    result, _ = _file(_Classifier("nope"))
    assert not (result.accepted or result.proposed or result.suggestions)


def test_replayed_is_carried_into_the_result() -> None:
    result, _ = _file(_Classifier("marketing"), _record(replayed=True))
    assert result.replayed and result.accepted == ("marketing",)


def test_an_invalid_policy_files_nothing_and_offers_no_provider() -> None:
    classifier = _Classifier("marketing")
    result, _ = _file(classifier, policy=access.PolicyError("access", "broken"))
    assert not result.accepted and classifier.calls == []


# --- single-user install ----------------------------------------------------------


def test_single_user_install_with_no_access_block_behaves_as_today() -> None:
    classifier = _Classifier("anything")
    sink = _Sink()
    result = file_note(
        FilingRecord("person:owner", is_owner=True),
        "a note",
        config={},
        universe=UNIVERSE,
        classify=classifier,
        sink=sink,
    )
    # every provider stays available, nothing is refused, nothing is invented
    assert classifier.calls == [UNIVERSE]
    assert not result.refused
    assert not (result.accepted or result.proposed or result.suggestions)
    assert not (sink.accepted or sink.proposed or sink.suggested)


def test_access_providers_for_a_single_owner_install_are_the_whole_universe() -> None:
    assert access.allowed_providers("store:x", universe=UNIVERSE, config={}) == UNIVERSE


# --- AST confinement --------------------------------------------------------------


def _uses(tree: ast.AST) -> list[ast.AST]:
    hits: list[ast.AST] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "filing_context":
            hits.append(node)
        elif isinstance(node, ast.Attribute) and node.attr == "filing_context":
            hits.append(node)
        elif isinstance(node, ast.ImportFrom) and any(
            a.name == "filing_context" for a in node.names
        ):
            hits.append(node)
    return hits


def _confined_violations(sources: dict[str, str]) -> list[str]:
    """Uses of ``filing_context`` outside ``file_note`` in routing.py and its definitions."""
    offenders: list[str] = []
    for rel, text in sources.items():
        if rel in ("access/filing.py", "access/__init__.py"):
            continue  # the definition, and the facade that re-exports it
        tree = ast.parse(text)
        inside: set[int] = set()
        if rel == "routing.py":
            for fn in ast.walk(tree):
                if isinstance(fn, ast.FunctionDef) and fn.name == "file_note":
                    inside |= {id(n) for n in ast.walk(fn)}
        offenders += [
            f"{rel}:{getattr(n, 'lineno', 0)}" for n in _uses(tree) if id(n) not in inside
        ]
    return offenders


def test_filing_context_is_used_only_inside_file_note() -> None:
    sources = {str(p.relative_to(SRC)): p.read_text(encoding="utf-8") for p in SRC.rglob("*.py")}
    assert "routing.py" in sources
    assert _confined_violations(sources) == []
    assert any("filing_context" in s for rel, s in sources.items() if rel == "routing.py")


def test_the_confinement_scan_catches_a_use_elsewhere() -> None:
    bad = {
        "routing.py": (
            "def file_note():\n    access.filing_context()\n\n"
            "def other():\n    access.filing_context()\n"
        ),
        "cli.py": "from athenaeum.access import filing_context\n",
        "other.py": "def f():\n    return filing_context(1, 2)\n",
    }
    assert _confined_violations(bad) == ["routing.py:5", "cli.py:1", "other.py:2"]
