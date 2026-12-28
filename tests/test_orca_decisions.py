from __future__ import annotations

import copy

import pytest

from agent_os import decisions, orca
from agent_os.demo import BOT, YOU, _item, fake_orca, orca_items


def by_ref(found):
    return {d.ref: d for d in found}


def test_export_records_question_options_recommendation_answer_and_times(conn):
    d = by_ref(decisions.export(conn, fake_orca))["item-21-e2102"]
    assert d.question.startswith("Drop the unused")
    assert [o["label"] for o in d.options] == ["Drop it now", "Rename it first", "Keep it"]
    assert d.recommended == "Rename it first" and d.followed_recommendation is False
    assert (d.status, d.answer, d.picks) == ("answered", "Keep it", ["Keep it"])
    assert (d.asked_at, d.answered_at) == (
        "2026-12-19T10:00:00+00:00",
        "2026-12-19T10:20:00+00:00",
    )
    assert d.links == ["acme/api#60"]
    # A title edited after the answer must not leak into the record of the question.
    assert d.title == "Sessions table in acme/api"


def test_export_reads_every_page_and_only_reads(conn):
    calls = []

    def run(args):
        calls.append(args)
        return fake_orca(args)

    found = decisions.export(conn, run)
    assert {d.item for d in found} == {21, 22, 23}
    assert {tuple(c[:3]) for c in calls if c[:2] == ["bot", "item"]} == {
        ("bot", "item", "list"),
        ("bot", "item", "show"),
    }


def test_bots_on_a_paired_server_are_left_out(conn):
    assert {d.bot for d in decisions.export(conn, fake_orca)} == {"Builder"}
    with pytest.raises(orca.OrcaError, match="no bot named Paired on this computer"):
        decisions.export(conn, fake_orca, bots=["Paired"])


def test_two_part_question(conn):
    found = by_ref(decisions.export(conn, fake_orca))
    assert found["item-22-e2202"].picks == ["Today"]
    assert found["item-22-e2202-2"].picks == ["Blog", "Changelog"]


def test_reexport_updates_in_place_and_keeps_what_left_orca(conn):
    items = orca_items()

    def run(args):
        if args[:3] == ["bot", "item", "list"]:
            return {"items": [i["item"] for i in items]}
        if args[:3] == ["bot", "item", "show"]:
            return next(i for i in items if str(i["item"]["number"]) == args[3])
        return fake_orca(args)

    decisions.export(conn, run)
    answered = items[2]
    assert by_ref(decisions.recorded(conn))["item-23-e2302"].status == "open"
    answered["events"].append(
        {
            "id": "e2303",
            "kind": "commented",
            "actor": YOU,
            "data": {"text": "Close it", "answers": "e2302"},
            "at": answered["events"][-1]["at"] + 1000,
        }
    )
    answered["item"]["question"] = None
    decisions.export(conn, run)
    now = by_ref(decisions.recorded(conn))
    assert len(now) == 4 and now["item-23-e2302"].answer == "Close it"
    items.clear()
    assert decisions.export(conn, run) == []
    assert len(decisions.recorded(conn)) == 4


ASK = {"questions": [{"prompt": "Ship it?", "options": [{"label": "Yes"}, {"label": "No"}]}]}


def ask(*log, **kw):
    made = _item(30, "T", [("10:00", "commented", BOT, {"ask": copy.deepcopy(ASK)}), *log], **kw)
    return decisions.from_item(made["item"], made["events"])


def test_own_words_are_an_answer_without_a_pick():
    [d] = ask(("10:01", "commented", YOU, {"text": "Yes, but after lunch", "answers": "e3002"}))
    assert (d.status, d.picks, d.answer) == ("answered", [], "Yes, but after lunch")


def test_comment_that_answers_nothing_is_not_an_answer():
    [d] = ask(("10:01", "commented", YOU, {"text": "Yes"}), status="needs_you")
    assert (d.status, d.answer) == ("open", "")


def test_replaced_question_is_unanswered():
    first, second = ask(("11:00", "commented", BOT, {"ask": ASK}), status="needs_you")
    assert (first.status, second.status) == ("unanswered", "open")


def test_closed_item_leaves_its_question_unanswered():
    [d] = ask(status="canceled")
    assert d.status == "unanswered"


def test_question_without_options():
    made = _item(
        31,
        "T",
        [
            ("10:00", "commented", BOT, {"text": "What should the name be?"}),
            ("10:05", "commented", YOU, {"text": "Heron", "answers": "e3102"}),
        ],
    )
    [d] = decisions.from_item(made["item"], made["events"])
    assert (d.question, d.options, d.answer) == ("What should the name be?", [], "Heron")


def test_skipped_part_of_a_set():
    two = {"questions": [*ASK["questions"], {"prompt": "When, *roughly*?", "options": []}]}
    made = _item(
        32,
        "T",
        [
            ("10:00", "commented", BOT, {"ask": two}),
            (
                "10:05",
                "commented",
                YOU,
                {"text": "Ship it? → No", "answers": "e3202", "skipped": ["When, roughly?"]},
            ),
        ],
    )
    first, second = decisions.from_item(made["item"], made["events"])
    assert (first.status, first.picks) == ("answered", ["No"])
    assert (second.status, second.answer) == ("skipped", "")


def test_later_answer_wins():
    [d] = ask(
        ("10:01", "commented", YOU, {"text": "Yes", "answers": "e3002"}),
        ("10:09", "commented", YOU, {"text": "No", "answers": "e3002"}),
    )
    assert d.picks == ["No"] and d.answered_at.endswith("10:09:00+00:00")


def test_unknown_bot_is_an_error(conn):
    with pytest.raises(orca.OrcaError, match="no bot named Nobody"):
        decisions.export(conn, fake_orca, bots=["Nobody"])
