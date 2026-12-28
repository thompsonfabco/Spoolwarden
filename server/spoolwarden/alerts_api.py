"""What the Hub says about events and alerts: one place behind `GET api/events`,
`GET api/alerts`, `POST api/alerts/test`, `GET api/spools/low`, `GET api/storage-use`, the Hub page's `P settings/alerts`
and the command line (`spoolwarden events`, `alerts`, `spools low`), so a client and the command line get the same
data and the same words.

Texts are not stored with an event; each is built here, in the Hub's language, from the kind and the
values. `MESSAGES` holds every text the server builds, under its key in strings/en.json; the catalogue holds exactly
the same text (test_alerts_api.py keeps them equal), so a client that builds its own sentence finds the same words by
the key. A plural text is {"one": ..., "other": ...} and takes its form from `count`.

    event_view(ev, settings)       one event as the API gives it: the stored fields plus alert, title, text, action
    events(...)                    the answer of `GET api/events` (cursor, wait, alert filter, gap, test)
    newest(n, kinds)               the last n events, oldest first (the command line's default)
    alerts_view / save             `GET api/alerts` and the write behind it (the Hub page, the command line)
    low_view(sm), storage_view()   `GET api/spools/low`, `GET api/storage-use`
    queue_test / send_test_to_all  `POST api/alerts/test` (no storage: the Hub keeps one test for the caller)
"""
from __future__ import annotations

from spoolwarden.inventory_port import inventory_provider

import hashlib
import logging
import math
import re
import threading
import time
from datetime import datetime, timezone

from . import alerts, config, events, iso_time, output, spool_reuse
from .secret_text import secrets

log = logging.getLogger("spoolwarden.alerts_api")

TEST_SECONDS = 60                 # a test alert waits this long for the caller's next events request
TEST_FILE = "alert-test"          # the command line's test: the time it was asked, in the state folder
WAIT_MAX = events.WAIT_MAX

