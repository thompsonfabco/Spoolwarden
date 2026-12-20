"""X0393 on the Hub page, in a real headless browser: Send now sends exactly the corrections the card showed when it was
pressed, or nothing, and says Sent only when the reader has finished. The real routes, helper and command against the fake
local reader, as in test_hub_corrections.py."""
from __future__ import annotations

import base64
import hashlib

import pytest
from starlette.responses import JSONResponse
from test_hub_corrections import JPEG, _add, _drive_corr, _jobs, _reader, _rid
from test_hub_page_audit import hub_app  # noqa: F401
from test_hub_presets_ui import AsHttps, T, hub  # noqa: F401

from spoolwarden import config, intake_history, local_reader, reader_corrections

# a photo of 24 x 16, unlike the one the Hub keeps with the record
QUEUED = base64.b64decode("/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAFA3PEY8MlBGQUZaVVBfeMiCeG5uePWvuZHI////////////////////////////////////////////////////wAALCAAQABgBAREA/8QAFQABAQAAAAAAAAAAAAAAAAAAAAP/xAAUEAEAAAAAAAAAAAAAAAAAAAAA/9oACAEBAAA/AJgA/9k=")

# page script: what the card shows; `change` does the test's change at the reader while the page stands as it is
CARD = r"""
const capture = () => ({ ids: rows().map((li) => li.dataset.id), receipt: text(cardResult()), state: $("#set-corrections .result").dataset.state,
  count: text($("#set-corrections .corr__count")), empty: !!$("#set-corrections .empty"), send: footButton("send-corrections").getAttribute("aria-disabled") });
const change = async () => { if (!(await fetch("/_change", { method: "POST" })).ok) throw Error("the change failed"); };
"""

# page script: press Send now and wait for its question
ASK = r"""
out.before = capture();
footButton("send-corrections").click();
out.ask = dialogInfo(await until(dialog, "the question"));
"""

# page script: confirm, keep the refusal the dialog shows, close it and wait for the card
REFUSED = r"""
press("confirm");
const box = await until(() => text($("dialog[open] .result[data-code] .result__text")) && $("dialog[open] .result[data-code]"), "the refusal");
out.refusal = { code: box.dataset.code, text: text($(".result__text", box)) };
press("cancel"); await closed();
out.after = await until(() => { const now = capture(); return JSON.stringify(now.ids) !== JSON.stringify(out.before.ids) || now.send ? now : null; }, "the card read again");
"""

# page script: confirm and follow the result line to the end of the job
SENT = r"""
press("confirm"); await closed();
out.receipts = [];
await until(() => {
  const t = text(cardResult());
  if (t && t !== out.receipts.at(-1)) out.receipts.push(t);
  return t && !$("#set-corrections .result[data-state=run]");
}, "the end of the send");
out.after = capture();
"""


def _on_change(monkeypatch, change):
    """POST /_change on the test's own server runs `change` at the reader."""
    real = AsHttps.__call__

    async def call(self, scope, receive, send):
        if scope.get("path") == "/_change":
            change()
            return await JSONResponse({})(scope, receive, send)
        return await real(self, scope, receive, send)
    monkeypatch.setattr(AsHttps, "__call__", call)


def _ids(data):
    return [e["id"] for e in data["queue"]]


def test_a_correction_added_while_the_question_is_open_is_not_sent_and_stays(hub, fake_reader, monkeypatch, tmp_path):
    data = _reader(fake_reader, monkeypatch)
    shown = [_add(data, _rid(), note=f"item {i}") for i in range(2)]
    started = _jobs(monkeypatch, data)
    _on_change(monkeypatch, lambda: _add(data, _rid(), note="late"))
    page = _drive_corr(hub, tmp_path, CARD + ASK + "await change();" + SENT)
    assert page["before"]["ids"] == shown and page["ask"]["title"] == T("settings_corr_send_title", count=2)
    assert started == ["corrections_send"] and [e["id"] for e in data["sent"]] == shown
    assert page["receipts"] == [T("settings_corr_sending", count=2), T("settings_corr_sent", count=2)]
    assert page["after"]["ids"] == _ids(data) == ["fb-3"]


