"""X0393: the Hub sends exactly the corrections that were reviewed, or nothing, and reports a send as sent only on the
reader's own word. The routes, the helper and the command against the fake reader (fakes/local_reader_fake.py)."""
from __future__ import annotations

import json
import os

import pytest
from test_reader_corrections import B, JPEG, add, env, hub, seen  # noqa: F401  (env and hub are fixtures)
from test_setup_page import post

from spoolwarden import cli, config, local_reader, output, reader_corrections
from spoolwarden.cli import intake_corrections
from spoolwarden.helper import _jobs as helper_jobs

SEND = "label-reader/corrections/send"       # the page's route behind Send now


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    """No test waits a minute for a reader that stays silent, or a second between two looks at a send."""
    monkeypatch.setattr(local_reader, "SUBMIT_LOST", 0.3, raising=False)
    real = local_reader.feedback_submit
    monkeypatch.setattr(local_reader, "feedback_submit", lambda cfg, selection: real(cfg, selection, poll_interval=0.02))


def ids(data) -> list[str]:
    return [e["id"] for e in data["queue"]]


def sharing(on: bool) -> None:
    cfg = config.load()
    cfg["label_reader"]["share_corrections"] = on
    config.save(cfg)


def job(capsys) -> tuple[int, str]:
    """Run the job the route started: (exit code, what it wrote, on one line)."""
    capsys.readouterr()
    code = intake_corrections.cmd_local_intake_corrections_send(pending=True)
    out = capsys.readouterr()
    return code, " ".join((out.out + out.err).split())


def refused(r, code, data, started, kept) -> None:
    assert r.status_code == 409 and r.json()["code"] == code, r.text
    assert started == [] and data["submits"] == [] and data["sent"] == [] and ids(data) == kept
    assert not (config.paths().etc / "corrections-send.xml").exists()


def test_a_correction_added_after_the_review_is_not_sent_and_stays(hub, capsys):
    c, data, started = hub
    a, b = add(data, "r1"), add(data, "r2")
    shown = seen(c)
    late = add(data, "r3")                                   # between the look and Send
    r = post(c, SEND, shown)
    assert r.status_code == 200 and r.json()["count"] == 2 and started == ["corrections_send"]
    later = add(data, "r4")                                  # between Send and the job
    code, said = job(capsys)
    assert code == 0 and "Sent 2 corrections. Thank you." in said
    assert [e["id"] for e in data["sent"]] == [a, b] and ids(data) == [late, later]


def change_photo(data):
    data["queue"][0]["jpegs"] = [JPEG + b"another photo"]


def change_value(data):
    data["queue"][0]["corrected"] = {"vendor": "SUNLU"}


def replace(data):
    data["queue"].pop(0)
    add(data, "r1", brand="SUNLU")


def remove(data):
    data["queue"].pop(0)


@pytest.mark.parametrize("change", [change_photo, change_value, replace, remove])
def test_a_reviewed_correction_that_changed_sends_nothing(hub, capsys, change):
    c, data, started = hub
    add(data, "r1"), add(data, "r2"), add(data, "r3")
    shown = seen(c)
    change(data)
    refused(post(c, SEND, shown), "changed", data, started, ids(data))
    # the same change after the Hub took the request: the job refuses
    shown = seen(c)
    assert post(c, SEND, shown).status_code == 200
    change_photo(data) if change is change_value else change_value(data) if change is change_photo else change(data)
    left = ids(data)
    code, said = job(capsys)
    assert code == output.FAILED and reader_corrections.CHANGED in said
    assert data["sent"] == [] and ids(data) == left


def test_the_reader_checks_again_when_a_photo_changes_after_the_hubs_last_look(hub):
    _, data, _ = hub
    add(data, "r1")
    entries = reader_corrections.waiting(config.load())["entries"]
    change_photo(data)
    with pytest.raises(reader_corrections.CorrectionsError) as e:
        reader_corrections.send(config.load(), entries)
    assert (e.value.status, e.value.code) == (409, "changed") and data["sent"] == [] and len(data["queue"]) == 1