# ---------------------------------------------------------------- the texts the server builds
MESSAGES = {
    # alert banners: titles, sentences, actions (the keys the shared alert banner already uses)
    "alert_title_runout": "Filament ran out on {printer}",
    "alert_text_runout": "{job} is paused at {percent} %. Load filament and resume at the printer.",
    "alert_text_runout_no_percent": "{job} is paused. Load filament and resume at the printer.",
    "alert_title_paused": "{printer} is paused",
    "alert_text_paused": "{job} is paused at {percent} %.",
    "alert_text_paused_no_percent": "{job} is paused.",
    "alert_title_failed": "Print stopped on {printer}",
    "alert_text_failed": "{job} stopped at {percent} %.",
    "alert_text_failed_no_percent": "{job} stopped.",
    "alert_cancelled": "It was cancelled.",
    "alert_title_error": "{printer} reports a problem",
    "alert_text_error_code": "Error code {code}.",
    "alert_title_finished": "Print finished on {printer}",
    "alert_text_finished": "{job} is done.",
    "alert_title_storage_warn": "Storage on the Hub is almost full",
    "alert_text_storage_warn": "{free} free of {total} ({percent} % used).",
    "alert_title_storage_bad": "Storage on the Hub is full",
    "alert_text_storage_bad": "{free} free of {total}. Backups and new photos may fail.",
    "alert_title_low": "Running low: {filament}",
    "alert_text_low": "Spool {id} has {grams} g left.",
    "alert_text_low_more": {"one": "{count} more in stock.", "other": "{count} more in stock."},
    "alert_text_low_last": "It is the last one.",
    "alert_title_device_down": "{device} stopped answering",
    "alert_text_device_down": "Last answer {time}.",
    "alert_title_offline": "{printer} is offline",
    "alert_text_offline": "Last seen {time}.",
    "alert_title_humidity_high": "High humidity: {source}",
    "alert_text_humidity_high": "Humidity is {rh} % (limit {threshold} %).",
    "alert_humidity_unknown": "Dry box",
    "alert_open_printer": "Open the printer",
    "alert_show_storage": "Show storage use",
    "alert_show_low": "Show running low",
    "alert_open_devices": "Open Devices",
    "alert_printer_unknown": "the printer",
    "alert_job_unknown": "The print",
    "alert_device_unknown": "A device",
    "alert_test_title": "Test alert",
    "alert_test_text": "If you can read this, alerts reach this device.",
    # the other events (the history and the command line show every kind)
    "event_title_print_started": "Print started on {printer}",
    "event_text_print_started": "{job} started.",
    "event_title_print_resumed": "Print resumed on {printer}",
    "event_text_print_resumed": "{job} is running again.",
    "event_title_printer_online": "{printer} is online",
    "event_text_printer_online": "It answers again.",
    "event_title_usage_recorded": "Filament use recorded on {printer}",
    "event_text_usage_recorded": "{job}: {grams} g from spool {spool}.",
    "event_title_spool_ok": "No longer running low: {filament}",
    "event_text_spool_ok": "Spool {spool} is above the limit again, or it was emptied or removed.",
    "event_title_spool_added": "Spool {spool} added",
    "event_text_spool_added": "{name} was added.",
    "event_title_spool_opened": "Spool {spool} opened",
    "event_text_spool_opened": "{name} was opened.",
    "event_title_spool_weighed": "Spool {spool} weighed",
    "event_text_spool_weighed": "{before} g before, {after} g now.",
    "event_title_spool_moved": "Spool {spool} moved",
    "event_text_spool_moved": "From {before} to {after}.",
    "event_title_spool_emptied": "Spool {spool} marked empty",
    "event_text_spool_emptied": "{name} is empty.",
    "event_title_spool_loaded": "Spool {spool} loaded",
    "event_text_spool_loaded": "Loaded into {slot}.",
    "event_title_spool_returned": "Spool {spool} returned",
    "event_text_spool_returned": "Returned {spool} from {slot} to {location}.",
    "event_text_spool_returned_no_home": "Returned {spool} from {slot}.",     # the rules placed it nowhere: no place
    "event_title_spool_unloaded": "Spool {spool} unloaded",
    "event_text_spool_unloaded": "Taken out of {slot}.",
    "event_text_spool_changed": "{name}.",
    "event_title_storage_ok": "Storage on the Hub is fine again",
    "event_text_storage_ok": "{free} free of {total}.",
    "event_title_device_up": "{device} is answering again",
    "event_text_device_up": "It answers again.",
    "event_title_humidity_ok": "Humidity is back to normal: {source}",
    "event_text_humidity_ok": "Humidity is {rh} % (under {threshold} %).",
    "event_title_check_failed": "A check needs a look",
    "event_title_check_ok": "A check is fine again",
    "event_title_condition_cleared": "An alert ended",
    "event_text_condition_cleared": "{key}: {reason}.",
    "event_reason_reconciled": "it is no longer true",
    "event_reason_subject_removed": "what it was about was removed",
    "event_reason_feature_off": "the check is gone",
    "event_title_slot_cleared": "Slot {slot} cleared",
    "event_text_slot_cleared": "{name} was cleared from {slot}.",
    "event_slot_unknown": "slot",
    "event_title_hub_started": "Hub started",
    "event_text_hub_started_version": "Version {version}.",
    "event_text_hub_started": "The Hub started.",
    "event_title_hub_updated": "Hub updated",
    "event_text_hub_updated_to": "Updated to {version}.",
    "event_text_hub_updated": "The Hub was updated.",
    "event_title_hub_restored": "Hub restored from backup",
    "event_text_hub_restored_from": "Restored from {backup}.",
    "event_text_hub_restored": "Restored from a backup.",
    "event_title_backup_finished": "Backup finished",
    "event_text_backup_finished_file": "Saved {file}.",
    "event_text_backup_finished": "Backup completed.",
    "event_title_backup_failed": "Backup failed",
    "event_text_backup_failed_reason": "{reason}.",
    "event_text_backup_failed": "The backup did not finish.",
    "event_title_device_paired": "Device paired: {name}",
    "event_text_device_paired": "{name} was paired.",
    "event_title_device_removed": "Device removed: {name}",
    "event_text_device_removed": "{name} was removed.",
    "event_text_device_removed_idle": "{name} was removed: not used for {days} days.",
    "event_title_settings_changed": "Settings changed ({group})",
    "event_text_settings_changed_names": "Updated {names}.",
    "event_text_settings_changed": "{group} settings changed.",
    "event_settings_group_hub": "Hub",
    "event_title_printer_added": "Printer added: {printer}",
    "event_text_printer_added": "{printer} was added.",
    "event_title_printer_changed": "Printer changed: {printer}",
    "event_text_printer_changed": "{printer} was changed.",
    "event_title_printer_removed": "Printer removed: {printer}",
    "event_text_printer_removed": "{printer} was removed.",
    "event_title_catalog_changed": "Filament Catalog changed",
    "event_text_catalog_changed": "Catalog {what}.",
    "event_catalog_updated": "updated",
    "event_title_usage_undone": "Usage undone on {printer}",
    "event_text_usage_undone": "Undid {grams} g on {job}.",
    "event_title_usage_reported": "Filament use reported by {printer}",
    "event_text_usage_reported": "{grams} g from spool {spool}; a report without a usage entry of its own.",
    "event_title_record_changed": "Intake record changed",
    "event_text_record_changed": "Record {what}.",
    "event_record_changed": "changed",
    "event_title_location_renamed": "Storage location renamed",
    "event_text_location_renamed": "{from} is now {to}. {spools} spools were updated.",
    "event_auth_login": "{user} signed in ({method}).",
    "event_auth_login_failed": "Failed sign-in for {user} ({method}).",
    "event_auth_logout": "{user} signed out.",
    "event_enterprise_user_changed": "User {user} was {action}.",
    "event_enterprise_policy_changed": "Enterprise policy {policy} was updated.",
    "event_cert_changed": "Certificate was {action}.",
    "event_auth_setup_code_used": "The setup code was used in place of a sign-in ({op}).",
    "event_enterprise_setup_code_fallback": "The setup code fallback was turned {state} at the Hub.",
    "event_enterprise_admin_login_lost": "Removing {target} left no administrator able to sign in ({reason}).",
    "event_enterprise_admin_sign_in_lost": "No administrator can sign in ({reason}).",
    "event_enterprise_db_config_missing": "Enterprise database configuration missing: Enterprise sign-in is closed ({process})",
    "event_siem_gap": "{count} events were not sent to the SIEM ({reason}).",
    "event_siem_anchor": "Audit chain anchor sent to the SIEM (event {head_id}).",
    "event_audit_rejected": "A security event was refused by the event store: {kind}.",
    "event_auth_factor_enrolled": "Factor enrolled for {username}",
    "event_auth_factor_enrolled_anon": "Factor enrolled",
    "event_auth_factor_revoked": "Factor revoked for {username}",
    "event_auth_factor_revoked_anon": "Factor revoked",
    "event_auth_step_up": "Step-up verification for {username}",
    "event_auth_step_up_anon": "Step-up verification",
    "event_auth_passkey_cloned": "Possible cloned passkey for {username}",
    "event_auth_passkey_cloned_anon": "Possible cloned passkey detected",
    "event_auth_recovery_under_phr": "Recovery code used under phishing-resistant policy for {username}",
    "event_auth_recovery_under_phr_anon": "Recovery code used under phishing-resistant policy",
    "event_audit_hole": "Events {first} to {last} ({count} ids) are missing; the file store's record accounts for them",
    "event_audit_hole_kept": "Events {first} to {last} ({count} ids) are missing; the file store's record accounts for them; ids {ids} are there without a chain hash",
    "event_audit_hole_old": "Events {first} to {last} ({count} ids) are missing; an earlier version's switch off of Enterprise leaves such a gap, and a removal looks the same here",
    "event_audit_hole_old_kept": "Events {first} to {last} ({count} ids) are missing; an earlier version's switch off of Enterprise leaves such a gap, and a removal looks the same here; ids {ids} are there without a chain hash",
    "event_audit_lost": "Events {ids} are named by the event files and are not in the trail",
    "event_audit_passed": "Events {ids} are in the event files and were not taken into the trail",
    "event_audit_unexplained": "Events {first} to {last} are not explained; accepted by {by}",
    "event_audit_pruned": "Audit partition pruned: {partition}",
    "event_audit_pruned_anon": "Audit partition pruned",
    "event_audit_restored": "Enterprise database restored ({mode})",
    "event_audit_restored_anon": "Enterprise database restored",
    "event_audit_spool_broken": "Audit spool chain broken ({source})",
    "event_audit_spool_broken_anon": "Audit spool chain broken",
    "event_audit_chain_merge": "Audit hash chain merged",
    "event_enterprise_db_state": "Enterprise database state: {state}",
    "event_enterprise_db_state_anon": "Enterprise database state changed",
    "event_enterprise_db_refused_password": "the database does not accept the Hub's password",
    "event_enterprise_db_refused_rules": "the database's access rules do not let the Hub connect",
    "event_enterprise_db_refused_login_off": "the Hub's database account is not allowed to sign in",
    "event_enterprise_db_refused_no_role": "the Hub's database account does not exist",
    "event_enterprise_db_refused_no_database": "the Hub's database is not on the server",
    "event_enterprise_db_refused_no_permission": "the Hub's database account may not use the database",
    "event_enterprise_db_refused_slots": "the database has no free connection for the Hub",
    "event_enterprise_db_refused_closed": "the database is not accepting connections",
    "event_enterprise_db_refused_other": "the database refuses the Hub's login",
    "event_enterprise_db_drill_ok": "Enterprise restore drill passed",
    "event_enterprise_db_drill_failed": "Enterprise restore drill failed",
    "event_enterprise_db_upgraded": "Enterprise database upgraded to PostgreSQL {major}",
    "event_enterprise_db_upgraded_anon": "Enterprise database upgraded",
    "event_enterprise_break_glass": "Enterprise break-glass {action}",
    "event_enterprise_break_glass_anon": "Enterprise break-glass changed",
    "event_enterprise_context_key_rotated": "Enterprise context key rotated",
    "event_enterprise_removed": "Enterprise removed",
    "event_enterprise_removal_unreadable": "An unfinished Enterprise removal has a record that cannot be read",
    "check_siem_ok": "SIEM forwarding working ({waiting} events waiting)",
    "check_siem_last_failed": "SIEM forwarding: the last delivery failed ({error}); {waiting} events waiting, they are kept and sent again",
    "check_siem_failing": "SIEM forwarding failing ({count} attempts in a row, {waiting} events waiting; they are kept and sent again)",
    "check_siem_fix": "check the SIEM target under Enterprise, SIEM Forwarding",
    "check_siem_cursor": "SIEM forwarding cannot save how far it got ({error}); the position is kept in memory until the Hub restarts",
    "check_siem_cursor_fix": "Check the Enterprise database connection and permissions: sudo {command} enterprise db status",
    "check_siem_not_delivered": "SIEM forwarding: {count} events never reached the SIEM (see the siem.gap events)",
    "check_admin_sign_in_ok": "Administrator sign-in: no alarm raised",
    "check_admin_sign_in_lost": "No administrator can sign in: multi-user login is on and no active built-in administrator has a sign-in method that is on",
    "check_admin_sign_in_lost_fix": "Turn on an administrator's sign-in method, or make a local administrator active, then run: sudo {command} enterprise db maintain",
    "check_siem_no_tls": "SIEM syslog is sent without TLS",
    "check_siem_no_tls_fix": "turn on Use TLS for Syslog under Enterprise, SIEM Forwarding",
    "check_siem_unknown": "SIEM forwarding state could not be read ({reason})",
    # undo (the history: what undoing says, and why it cannot)
    "undo_why_changed_since": "This changed again since, so it cannot be undone.",
    "undo_why_tag_save_pending": "Another save is using this tag. Nothing was undone; try again in a minute.",
    "undo_why_tag_taken": "Another spool has this tag now. Nothing was undone.",
    "undo_why_too_old": "This is older than 7 days, so it cannot be undone.",
    "undo_why_already_undone": "This was already undone.",
    "undo_why_not_undoable": "This cannot be undone.",
    "undo_no_event": "there is no event {id}.",
    "undo_load_note": "The printer still shows what it was set to.",
    # monthly usage (analytics): the plain-language lines and notes
    "analytics_removed_printer": "A removed printer",
    "analytics_unknown_material": "Unknown material",
    "analytics_insight_total": "Filament used this month: {used}.",
    "analytics_insight_total_prev": "Filament used this month: {used} (last month {last}).",
    "analytics_insight_favourite": "Your favourite material this month was {material} ({used}).",
    "analytics_insight_busiest": {"one": "{printer} did the most work this month ({used}, {count} print).",
                                  "other": "{printer} did the most work this month ({used}, {count} prints)."},
    "analytics_insight_unfinished": "{count} of {total} prints did not finish this month ({used}).",
    "analytics_insight_biggest": "The biggest print this month used {used}.",
    "analytics_insight_finished": {"one": "You finished {count} spool this month.",
                                   "other": "You finished {count} spools this month."},
    "analytics_note_logged": "Includes {grams} g the Hub logged but took off no spool.",
    "analytics_note_no_weight": {"one": "{count} print has no weight.", "other": "{count} prints have no weight."},
    # health history
    "health_row_storage": "Storage on the Hub",
    # CSV export and import
    "csv_export_unavailable": "The inventory's own export is not available.",
    "csv_ambiguous_printer": "More than one printer starts with {selector}.",
    "csv_no_printer": "No printer named {selector}.",
    "csv_days_number": "days must be a number.",
    "csv_days_above_zero": "days must be above 0.",
    "csv_unknown_set": "Unknown export set {name}.",
    "csv_not_readable": "This file is not a CSV file that {product} can read.",
    "csv_enter_yes_no": "{column}: Enter yes or no.",
    "csv_enter_whole": "{column}: Enter a whole number.",
    "csv_enter_whole_min": "{column}: Enter a whole number of at least {min}.",
    "csv_enter_number": "{column}: Enter a number.",
    "csv_enter_number_above_zero": "{column}: Enter a number above 0.",
    "csv_need_vendor": "vendor: Enter a vendor.",
    "csv_need_name": "name: Enter a filament name.",
    "csv_need_material": "material: Enter a material.",
    "csv_need_net": "net: Enter grams above 0.",
    "csv_bad_color": "color_hex: Enter 6 or 8 hex digits, like #2B2B2E.",
    "csv_gross_count": "gross: Gross weight requires count 1.",
    "csv_gross_tare": "gross: Gross weight must be above tare.",
    "csv_need_location_name": "name: Enter a name for the location.",
    "csv_bad_type": "type: Use bulk or containers.",
    "csv_bad_fill": "fill: Use none, any, or materials.",
    "csv_left_out": "left out",
    "csv_line_add_spools": "Add {count} \u00d7 {vendor} {name} ({material}, {net})",
    "csv_line_add_spools_at": "Add {count} \u00d7 {vendor} {name} ({material}, {net}, {location})",
    "csv_line_add_location": "Add {name} ({type})",
    "csv_line_change_location": "Change {name} ({type})",
    "csv_problem_line": "{field}: {error}",
    "csv_locations_invalid": "Locations CSV has validation errors.",
    # the alert types (GET api/alerts)
    "alerts_type_runout": "Filament ran out",
    "alerts_type_paused": "Print paused",
    "alerts_type_failed": "Print failed or stopped",
    "alerts_type_printer_error": "Printer error",
    "alerts_type_finished": "Print finished",
    "alerts_type_storage": "Storage almost full",
    "alerts_type_running_low": "Spool running low",
    "alerts_type_device_down": "Device stopped answering",
    "alerts_type_device_down_hint": "A Weigh Station or a printer stopped answering.",
    "alerts_type_humidity": "High humidity",
    "alerts_type_setup_code": "Setup code used in place of a sign-in",
    "alerts_type_admin_login_lost": "No administrator can sign in any more",
    "alerts_type_rule": "Alerts from your rules",
    "alert_text_rule": "Rule {rule}, set off by event {event}.",
    "alert_text_rule_about": "Rule {rule}, set off by event {event}: {subject}.",
    "alert_text_rule_held": "Further rule alerts are not sent for up to an hour.",
    # refusals of a change to the alert settings (the Hub page, the command line)
    "alerts_error_body": "Send the alert settings as named values.",
    "alerts_error_unknown": "{field} is not an alert setting.",
    "alerts_error_type": "{type} is not an alert type. The types are: {types}.",
    "alerts_error_flag": "{field} must be on or off.",
    "alerts_error_whole": "Enter a whole number, {low} to {high}.",
    "alerts_error_warn_below_bad": "The storage warning must be lower than {bad} % used, where storage counts as full.",
    # storage use (GET api/storage-use)
    "storage_use_disk_state": "The Hub's disk",
    "storage_use_disk_backups": "The backups disk",
    "storage_use_item_backups": "Backups",
    "storage_use_item_photos": "Photos of recently added spools",
    "storage_use_item_reader": "Label Reader on this Hub",
    "storage_use_item_events": "Events",
    "storage_use_item_logs": "Logs",
    "storage_use_row": "Storage: {free} free of {total} ({percent} % used)",
    "storage_use_fix": "Show storage use (Hub page, Overview)",
    # the Checks rows of this phase (status, the Overview)
    "status_running_low": {"one": "Running low: {count} spool", "other": "Running low: {count} spools"},
    "status_running_low_fix": "{command} spools low",
    "status_alerts_unsaved": "Alerts settings could not be saved ({reason}).",
    "status_alerts_unsaved_fix": "Check that the Hub's state folder can be written, then change an alert setting again.",
    "status_alerts_unreadable": "Alerts settings could not be read ({reason}).",
    "status_alerts_unreadable_fix": "Fix or remove alerts.xml in the Hub's state folder; the defaults apply meanwhile.",
    "ent_db_unavailable_banner": "Enterprise database is unavailable. Sign-in and changes are paused until it returns.",
    "ent_db_check_unreachable_fix": "Check the database service: sudo {command} enterprise db status",
    "ent_db_check_unreachable_local_fix": "Start the database: sudo {command} enterprise db start",
    # the command line
    "cli_alerts_heading": "Alerts · {count} of {total} on",
    "cli_alerts_columns": "Key|Alert|Events|State",
    "cli_alerts_state_on": "on",
    "cli_alerts_state_off": "off",
    "cli_alerts_last_spool": "Spool running low only when it is the last spool of that filament: {state}",
    "cli_alerts_limits": "Running low under {grams} g · Storage warning at {warn} % used (bad at {bad} %, or under 1 GB free)",
    "cli_alerts_change": "Change them: sudo {command} alerts set -h",
    "cli_alerts_summary": "{count} of {total} on · running low under {grams} g · storage warning at {warn} % used",
    "cli_alerts_set_on": "{alert} alerts are on.",
    "cli_alerts_set_off": "{alert} alerts are off.",
    "cli_alerts_set_low": "Running low under {grams} g.",
    "cli_alerts_set_warn": "Storage warning at {percent} % used.",
    "cli_alerts_unknown_type": "{type} is not an alert type.",
    "cli_alerts_unknown_type_fix": "the types are: {types}.",
    "cli_alerts_need_value": "Say on or off, or a number: {usage}",
    "cli_alerts_test_sent": "Test alert sent. Every device that asks in the next {seconds} seconds gets it.",
    "cli_events_columns": "Id|Time|Kind|Subject|What",
    "cli_events_count": {"one": "{count} event.", "other": "{count} events."},
    "cli_events_raised": "Raised now: {keys}",
    "cli_events_none": "No events.",
    "cli_events_gap": "Note: some events were deleted by age.",
    "cli_events_following": "Following events after {id}. Ctrl-C ends.",
    "cli_events_bad_since": "{value} is not an event number or a time.",
    "cli_events_bad_since_fix": "give a number such as 1412, or a time such as 2026-11-17 04:00.",
    "cli_events_unreadable": "The events could not be read ({reason}).",
    "cli_events_unreadable_fix": "run it with sudo: sudo {command} events",
    "cli_low_heading": {"one": "{count} spool running low (at or under {grams} g)",
                        "other": "{count} spools running low (at or under {grams} g)"},
    "cli_low_columns": "Spool|Filament|Left|Location|Stock",
    "cli_low_left": "{grams} g",
    "cli_low_in_stock": {"one": "{count} more in stock", "other": "{count} more in stock"},
    "cli_low_last": "Last one",
    "cli_low_none": "No spools are running low (at or under {grams} g).",
    "cli_low_change": "Change the limit: sudo {command} alerts set running-low <grams>",
    # why a planned rule action was denied or did not finish (rule_journal.REASONS)
    "settings_rule_reason_rule_changed": "The rule was changed, switched off or removed.",
    "settings_rule_reason_event_gone": "The event behind it was changed or is no longer kept.",
    "settings_rule_reason_too_old": "The event was too old to act on.",
    "settings_rule_reason_not_allowed": "The action was not allowed.",
    "settings_rule_reason_owner_missing": "The rule's action or trigger is no longer there.",
    "settings_rule_reason_restored": "It was still waiting when a backup was restored.",
    "settings_rule_reason_failed": "Not finished. The action may have run and is not run again.",
    "settings_rule_reason_too_many": "The limit of rule alerts for one hour was reached. Further alerts are not sent.",
    "settings_rule_reason_uncertain": "No clear answer: the alert may have been sent. It is not sent again.",
    # removing a claimed or denied rule action by hand (rule_execution.discard)
    "settings_rule_discard_ask_claimed": "Event {event}, rule {rule}: the action may already have run. Discarding removes the entry only; it does not undo the action and does not run it again.",
    "settings_rule_discard_ask_denied": "Event {event}, rule {rule}: the action was denied and did not run. Discarding removes the entry; the action is not run.",
    "settings_rule_discard_waiting": "This entry is still waiting to run and cannot be discarded.",
    "settings_rule_discard_running": "The action may still be running, try again later.",
    "settings_rule_discard_busy": "The rule queue is in use, try again later.",
    "settings_rule_discard_unrecorded": "The entry stays: discarding it could not be recorded.",
    "cli_rule_discard_missing": "There is no such entry in the rule queue.",
    "cli_rule_discard_file": "On this Hub only the setup page can discard an entry: Settings > Alerts > Inspect rule queue.",
    "cli_rule_discarded": "Discarded the entry for event {event}, rule {rule}.",
}