@pytest.mark.parametrize("case", ["replaced", "removed", "photo"])
def test_a_correction_that_changed_while_the_question_is_open_refuses_and_the_card_shows_the_new_list(hub, fake_reader, monkeypatch, tmp_path, case):
    data = _reader(fake_reader, monkeypatch)
    shown = [_add(data, _rid(), note=f"item {i}") for i in range(2)]
    started = _jobs(monkeypatch, data)

    def change():
        if case == "photo":                                  # under the same name, with nothing else changed
            data["queue"][0]["jpegs"] = [JPEG + b"another photo"]
            return
        data["queue"].pop(0)
        if case == "replaced":
            _add(data, _rid(), note="replacement")
    _on_change(monkeypatch, change)
    after = REFUSED if case != "photo" else REFUSED.replace("|| now.send ? now : null", "|| true ? now : null")
    page = _drive_corr(hub, tmp_path, CARD + ASK + "await change();" + after)
    assert page["before"]["ids"] == shown
    assert page["refusal"] == {"code": "changed", "text": reader_corrections.CHANGED}
    assert started == [] and data["submits"] == [] and data["sent"] == []
    assert page["after"]["ids"] == _ids(data)


def test_a_list_that_is_empty_by_now_refuses_and_the_card_says_so(hub, fake_reader, monkeypatch, tmp_path):
    data = _reader(fake_reader, monkeypatch)
    _add(data, _rid()), _add(data, _rid())
    started = _jobs(monkeypatch, data)
    _on_change(monkeypatch, data["queue"].clear)
    page = _drive_corr(hub, tmp_path, CARD + ASK + "await change();" + REFUSED)
    assert page["refusal"] == {"code": "empty", "text": reader_corrections.EMPTY} and started == [] and data["submits"] == []
    assert page["after"]["empty"] is True and page["after"]["ids"] == [] and page["after"]["send"] == "true"


def test_a_photo_replaced_after_the_hub_answered_fails_the_job_and_nothing_is_sent(hub, fake_reader, monkeypatch, tmp_path):
    data = _reader(fake_reader, monkeypatch)
    shown = [_add(data, _rid(), note=f"item {i}") for i in range(2)]
    started = _jobs(monkeypatch, data)                       # the job begins half a second after the answer
    _on_change(monkeypatch, lambda: data["queue"][0].update(jpegs=[JPEG + b"another photo"]))
    page = _drive_corr(hub, tmp_path, CARD + r"""
const real = window.fetch.bind(window);
window.fetch = async (...args) => { const r = await real(...args); if (r.url.endsWith("/corrections/send") && r.ok) await real("/_change", { method: "POST" }); return r; };
""" + ASK + SENT)
    assert started == ["corrections_send"] and data["sent"] == [] and _ids(data) == shown
    assert page["after"]["receipt"] == T("settings_corr_not_sent", reason=reader_corrections.CHANGED) and page["after"]["state"] == "bad"


def test_sharing_switched_off_by_another_page_while_the_question_is_open_refuses(hub, fake_reader, monkeypatch, tmp_path):
    data = _reader(fake_reader, monkeypatch)
    shown = [_add(data, _rid()), _add(data, _rid())]
    started = _jobs(monkeypatch, data)

    def off():
        cfg = config.load()
        cfg["label_reader"]["share_corrections"] = False
        config.save(cfg)
    _on_change(monkeypatch, off)
    page = _drive_corr(hub, tmp_path, CARD + ASK + r"""await change();
press("confirm");
const box = await until(() => text($("dialog[open] .result[data-code] .result__text")) && $("dialog[open] .result[data-code]"), "the refusal");
out.refusal = { code: box.dataset.code, text: text($(".result__text", box)) };
press("cancel"); await closed();
""")
    assert page["refusal"] == {"code": "sharing_off", "text": reader_corrections.SHARING_OFF}
    assert started == [] and data["submits"] == [] and _ids(data) == shown


