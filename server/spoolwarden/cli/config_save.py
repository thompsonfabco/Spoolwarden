"""Save, validation, and secret-writing mixin for ``_ConfigMenu``."""
from __future__ import annotations

import copy

from .. import (alerts_api, config, datastore_mode, datastore_status, library, locations_cli, modules, moved_store, output,
                safe_fs, setting_keys, storage, storage_api, trusted, voice_cli)
from ..core.constants import Timeouts
from ..inventory_client import InventoryError
from ..spoolman import Spoolman, SpoolmanError
from ..inventory_backends import configured_client
from . import config_security, context
from .common import KEY_FILE, GroupMissing, _Ended, _Remove, _changes_word, _cli_text, _lower_first
from .config_items import _APPLY_KEYS, _ITEMS, _set_path


class _ConfigSaveMixin:
    """Persistence and validation methods for ``_ConfigMenu``."""

    def _resolve_save_conflicts(self, now: dict) -> None:
        for iid in list(self.staged):
            it = _ITEMS[iid]
            if it.kind in ("secret", "storage"):
                continue
            mine, theirs = self.stored(it), self.stored(it, now)
            if theirs != mine and theirs != self.staged[iid]:
                yes = self.ui.yesno(
                    f'{it.label} was changed elsewhere to "{self.show(it, theirs)}" while this menu was open. Keep yours?'
                )
                if yes is None:
                    raise _Ended
                if not yes:
                    del self.staged[iid]

    def _save_sidecar_stores(self) -> tuple[str, bool]:
        rules = {i: self.staged[i] for i in self.staged if _ITEMS[i].alert}
        if rules:
            body: dict = {"types": {}}
            for iid, value in rules.items():
                field = _ITEMS[iid].alert
                if field.startswith("type:"):
                    body["types"][field[5:]] = value
                else:
                    body[field] = value
            try:
                alerts_api.save(body)
            except (alerts_api.AlertsRefused, OSError, safe_fs.LockWaitExpired) as e:
                self.ui.error(f"nothing was saved: {str(e).rstrip('.')}. Your changes are still here.")
                return "", False
            for iid in rules:
                del self.staged[iid]
        voices = {i: self.staged[i] for i in self.staged if _ITEMS[i].voice}
        if voices:
            try:
                voice_cli.save(context._server_api, {_ITEMS[i].voice: v for i, v in voices.items()})
            except voice_cli.VoiceRefused as e:
                self.ui.error(f"nothing was saved: {str(e).rstrip('.')}. Your changes are still here.")
                return "", False
            for iid in voices:
                del self.staged[iid]
        renamed = ""
        if "storage" in self.staged:
            try:
                saved = self.storage_editor().save_rows(self.staged["storage"])
            except (datastore_mode.DatastoreRefused, storage_api.StorageRefused, storage.StorageError,
                    ValueError, InventoryError, OSError, safe_fs.LockWaitExpired) as e:
                refused = datastore_mode.refusal_from(e)
                if refused is not None:
                    action = datastore_status.refusal_fields(refused)["action"]
                    self.ui.error(f"Storage update stopped ({refused.reason}). {action.rstrip('.')}. "
                                  "Your changes are still here. Check the locations, then retry the save.")
                else:
                    self.ui.error(f"nothing was saved: {locations_cli.reason(e).rstrip('.')}. Your changes are still here.")
                return "", False
            del self.staged["storage"]
            renamed = saved.get("text", "")
            if saved.get("counts_refusal"):
                self.ui.say(locations_cli.counts_problem(saved["counts_refusal"]))
        return renamed, True

    def _apply_share_corrections_change(self, new: dict, share_want: bool, share_delete: bool) -> None:
        from .. import local_reader, share_corrections as sc

        n_del = 0
        with self.ui.suspended():
            if not share_want:
                waiting_n = sc.state(new).get("count") or 0
                if share_delete:
                    try:
                        n_del = sc.delete_waiting(new)
                        key = "cli_config_share_corrections_deleted" if n_del != 1 else "cli_config_share_corrections_deleted_one"
                        output.out(output.fill(_cli_text(key), count=n_del))
                    except (sc.DeleteFailed, local_reader.LocalReaderError) as e:
                        self.ui.error(str(e))
                elif waiting_n > 0:
                    key = "cli_config_share_corrections_kept" if waiting_n != 1 else "cli_config_share_corrections_kept_one"
                    output.out(output.fill(_cli_text(key), count=waiting_n))
            try:
                sc.apply(new, say=output.out)
            except sc.AppliedButUnverified as exc:
                fields = datastore_status.refusal_fields(exc)
                progress = f"{n_del} waiting corrections were deleted. " if n_del else ""
                self.ui.error(f"{progress}The reader was set, but verification failed. "
                              f"{fields['message']} ({exc.reason}). {fields['action']}")
                self.rc = self.rc or output.FAILED
            except datastore_mode.DatastoreRefused as exc:
                if n_del:
                    raise sc.DeleteRefused(exc, n_del, n_del) from exc
                raise
            except sc.ShareError as e:
                self.ui.error(str(e))

    def _secret_refused(self, exc: datastore_mode.DatastoreRefused, done: list[str]) -> None:
        from .. import share_corrections as sc
        fields = datastore_status.refusal_fields(exc)
        progress = exc.progress() + " " if isinstance(exc, sc.DeleteRefused) else ""
        kept = f" Already written: {', '.join(_ITEMS[i].label for i in done)}." if done else ""
        self.ui.error(f"{progress}{fields['message']} ({exc.reason}). {fields['action']}{kept} Your changes are still here.")
        self.rc = self.rc or output.FAILED

    def _put_back(self, written: dict, previous: dict) -> bool:
        """This save's settings taken back; False, and said so, when another saver holds them too long."""
        try:
            config.put_back(written, previous)
        except safe_fs.LockWaitExpired:
            self.ui.error("the save failed part way and could not be undone, because another task holds the settings. "
                          "The new settings were saved; anything else may be missing. Check them and save again.")
            self.rc = self.rc or output.FAILED
            return False
        return True

    def _drop_refused_trust(self, now: dict) -> None:
        """The trusted-computers change is dropped when the policy decides the switch by now, or cannot be read."""
        if "trusted" not in self.staged:
            return
        state = config_security.state(_ITEMS["trusted"], self.stored(_ITEMS["trusted"]), now)
        if state == "unknown" or (state == "governed" and self.staged["trusted"]):
            del self.staged["trusted"]
            self.ui.error(f"{_ITEMS['trusted'].label} was not changed: {config_security.words(state)}.")
            self.rc = self.rc or output.FAILED

    def _save_trust(self) -> dict:
        """Store the trusted-computers switch; the change still staged when that failed."""
        if "trusted" not in self.staged:
            return {}
        try:
            trusted.set_enabled(self.staged["trusted"])
        except OSError as e:
            self.ui.error(f"{_ITEMS['trusted'].label} was not changed: {str(e).rstrip('.')}. That change is still here.")
            self.rc = self.rc or output.FAILED
            return {"trusted": self.staged["trusted"]}
        return {}

    def _record_security(self, changed: dict) -> None:
        """The audit line and the event `config set` writes, for each Security setting saved: its name, never its value."""
        from .cmd_config import _changed_event

        for iid in changed:
            if _ITEMS[iid].security:
                key = _ITEMS[iid].key or "trusted.enabled"
                context._hub_audit(f"setting {key} changed")
                _changed_event(key)

    def _say_what_is_left(self, changed: dict) -> None:
        for iid, value in changed.items():
            spec = setting_keys.KEYS.get(_ITEMS[iid].key)
            if spec is None:
                continue
            if spec.warn and value is True:
                self.ui.say(setting_keys.WARNING)
            self.ui.say(spec.off_after if value is False and spec.off_after else spec.after)

    def save(self) -> None:
        if not self.staged:
            self.ui.say("Nothing to save.")
            return
        try:
            now = config.load()
        except (moved_store.Unreachable, safe_fs.LockWaitExpired) as e:
            why = "the database does not answer" if isinstance(e, moved_store.Unreachable) else str(e).rstrip(".")
            self.ui.error(f"nothing was saved: {why}. Your changes are still here.")
            return
        self._resolve_save_conflicts(now)
        self.cfg = now
        self._drop_refused_trust(now)
        if not self.staged:
            self.ui.say("Nothing to save.")
            return
        new = copy.deepcopy(now)
        err = self.build(new)
        if err:
            self.ui.error(f"nothing was saved: {err.rstrip('.')}. Your changes are still here.")
            return
        restarts = any(_ITEMS[i].restarts for i in self.staged)
        applies = any(_ITEMS[i].key in _APPLY_KEYS for i in self.staged)
        # Refuse before persisting even unrelated settings, then check again after the save.
        try:
            if "apikey" in self.staged:
                context._key_in_database()
            if "share_corrections" in self.staged:
                # Switching sharing off can still contact an installed reader after its feature was disabled.
                from .. import local_reader
                local_reader._token_in_database()
        except datastore_mode.DatastoreRefused as exc:
            self._secret_refused(exc, [])
            return
        changed = dict(self.staged)     # everything being saved, the sidecar stores included
        renamed, ok = self._save_sidecar_stores()
        if not ok:
            return
        try:
            new = config.save_changes(now, new)    # only the staged fields, over what is stored by now
        except (GroupMissing, ValueError, library.LibraryError, OSError, safe_fs.LockWaitExpired) as e:
            self.ui.error(f"nothing was saved: {str(e).rstrip('.')}. Your changes are still here.")
            return
        done: list[str] = []
        try:
            self.write_secrets(done)
        except datastore_mode.DatastoreRefused as exc:
            if self._put_back(new, now):
                self._secret_refused(exc, done)
            return
        except (GroupMissing, ValueError, library.LibraryError, OSError, safe_fs.LockWaitExpired) as e:
            if not self._put_back(new, now):
                return
            kept = f" ({', '.join(_ITEMS[i].label for i in done)} had already been written)" if done else ""
            self.ui.error(f"not everything was saved: {str(e).rstrip('.')}. The settings are as before{kept}. Your changes are still here.")
            return
        if "share_corrections" in self.staged:
            try:
                self._apply_share_corrections_change(new, bool(self.staged["share_corrections"]), self._delete_waiting)
            except datastore_mode.DatastoreRefused as exc:
                if self._put_back(new, now):
                    self._secret_refused(exc, done)
                return
        for iid in ("printer_edits", "reader_only"):
            if iid not in self.staged:
                continue
            from ..helper import ops_storage
            from ..helper.protocol import Refused
            try:
                key = _ITEMS[iid].key
                ops_storage._rewrite_listener_policy(new, now.get(key), bool(self.staged[iid]), key)
            except Refused as e:
                self.ui.error(str(e))
                self.rc = self.rc or output.FAILED
        left = self._save_trust()
        changed = {i: v for i, v in changed.items() if i not in left}
        self.cfg, self.staged, self._delete_waiting = new, left, False
        if changed:
            self.ui.say(f"Saved {_changes_word(len(changed))}: {', '.join(_lower_first(_ITEMS[i].label) for i in changed)}.")
            self._record_security(changed)
            self._say_what_is_left(changed)
        if renamed:
            self.ui.say(renamed)
        if applies or restarts:
            with self.ui.suspended():
                if applies:
                    self.rc = self.rc or context._run_apply(pairing=False)
                if restarts and not context._no_systemd():
                    output.out(f"{output.glyph('working')} The Hub is restarting{output.sym('ellipsis')}".strip())
                    if context._restart_service():
                        output.out("The Hub is back.")
                    else:
                        self.rc = self.rc or output.FAILED

    def build(self, new: dict) -> str | None:
        for iid, value in self.staged.items():
            it = _ITEMS[iid]
            if it.kind in ("secret", "storage") or it.alert or it.voice or not it.key:
                continue
            if it.key == "backup.keep_days":
                new.setdefault("backup", {})["keep_days"] = value
            else:
                _set_path(new, it.key, value)
        if "spoolman" in self.staged:
            try:
                configured_client(new, timeout=Timeouts.HTTP_SHORT, default=Spoolman).ping()
            except (SpoolmanError, OSError, ValueError) as e:
                return f"no Spoolman answered at that address ({e})"
        if any(i in self.staged for i in ("public", "station", "spoolman")):
            try:
                modules.validate(new)
            except modules.ModuleError as e:
                return str(e)
        if any(_ITEMS[i].key in _APPLY_KEYS for i in self.staged):
            return context._plan_error(new)
        return None

    def write_secrets(self, done: list[str]) -> None:
        s = self.staged
        if "passphrase" in s:
            context.write_passphrase(s["passphrase"])
            done.append("passphrase")
        if "apikey" in s:
            context._key_in_database()
            if s["apikey"] is _Remove:
                context.remove_key()
            else:
                context.write_key(s["apikey"])
            done.append("apikey")