PRODUCT, COMMAND = "Spoolwarden", "spoolwarden"     # the catalogue holds {product} and {command} (app_name, command_name)


# the reason code of a refused login (database_ask.refusal_code) -> the key of its sentence
_DB_REFUSED = {
    "password": "event_enterprise_db_refused_password",
    "rules": "event_enterprise_db_refused_rules",
    "login_off": "event_enterprise_db_refused_login_off",
    "no_role": "event_enterprise_db_refused_no_role",
    "no_database": "event_enterprise_db_refused_no_database",
    "no_permission": "event_enterprise_db_refused_no_permission",
    "slots": "event_enterprise_db_refused_slots",
    "closed": "event_enterprise_db_refused_closed",
    "other": "event_enterprise_db_refused_other",
}

# the status of a rule queue entry -> the question before it is discarded
DISCARD_QUESTIONS = {"claimed": "settings_rule_discard_ask_claimed", "denied": "settings_rule_discard_ask_denied"}
# the outcome of a discard -> why the entry is still there
DISCARD_REFUSALS = {
    "waiting": "settings_rule_discard_waiting",
    "running": "settings_rule_discard_running",
    "busy": "settings_rule_discard_busy",
    "unrecorded": "settings_rule_discard_unrecorded",
}


def say(key: str, /, **fill) -> str:
    """The text of `key` with its {names} filled in; a plural text takes its form from `count`. {product} and
    {command} are the product's and the command's name, as in the generated catalogues."""
    text = MESSAGES[key]
    if isinstance(text, dict):
        text = text["one" if fill.get("count") == 1 else "other"]
    return output.fill(text, product=PRODUCT, command=COMMAND, **fill)


