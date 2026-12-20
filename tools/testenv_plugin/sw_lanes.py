"""Which server test files run in the browser lane: the one answer for tools/testenv.sh, tools/testenv.ps1, the CI
shards (sw_shard.py) and server/tests/conftest.py.

A browser lane file starts a headless browser through Node (a tests/*.mjs driver), or is as sensitive to load as one
(test_menu_ui.py drives a terminal through a pty). Each of its tests gets the `browser_audit` mark at collection, so
`-m browser_audit` runs them on the browser workers (SPOOLWARDEN_TESTENV_AUDIT_WORKERS) and `-m "not browser_audit"` leaves them
out of the big non-browser run. The two selections are complements, so together they still run every test once.
server/tests/test_testenv_lanes.py fails when a file drives a browser and is not listed here.
"""
from __future__ import annotations

from fnmatch import fnmatch

BROWSER_LANE = (      # file name patterns of the tests that run on the browser workers
    "test_hub_*.py",
    "test_datastore_residual_readers.py",
    "test_rows_preview_errors.py",
    "test_w00_setup_state.py",
    "test_alerts_ui.py",
    "test_menu_ui.py",
    "test_web_app_audit.py",
    "test_webapp_offline_marks.py",
    "test_languages.py",
    "test_vodev_devices.py",
    "test_enterprise_ldap_live.py",
    "test_print_management_fleet_ui.py",
    "test_print_management_queue_ui.py",
    "test_print_management_stage4_6_ui.py",
    "test_mr_at_x0056_x0134_relock.py",
    "test_mr_at_x0001_enterprise_off_view.py",
    "test_mr_at_x0051_one_time_secrets.py",
    "test_mr_at_x0335_deep_link_gate.py",
    "test_mr_at_x0366_toast_in_dialog.py",
    "test_mr_at_x0374_failed_reads_say_so.py",
    "test_mr_at_x0383_enterprise_capacity.py",
    "test_mr_at_x0386_restore_preview_failure.py",
    "test_mr_at_x0392_changed_certificate.py",
    "test_mr_at_x0392_real_tls_reader.py",
    "test_mr_at_w3b_inventory_screens.py",
    "test_mr_at_w3b_layout.py",
    "test_mr_at_w3b_overview_devices_tile.py",
    "test_mr_at_w3b_page_icon.py",
    "test_mr_at_w3b_reader_corrections.py",
    "test_mr_at_w3b_recent_list.py",
    "test_mr_at_w3b_spools_list.py",
    "test_mr_at_w3b_storage_editor.py",
    "test_mr_at_w4_x0014_x0087_saml_cert_key.py",
    "test_mr_at_w4_x0028_assignment_scope.py",
    "test_mr_at_w4_x0062_restart_poll.py",
    "test_mr_at_w4_x0181_x0057_mfa_enroll.py",
    "test_mr_at_w4_x0301_encrypted_restore.py",
    "test_mr_at_w4_x0314_alert_ranges.py",
    "test_mr_at_w4_x0375_enterprise_backup_password.py",
    "test_mr_at_w4l_x0009_policy_version.py",
    "test_mr_at_w4l_x0028_owner_and_pages.py",
    "test_mr_at_w4l_x0028_pool_filter.py",
    "test_mr_at_w4l_x0168_demo_available.py",
    "test_mr_at_w4l_x0226_turn_off_kept.py",
    "test_mr_at_w4l_x0375_backups_stalled.py",
    "test_mr_at_ml_x0028_stale_publish.py",
    "test_mr_at_ml_x0083_named_controls.py",
    "test_mr_at_ml_x0158_pc_failure_shown.py",
    "test_mr_at_ml_x0224_key_note_kept.py",
    "test_mr_at_ml_x0382_service_logs_reached.py",
    "test_mr_at_x0059_x0154_enterprise_error.py",
    "test_mr_at_x0075_forget_while_locked.py",
    "test_mr_at_x0096_x0367_saved_reports.py",
    "test_mr_at_x0097_assurance_code.py",
    "test_mr_at_x0099_x0250_production_views.py",
    "test_mr_at_x0123_body_timeout.py",
    "test_mr_at_x0130_live_refresh_order.py",
    "test_mr_at_x0132_lineage_order.py",
    "test_mr_at_x0149_mfa_token_entry.py",
    "test_mr_at_x0158_phone_presets_failure.py",
    "test_mr_at_x0168_demo_not_mounted.py",
    "test_mr_at_x0185_features_pending_apply.py",
    "test_mr_at_x0194_export_validate_toast.py",
    "test_mr_at_x0212_production_not_on.py",
    "test_mr_at_x0221_prompt_busy_button.py",
    "test_mr_at_x0222_feature_change_notes.py",
    "test_mr_at_x0223_activity_user_filter.py",
    "test_mr_at_x0256_refused_change_value.py",
    "test_mr_at_x0257_card_watchers.py",
    "test_mr_at_x0315_create_line_template.py",
    "test_mr_at_x0334_database_banner.py",
    "test_mr_at_x0360_job_log_toggle.py",
    "test_mr_at_x0368_unknown_model_counted.py",
    "test_mr_at_x0380_printers_list_errors.py",
    "test_mr_at_x0381_plugin_manifest_failure.py",
    "test_mr_at_x0385_confirm_refusal_text.py",
    "test_mr_at_x0388_unlock_sign_in_needed.py",
    "test_mr_at_x0391_activity_links.py",
    "test_mr_at_x0394_form_error_summary.py",
    "test_mr_at_x0396_restart_late_hang.py",
    "test_nav_label_lines.py",
    "test_nav_rail_focus.py",
)


def is_browser_file(name: str) -> bool:
    """`name` is a test file's base name (test_hub_recent.py)."""
    return any(fnmatch(name, pattern) for pattern in BROWSER_LANE)
