"""State regressions with a real Note subprocess and an offline model script."""

from __future__ import annotations

import json
import sys
from copy import deepcopy
from pathlib import Path

import pytest

from docatlas.agent.dispatch import SkillDispatcher, SkillResult
from docatlas.agent.loop import AgentLoop
from docatlas.agent.post_note import PostNoteHooks
from docatlas.llm.base import FunctionCall, NormalizedResponse
from docatlas.session import DocEnv, SessionStore
from docatlas.skill_loader import load_skill

EVIDENCE = "The balance is 42."
NOTE = {
    "found": EVIDENCE,
    "evidence": [{"type": "text", "source": "Page 1", "content": EVIDENCE}],
}


class ScriptedBackend:
    def __init__(self, turns):
        self.turns = turns
        self.requests = []

    def create_response(self, **kwargs):
        self.requests.append(deepcopy(kwargs))
        index = len(self.requests) - 1
        calls = self.turns[index] if index < len(self.turns) else []
        return NormalizedResponse(
            response_id=f"response-{index + 1}",
            text="Done." if not calls else "",
            function_calls=[
                FunctionCall(f"call-{index}-{offset}", name, json.dumps(arguments))
                for offset, (name, arguments) in enumerate(calls)
            ],
        )


class StatefulDispatcher:
    def __init__(self, session):
        self.session = session
        self.search_snapshots = []
        self.note = SkillDispatcher(
            [load_skill(Path(__file__).resolve().parents[1] / "docatlas/skills/note")],
            session_args={},
            session_file=session.path,
            python_executable=sys.executable,
        )

    def call(self, name, arguments):
        if name == "note":
            return self.note.call(name, arguments)
        # Model-free Read/Search stand-ins persist through a separate disk view,
        # just like their Skill subprocesses. No API credentials are used.
        disk = SessionStore.load(self.session.path)
        if name == "search":
            self.search_snapshots.append(deepcopy(disk.to_dict()))
        disk.workspace[f"{name}_history"].append(dict(arguments))
        disk.save()
        return SkillResult(skill_name=name, ok=True, text_output=EVIDENCE)


@pytest.fixture
def session(tmp_path):
    store = SessionStore.new(DocEnv(), question="What is the balance?", sessions_root=tmp_path)
    store.tree = [{"node_id": "0001", "title": "Report", "start_index": 1, "end_index": 3}]
    store.save()
    return store


def make_loop(session, turns, hooks=None):
    backend = ScriptedBackend(turns)
    dispatcher = StatefulDispatcher(session)
    loop = AgentLoop(
        backend=backend,
        dispatcher=dispatcher,
        tool_schemas=[],
        system_prompt="Use evidence.",
        session_store=session,
        post_note_hooks=hooks,
    )
    return loop, backend, dispatcher


@pytest.mark.parametrize("hooks_enabled", [False, True])
@pytest.mark.parametrize("same_turn", [False, True])
def test_search_preserves_skill_notes_and_histories(session, hooks_enabled, same_turn):
    calls = [
        ("note", NOTE),
        ("search", {"query": "Find supporting context"}),
        ("read", {"pages": "1"}),
        ("search", {"query": "Find the next section"}),
    ]
    turns = [calls] if same_turn else [[call] for call in calls]
    hooks = PostNoteHooks(archive_enabled=False) if hooks_enabled else None
    loop, _, dispatcher = make_loop(session, turns, hooks)

    result = loop.run("What is the balance?")

    assert result.error is None
    for snapshot in dispatcher.search_snapshots:
        assert len(snapshot["notes"]["entries"]) == 1
    second_search = dispatcher.search_snapshots[1]["workspace"]
    assert len(second_search["search_history"]) == 1
    assert second_search["read_history"] == [{"pages": "1"}]
    disk = SessionStore.load(session.path)
    assert disk.notes.analysis_count == session.notes.analysis_count == 1
    assert disk.workspace == session.workspace
    assert len(disk.workspace["search_history"]) == 2
    assert disk.workspace["recent_messages"][-1]["text"] == "What is the balance?"


def test_note_refreshes_memory_without_hooks_or_a_following_search(session):
    loop, _, _ = make_loop(session, [[("note", NOTE)]])

    result = loop.run("What is the balance?")

    assert result.error is None
    assert session.notes.analysis_count == 1
    assert session.to_dict() == SessionStore.load(session.path).to_dict()


@pytest.mark.parametrize("prior_note", [False, True])
def test_failed_note_does_not_archive_or_enrich(session, prior_note):
    if prior_note:
        session.notes.add_analysis(**NOTE)
        session.save()
    original_tree = deepcopy(session.tree)
    loop, backend, _ = make_loop(
        session,
        [[("read", {"pages": "1"})], [("note", {"found": "x" * 4001})]],
        PostNoteHooks(),
    )

    result = loop.run("What is the balance?", continue_conversation=True)

    assert result.error is None
    assert not result.turns[1].tool_calls[0].ok
    assert result.turns[1].archived_count == 0
    assert backend.requests[-1]["previous_response_id"] == "response-2"
    outputs = [
        item["output"]
        for item in loop._conversation_items
        if item.get("type") == "function_call_output" and item["call_id"] == "call-0-0"
    ]
    assert outputs == [EVIDENCE]
    disk = SessionStore.load(session.path)
    assert disk.notes.analysis_count == int(prior_note)
    assert disk.tree == original_tree


def test_successful_note_still_archives_and_enriches(session):
    loop, backend, _ = make_loop(
        session, [[("read", {"pages": "1"})], [("note", NOTE)]], PostNoteHooks()
    )

    result = loop.run("What is the balance?")

    assert result.error is None
    assert result.turns[1].tool_calls[0].ok
    assert result.turns[1].archived_count == 1
    assert backend.requests[-1]["previous_response_id"] is None
    disk = SessionStore.load(session.path)
    assert disk.notes.analysis_count == 1
    assert disk.workspace["read_history"] == [{"pages": "1"}]
    assert disk.tree[0]["page_findings"][0]["page_id"] == 1
    assert EVIDENCE in disk.tree[0]["page_findings"][0]["observation_summary"]


def test_search_snapshot_does_not_overwrite_disk_if_refresh_fails(session, monkeypatch):
    disk = SessionStore.load(session.path)
    disk.notes.add_analysis(**NOTE)
    disk.save()
    original_bytes = session.path.read_bytes()

    def fail_refresh():
        raise OSError("temporary state read failure")

    monkeypatch.setattr(session, "refresh_from_disk", fail_refresh)
    loop, _, _ = make_loop(session, [])
    loop._snapshot_recent_messages([{"role": "user", "content": "Follow-up"}])

    assert session.path.read_bytes() == original_bytes


def test_post_note_effects_wait_for_successful_state_refresh(session, monkeypatch):
    def fail_refresh():
        raise OSError("temporary state read failure")

    monkeypatch.setattr(session, "refresh_from_disk", fail_refresh)
    loop, backend, _ = make_loop(
        session, [[("read", {"pages": "1"})], [("note", NOTE)]], PostNoteHooks()
    )

    result = loop.run("What is the balance?")

    assert result.error is None
    assert result.turns[1].tool_calls[0].ok
    assert result.turns[1].archived_count == 0
    assert backend.requests[-1]["previous_response_id"] == "response-2"
    assert SessionStore.load(session.path).notes.analysis_count == 1