# ---------------------------------------------------------------- refusals

class AlertsRefused(ValueError):
    """A change to the alert settings that is not allowed; `field` names the setting when it is about one."""

    def __init__(self, message: str, field: str | None = None):
        super().__init__(message)
        self.field = field


# ---------------------------------------------------------------- words for values

def size_text(n) -> str:
    """Bytes as people read a disk: `41 GB`, `0.8 GB`, `512 MB` (units of 1000, as the disk's own maker counts)."""
    try:
        n = float(n)
    except (TypeError, ValueError):
        return str(n)
    for unit, step in (("TB", 1000 ** 4), ("GB", 1000 ** 3), ("MB", 1000 ** 2), ("kB", 1000)):
        if n >= step:
            v = n / step
            return f"{v:.0f} {unit}" if v >= 10 or unit in ("MB", "kB") else f"{v:.1f} {unit}"
    return f"{n:.0f} B"


def number(v) -> str:
    """A stored value as a short number: `41`, `85.2`; text that is not a number as it is."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    return str(int(f)) if f == int(f) else f"{f:.1f}"


def when(at: str) -> str:
    """An event's time in the Hub's own clock: `14:02` today, `17 Nov 14:02` another day."""
    parsed = iso_time.parse_utc(at)
    if parsed is None:
        return str(at)
    t = parsed.astimezone()
    today = datetime.now(t.tzinfo).date()
    return t.strftime("%H:%M") if t.date() == today else f"{t.day} {t.strftime('%b %H:%M')}"


# ---------------------------------------------------------------- one event

def _d(ev: dict, name: str) -> str:
    return str((ev.get("data") or {}).get(name) or "")


def _printer(ev: dict) -> str:
    s = ev.get("subject") or {}
    return s.get("name") or s.get("id") or say("alert_printer_unknown")


def _job(ev: dict) -> str:
    return _d(ev, "job") or say("alert_job_unknown")


def _with_percent(ev: dict, key: str, **fill) -> str:
    """`<job> is paused at 41 %.` or, when the percent is not known, the sentence without it."""
    if _d(ev, "percent"):
        return say(key, job=_job(ev), percent=number(_d(ev, "percent")), **fill)
    return say(key + "_no_percent", job=_job(ev), **fill)


def _more(*parts: str) -> str:
    return " ".join(p for p in parts if p)


def _spool_name(ev: dict) -> str:
    s = ev.get("subject") or {}
    return s.get("name") or f"Spool {s.get('id', '')}".strip()


def _actor_name(ev: dict) -> str:
    a = ev.get("actor") or {}
    if a.get("type") == "user":
        return a.get("name") or a.get("id") or "user"
    return a.get("name") or a.get("id") or a.get("type") or ""


def words(ev: dict) -> tuple[str, str]:
    """(title, sentence) of an event in the Hub's language."""
    kind, sev = ev.get("kind", ""), ev.get("severity", "")
    if kind.startswith("extension."):
        for spec in alerts.contributed_types().values():
            if kind in spec.kinds and spec.message is not None:
                return spec.message(ev)
    sub = ev.get("subject") or {}
    if kind == "rule.alert":  # the title is what root wrote in the rule
        about = sub.get("type") != "hub" and (sub.get("name") or sub.get("id"))
        text = say("alert_text_rule_about" if about else "alert_text_rule", rule=_d(ev, "rule"),
                   event=_d(ev, "event"), **({"subject": about} if about else {}))
        return _d(ev, "message"), _more(text, say("alert_text_rule_held") if _d(ev, "held") else "")
    if kind == "print.runout":
        return say("alert_title_runout", printer=_printer(ev)), _with_percent(ev, "alert_text_runout")
    if kind == "print.paused":
        return say("alert_title_paused", printer=_printer(ev)), _more(_with_percent(ev, "alert_text_paused"),
                                                                      _d(ev, "stage"))
    if kind == "print.failed":
        why = _d(ev, "error") or (say("alert_cancelled") if _d(ev, "reason") == "cancelled" else "")
        return say("alert_title_failed", printer=_printer(ev)), _more(_with_percent(ev, "alert_text_failed"), why)
    if kind == "printer.error":
        text = _d(ev, "text") or (say("alert_text_error_code", code=_d(ev, "code")) if _d(ev, "code") else "")
        return say("alert_title_error", printer=_printer(ev)), text
    if kind == "print.finished":
        return say("alert_title_finished", printer=_printer(ev)), say("alert_text_finished", job=_job(ev))
    if kind == "storage.low":
        free, total = size_text(_d(ev, "free")), size_text(_d(ev, "total"))
        if sev == "bad":
            return say("alert_title_storage_bad"), say("alert_text_storage_bad", free=free, total=total)
        return say("alert_title_storage_warn"), say("alert_text_storage_warn", free=free, total=total,
                                                    percent=number(_d(ev, "percent")))
    if kind == "spool.low":
        stock = _d(ev, "in_stock")
        tail = "" if stock == "" else (say("alert_text_low_more", count=int(float(stock)))
                                       if float(stock) > 0 else say("alert_text_low_last"))
        return (say("alert_title_low", filament=_d(ev, "filament") or sub.get("name", "")),
                _more(say("alert_text_low", id=_d(ev, "spool") or sub.get("id", ""), grams=number(_d(ev, "grams"))),
                      tail))
    if kind == "device.down":
        return (say("alert_title_device_down", device=sub.get("name") or sub.get("id") or say("alert_device_unknown")),
                say("alert_text_device_down", time=when(ev.get("at", ""))))
    if kind == "printer.offline":
        return say("alert_title_offline", printer=_printer(ev)), say("alert_text_offline", time=when(ev.get("at", "")))
    if kind == "humidity.high":
        src = _d(ev, "source") or sub.get("name") or sub.get("id") or say("alert_humidity_unknown")
        return (say("alert_title_humidity_high", source=src),
                say("alert_text_humidity_high", rh=number(_d(ev, "rh")), threshold=number(_d(ev, "threshold"))))
    if kind == "humidity.ok":
        src = _d(ev, "source") or sub.get("name") or sub.get("id") or say("alert_humidity_unknown")
        return (say("event_title_humidity_ok", source=src),
                say("event_text_humidity_ok", rh=number(_d(ev, "rh")), threshold=number(_d(ev, "threshold"))))
    if kind == "print.started":
        return say("event_title_print_started", printer=_printer(ev)), say("event_text_print_started", job=_job(ev))
    if kind == "print.resumed":
        return say("event_title_print_resumed", printer=_printer(ev)), say("event_text_print_resumed", job=_job(ev))
    if kind == "printer.online":
        return say("event_title_printer_online", printer=_printer(ev)), say("event_text_printer_online")
    if kind == "usage.recorded":
        return (say("event_title_usage_recorded", printer=_d(ev, "printer") or say("alert_printer_unknown")),
                say("event_text_usage_recorded", job=_job(ev), grams=number(_d(ev, "grams")), spool=_d(ev, "spool")))
    if kind == "spool.ok":
        return say("event_title_spool_ok", filament=sub.get("name", "")), say("event_text_spool_ok",
                                                                             spool=_d(ev, "spool") or sub.get("id", ""))
    if kind.startswith("spool.") and kind[6:] in ("added", "opened", "weighed", "moved", "emptied", "loaded",
                                                  "unloaded", "returned"):
        what, sid, name = kind[6:], _d(ev, "spool") or sub.get("id", ""), _spool_name(ev)
        title = say(f"event_title_spool_{what}", spool=sid)
        if what == "weighed" and _d(ev, "before_grams") and _d(ev, "after_grams"):
            return title, say("event_text_spool_weighed", before=number(_d(ev, "before_grams")),
                              after=number(_d(ev, "after_grams")))
        if what == "moved" and _d(ev, "before_location") and _d(ev, "after_location"):
            return title, say("event_text_spool_moved", before=_d(ev, "before_location"),
                              after=_d(ev, "after_location"))
        if what == "loaded" and _d(ev, "after_slot"):
            return title, say("event_text_spool_loaded", slot=_d(ev, "after_slot"))
        if what == "unloaded" and _d(ev, "before_slot"):
            return title, say("event_text_spool_unloaded", slot=_d(ev, "before_slot"))
        if what == "returned" and _d(ev, "before_slot"):
            if not _d(ev, "after_location"):
                return title, say("event_text_spool_returned_no_home", spool=name, slot=_d(ev, "before_slot"))
            return title, say("event_text_spool_returned", spool=name, slot=_d(ev, "before_slot"),
                              location=_d(ev, "after_location"))
        if what in ("added", "opened", "emptied"):
            return title, say(f"event_text_spool_{what}", name=name)
        return title, say("event_text_spool_changed", name=name)
    if kind == "storage.ok":
        return say("event_title_storage_ok"), say("event_text_storage_ok", free=size_text(_d(ev, "free")),
                                                  total=size_text(_d(ev, "total")))
    if kind == "device.up":
        return (say("event_title_device_up", device=sub.get("name") or sub.get("id") or say("alert_device_unknown")),
                say("event_text_device_up"))
    if kind in ("check.failed", "check.ok"):
        return say(f"event_title_{kind.replace('.', '_')}"), _d(ev, "text")
    if kind == "condition.cleared":
        reason = _d(ev, "reason")
        why = say(f"event_reason_{reason}") if f"event_reason_{reason}" in MESSAGES else reason
        return say("event_title_condition_cleared"), say("event_text_condition_cleared", key=_d(ev, "key"), reason=why)
    if kind == "location.renamed":
        return say("event_title_location_renamed"), say("event_text_location_renamed", **{
            "from": _d(ev, "from"), "to": _d(ev, "to"), "spools": _d(ev, "spools") or "0"})
    if kind == "slot.cleared":
        slot = _d(ev, "slot") or _d(ev, "before_slot") or say("event_slot_unknown")
        return say("event_title_slot_cleared", slot=slot), say("event_text_slot_cleared", name=_spool_name(ev), slot=slot)
    if kind == "hub.started":
        ver = _d(ev, "version")
        return say("event_title_hub_started"), (say("event_text_hub_started_version", version=ver) if ver
                                                 else say("event_text_hub_started"))
    if kind == "hub.updated":
        to_v = _d(ev, "to")
        return say("event_title_hub_updated"), (say("event_text_hub_updated_to", version=to_v) if to_v
                                                 else say("event_text_hub_updated"))
    if kind == "hub.restored":
        b = _d(ev, "backup")
        return say("event_title_hub_restored"), (say("event_text_hub_restored_from", backup=b) if b
                                                  else say("event_text_hub_restored"))
    if kind == "backup.finished":
        f = _d(ev, "file")
        return say("event_title_backup_finished"), (say("event_text_backup_finished_file", file=f) if f
                                                     else say("event_text_backup_finished"))
    if kind == "backup.failed":
        r = _d(ev, "reason")
        return say("event_title_backup_failed"), (say("event_text_backup_failed_reason", reason=r) if r
                                                   else say("event_text_backup_failed"))
    if kind in ("device.paired", "device.removed"):
        name = sub.get("name") or sub.get("id") or say("alert_device_unknown")
        what = kind.split(".", 1)[1]
        text = (say("event_text_device_removed_idle", name=name, days=_d(ev, "days")) if _d(ev, "reason") == "idle"
                else say(f"event_text_device_{what}", name=name))
        return say(f"event_title_device_{what}", name=name), text
    if kind == "settings.changed":
        grp = _d(ev, "group") or _d(ev, "feature") or say("event_settings_group_hub")
        names = _d(ev, "names")
        if changes := _d(ev, "changes"):
            return say("event_title_settings_changed", group=grp), changes
        return say("event_title_settings_changed", group=grp), (say("event_text_settings_changed_names", names=names)
                                                                  if names else say("event_text_settings_changed", group=grp))
    if kind in ("printer.added", "printer.changed", "printer.removed"):
        what = kind.split(".", 1)[1]
        return say(f"event_title_printer_{what}", printer=_printer(ev)), say(f"event_text_printer_{what}",
                                                                               printer=_printer(ev))
    if kind == "catalog.changed":
        what = _d(ev, "what").replace("_", " ") or say("event_catalog_updated")
        return say("event_title_catalog_changed"), say("event_text_catalog_changed", what=what)
    if kind == "usage.undone":
        return (say("event_title_usage_undone", printer=_printer(ev)),
                say("event_text_usage_undone", grams=number(_d(ev, "grams")), job=_job(ev)))
    if kind == "usage.reported":     # a printer report: an audit fact only, never counted (its job's entry counts)
        return (say("event_title_usage_reported", printer=_d(ev, "printer") or say("alert_printer_unknown")),
                say("event_text_usage_reported", grams=number(_d(ev, "grams")), spool=_d(ev, "spool")))
    if kind == "record.changed":
        what = _d(ev, "what") or say("event_record_changed")
        return say("event_title_record_changed"), say("event_text_record_changed", what=what)
    if kind == "auth.login":
        user = _actor_name(ev)
        method, ip, surface = _d(ev, "method"), _d(ev, "ip"), _d(ev, "surface")
        title = say("event_auth_login", user=user, method=method)
        return title, ", ".join(p for p in (user, method, surface, ip) if p)
    if kind == "auth.login_failed":
        username = _d(ev, "username") or _actor_name(ev)
        method, ip, reason = _d(ev, "method"), _d(ev, "ip"), _d(ev, "reason")
        title = say("event_auth_login_failed", user=username, method=method)
        return title, ", ".join(p for p in (username, method, reason, ip) if p)
    if kind == "auth.logout":
        user = _actor_name(ev)
        surface = _d(ev, "surface")
        title = say("event_auth_logout", user=user)
        return title, ", ".join(p for p in (user, surface) if p)
    if kind == "auth.denied":
        user = _actor_name(ev)
        method, path, required = _d(ev, "method"), _d(ev, "path"), _d(ev, "required")
        title = f"Access denied for {user}" if user else "Access denied"
        return title, ", ".join(p for p in (method, path, required) if p)
    if kind == "auth.mfa_enrolled":
        username = _d(ev, "username") or _actor_name(ev)
        method = _d(ev, "method")
        title = f"MFA enrolled for {username}" if username else "MFA enrolled"
        return title, ", ".join(p for p in (username, method) if p)
    if kind == "auth.mfa_failed":
        username = _d(ev, "username") or _actor_name(ev)
        method, ip, reason = _d(ev, "method"), _d(ev, "ip"), _d(ev, "reason")
        title = f"MFA failed for {username}" if username else "MFA verification failed"
        return title, ", ".join(p for p in (username, method, reason, ip) if p)
    if kind == "enterprise.user_changed":
        target = _d(ev, "target") or sub.get("name") or sub.get("id") or ""
        action, role = _d(ev, "action"), _d(ev, "role")
        title = say("event_enterprise_user_changed", user=target, action=action)
        return title, ", ".join(p for p in (target, action, role, _d(ev, "reason"), _d(ev, "directory")) if p)
    if kind == "enterprise.policy_changed":
        setting, state = _d(ev, "setting"), _d(ev, "state")
        title = say("event_enterprise_policy_changed", policy=setting)
        return title, ", ".join(p for p in (setting, state) if p)
    if kind == "enterprise.role_changed":
        role, action = _d(ev, "role"), _d(ev, "action")
        title = f"Role {role} {action}".strip() if (role or action) else "Enterprise role changed"
        return title, ", ".join(p for p in (role, action) if p)
    if kind == "enterprise.session_revoked":
        target = _d(ev, "target") or sub.get("name") or sub.get("id") or ""
        sid, reason = _d(ev, "session_id"), _d(ev, "reason")
        title = f"Session revoked for {target}" if target else "Enterprise session revoked"
        return title, ", ".join(p for p in (target, sid, reason) if p)
    if kind == "enterprise.sso_changed":
        provider, action = _d(ev, "provider"), _d(ev, "action")
        title = f"SSO {provider} {action}".strip() if (provider or action) else "Enterprise SSO updated"
        return title, ", ".join(p for p in (provider, action) if p)
    if kind == "enterprise.service_account_changed":
        target = _d(ev, "target") or sub.get("name") or sub.get("id") or ""
        action, role = _d(ev, "action"), _d(ev, "role")
        title = f"Service account {target} {action}".strip() if (target or action) else "Service account changed"
        return title, ", ".join(p for p in (target, action, role) if p)
    if kind == "auth.setup_code_used":
        op, ip, reason = _d(ev, "op"), _d(ev, "ip"), _d(ev, "reason")
        return say("event_auth_setup_code_used", op=op), ", ".join(p for p in (op, reason, ip) if p)
    if kind == "enterprise.setup_code_fallback":
        return say("event_enterprise_setup_code_fallback", state=_d(ev, "state")), ""
    if kind == "enterprise.admin_login_lost":
        target, reason = _d(ev, "target"), _d(ev, "reason")
        if not target:          # the state check: no account's removal, the Hub's state
            return say("event_enterprise_admin_sign_in_lost", reason=reason), reason
        return (say("event_enterprise_admin_login_lost", target=target, reason=reason),
                ", ".join(p for p in (target, reason) if p))
    if kind == "enterprise.db_config_missing":
        return say("event_enterprise_db_config_missing", process=_d(ev, "process")), _d(ev, "path")
    if kind == "cert.changed":
        action, subject = _d(ev, "action"), _d(ev, "subject")
        expires = _d(ev, "expires")
        title = say("event_cert_changed", action=action)
        return title, ", ".join(p for p in (action, subject, expires) if p)
    if kind == "cert.expiring":
        subject, expires, days_left = _d(ev, "subject"), _d(ev, "expires"), _d(ev, "days_left")
        title = f"Certificate expiring for {subject}" if subject else "Certificate expiring"
        return title, ", ".join(p for p in (subject, expires, days_left) if p)
    if kind == "siem.gap":
        count, reason = _d(ev, "count"), _d(ev, "reason")
        first, last = _d(ev, "first"), _d(ev, "last")
        return say("event_siem_gap", count=count, reason=reason), ", ".join(p for p in (first, last) if p)
    if kind == "siem.anchor":
        return say("event_siem_anchor", head_id=_d(ev, "head_id")), _d(ev, "head_hash")
    if kind == "enterprise.audit_rejected":
        return say("event_audit_rejected", kind=_d(ev, "rejected")), _d(ev, "error")
    if kind == "auth.factor_enrolled":
        username = _d(ev, "username") or _actor_name(ev)
        provider = _d(ev, "provider") or _d(ev, "method")
        title = say("event_auth_factor_enrolled", username=username) if username else say("event_auth_factor_enrolled_anon")
        return title, ", ".join(p for p in (username, provider, _d(ev, "name")) if p)
    if kind == "auth.factor_revoked":
        username = _d(ev, "username") or _d(ev, "target") or _actor_name(ev)
        provider = _d(ev, "provider") or _d(ev, "method")
        title = say("event_auth_factor_revoked", username=username) if username else say("event_auth_factor_revoked_anon")
        return title, ", ".join(p for p in (username, provider, _d(ev, "reason")) if p)
    if kind == "auth.step_up":
        username = _d(ev, "username") or _actor_name(ev)
        provider = _d(ev, "provider") or _d(ev, "method")
        title = say("event_auth_step_up", username=username) if username else say("event_auth_step_up_anon")
        return title, ", ".join(p for p in (username, provider, _d(ev, "surface"), _d(ev, "ip")) if p)
    if kind == "auth.passkey_cloned":
        username = _d(ev, "username") or _actor_name(ev)
        title = say("event_auth_passkey_cloned", username=username) if username else say("event_auth_passkey_cloned_anon")
        return title, ", ".join(
            p for p in (username, _d(ev, "credential_id"), _d(ev, "stored_count"), _d(ev, "received_count"),
                        _d(ev, "ip"), _d(ev, "rp_id")) if p
        )
    if kind == "auth.recovery_under_phr":
        username = _d(ev, "username") or _actor_name(ev)
        title = (say("event_auth_recovery_under_phr", username=username) if username
                 else say("event_auth_recovery_under_phr_anon"))
        return title, ", ".join(
            p for p in (username, _d(ev, "surface"), _d(ev, "role"), _d(ev, "ip")) if p
        )
    if kind == "audit.pruned":
        part = _d(ev, "partition")
        if part in ("events-hole", "events-head", "events-old"):
            kept = _d(ev, "unchained")
            if part == "events-old":
                name = "event_audit_hole_old_kept" if kept else "event_audit_hole_old"
            else:
                name = "event_audit_hole_kept" if kept else "event_audit_hole"
            title = say(name, first=_d(ev, "first_id"),
                        last=_d(ev, "below_id"), count=_d(ev, "removed"), ids=kept)
            return title, ""       # the title names the ids and the count
        if part == "events-unexplained":
            return say("event_audit_unexplained", first=_d(ev, "first_id"), last=_d(ev, "below_id"), by=_d(ev, "by")), ""
        if part in ("events-passed", "events-lost"):
            return say("event_audit_passed" if part == "events-passed" else "event_audit_lost", ids=_d(ev, "ids")), ""
        title = say("event_audit_pruned", partition=part) if part else say("event_audit_pruned_anon")
        return title, ", ".join(p for p in (part, _d(ev, "below_id"), _d(ev, "removed")) if p)
    if kind == "audit.restored":
        mode = _d(ev, "mode")
        title = say("event_audit_restored", mode=mode) if mode else say("event_audit_restored_anon")
        return title, ", ".join(p for p in (_d(ev, "restore_id"), mode) if p)
    if kind == "audit.spool_broken":
        src = _d(ev, "source")
        title = say("event_audit_spool_broken", source=src) if src else say("event_audit_spool_broken_anon")
        return title, ", ".join(p for p in (src, _d(ev, "file"), _d(ev, "reason")) if p)
    if kind == "audit.chain_merge":
        return say("event_audit_chain_merge"), ", ".join(
            p for p in (_d(ev, "db_head_id"), _d(ev, "file_head_id"), _d(ev, "imported")) if p
        )
    if kind == "enterprise.db_state":
        state = _d(ev, "state")
        title = say("event_enterprise_db_state", state=state) if state else say("event_enterprise_db_state_anon")
        reason = _d(ev, "reason")
        if state == "refused":     # the watcher stores a code: the sentence is in the reader's language
            reason = say(_DB_REFUSED.get(reason, "event_enterprise_db_refused_other"))
        return title, ", ".join(p for p in (state, _d(ev, "check"), reason, _d(ev, "detail")) if p)
    if kind == "enterprise.db_drill":
        ok = _d(ev, "ok")
        title = say("event_enterprise_db_drill_ok") if ok in ("true", "1", "yes") else say("event_enterprise_db_drill_failed")
        return title, ", ".join(p for p in (_d(ev, "duration_s"), _d(ev, "reason")) if p)
    if kind == "enterprise.db_upgraded":
        to_m = _d(ev, "to_major")
        title = say("event_enterprise_db_upgraded", major=to_m) if to_m else say("event_enterprise_db_upgraded_anon")
        return title, ", ".join(p for p in (_d(ev, "from_major"), to_m, _d(ev, "cluster")) if p)
    if kind == "enterprise.break_glass":
        action = _d(ev, "action") or _d(ev, "state")
        title = say("event_enterprise_break_glass", action=action) if action else say("event_enterprise_break_glass_anon")
        return title, ", ".join(p for p in (action, _d(ev, "reason"), _d(ev, "actor")) if p)
    if kind == "enterprise.removed":
        if str(_d(ev, "moved_database_xml")).startswith("unreadable-record-"):    # no removal known to be complete
            return say("event_enterprise_removal_unreadable"), str(_d(ev, "backup"))
        return say("event_enterprise_removed"), ", ".join(
            p for p in (_d(ev, "backup"), _d(ev, "moved_database_xml")) if p)
    if kind == "enterprise.context_key_rotated":
        return say("event_enterprise_context_key_rotated"), ", ".join(
            p for p in (_d(ev, "actor"), _d(ev, "reason")) if p
        )
    return kind, ""