@pytest.mark.parametrize("case", ["off", "old reader"])
def test_send_now_says_why_it_cannot_be_used(hub, fake_reader, monkeypatch, tmp_path, case):
    data = _reader(fake_reader, monkeypatch, saved=case != "off")
    _add(data, _rid())
    data["old_reader"] = case == "old reader"
    page = _drive_corr(hub, tmp_path, CARD + r"""
out.card = capture();
out.reasons = [...foot().querySelectorAll(".btn__reason")].map(text);
footButton("send-corrections").click();
await sleep(300);
out.asked = !!dialog();
""")
    assert page["card"]["send"] == "true" and page["asked"] is False
    assert page["reasons"] == [T("settings_corr_send_off" if case == "off" else "settings_corr_too_old")]


def test_the_page_says_sent_only_when_the_reader_has_finished(hub, fake_reader, monkeypatch, tmp_path):
    data = _reader(fake_reader, monkeypatch)
    _add(data, _rid()), _add(data, _rid())
    _jobs(monkeypatch, data)
    told = []

    def slow(d, state):
        d["submit_state"] = state
    data["after_submit"] = slow
    real = local_reader.feedback_submit

    def submit(cfg, selection):
        import threading
        threading.Timer(3, lambda: data.update(submit_state={**data["submit_state"], "state": "completed"})).start()
        got = real(cfg, selection, poll_interval=0.1)
        told.append(got["state"])
        return got
    monkeypatch.setattr(local_reader, "feedback_submit", submit)
    page = _drive_corr(hub, tmp_path, CARD + ASK + r"""
press("confirm"); await closed();
await until(() => text(cardResult()), "the sending line");
await sleep(1500);
out.during = capture();
""" + SENT.split("\n", 2)[2])
    assert page["during"]["receipt"] == T("settings_corr_sending", count=2) and told == ["completed"]
    assert page["after"]["receipt"] == T("settings_corr_sent", count=2) and page["after"]["empty"] is True


def test_a_reader_that_restarted_during_the_send_leaves_the_result_unknown(hub, fake_reader, monkeypatch, tmp_path):
    data = _reader(fake_reader, monkeypatch)
    shown = [_add(data, _rid())]
    _jobs(monkeypatch, data)

    def restarted(d, _state):
        d["queue"], d["sent"] = d["sent"] + d["queue"], []
        d["submit_state"] = {"api_version": "1.1", "send_id": "", "state": "idle"}
    data["after_submit"] = restarted
    page = _drive_corr(hub, tmp_path, CARD + ASK + SENT)
    assert page["after"]["receipt"] == T("settings_corr_send_unknown") and page["after"]["state"] == "warn"
    assert page["after"]["ids"] == _ids(data) == shown and len(data["submits"]) == 1


def test_the_result_line_stays_after_a_send_that_took_longer_than_the_page_keeps_a_read_fresh(hub, fake_reader, monkeypatch, tmp_path):
    data = _reader(fake_reader, monkeypatch)
    _add(data, _rid()), _add(data, _rid())
    _jobs(monkeypatch, data)
    page = _drive_corr(hub, tmp_path, CARD + r"""
const wrap = $("#set-corrections").closest(".settings__group");
wrap._readAt = 0;                                            // the group was read more than FRESH_MS ago, as after a send of 6 s
""" + ASK + SENT + r"""
out.first = text(cardResult());
await new Promise((done) => setTimeout(done, 2500));        // time for a quiet read of the group to draw the card anew
out.later = text(cardResult());
out.held = wrap._hold;
wrap.querySelector(".group__title, h2").dispatchEvent(new Event("click", { bubbles: true }));      // something else in the group, outside the card
out.released = wrap._hold;
""")
    assert page["first"] == T("settings_corr_sent", count=2) and page["later"] == page["first"] and page["held"] is True and page["released"] is False