def test_a_page_that_names_nothing_sends_nothing(hub):
    """A page of the release before, still open after the update."""
    c, data, started = hub
    kept = [add(data, "r1"), add(data, "r2")]
    shown = seen(c)
    for body in ({}, {"ids": kept}, {"review": shown["review"]}, {"ids": "all", "review": shown["review"]}):
        refused(post(c, SEND, body), "no_review", data, started, kept)
    # the helper's own job list: no start without a selection either
    r = post(c, "job", {"name": "corrections_send"})
    assert r.status_code in (400, 409) and started == []


def test_one_page_sends_what_another_page_already_sent(hub, capsys):
    c, data, started = hub
    add(data, "r1")
    first, second = seen(c), seen(c)
    assert post(c, SEND, first).status_code == 200 and job(capsys)[0] == 0
    late = add(data, "r2")
    started.clear()
    data["submits"].clear(), data["sent"].clear()
    refused(post(c, SEND, second), "changed", data, started, [late])


def test_with_sharing_off_send_is_refused_with_409(hub, capsys):
    c, data, started = hub
    kept = [add(data, "r1")]
    shown = seen(c)
    sharing(False)
    refused(post(c, SEND, shown), "sharing_off", data, started, kept)
    assert cli.main(["label-reader", "corrections", "send", "--reviewed", shown["review"]]) == output.FAILED
    assert reader_corrections.SHARING_OFF in " ".join(capsys.readouterr().err.split()) and data["submits"] == []


def test_sharing_switched_off_after_send_was_pressed_stops_the_job(hub, capsys):
    c, data, _ = hub
    kept = [add(data, "r1")]
    assert post(c, SEND, seen(c)).status_code == 200
    sharing(False)
    code, said = job(capsys)
    assert code == output.FAILED and reader_corrections.SHARING_OFF in said and data["submits"] == [] and ids(data) == kept


def test_sharing_switched_off_just_before_the_reader_is_asked_stops_the_send(hub):
    _, data, _ = hub
    add(data, "r1")
    cfg = config.load()
    entries = reader_corrections.waiting(cfg)["entries"]
    sharing(False)                                           # `cfg` still says on
    with pytest.raises(reader_corrections.CorrectionsError) as e:
        reader_corrections.send(cfg, entries)
    assert e.value.code == "sharing_off" and data["submits"] == []


def restarted(data, _state):
    """The reader restarted (sharing was switched off at the command line, or it crashed): it has no record of the send."""
    data["queue"], data["sent"] = data["sent"] + data["queue"], []
    data["submit_state"] = {"api_version": "1.1", "send_id": "", "state": "idle"}


def reply_lost_by_recipient(data, state):
    data["queue"], data["sent"] = data["sent"] + data["queue"], []
    data["submit_state"] = {**state, "state": "failed", "error": "The read operation timed out", "error_code": "upload_unknown"}


def never_finishes(data, state):
    data["submit_state"] = {**state, "state": "finishing"}


def failed_without_a_known_code(data, state):
    data["submit_state"] = {**state, "state": "failed", "error": "HTTP 504", "error_code": "other"}


@pytest.mark.parametrize("happens", [restarted, reply_lost_by_recipient, never_finishes, failed_without_a_known_code])
def test_a_send_without_a_confirmed_end_is_unknown_never_sent(hub, capsys, happens):
    c, data, _ = hub
    add(data, "r1")
    data["after_submit"] = happens
    assert post(c, SEND, seen(c)).status_code == 200
    code, said = job(capsys)
    assert code == output.FAILED and reader_corrections.UNKNOWN in said and "Sent 1" not in said
    assert len(data["submits"]) == 1                         # never asked again by itself


def test_a_lost_answer_to_the_request_is_followed_up_not_repeated(hub, capsys):
    c, data, _ = hub
    a = add(data, "r1")
    data["after_submit"] = lambda _data, _state: b""
    assert post(c, SEND, seen(c)).status_code == 200
    code, said = job(capsys)
    assert code == 0 and "Sent 1 correction. Thank you." in said
    assert len(data["submits"]) == 1 and [e["id"] for e in data["sent"]] == [a]