# where an alert's action goes: the place names the interfaces know (the Hub page's addresses)
_ACTION = {"print.runout": "printer", "print.paused": "printer", "print.failed": "printer", "printer.error": "printer",
           "print.finished": "printer", "printer.offline": "printer", "storage.low": "storage-use",
           "spool.low": "running-low", "device.down": "devices"}
# where an activity event's action goes (RTA-X0391): a printer that is still there, a place every interface knows
_ACTIVITY_ACTION = {"printer.added": "printer", "printer.changed": "printer"}
ACTION_LABELS = {"printer": "alert_open_printer", "storage-use": "alert_show_storage",
                 "running-low": "alert_show_low", "devices": "alert_open_devices"}


def action_of(ev: dict) -> dict | None:
    """{place, id} of the place that fixes the event, None for a kind with none."""
    sub = ev.get("subject") or {}
    if ev.get("kind") == "humidity.high":
        place = "printer" if sub.get("type") == "printer" else "devices"
        return {"place": place, "id": sub.get("id") or ""}
    if ev.get("kind") == "rule.alert":
        place = {"printer": "printer", "device": "devices"}.get(sub.get("type"))
        return {"place": place, "id": sub.get("id") or ""} if place else None
    place = _ACTION.get(ev.get("kind", "")) or _ACTIVITY_ACTION.get(ev.get("kind", ""))
    if place is None:
        return None
    return {"place": place, "id": "" if place == "storage-use" else (sub.get("id") or "")}


