"""Interactive settings menu (``_ConfigMenu``) for ``spoolwarden config``."""
from __future__ import annotations

import copy

from .. import alerts, alerts_api, config, datastore_mode, datastore_status, library, locations_cli, menu_ui, modules, moved_store, output, security_limits, spools_cli, storage, storage_api, voice_cli
from ..bridge import registry
from ..core.constants import Timeouts
from ..spoolman import Spoolman, SpoolmanError
from . import config_security, context
from .cmd_station import _speaker_count
from .common import KEY_FILE, WEB_PASSPHRASE, GroupMissing, _Ended, _Remove, _Sentence, _changes_word, _cli_text, _lower_first
from .intake_corrections import _guard_corrections
from .config_items import (
    _APPLY_KEYS,
    _GROUP_ITEMS,
    _has_readers,
    _GROUPS,
    _ITEMS,
    FEATURES_ROW,
    _Item,
    _alert_value,
    _check_general,
    _general_value,
    _group_note,
    _history_hint,
    _item_note,
    _set_path,
)
from .config_save import _ConfigSaveMixin
from .modules_menu import _features_screen


class _ConfigMenu(_ConfigSaveMixin):
    """The Hub's settings, changed in a list of groups, collected, then saved together."""

    def __init__(self, cfg: dict, ui):
        self.cfg = cfg
        self.ui = ui
        self.staged: dict[str, object] = {}
        self.rc = 0
        self.embedded = False
        self.sm_factory = None
        self.final: list[str] = []
        self._voice_asked = False
        self._voice: dict | None = None
        self._storage = None
        self._delete_waiting = False

    def stored(self, it: _Item, cfg: dict | None = None):
        if it.kind == "storage":
            return self.storage_editor().base
        if it.alert:
            return _alert_value(alerts.load(), it.alert)
        if it.voice:
            return (self.voice_view() or {}).get(it.voice)
        if it.security:
            return config_security.stored(it, self.cfg if cfg is None else cfg)
        return _general_value(self.cfg if cfg is None else cfg, it.key)

    def voice_view(self) -> dict | None:
        if not self._voice_asked:
            self._voice_asked, self._voice = True, voice_cli.view(context._server_api)
        return self._voice

    def storage_editor(self):
        if self._storage is None:
            self._storage = locations_cli.StorageEditor(self, self.sm_factory)
        return self._storage

    def ended(self) -> Exception:
        return _Ended()

    def value(self, it: _Item):
        return self.staged[it.id] if it.id in self.staged else self.stored(it)

    def show(self, it: _Item, value) -> str:
        if it.kind == "secret":
            return "will be removed" if value is _Remove else "new value, not saved yet" if value else ""
        if it.security and not config_security.known(it, value):
            return config_security.words("unknown")
        if it.kind == "choice":
            return dict(it.choices).get(value, str(value))
        if it.kind == "bool":
            return "on" if value else "off"
        if it.kind == "list":
            return (", " if it.sep == "," else " ").join(value or [])
        if value is None or value == "":
            return "not set" if it.id in ("public", "station", "spoolman", "hosts") else ""
        if it.keep_spaces and (str(value) != str(value).strip()):
            return f'"{value}"'
        return str(value)

    def row_value(self, it: _Item) -> str:
        if it.kind == "secret":
            gone = self.staged.get(it.id) is _Remove
            try:
                text = "set" if self.is_set(it) else "not set"
            except datastore_mode.DatastoreRefused as exc:
                fields = datastore_status.refusal_fields(exc)
                return f"{fields['message']} ({exc.reason}). {fields['action']}"
            except moved_store.Unreachable:
                return "not read: the database does not answer"
            return text + ("  (will be removed)" if gone else "  (not saved)" if it.id in self.staged else "")
        v = self.value(it)
        if self.printers_only(it):
            return _cli_text("settings_security_public_printers_only")
        if it.security and (state := config_security.state(it, v, self.cfg)) != "ok":
            return config_security.words(state)
        text = self.show(it, v)
        if it.id in self.staged and it.kind != "secret":
            text += "  (not saved" + ("; restarts the Hub" if it.restarts else "") + ")"
        return text

    def check(self, it: _Item, raw: str):
        from .. import helper, local_reader

        label = _lower_first(it.label)
        text = raw if it.keep_spaces else raw.strip()
        try:
            if it.id == "spoolman":
                if modules.check_setting("spoolman_url", text):
                    raise _Sentence("give the address of the Spoolman to use, on another machine, e.g. http://spoolman.example:7912.")
                return text.rstrip("/")
            if it.id == "public":
                if modules.check_setting("web.public_url", text):
                    raise _Sentence("the public address must start with https://, e.g. https://hub.example/filament.")
                return text.rstrip("/")
            if it.id == "station":
                if text == "-":
                    return None
                if helper.station_url_error(text):
                    raise _Sentence("give the Weigh Station's address, e.g. http://station.local:5003.")
                return text.rstrip("/")
            if it.id == "address":
                err = local_reader.check_url(text)
                if err:
                    raise _Sentence(f"the {label} is not usable: {err.rstrip('.')}.")
            if it.alert and it.kind == "int":
                try:
                    return alerts_api.whole(text, it.low, it.high)
                except alerts_api.AlertsRefused as e:
                    raise _Sentence(str(e)) from None
            if it.voice and it.kind == "int":
                try:
                    return voice_cli.check(it.voice, int(text), self.voice_view() or {})
                except voice_cli.VoiceRefused as e:
                    raise _Sentence(str(e)) from None
            if it.kind == "int":
                return _check_general(it, int(text))
            if it.kind == "list":
                split = text.replace(",", " ").split() if it.sep == " " else text.split(",")
                return _check_general(it, [x.strip() for x in split if x.strip()])
            return _check_general(it, text)
        except _Sentence:
            raise
        except ValueError as e:
            if it.kind == "int":
                raise _Sentence(f"the {label} is a whole number, {it.words}.") from None
            raise _Sentence(f"the {label} {str(e).rstrip('.')}.") from None

    def _edit_share_corrections(self, new: bool) -> bool:
        from .. import share_corrections as sc

        self.ui.say(output.fill(_cli_text("cli_config_share_corrections_desc"), command=spools_cli.COMMAND))
        if new:
            why = sc.refusal(self.cfg)
            if why:
                self.ui.error(why)
                return False
            self._delete_waiting = False
            return True
        _guard_corrections(self.cfg)
        count = sc.state(self.cfg).get("count") or 0
        if count > 0:
            key = "cli_config_share_corrections_delete_ask" if count != 1 else "cli_config_share_corrections_delete_ask_one"
            yes = self.ui.yesno(output.fill(_cli_text(key), count=count))
            if yes is None:
                raise _Ended
            self._delete_waiting = bool(yes)
        else:
            self._delete_waiting = False
        return True

    def printers_only(self, it: _Item) -> bool:
        """The public-address switch with an earlier yes that covered printers only, and no change staged."""
        return (it.id == "changes" and it.id not in self.staged
                and security_limits.public_state(self.cfg) == "printers")

    def _edit_printers_only(self, it: _Item) -> None:
        """Both answers are offered: a plain switch could only turn the rest on."""
        self.ui.say(_cli_text("settings_security_public_printers_only_explain"))
        rows = [menu_ui.Row(_cli_text(key)) for key in ("settings_security_public_allow_all", "common_turn_off")]
        sc = menu_ui.Screen(f"choice-{it.id}", it.label, rows, leave="back", empty_leaves=True, prompt="Number (Enter keeps it): ")
        ev = self.ui.choose(sc, True)
        if ev[0] == "eof":
            raise _Ended
        if ev[0] != "open":
            self.ui.say("Unchanged.")
            return
        self.staged[it.id] = ev[1] == 0    # "off" reads like the stored value of this switch, and is a change all the same
        self.ui.say("Changed, not saved yet.")

    def _edit_security_switch(self, it: _Item) -> None:
        if self.printers_only(it):
            return self._edit_printers_only(it)
        new = self.value(it) is not True
        if new != self.stored(it) and (question := config_security.question(it, new)):
            yes = self.ui.yesno(question)
            if yes is None:
                raise _Ended
            if not yes:
                self.ui.say("Unchanged.")
                return
        self.stage(it, new)

    def edit(self, it: _Item) -> None:
        ui = self.ui
        if it.kind == "secret":
            return self.edit_secret(it)
        if it.security:
            # A switch the policy decides, or may decide, is not changed here.
            state = config_security.state(it, self.value(it), self.cfg)
            if state == "governed" or (it.id == "trusted" and state != "ok"):
                ui.say(config_security.words(state))
                return
            if it.kind == "bool":
                return self._edit_security_switch(it)
        if it.kind == "bool":
            new = not bool(self.value(it))
            if it.id == "share_corrections" and not self._edit_share_corrections(new):
                return
            self.stage(it, new)
            return
        if it.kind == "choice":
            return self.edit_choice(it)
        shown = self.show(it, self.value(it))
        while True:
            raw = ui.ask(f"{it.label} [{shown}]: ")
            if raw is None:
                raise _Ended
            if raw == "" or (not it.keep_spaces and not raw.strip()):
                ui.say("Unchanged.")
                return
            try:
                value = self.check(it, raw)
            except ValueError as e:
                ui.error(str(e))
                continue
            self.stage(it, value)
            return

    def stage(self, it: _Item, value) -> None:
        # printers only reads as off too: an "off" chosen there is a change all the same
        same = value == self.stored(it) and not (it.id == "changes" and security_limits.public_state(self.cfg) == "printers")
        if same or (it.id in self.staged and self.staged[it.id] == value):
            if same:
                self.staged.pop(it.id, None)
            self.ui.say("Unchanged.")
        else:
            self.staged[it.id] = value
            self.ui.say("Changed, not saved yet.")

    def edit_choice(self, it: _Item) -> None:
        now = self.value(it)
        rows = [menu_ui.Row(words + ("  (now)" if value == now else "")) for value, words in it.choices]
        sc = menu_ui.Screen(f"choice-{it.id}", it.label, rows, leave="back", empty_leaves=True, prompt="Number (Enter keeps it): ")
        ev = self.ui.choose(sc, True)
        if ev[0] == "eof":
            raise _Ended
        if ev[0] == "open":
            self.stage(it, it.choices[ev[1]][0])
        else:
            self.ui.say("Unchanged.")

    def edit_secret(self, it: _Item) -> None:
        if it.id == "passphrase":
            return self.edit_passphrase(it)
        raw = self.ui.ask(f"{it.label} (Enter keeps it): ", secret=True)
        if raw is None:
            raise _Ended
        raw = raw.strip()
        if not raw:
            self.ui.say("Unchanged.")
            return
        self.staged[it.id] = raw
        self.ui.say("Changed, not saved yet.")

    def edit_passphrase(self, it: _Item) -> None:
        ui = self.ui
        while True:
            first = ui.ask("New passphrase (Enter keeps it): ", secret=True)
            if first is None:
                raise _Ended
            if not first:
                ui.say("Unchanged.")
                return
            try:
                from ..web import auth
                if len(first) < auth.MIN_PASSPHRASE:
                    ui.error(f"use at least {auth.MIN_PASSPHRASE} characters. This one has {len(first)}.")
                    continue
            except ImportError:
                pass
            second = ui.ask("New passphrase again: ", secret=True)
            if second is None:
                raise _Ended
            if first != second:
                ui.error("the two passphrases do not match. Type them again.")
                continue
            self.staged[it.id] = first
            ui.say("Changed, not saved yet.")
            return

    def labels(self) -> str:
        return ", ".join(_ITEMS[i].label for i in self.staged)

    def title(self) -> str:
        return f"Settings{output.sym('sep')}{self.cfg.get('server_name', '')}"

    def features_on(self) -> frozenset[str]:
        return modules.enabled(self.cfg)

    def _reader_summary(self, cfg: dict, sep: str) -> tuple[str, bool]:
        from .. import intake, share_corrections as sc

        order = intake.reader_order(cfg)
        _guard_corrections(cfg)
        sc_st = sc.state(cfg)
        sc_count = sc_st.get("count") or 0
        if not order:
            if sc_count > 0:
                return f"off: only Records kept{sep}{output.fill(_cli_text('cli_status_share_corrections_off_waiting'), count=sc_count)}", True
            return "off: only Records kept", True
        names = {"local": "On this Hub", "cloud": "Cloud (Claude)"}
        text = " then ".join(names[r] for r in order)
        if "cloud" in order:
            try:
                key = "set" if self.key_set() else "not set"
            except moved_store.Unreachable:
                key = "not read: the database does not answer"
            text += f"{sep}{self.value(_ITEMS['reads'])} reads a day{sep}key {key}"
        if sc_st.get("saved"):
            text += f"{sep}{output.fill(_cli_text('cli_status_share_corrections_on'), count=sc_count)}"
        elif sc_count > 0:
            text += f"{sep}{output.fill(_cli_text('cli_status_share_corrections_off_waiting'), count=sc_count)}"
        return text, False

    def summary(self, gid: str) -> tuple[str, bool]:
        on, sep, cfg, it = self.features_on(), output.sym("sep"), self.cfg, _ITEMS
        if gid == "appearance":
            return f"Theme for new devices: {self.show(it['theme'], self.value(it['theme'])).split(' (')[0]}", False
        if gid == "general":
            return str(self.value(it["name"])), False
        if gid == "storage":
            return locations_cli.summary(self.storage_editor().rows), False
        if gid == "alerts":
            now = {k: self.value(_ITEMS["alert_" + k]) for k in alerts.KEYS}
            return alerts_api.say("cli_alerts_summary", count=sum(1 for v in now.values() if v), total=len(now),
                                  grams=self.value(it["alert_low"]), warn=self.value(it["alert_warn"])).replace(" · ", sep), False
        if gid == "reader":
            try:
                return self._reader_summary(cfg, sep)
            except datastore_mode.DatastoreRefused as exc:
                fields = datastore_status.refusal_fields(exc)
                return f"{fields['message']} ({exc.reason}). {fields['action']}", True
        if gid == "backups":
            return f"Nightly backups kept {self.value(it['days'])} days", False
        if gid == "network":
            url = self.value(it["public"])
            return (f"Public address {url}" if url else "Public address not set"), False
        if gid == "security":
            return f"Web passphrase {'set' if self.passphrase_set() else 'not set'}", False
        if gid == "catalog":
            if "library" not in on:
                return f"off: switch it on in Features ({FEATURES_ROW})", True
            try:
                st = library.status()
            except datastore_mode.DatastoreRefused as exc:
                fields = datastore_status.refusal_fields(exc)
                return f"{fields['message']} ({exc.reason}). {fields['action']}", True
            return (f"Version {st['version']}" if st["source"] != "none" else "Not downloaded yet"), False
        if "station" not in on:
            return f"off: switch it on in Features ({FEATURES_ROW})", True
        return {"auto": "Piper (natural)", "espeak": "espeak-ng (robotic)"}.get(self.value(it["voice"]), ""), False

    def is_set(self, it: _Item) -> bool:
        return {"apikey": self.key_set, "passphrase": self.passphrase_set}[it.id]()

    def key_set(self) -> bool:
        if "apikey" in self.staged:
            return self.staged["apikey"] is not _Remove
        if context._key_in_database():
            return context.key_stored()
        return bool(context.read_key())

    def passphrase_set(self) -> bool:
        return "passphrase" in self.staged or (config.paths().etc / WEB_PASSPHRASE).exists()

    def main_screen(self) -> menu_ui.Screen:
        rows = []
        for gid, title in _GROUPS:
            summary, dim = self.summary(gid)
            rows.append(menu_ui.Row(title, summary, dim=dim, note=_group_note(gid)))
        printers = list(registry.load().values())
        found = sum(1 for p in printers if not p.configured)
        rows.append(menu_ui.Row("Printers", f"{len(printers) - found} set up{output.sym('sep')}{found} found",
                                before=("These open their own screens; changes there apply at once:",),
                                note="Opens the Printers screen."))
        rows.append(menu_ui.Row("Features", context._SETUP_WORDS[modules.mode_of(self.features_on())],
                                note="Opens the Features checklist."))
        return menu_ui.Screen("config", self.title(), rows, save="save", changes=len(self.staged))

    def _populate_reader_group(self, add, rows, targets, actions) -> None:
        on = self.features_on()
        cloud, local = "ai_intake" in on, "local_intake" in on
        if cloud and local:
            add("engine")
        elif cloud or local:
            one = "Cloud (Claude)" if cloud else "On this Hub"
            rows.append(menu_ui.Row("Engine order", f"Engine: {one}. Switch on the other one in Features ({FEATURES_ROW}) to use both.", dim=True))
            targets.append(None)
        if cloud:
            add("apikey", ("Cloud (Claude)",))
            add("model")
            add("reads")
            actions += [("c", "check the key"), ("x", "remove the key")]
        if local:
            add("address", ("On this Hub",))
            add("tier")
        add("keep", ("Recently added",), _history_hint())
        from .. import share_corrections as sc
        _guard_corrections(self.cfg)
        sc_count = sc.state(self.cfg).get("count") or 0
        add("share_corrections", ("Share corrections",),
            f"  {output.fill(_cli_text('cli_config_share_corrections_waiting_extra'), count=sc_count)}" if sc_count > 0 else "")

    def group_screen(self, gid: str) -> tuple[menu_ui.Screen, list[str | None]]:
        title, on, rows, targets, actions = dict(_GROUPS)[gid], self.features_on(), [], [], []

        def add(iid: str, before: tuple[str, ...] = (), extra: str = "") -> None:
            it = _ITEMS[iid]
            rows.append(menu_ui.Row(it.label, self.row_value(it) + extra, before=before, note=_item_note(it)))
            targets.append(iid)

        if gid == "reader":
            self._populate_reader_group(add, rows, targets, actions)
        else:
            for iid in _GROUP_ITEMS[gid]:
                if iid == "spoolman" and not ("server" in on and "spoolman" not in on):
                    continue
                if not config_security.applies(_ITEMS[iid], on):
                    continue
                if iid == "reader_only" and not _has_readers(self.cfg):
                    continue
                if _ITEMS[iid].voice and self.voice_view() is None:
                    continue
                if iid == "voice_speaker" and (self.value(_ITEMS["voice"]) == "espeak" or _speaker_count(self.voice_view().get("speaker_range")) is None):
                    continue
                add(iid, extra=f"  {voice_cli.speaker_hint(_speaker_count(self.voice_view()['speaker_range']))}" if iid == "voice_speaker" else "")
        after = {
            "backups": ["Back up now: sudo spoolwarden backup create", "Restore: sudo spoolwarden restore <zip>"],
            "catalog": ["Update now: sudo spoolwarden catalog update", "Catalog token: sudo spoolwarden catalog token"],
            "network": ["Firewall rules: spoolwarden remote firewall"],
            "security": ["New setup code: sudo spoolwarden setup-code --new", "Backup password: sudo spoolwarden backup password",
                         "API clients: sudo spoolwarden inventory api-clients list"],
            "voice": ["Test the voice: sudo spoolwarden weigh-station voice-test"],
        }.get(gid, [])
        if gid == "backups":
            from ..enterprise.store.restore import command
            words = command.NO_RESTORE_WORDS.get(command.page_restore())
            if words:
                from ..station.page import say
                after[-1] = say(words)
        sc = menu_ui.Screen(f"group-{gid}", f"Settings > {title}", rows, actions=tuple(actions),
                            save="" if self.embedded else "save", leave="back", changes=len(self.staged), after=tuple(after))
        return sc, targets

    def _drawn(self, draw, last):
        """`draw()`, or the screen drawn last when the database does not answer: the waiting changes stay."""
        try:
            return draw()
        except moved_store.Unreachable:
            if last is None:
                raise
            (last[0] if isinstance(last, tuple) else last).changes = len(self.staged)
            return last

    def run(self) -> int:
        from .printer_menu import _printers_screen

        ui, show, screen = self.ui, True, None
        while True:
            screen = self._drawn(self.main_screen, screen)
            ev = ui.choose(screen, show)
            show = False
            if ev[0] == "eof":
                raise _Ended
            if ev[0] == "save":
                self.save()
            elif ev[0] == "leave":
                if self.leave():
                    return self.rc or (5 if self.staged else 0)
            elif ev[0] == "open":
                i = ev[1]
                if i < len(_GROUPS):
                    try:
                        self.group(_GROUPS[i][0])
                    except datastore_mode.DatastoreRefused as exc:
                        fields = datastore_status.refusal_fields(exc)
                        ui.error(f"{fields['message']} ({exc.reason}). {fields['action']}")
                        self.rc = self.rc or output.FAILED
                elif i == len(_GROUPS):
                    _printers_screen(ui)
                else:
                    self.features()
                show = True

    def leave(self) -> bool:
        if not self.staged:
            return True
        yes = self.ui.yesno(f"Leave without saving {_changes_word(len(self.staged))} ({self.labels()})?")
        if yes is None:
            raise _Ended
        if yes:
            self.final.append("Nothing saved.")
        return bool(yes)

    def group(self, gid: str) -> None:
        ui, on = self.ui, self.features_on()
        if gid == "voice" and "station" not in on:
            ui.say(f"Weigh Station is off on this Hub. Switch it on in Features ({FEATURES_ROW}) first.")
            return
        if gid == "reader" and not ({"ai_intake", "local_intake"} & on):
            ui.say(f"The Label Reader is switched off. Spools are then added by hand. Switch it on in Features ({FEATURES_ROW}).")
        if gid == "catalog" and "library" not in on:
            ui.say(f"The Filament Catalog is switched off. Switch it on in Features ({FEATURES_ROW}).")
            return
        if gid == "storage":
            return self.storage_editor().run()
        show, drawn = True, None
        while True:
            drawn = self._drawn(lambda: self.group_screen(gid), drawn)
            sc, targets = drawn
            if gid == "reader" and not ({"ai_intake", "local_intake"} & self.features_on()):
                sc.rows, targets = sc.rows[-2:], targets[-2:]
            ev = ui.choose(sc, show)
            show = False
            if ev[0] == "eof":
                raise _Ended
            if ev[0] == "leave":
                return
            if ev[0] == "save":
                self.save()
            elif ev[0] == "action":
                self.action(gid, ev[1])
            elif ev[0] == "open":
                iid = targets[ev[1]]
                if iid is None:
                    ui.say(sc.rows[ev[1]].value)
                else:
                    self.edit(_ITEMS[iid])

    def action(self, gid: str, letter: str) -> None:
        ui = self.ui
        if letter == "c":
            ui.say("Checking the key…")
            context._key_in_database()
            ok, text = context.check_key()
            ui.say(text if ok else f"{text}.")
        elif letter == "x" and gid == "reader":
            try:
                stored = self.key_set()
            except moved_store.Unreachable:
                ui.say("The key is not read: the database does not answer.")
                return
            if not stored:
                ui.say("No key is set.")
                return
            yes = ui.yesno("Remove the Anthropic API key? Label Reader: Cloud (Claude) stops reading labels until a new key is set.")
            if yes is None:
                raise _Ended
            if yes:
                self.staged["apikey"] = _Remove
                ui.say("Changed, not saved yet.")

    def features(self) -> None:
        state, rc = _features_screen(self.ui, self.cfg, fresh=True)
        self.cfg = config.load()
        self.rc = self.rc or rc
        if state == "discarded":
            self.ui.say("Nothing applied.")