def test_a_send_that_ends_after_the_page_stopped_waiting_clears_its_line_and_lets_the_group_be_read_again(hub, fake_reader, monkeypatch, tmp_path):
    """The page has said that the result is unknown; then the job ends after all. The group must not stay as it was at the send."""
    data = _reader(fake_reader, monkeypatch)
    shown = [_add(data, _rid())]
    _jobs(monkeypatch, data)
    _on_change(monkeypatch, data["queue"].clear)
    page = _drive_corr(hub, tmp_path, CARD + r"""
const wrap = $("#set-corrections").closest(".settings__group");
let end;
SW.configure({ waitJob: async () => ({ state: "unknown", text: "No result yet.", later: new Promise((done) => { end = done; }) }) });
""" + ASK + SENT + r"""
out.held = wrap._hold;
await change();                                              // what the late send did to the list
end({ state: "done" });
out.late = await until(() => { const now = capture(); return now.empty && !now.receipt ? now : null; }, "the list read again without the line");
out.released = wrap._hold;
""")
    assert page["after"]["receipt"] == "No result yet." and page["after"]["ids"] == shown and page["held"] is True
    assert page["late"]["ids"] == [] and page["released"] is False


# page script: the SHA-256 and the size of the photo an <img> shows
SHOWN = r"""
const shownPhoto = async (img) => {
  await until(() => img.complete && img.naturalWidth, "the photo");
  const hash = await crypto.subtle.digest("SHA-256", await (await fetch(img.src)).arrayBuffer());
  return { sha: [...new Uint8Array(hash)].map((b) => b.toString(16).padStart(2, "0")).join(""), size: [img.naturalWidth, img.naturalHeight] };
};
"""


def test_the_card_shows_the_photo_that_waits_at_the_reader_not_the_hubs(hub, fake_reader, monkeypatch, tmp_path):
    data = _reader(fake_reader, monkeypatch)
    assert intake_history.photo(_rid(), 1) not in (QUEUED, b"")          # the Hub's own photo of the record
    _add(data, _rid())
    _add(data, "zz-gone")                                    # a record the Hub no longer has: still shown before it is sent
    for entry in data["queue"]:
        entry["jpegs"] = [QUEUED, JPEG]
    _jobs(monkeypatch, data)
    page = _drive_corr(hub, tmp_path, CARD + SHOWN + r"""
out.card = [];
for (const li of rows()) out.card.push(await shownPhoto(li.querySelector(".thumb img")));
rows()[0].querySelector(".thumb").click();
const viewer = () => $("dialog[open] .recent__viewer-img");
out.viewer = [await shownPhoto(await until(viewer, "the viewer"))];
const first = viewer().src;
dialog().dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true }));
await until(() => viewer().src !== first, "the second photo");
out.viewer.push(await shownPhoto(viewer()));
dialog().close(); await closed();
""" + ASK + SENT)
    queued, kept = ({"sha": hashlib.sha256(photo).hexdigest(), "size": size} for photo, size in ((QUEUED, [24, 16]), (JPEG, [64, 48])))
    assert page["card"] == [queued, queued] and page["viewer"] == [queued, kept]
    assert [e["jpegs"] for e in data["sent"]] == [[QUEUED, JPEG]] * 2 and page["after"]["receipt"] == T("settings_corr_sent", count=2)