MASKED_TEXTS = 4096       # how many texts keep their masked form
MASKED_LENGTH = 2000      # a longer text is masked every time, which bounds the memory the kept ones take


_masked_by_digest: dict[bytes, str] = {}    # digest of a text -> its masked form; the text itself is not kept


def _masked(text: str) -> str:
    """`secrets(text)`, a pure function: an event's texts are the same at every poll. The key is a digest of the text
    as it was stored, so what stays in this process holds no secret."""
    if len(text) > MASKED_LENGTH:
        return secrets(text)
    key = hashlib.sha256(text.encode("utf-8", "surrogatepass")).digest()
    masked = _masked_by_digest.get(key)
    if masked is None:
        masked = secrets(text)
        if len(_masked_by_digest) >= MASKED_TEXTS:
            _masked_by_digest.clear()
        _masked_by_digest[key] = masked
    return masked


def _without_secrets(fields: dict, *names: str) -> dict:
    """A copy of `fields` with the secrets taken out of its texts, of all or of those in `names`."""
    return {k: _masked(v) if isinstance(v, str) and (not names or k in names) else v for k, v in fields.items()}


def event_view(ev: dict, settings: dict | None = None, *, predicates=None, hub=False) -> dict:
    """An event as the API gives it: what is stored, whether an alert type that is on covers it, and
    its title, sentence and action in the Hub's language. Any value can quote an error (`text`, `reason`, `detail`, `changes`
    and so on), and a name is typed by a person, so secrets are taken out of all of them here and not in `words`: the audit
    export and the SIEM rows are compared with what was stored."""
    title, text = map(_masked, words(ev))
    out = {"id": ev["id"], "at": ev["at"], "kind": ev["kind"], "severity": ev["severity"],
           "subject": _without_secrets(ev["subject"], "name"), "actor": _without_secrets(ev["actor"], "name"),
           "data": _without_secrets(ev["data"]),
           "condition": dict(ev["condition"]) if ev.get("condition") else None,
           "alert": alerts.is_alert(ev, settings, predicates=predicates, hub=hub), "title": title, "text": text, "action": action_of(ev)}
    for k in ("undo", "undone", "undo_of"):
        if k in ev:
            out[k] = ev[k]
    return out