def test_a_reader_that_goes_silent_during_the_send_is_unknown(hub, capsys):
    c, data, _ = hub
    add(data, "r1")

    def silent(d, state):
        d["submit_state"] = state
        d["errors"] += [(503, "starting", None)] * 100
    data["after_submit"] = silent
    assert post(c, SEND, seen(c)).status_code == 200
    code, said = job(capsys)
    assert code == output.FAILED and reader_corrections.UNKNOWN in said


def test_the_count_told_is_the_readers_and_comes_only_when_it_has_finished(hub, capsys):
    c, data, _ = hub
    add(data, "r1"), add(data, "r2")
    looks = []

    def slow(d, state):
        d["submit_state"] = state
        looks.append(state["state"])
    data["after_submit"] = slow
    real = local_reader._request

    def request(url, **kw):
        if url.endswith("/submit") and kw.get("body") is None:
            looks.append(data["submit_state"]["state"])
            if len(looks) == 4:
                data["submit_state"] = {**data["submit_state"], "state": "completed", "submitted_count": 2}
        return real(url, **kw)
    local_reader._request = request
    try:
        assert post(c, SEND, seen(c)).status_code == 200
        code, said = job(capsys)
    finally:
        local_reader._request = real
    assert code == 0 and looks == ["running"] * 4 and "Sent 2 corrections. Thank you." in said


def test_an_older_reader_never_sends_its_whole_queue(hub, capsys):
    c, data, started = hub
    kept = [add(data, "r1"), add(data, "r2")]
    data["old_reader"] = True
    shown = seen(c)
    assert shown == {"ids": kept, "review": None}
    refused(post(c, SEND, shown), "no_review", data, started, kept)
    refused(post(c, SEND, {"ids": kept, "review": "0" * 32}), "too_old", data, started, kept)
    assert cli.main(["label-reader", "corrections", "send", "--reviewed", "0" * 32]) == output.FAILED
    assert reader_corrections.TOO_OLD in " ".join(capsys.readouterr().err.split()) and data["submits"] == []


def test_a_reader_put_back_to_an_older_release_during_the_send_refuses(hub):
    """The digests were read from a new reader; the one that gets the send has no such call (404)."""
    _, data, _ = hub
    kept = [add(data, "r1")]
    entries = reader_corrections.waiting(config.load())["entries"]
    data["old_reader"] = True
    with pytest.raises(reader_corrections.CorrectionsError) as e:
        reader_corrections.send(config.load(), entries)
    assert (e.value.status, e.value.code) == (409, "too_old") and data["sent"] == [] and ids(data) == kept


def test_the_package_of_a_reviewed_list_is_refused_once_the_list_changed(hub):
    c, data, _ = hub
    add(data, "r1")
    review = seen(c)["review"]
    assert c.get(f"{B}/package?review={review}").status_code == 200
    add(data, "r2")
    r = c.get(f"{B}/package?review={review}")
    assert r.status_code == 409 and r.json()["code"] == "changed"


def test_the_selection_left_for_the_job_is_private_taken_once_and_not_old(hub, capsys, monkeypatch):
    c, data, _ = hub
    add(data, "r1")
    shown = seen(c)
    path = config.paths().etc / "corrections-send.xml"
    assert post(c, SEND, shown).status_code == 200
    if os.name == "posix":      # Windows has no such modes: every file there reads as 0o666
        assert path.stat().st_mode & 0o777 == 0o600
    assert reader_corrections.take_pending() == (shown["ids"], shown["review"]) and not path.exists()
    code, said = job(capsys)                                 # nothing left: the job on its own sends nothing
    assert code == output.FAILED and reader_corrections.NO_REVIEW in said
    reader_corrections.leave_pending(shown["ids"], shown["review"])
    now = reader_corrections.time.time()
    monkeypatch.setattr(reader_corrections.time, "time", lambda: now + reader_corrections.PENDING_MAX_AGE + 5)
    code, said = job(capsys)
    assert code == output.FAILED and reader_corrections.NO_REVIEW in said and data["submits"] == [] and not path.exists()