@pytest.mark.parametrize("case", ["file gone", "reader refuses", "not a photo", "second photo"])
def test_a_queued_photo_that_cannot_be_shown_keeps_send_off_and_the_card_says_so(hub, fake_reader, monkeypatch, tmp_path, case):
    data = _reader(fake_reader, monkeypatch)
    _add(data, _rid()), _add(data, _rid())
    bad = data["queue"][1]
    bad["jpegs"] = {"file gone": [None], "reader refuses": [JPEG], "not a photo": [b"not a photo"], "second photo": [JPEG, None]}[case]
    if case == "reader refuses":
        real = local_reader.feedback_image

        def image(cfg, eid, *rest):
            if eid == bad["id"]:
                raise local_reader.LocalReaderError("unreachable", "down")
            return real(cfg, eid, *rest)
        monkeypatch.setattr(local_reader, "feedback_image", image)
    page = _drive_corr(hub, tmp_path, CARD + r"""
out.card = capture();
out.reasons = [...foot().querySelectorAll(".btn__reason")].map(text);
out.failed = rows().map((li) => text(li.querySelector(".corr__photo-failed")));
footButton("send-corrections").click();
await sleep(300);
out.asked = !!dialog();
""")
    assert page["card"]["send"] == "true" and page["asked"] is False and page["reasons"] == [T("settings_corr_photo_failed")]
    assert [bool(text) for text in page["failed"]] == [False, True] and page["failed"][1] == T("photo_load_failed")

def test_the_card_shows_everything_that_is_sent(hub, fake_reader, monkeypatch, tmp_path):
    """The note, the values that were not changed and each photo, not only their number."""
    data = _reader(fake_reader, monkeypatch)
    _add(data, _rid(), note="MY PRIVATE NOTE")
    data["queue"][0].update(jpegs=[JPEG, QUEUED, JPEG], predicted={"vendor": "Polymakr", "material": "PLA", "net": 1000},
                            corrected={"vendor": "Polymaker", "material": "PLA", "net": 1000})
    page = _drive_corr(hub, tmp_path, CARD + SHOWN + r"""
const li = rows()[0];
out.changes = text(li.querySelector(".corr__changes"));
out.kept = text(li.querySelector(".corr__kept"));
out.rows = li.querySelectorAll(".changes__item").length;
out.photos = [];
for (const img of li.querySelectorAll(".thumb img")) out.photos.push(await shownPhoto(img));
out.count = text(li.querySelector(".thumb__count"));
const edge = li.getBoundingClientRect().right;
out.outside = [...li.querySelectorAll("*")].filter((el) => el.getBoundingClientRect().right > edge + 1).map((el) => el.className);
li.querySelectorAll(".thumb")[1].click();
out.viewer = (await shownPhoto(await until(() => $("dialog[open] .recent__viewer-img"), "the viewer"))).sha;
dialog().close(); await closed();
""" + ASK)
    shas = [hashlib.sha256(photo).hexdigest() for photo in (JPEG, QUEUED, JPEG)]
    assert [photo["sha"] for photo in page["photos"]] == shas and page["count"] == "3" and page["viewer"] == shas[1]
    assert page["rows"] == 1 and "PLA" in page["kept"] and "1000" in page["kept"] and "MY PRIVATE NOTE" in page["changes"] and page["outside"] == []
    assert page["ask"]["body"] == T("settings_corr_send_body")


def test_with_more_waiting_than_a_send_holds_the_card_says_what_to_do(hub, fake_reader, monkeypatch, tmp_path):
    data = _reader(fake_reader, monkeypatch)
    for _ in range(3):
        _add(data, _rid())
    monkeypatch.setattr(reader_corrections, "SEND_MAX", 2, raising=False)
    page = _drive_corr(hub, tmp_path, CARD + r"""
out.card = capture();
out.reasons = [...foot().querySelectorAll(".btn__reason")].map(text);
footButton("send-corrections").click();
await sleep(300);
out.asked = !!dialog();
""")
    assert page["card"]["send"] == "true" and page["asked"] is False and len(page["card"]["ids"]) == 3
    assert page["reasons"] == [T("settings_corr_too_many", limit=2, command="spoolwarden")]