# ---------------------------------------------------------------- GET api/events

def parse_time(text: str) -> str:
    """An ISO time (UTC `Z`, or with an offset) as the store writes times: `2026-11-17T04:00:00Z`."""
    from . import iso_time
    dt = iso_time.parse_utc(str(text))
    if dt is None:
        raise ValueError(f"{text!r} is not a time (2026-11-17T04:00:00Z)") from None
    if dt.microsecond:
        return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _spool_of(subject):
    """The spool a `spool:<id>` subject names now; None for another subject or a spool that cannot be read."""
    from . import inventory_backends, inventory_client
    kind, _, number = (subject or "").partition(":")
    if kind != "spool" or not number.isdecimal():
        return None
    try:
        return inventory_backends.configured_client(config.load(), timeout=3).get(f"spool/{number}")
    except (inventory_client.InventoryError, ValueError) as e:
        log.info("events of spool %s: its history is not cut at its start (%s)", number, type(e).__name__)
        return None


def events_answer(*, since: int | None = None, since_at: str | None = None, wait: float = 0, kinds=None,
                  limit: int = events.LIMIT_DEFAULT, alert: bool = False, callers=(),
                  activity: bool = False, subject: str | None = None, actor: str | None = None,
                  newest: int | None = None, audit=None, hub=False) -> dict:
    """`GET api/events`: {events, next, oldest, gap, test, conditions}; security events only with `audit` (an
    audit_read Decision or token, F-076). `since` (an id) or `since_at` (a time, UTC);
    `wait` up to 55 s waits for news; `alert` keeps only the events an alert type that is on covers (the cursor still
    moves over the others); `callers` are the keys this caller is known by (`device:<id>`, `client:<browser id>`),
    for the test alert it may be waiting for. `newest=N` answers the newest N matching events (oldest of them first)
    instead of the oldest page after `since`. Blocking: call it in a thread."""
    if since is not None and since_at:
        raise ValueError("give since or since_at, not both")
    store, settings = events.store(), alerts.load()
    predicates = alerts.configured_predicates()
    spool = _spool_of(subject)      # a number's older events may be of the spool that had it before
    deadline = time.monotonic() + min(max(float(wait or 0), 0.0), WAIT_MAX)
    cur, shown, res = max(int(since or 0), 0), [], {"events": [], "next": 0}
    while True:
        res = store.read(cur, limit, kinds, max(0.0, deadline - time.monotonic()),
                         since_at=since_at, activity=activity, subject=subject, actor=actor,
                         newest=events.LIMIT_MAX if newest and alert else newest, audit=audit)
        found = res["events"]
        if spool:
            res["events"] = [e for e in found if not spool_reuse.added_after(spool, e["at"])]
        shown = [e for e in res["events"] if alerts.is_alert(e, settings, predicates=predicates, hub=hub)] if alert else res["events"]
        if newest:
            shown = shown[-int(newest):]
        cur = res["next"]
        if shown or not found or newest:
            break
    oldest = res.get("oldest", store.oldest())
    gap = since is not None and oldest > 0 and since < oldest - 1
    return {"events": [event_view(e, settings, predicates=predicates, hub=hub) for e in shown], "next": cur, "oldest": oldest, "gap": bool(gap),
            "test": take_test(callers), "conditions": [event_view(c, settings, predicates=predicates, hub=hub) for c in store.conditions()]}