def test_a_job_that_does_not_start_leaves_no_selection(hub, monkeypatch):
    from spoolwarden.helper.protocol import Refused
    c, data, _ = hub
    add(data, "r1")

    def no_start(name, why="", checked=False):
        raise Refused(500, "the job did not start")
    monkeypatch.setattr(helper_jobs, "_start_job", no_start)
    assert post(c, SEND, seen(c)).status_code == 500
    assert not (config.paths().etc / "corrections-send.xml").exists()


# ---------- the command line ----------

def test_the_command_shows_the_list_and_sends_exactly_that_after_a_yes(hub, capsys, monkeypatch):
    _, data, _ = hub
    a = add(data, "r1")
    asked = []

    def answer(question):
        asked.append((question, capsys.readouterr().out))
        add(data, "r2")                                      # added while the question is open
        return None
    monkeypatch.setattr(output, "terminal", lambda: True)
    monkeypatch.setattr(output, "confirm", answer)
    assert cli.main(["label-reader", "corrections", "send"]) == 0
    ((question, shown),) = asked
    assert question == "Send this correction with the photos?" and a in shown and "Polymaker" in shown
    assert "Sent 1 correction. Thank you." in capsys.readouterr().out
    assert [e["id"] for e in data["sent"]] == [a] and len(data["queue"]) == 1
    monkeypatch.setattr(output, "confirm", lambda question: output.USAGE)      # a no
    assert cli.main(["label-reader", "corrections", "send"]) == output.USAGE and len(data["submits"]) == 1


def test_without_a_terminal_the_command_needs_the_code_of_the_list(hub, capsys):
    _, data, _ = hub
    a = add(data, "r1")
    assert cli.main(["label-reader", "corrections", "send"]) == output.USAGE
    assert reader_corrections.NO_REVIEW in " ".join(capsys.readouterr().err.split()) and data["submits"] == []
    assert cli.main(["--json", "label-reader", "corrections", "list"]) == 0
    review = json.loads(capsys.readouterr().out)["review"]
    assert cli.main(["label-reader", "corrections", "list"]) == 0
    assert f"--reviewed {review}" in " ".join(capsys.readouterr().out.split())
    add(data, "r2")
    assert cli.main(["label-reader", "corrections", "send", "--reviewed", review]) == output.FAILED
    assert reader_corrections.CHANGED in " ".join(capsys.readouterr().err.split()) and data["submits"] == []
    data["queue"].pop()
    assert cli.main(["label-reader", "corrections", "send", "--reviewed", review]) == 0
    assert [e["id"] for e in data["sent"]] == [a]


def test_the_command_shows_everything_that_is_sent(hub, capsys, monkeypatch):
    """The note, the number of photos and what was read go along too, so `list` (which gives the code) and `send` show them."""
    _, data, _ = hub
    a = add(data, "r1")
    data["queue"][0].update(note="MY PRIVATE\nNOTE\x1b[2J", jpegs=[JPEG] * 3, predicted={"vendor": "Polymakr"}, source="cloud")
    shown = []

    def answer(_question):
        shown.append(capsys.readouterr().out)
        return None
    assert cli.main(["label-reader", "corrections", "list"]) == 0
    shown.append(capsys.readouterr().out)
    monkeypatch.setattr(output, "terminal", lambda: True)
    monkeypatch.setattr(output, "confirm", answer)
    assert cli.main(["label-reader", "corrections", "send"]) == 0
    assert len(shown) == 2
    for text in shown:
        assert "\x1b" not in text
        text = " ".join(text.split())
        assert "Note: MY PRIVATE NOTE" in text and "Photos: 3" in text and "Read by Cloud (Claude): vendor: Polymakr" in text
        assert a in text and "public key" in text
    assert data["sent"][0]["note"].startswith("MY PRIVATE")


@pytest.mark.parametrize("field, value", [("note", "another note"), ("predicted", {"vendor": "x"}), ("corrected", {"vendor": "x"}),
                                          ("photo_digests", [])])
def test_the_code_covers_each_part_that_is_shown(hub, field, value):
    """By itself, also when a reader gives the same digest for it."""
    c, data, _ = hub
    add(data, "r1")
    entries = c.get(B).json()["entries"]
    assert reader_corrections.review_code(entries) != reader_corrections.review_code([{**entries[0], field: value}])


