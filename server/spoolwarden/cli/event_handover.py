"""The command line's hand-over of its events to the running Hub.

`sudo spoolwarden ...` runs most commands as the service user (install/spoolwarden-cli.sh). That user may not write
the event store as the command line: the database lets only the root helper write the actor `cli`, and the file store
belongs to the Hub. So the sink of such a run (`HandoverSink`) keeps each event the command reports and, when the command
ends, posts them to the Hub's `POST api/events/cli` through the command line's own pairing (`context._server_api`). The
Hub records them under that paired device and shows "command line" as the origin.

Nothing is silent: when the Hub does not answer, refuses, or an event is of a kind the command line may not hand over, the
command prints what is missing (the change itself has been made or refused as before, and is not repeated). The rest of
the run is not changed: the exit code stays the command's own."""
from __future__ import annotations

import logging

from .. import event_kinds, event_sink, events, hub_jobs, output
from ..station.page import catalogue_text

log = logging.getLogger(__name__)  # keeps the technical cause out of the notice the owner reads

PATH = "/api/events/cli"       # the Hub's route for it
BATCH = 100                    # events per call (the Hub takes 500)


class HandoverSink(event_sink.NullSink):
    """The sink of a command line run as the service user: keeps what the command reports until `send`."""

    def __init__(self):
        self.items: list[dict] = []        # the events to hand over, in order
        self.unlisted: list[str] = []      # kinds the command line may not hand over (named in the notice, never dropped silently)

    def write(self, kind, subject, actor=None, data=None, **kw):
        if kind not in event_kinds.CLI_HANDOVER_KINDS:
            self.unlisted.append(str(kind))
            return None
        if isinstance(subject, str):
            subject = {"type": subject}
        at = events._utc(kw.get("now")).strftime("%Y-%m-%dT%H:%M:%SZ")      # made when the change is made
        origin = actor if isinstance(actor, dict) else {}
        self.items.append({"kind": kind, "at": at, "subject": subject or {"type": "hub"}, "data": data or {},
                           "actor": {"type": str(origin.get("type") or "cli")}})
        return None

    def send(self, api) -> str:
        """Post everything kept to the Hub through `api` (the paired client, or None when the Hub does not answer). The reason it
        did not all arrive, or "" when it did (or there was nothing). Unlisted kinds are never posted (`_say_unlisted`)."""
        return self._post(api) if self.items else ""

    def send_to_job_socket(self) -> str | None:
        """For a run without the master key in ENTERPRISE_PG (the daily catalog job), which cannot pair: the catalog
        events through the Hub's job socket. None when this is no such run or the socket is not there (the usual way is
        tried then); else as `send`."""
        from .. import datastore_mode, library
        if not self.items or any(i["kind"] != "catalog.changed" for i in self.items):
            return None
        if datastore_mode.read_mode().mode != datastore_mode.ENTERPRISE_PG or library.key_here():
            return None
        try:
            reply = hub_jobs.ask({"op": hub_jobs.EVENTS, "events": self.items})
        except hub_jobs.Unanswered:      # the Hub has them: posting them again could record them twice
            raise
        except hub_jobs.Unreachable:
            return None
        ids = reply.get("ids")
        if reply.get("ok") is True and isinstance(ids, list) and len(ids) == len(self.items):
            return ""
        return catalogue_text("cli_events_reason_refused", "the Hub refused them ({detail})",
                              detail=str(reply.get("why") or "no confirmation")[:200])

    def _post(self, api) -> str:
        from ..web.slots import SlotError      # only when the Hub answered: the command line runs without the web extra

        if api is None:
            return catalogue_text("cli_events_reason_down", "the Hub is not running or does not answer")
        for start in range(0, len(self.items), BATCH):
            chunk = self.items[start:start + BATCH]
            try:
                reply = api.post(PATH, {"events": chunk})
            except SlotError as e:
                if e.http is None or e.code in ("unreachable", "unpaired"):
                    return catalogue_text("cli_events_reason_down", "the Hub is not running or does not answer")
                return catalogue_text("cli_events_reason_refused", "the Hub refused them ({detail})", detail=str(e)[:200])
            ids = reply.get("ids") if isinstance(reply, dict) else None
            if not isinstance(reply, dict) or reply.get("ok") is not True or not isinstance(ids, list) or len(ids) != len(chunk):
                return catalogue_text("cli_events_reason_refused", "the Hub refused them ({detail})",
                                      detail="no confirmation")
        return ""


def finish(sink: HandoverSink, api_factory) -> None:
    """End of a run: hand over, and say so when it did not all arrive. Never raises (the command has done its work)."""
    try:
        if not sink.items and not sink.unlisted:
            return
        reason = sink.send_to_job_socket()
        if reason is None:
            reason = sink.send(api_factory()) if sink.items else ""
    except hub_jobs.Unanswered:
        _say_unconfirmed(len(sink.items))
        return
    except Exception as e:  # noqa: BLE001 - the notice is the point; a failure here must not hide the command's own result
        log.warning("command line events not handed over: %s", type(e).__name__)
        if type(e).__name__ == "SecretsError":      # the Hub answered: it is this command that has no key
            reason = catalogue_text("cli_events_reason_key", "this command could not read the Hub's key ({detail})",
                                    detail=str(e)[:200])
        else:
            reason = catalogue_text("cli_events_reason_down", "the Hub is not running or does not answer")
    if reason:
        count = len(sink.items)
        # a warning on standard error that `--quiet` does not drop and that is not the command's error (its exit code stays)
        output.err("Warning: " + catalogue_text("cli_events_not_recorded",
                                                "the change was made, but {count} event log entries were not recorded: {reason}",
                                                count=str(count), reason=reason))
        output.err("Fix: " + catalogue_text("cli_events_not_recorded_fix",
                                            "check that the Hub is running (sudo {command} status); the command is not repeated, so the entries stay missing"))
    _say_unlisted(sink.unlisted)


def _say_unlisted(unlisted: list[str]) -> None:
    """Name the events the command line may not hand over. The Hub may well be running, so no advice to check it: the one
    advice given is for an unpairing, which the Hub's own web page records."""
    security = sorted({kind for kind in unlisted if event_kinds.is_security(kind)})
    other = sorted(set(unlisted) - set(security))
    if security:
        output.err("Warning: " + catalogue_text("cli_events_security_not_recorded",
                                                "the change was made, but this security event is not in the log: {kinds}",
                                                kinds=", ".join(security)))
    if security == ["device.removed"]:
        output.err("Fix: " + catalogue_text("cli_events_unpair_fix",
                                            "to have an unpairing in the log, unpair devices on the Hub's web page"))
    if other:
        output.err("Warning: " + catalogue_text("cli_events_unlisted_not_recorded",
                                                "the change was made, but this event is not in the log: {kinds}",
                                                kinds=", ".join(other)))


def _say_unconfirmed(count: int) -> None:
    """The Hub got the entries and did not answer: whether it records them is not known."""
    output.err("Warning: " + catalogue_text("cli_events_unconfirmed",
                                            "the change was made, but the Hub did not answer in time about {count} event log entries: they may or may not be recorded",
                                            count=str(count)))
    output.err("Fix: " + catalogue_text("cli_events_unconfirmed_fix",
                                        "look later with sudo {command} events; the command is not repeated"))