def newest(n: int = 50, kinds=None, *, audit=None) -> list[dict]:
    """The last `n` events (oldest first) with their views; security events only with `audit`."""
    settings = alerts.load()
    predicates = alerts.configured_predicates()
    return [event_view(e, settings, predicates=predicates)
            for e in events.store().read(kinds=kinds, newest=max(int(n), 1), audit=audit)["events"]]


# ---------------------------------------------------------------- the test alert

_tests: dict[str, tuple[float, dict]] = {}
_served: dict[str, int] = {}
_tlock = threading.Lock()


def test_body() -> dict:
    return {"title": say("alert_test_title"), "text": say("alert_test_text"),
            "at": iso_time.utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")}


def queue_test(caller: str) -> dict:
    """Keep one test alert for `caller` (`device:<id>` or `client:<browser id>`) for 60 seconds; the next
    `GET api/events` of that caller gives it once. Nothing is stored."""
    caller = str(caller or "").strip()
    if not caller:
        raise ValueError("a test alert needs a device or a client id")
    body = test_body()
    now = time.monotonic()
    with _tlock:
        for c in list(_tests):
            if _tests[c][0] <= now:
                del _tests[c]
        _tests.pop(caller, None)
        _tests[caller] = (now + TEST_SECONDS, body)
        while len(_tests) > 500:
            _tests.pop(next(iter(_tests)))
    return body


def _all_marker():
    return config.paths().state / TEST_FILE


def send_test_to_all() -> None:
    """The command line's test (as root): every client that asks within 60 seconds gets one (the Hub reads the file)."""
    f = _all_marker()
    f.parent.mkdir(parents=True, exist_ok=True)
    events.EventStore()._atomic(f, (datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") + "\n").encode("ascii"))


def take_test(callers=()) -> dict | None:
    """The test waiting for one of `callers`, once; None when there is none."""
    callers = [c for c in callers if c]
    if not callers:
        return None
    now = time.monotonic()
    with _tlock:
        for c in list(_tests):
            if _tests[c][0] <= now:
                del _tests[c]
        for c in callers:
            if c in _tests:
                return _tests.pop(c)[1]
        try:
            st = _all_marker().stat()
        except OSError:
            return None
        if time.time() - st.st_mtime > TEST_SECONDS:
            return None
        for c in callers:
            if _served.get(c) != st.st_mtime_ns:
                _served[c] = st.st_mtime_ns
                if len(_served) > 500:
                    _served.pop(next(iter(_served)))
                return test_body()
    return None


# ---------------------------------------------------------------- GET api/alerts and its write

def alerts_view(settings: dict | None = None, *, hub=True) -> dict:
    """`GET api/alerts`: {types: [{key, title, on, events, description}], last_spool_only, running_low_g,
    storage_warn_percent, storage_bad_percent}."""
    s = settings or alerts.load()
    contributed = alerts.contributed_types()
    return {"types": [{"key": k, "title": contributed[k].title if k in contributed else say(f"alerts_type_{k}"),
                       "on": bool(s["types"].get(k, False)), "events": list(kinds),
                       "description": say("alerts_type_device_down_hint") if k == "device_down" else ""}
                      for k, kinds, _on in alerts.all_types() if hub or k not in contributed or not contributed[k].hub_only],
            "last_spool_only": s["last_spool_only"], "running_low_g": s["running_low_g"],
            "storage_warn_percent": s["storage_warn_percent"], "storage_bad_percent": s["storage_bad_percent"],
            "humidity_high_pct": s["humidity_high_pct"]}


_NUMBERS = {"running_low_g": (alerts.LOW_G_MIN, alerts.LOW_G_MAX), "storage_warn_percent": (1, 99),
            "storage_bad_percent": (2, 100),
            "humidity_high_pct": (alerts.HUMIDITY_PCT_MIN, alerts.HUMIDITY_PCT_MAX)}


def whole(value, low: int, high: int, field: str | None = None) -> int:
    """`value` (a number or the text of one) as a whole number from `low` to `high`, or AlertsRefused."""
    if isinstance(value, str) and re.fullmatch(r"\s*\d+\s*", value):
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value != int(value) or not low <= value <= high:
        raise AlertsRefused(say("alerts_error_whole", low=low, high=high), field)
    return int(value)


def changes_of(body) -> dict:
    """The checked changes of a body {types, last_spool_only, running_low_g, storage_warn_percent,
    storage_bad_percent}; `types` may be {key: true or false} or the list GET api/alerts gives ([{key, on}]).
    Raises AlertsRefused naming the setting."""
    if not isinstance(body, dict):
        raise AlertsRefused(say("alerts_error_body"))
    out: dict = {}
    for field, value in body.items():
        if field == "types":
            pairs = ({t.get("key"): t.get("on") for t in value if isinstance(t, dict)} if isinstance(value, list)
                     else value if isinstance(value, dict) else None)
            if pairs is None:
                raise AlertsRefused(say("alerts_error_body"), "types")
            for key, on in pairs.items():
                if key not in alerts.all_keys():
                    raise AlertsRefused(say("alerts_error_type", type=key, types=", ".join(alerts.all_keys())), "types")
                if not isinstance(on, bool):
                    raise AlertsRefused(say("alerts_error_flag", field=key), "types")
            out["types"] = dict(pairs)
        elif field == "last_spool_only":
            if not isinstance(value, bool):
                raise AlertsRefused(say("alerts_error_flag", field=field), field)
            out[field] = value
        elif field in _NUMBERS:
            out[field] = whole(value, *_NUMBERS[field], field)
        else:
            raise AlertsRefused(say("alerts_error_unknown", field=field), field)
    return out


def security_types() -> tuple[str, ...]:
    """The alert types fed by security event kinds (event_kinds.is_security: setup_code, admin_login_lost): switching
    one on or off is an administrator action (E8a; api._security_alerts_denied)."""
    from . import event_kinds
    return tuple(k for k, kinds, _on in alerts.TYPES if any(event_kinds.is_security(kind) for kind in kinds))


def security_changes(body) -> list[str]:
    """The security alert types `body` would switch (on to off or off to on); [] when it leaves them as they are."""
    wanted = changes_of(body).get("types") or {}
    now = alerts.load()["types"]
    return [k for k in security_types() if k in wanted and bool(wanted[k]) != bool(now.get(k))]


def save(body, *, hub=True, administrator=True) -> dict:
    """The write behind `GET api/alerts` (the Hub page's `P settings/alerts` calls it in the Hub process; the command
    line as root writes the same file with the same code): checks the body, writes alerts.xml, returns the view."""
    changes = changes_of(body)
    now = alerts.load()
    requested = changes.get("types", {})
    for spec in alerts.contributed_types().values():
        if spec.hub_only and spec.key in requested:
            if not hub:
                raise AlertsRefused("This alert is configured in Hub settings.", "types")
            if not administrator and requested.pop(spec.key) != now["types"].get(spec.key, False):
                raise PermissionError("Only a Hub administrator can change this alert.")
    warn = changes.get("storage_warn_percent", now["storage_warn_percent"])
    bad = changes.get("storage_bad_percent", now["storage_bad_percent"])
    if warn >= bad:
        raise AlertsRefused(say("alerts_error_warn_below_bad", bad=bad), "storage_warn_percent")
    try:
        return alerts_view(alerts.save(changes), hub=hub)
    except alerts.AlertsError as e:
        raise AlertsRefused(str(e)) from None


# ---------------------------------------------------------------- GET api/spools/low and api/storage-use

def low_view(sm) -> dict:
    """`GET api/spools/low`: {threshold_g, spools: [{id, filament, material, color, remaining_g, location, in_stock,
    last_one}]}, least filament first."""
    return alerts.running_low(inventory_provider(sm).list_spools())


def storage_view(settings: dict | None = None) -> dict:
    """`GET api/storage-use`: {filesystems: [{path_label, path, total, free, percent_used, state, title}], items:
    [{key, title, bytes}]}."""
    got = alerts.storage_use(settings)
    return {"filesystems": [{**f, "title": say(f"storage_use_disk_{f['path_label']}")} for f in got["filesystems"]],
            "items": [{"key": i["key"], "title": say(f"storage_use_item_{i['key']}"), "bytes": i["bytes"]}
                      for i in got["items"]]}