# ---------- more than one send holds ----------

def test_more_corrections_than_a_send_holds_are_refused_with_what_to_do(hub, capsys):
    c, data, started = hub
    add(data, "r1")
    data["queue"] += [{**data["queue"][0], "id": f"fb-{n}", "record": f"r{n}"} for n in range(2, 502)]
    shown, kept = seen(c), ids(data)
    assert len(kept) == 501 and c.get(B).json()["send_max"] == 500
    refused(post(c, SEND, shown), "too_many", data, started, kept)
    text = post(c, SEND, shown).json()["error"]
    assert "at most 500" in text and "Nothing was sent" in text and "sudo spoolwarden label-reader corrections send" in text
    # what the text names: the command sends them all, and the page sends 500
    last = data["queue"].pop()
    assert post(c, SEND, seen(c)).status_code == 200 and started == ["corrections_send"]
    reader_corrections.drop_pending()
    data["queue"].append(last)
    assert cli.main(["label-reader", "corrections", "send", "--reviewed", shown["review"]]) == 0
    assert "Sent 501 corrections." in capsys.readouterr().out and len(data["sent"]) == 501


def test_a_correction_that_is_being_sent_is_not_removed_and_the_hub_says_why(hub):
    c, data, _ = hub
    a = add(data, "r1")
    data["errors"].append((409, "send_running", None))
    r = post(c, f"label-reader/corrections/{a}/remove", {})
    assert (r.status_code, r.json()["code"], r.json()["error"]) == (409, "send_running", reader_corrections.SEND_RUNNING)
    assert ids(data) == [a]


# ---------- the queued photo ----------

def photo_url(entry: dict, number: int = 1) -> str:
    return f"{B}/{entry['id']}/photos/{number}?digest={entry['photo_digests'][number - 1]}"


def test_the_photo_route_gives_the_queued_bytes_only_while_they_are_the_listed_ones(hub, caplog):
    c, data, _ = hub
    add(data, "r1")
    data["queue"][0]["jpegs"] = [JPEG, JPEG + b"second"]
    (entry,) = c.get(B).json()["entries"]
    assert [c.get(photo_url(entry, n)).content for n in (1, 2)] == [JPEG, JPEG + b"second"]
    r = c.get(photo_url(entry))
    assert r.headers["content-type"] == "image/jpeg" and r.headers["cache-control"] == "no-store"
    assert r.headers["x-content-type-options"] == "nosniff"
    change_photo(data)                                       # between the list and the look at the photo
    for url in (photo_url(entry), photo_url(entry).partition("?")[0]):
        r = c.get(url)
        assert r.status_code == 409 and r.json()["code"] == "changed"
    for number in (0, 9):
        assert c.get(f"{B}/{entry['id']}/photos/{number}?digest=x").status_code == 404
    assert "xxxxxxxx" not in caplog.text


def test_the_photo_route_has_the_checks_of_the_list(hub):
    c, data, _ = hub
    add(data, "r1")
    (entry,) = c.get(B).json()["entries"]
    cfg = config.load()
    cfg["modules"]["local_intake"] = False
    config.save(cfg)
    for url in (B, photo_url(entry)):
        r = c.get(url)
        assert r.status_code == 409 and r.json()["code"] == "no_reader"
        assert c.get(url, headers={"Host": "evil.example"}).status_code == c.get(B, headers={"Host": "evil.example"}).status_code != 409


def test_a_photo_over_the_size_limit_is_not_passed_on(hub, monkeypatch):
    c, data, _ = hub
    add(data, "r1")
    (entry,) = c.get(B).json()["entries"]
    monkeypatch.setattr(local_reader.feedback_image, "__defaults__", (0, 10))
    r = c.get(photo_url(entry))
    assert r.status_code == 413 and r.json()["code"] == "too_large"


def test_a_photo_that_is_gone_sends_nothing(hub):
    c, data, started = hub
    kept = [add(data, "r1"), add(data, "r2")]
    data["queue"][0]["jpegs"] = [None]
    refused(post(c, SEND, seen(c)), "photo_gone", data, started, kept)
