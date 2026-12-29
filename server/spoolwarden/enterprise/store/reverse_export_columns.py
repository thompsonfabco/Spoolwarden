"""The columns of every table of the database, classified for the files under native/ (`reverse_export_native`): a column is
written only when `ALLOWED` names it, and `WITHHELD` says why the rest are not. A test walks the schema and fails for a
column that neither names."""
from __future__ import annotations

PASSWORD = "a password hash"                              # why a column is withheld
SEED = "a second-factor seed"                             # why a column is withheld
KEY = "a key the database signs with"                     # why a column is withheld
TOKEN = "the hash of a token, code or one-time value"     # why a column is withheld
ONCE = "a value used once to prove a sign-in"             # why a column is withheld
SEALED = "sealed: a secret"                               # why a column is withheld
BODY = "may hold token hashes"                            # why a column is withheld


def _c(names: str) -> tuple[str, ...]:
    return tuple(names.split())


ALLOWED: dict[str, tuple[str, ...]] = {     # table -> the columns that are written
    "audit.chain_head": _c("singleton last_id chain_id chain_hash pruned_below pruned_anchor_hash last_stored_at"),
    "audit.chain_start": _c("kind from_id"),
    "audit.condition": _c(
        "key state event_id event_at event_kind event_severity subject_type subject_id subject_name actor_type "
        "actor_id actor_name value_names value_values raised_by"),
    "audit.event": _c(
        "id stored_at at kind severity subject_type subject_id subject_name actor_type actor_id actor_name "
        "actor_user_id condition_key condition_state undo_of security value_names value_values chain_version "
        "prev_hash hash written_by unchained_security"),
    "audit.kind": _c("name security writer condition condition_base"),
    "audit.prune_log": _c("id at partition_name below_id anchor_hash removed keep_days by_role"),
    "audit.siem_target": _c(
        "target last_id failures gaps anchored_at anchor_event_id retry_at stuck_id stuck_n last_error updated_at "
        "anchored_id"),
    "audit.spool_seen": _c("spool_id event_id drained_at written_by"),
    "auth.attempt": _c("reservation key at"),
    "auth.attempt_counter": _c("key touched_at"),
    "auth.challenge": _c("purpose pending_ref user_id rp_id uv_required created_at expires_at"),
    "auth.code_grant": _c("client admin_level created_at expires_at"),
    "auth.network_marker": _c("until"),
    "auth.pkce_code": _c(
        "user_id client_type redirect_uri auth_method amr aal phishing_resistant auth_time idp_acr saml_name_id "
        "saml_session_index oidc_sid minted_by expires_at"),
    "auth.seal_credential": _c("session_id credential_id"),
    "auth.session": _c(
        "id user_id kind client_type auth_method amr aal phishing_resistant auth_time idp_acr client_ip "
        "user_agent created_at last_seen_at expires_at abs_expires_at idle_s sliding_s saml_name_id "
        "saml_session_index oidc_sid minted_by"),
    "auth.session_revocation": _c("subject at"),
    "auth.session_seal": _c("session_id user_id factor_count aal amr sealed_at last_used_at idle_s expires_at"),
    "auth.signin_pending": _c(
        "user_id client_kind client_type client_ip network redirect_uri first_method amr phishing_resistant "
        "satisfied fails reauth reauth_min_aal reauth_requested_at created_at expires_at"),
    "auth.signin_proof": _c("user_id satisfied amr credential_ids created_at expires_at"),
    "ctx.key": _c("singleton created_at"),
    "delivery.pm_webhook_delivery": _c(
        "delivery_id seq subscription_id owner_id event_kind idempotency_key body attempt status last_error "
        "last_status_code created_at next_attempt_at lease_until failed_at"),
    "delivery.pm_webhook_dropped": _c("owner_id dropped"),
    "delivery.pm_webhook_egress": _c("address"),
    "delivery.pm_webhook_seen": _c("owner_id idempotency_key seen_at"),
    "delivery.pm_webhook_subscription": _c("id owner_id project_key pool_id url event_kinds description created_at revoked_at"),
    "delivery.push_subscription": _c("endpoint_sha256 seq created_at lang delivery owner_user_id"),
    "delivery.share_state": _c("record_id entries failed_reason failed_at"),
    "delivery.webhook_delivery": _c("id seq rule version event_id kind stamp fingerprint state attempts due"),
    "delivery.webhook_rule": _c("id seq version url private_ip kinds enabled enterprise issuer position"),
    "devices.connector_client": _c("client_id metadata"),
    "devices.connector_token": _c("kind client_id expires_at"),
    "devices.endpoint_pin": _c("kind key fingerprint updated_at"),
    "devices.hub": _c("singleton hub_id"),
    "devices.overview_layout": _c("account_hash widgets updated_at"),
    "devices.paired_device": _c("device_id name scope role paired_at last_seen_at expires_at claimed_at body"),
    "devices.pairing_invite": _c("device_id expires_at attempts"),
    "devices.pairing_spent_code": _c("spent_at"),
    "devices.pc_sync_binding": _c("device_id verified_at"),
    "devices.reader_config": _c("token_id config_version ota_now reboot_now settings"),
    "devices.reader_seen": _c("token_id build last_seen"),
    "devices.reader_token": _c("token_id name created_at"),
    "devices.reader_token_counter": _c("singleton next_id"),
    "devices.station_request": _c("row_id id request_id state expires_at body"),
    "federation.oidc_flow": _c("redirect_uri client network pending_ref created_at expires_at"),
    "federation.oidc_logout_jti": _c("until"),
    "federation.saml_assertion_seen": _c("assertion_id expires_at"),
    "federation.saml_request": _c("id client network created_at expires_at"),
    "federation.scim_token": _c("singleton created_at"),
    "identity.app_user": _c(
        "id username username_key display_name email source issuer subject role_id active must_change_password "
        "webauthn_handle created_at updated_at last_login_at disabled_at disabled_by scim_managed written_by"),
    "identity.credential": _c("id user_id type state name created_at changed_at last_used_at expires_at written_by"),
    "identity.credential_password": _c("credential_id type"),
    "identity.credential_totp": _c("credential_id type last_step"),
    "identity.credential_type": _c("id roles phishing_resistant secret_table"),
    "identity.credential_webauthn": _c("credential_id type cred_id public_key sign_count rp_id aaguid transports uv backup_eligible backup_state"),
    "identity.enrol_code": _c("user_id issued_by issued_at expires_at"),
    "identity.helper_attempt": _c("id user_id at refunded"),
    "identity.recovery_code": _c("credential_id type n used_at"),
    "identity.service_account": _c("id name role_id owner_id created_by created_at expires_at active last_used_at"),
    "identity.service_account_cidr": _c("service_account_id cidr"),
    "identity.service_account_disable": _c("service_account_id reason at written_by"),
    "identity.service_account_use": _c("service_account_id at ip"),
    "intake.failed_read": _c("holder read_id hint tag_uid created_at"),
    "intake.failed_read_photo": _c("holder read_id n jpeg"),
    "intake.history_photo": _c("record_id n jpeg"),
    "intake.history_record": _c("record_id published_at save_key version body"),
    "intake.order_line": _c("id seq ordered_on seller material color weight_g price currency qty spool_id notes imported_at"),
    "intake.pending_read": _c("read_id body created_at"),
    "intake.pending_read_photo": _c("read_id n jpeg"),
    "intake.read_stamp": _c("id taken_at device"),
    "intake.save_record": _c("key record aside reserved finished"),
    "inventory.field": _c("entity key name order unit field_type default_value choices multi_choice"),
    "inventory.filament": _c("id vendor_id payload payload_json"),
    "inventory.import_report": _c(
        "id kind finished source_kind source_url source_version source_cert_sha256 source_file_sha256 vendors "
        "filaments spools fields settings difference anomalies printers printers_pending notes"),
    "inventory.meta": _c("key value"),
    "inventory.named_lock": _c("name"),
    "inventory.rating_v1": _c("authority product entry facts added"),
    "inventory.receipt": _c(
        "installation producer operation_id producer_binding operation_kind request_digest dataset_generation "
        "outcome result_kind result_id response_status response ledger_printer_id ledger_entry_id "
        "reversed_operation_id created_at completed_at compacted_at"),
    "inventory.save_intent": _c(
        "installation producer save_id request_digest dataset_generation spool_id spool_registered pending_uid "
        "keep_sealed link_state created_at linked_at"),
    "inventory.setting": _c("key value"),
    "inventory.spool": _c("id filament_id payload payload_json"),
    "inventory.tare_v1": _c("authority spool registered vendor line construction revision grams uncertainty"),
    "inventory.usage_entry": _c(
        "source_kind printer_id id month at job file started ended status outcome filament_mm grams spool_id slot "
        "observe material vendor name color_hex printer_name error inventory_authority spool_registered "
        "price_amount price_weight_g price_currency price_source print_id print_row run state attempt used_before "
        "event_published event_material undone_at credit_state why earlier"),
    "inventory.vendor": _c("id payload payload_json"),
    "inventory.write_gate": _c("singleton_id state holder started expires"),
    "monitoring.alert_schedule": _c("user_ref schedule"),
    "monitoring.alert_settings": _c("singleton document"),
    "monitoring.battery_state": _c("device epoch sequence low reported_at last_low_at policy pending_incident"),
    "monitoring.drying_session": _c(
        "scope authority id spool_ids temperature_kind temperature_c dryer_location source state started_at "
        "ended_at duration_seconds outcome"),
    "monitoring.environment_policy": _c("scope authority revision document"),
    "monitoring.observation_cursor": _c("source epoch sequence"),
    "monitoring.observation_day": _c("utc_day source metric samples valid minimum maximum first_received last_received projection"),
    "monitoring.projection_evidence": _c(
        "utc_day source receiver epoch sequence binding_revision location observed_at received_at quality "
        "humidity_pct temperature_c transition reference policy_revision policy_authority"),
    "monitoring.sample": _c("id metric source value at observation"),
    "monitoring.sensor_binding": _c("device revision scope epoch model firmware location reference contact battery calibration effective_at"),
    "ops.acme_account": _c("directory_url account_url created_at"),
    "ops.api_client_list": _c("singleton bind clients revision"),
    "ops.assurance_sample": _c("bucket at authority document"),
    "ops.assurance_setting": _c("singleton enabled"),
    "ops.command_barrier": _c("printer_ref wall mark"),
    "ops.digest_schedule": _c("user_ref cadence quiet since period start_date inbox_ref"),
    "ops.drill_result": _c("singleton ok at duration_s failures_in_a_row reason removed_by_never_wider"),
    "ops.equivalence_policy": _c("authority revision document"),
    "ops.follow_queue": _c("id change printer_id queued_at batch_id"),
    "ops.health_acknowledged": _c("authority evidence"),
    "ops.hub_document": _c("name doc unreadable version"),
    "ops.hub_lock": _c("name"),
    "ops.hub_usage_state": _c("kind printer name body updated_at"),
    "ops.inventory_outbox": _c(
        "operation_id producer method path request_body request_digest dataset_id state created_at updated_at "
        "not_sent_at seen_at requested_by"),
    "ops.inventory_preference": _c("scope authority data updated_at"),
    "ops.inventory_selection": _c("selection_key generation imported_identity imported_generation"),
    "ops.ldap_sync_snapshot": _c("singleton pass_id server checked_count gone_user_ids taken_at expires_at"),
    "ops.maintenance_attempt": _c("task_key revision attempted_at"),
    "ops.note": _c("name at value"),
    "ops.price_currency": _c("authority_sha256 currency"),
    "ops.printer_maintenance_publication": _c("singleton sampled sampled_mark"),
    "ops.printer_maintenance_request": _c("singleton requested_at"),
    "ops.printer_maintenance_status": _c("printer_id family state online observed mark"),
    "ops.process": _c("name"),
    "ops.process_role": _c("process role"),
    "ops.recall_list": _c("authority revision document"),
    "ops.rule_cursor": _c("singleton event_id"),
    "ops.rule_intent": _c("rule event_id action arguments status definition seq event_digest reason"),
    "ops.schema_migration": _c("version name kind sha256 release applied_at applied_by"),
    "ops.schema_state": _c("singleton version compatible_from updated_at"),
    "ops.shopping_policy": _c("authority filament_id data revision"),
    "ops.storage_layout": _c("singleton document revision"),
    "ops.task": _c("name"),
    "ops.task_grant": _c("process task"),
    "ops.workshop_ack": _c("handoff person at"),
    "ops.workshop_center": _c("id department project members"),
    "ops.workshop_choice": _c("person center_id"),
    "ops.workshop_fact": _c(
        "event_id kind at origin spool registered printer entry grams person provenance evidence center_id "
        "department project occurred_at verified_actor undo_of reversed_by"),
    "ops.workshop_group": _c("id label printers"),
    "ops.workshop_handoff": _c("id created author recipient note care_count evidence"),
    "ops.workshop_handoff_care": _c("handoff printer task label unit remaining"),
    "policy.config_secret": _c("name updated_at updated_by"),
    "policy.device_role": _c("version kind role_id"),
    "policy.document": _c(
        "version created_at written_by actor_type actor_id actor_name reason document document_sha256 toggles_on "
        "admins_local_only password_max_age_days browser_idle_s browser_abs_s client_sliding_s client_abs_s "
        "sso_client_sliding_s sso_client_abs_s max_sessions_per_user manager_min_aal admin_min_aal "
        "auditor_min_aal sso_mfa_contexts step_up_directory_exempt step_up_service_accounts_exempt "
        "service_accounts_delegated_max_days audit_keep_days"),
    "policy.function": _c("name section manager_scope canonical_key"),
    "policy.group_rule": _c("version source kind ord group_exact group_lower role_id"),
    "policy.role": _c("id name builtin device admin_class created_at updated_at written_by"),
    "policy.role_grant": _c("role_id scope name level"),
    "policy.source_setting": _c("version source issuer jit default_role"),
    "printer.care_entry": _c("printer_id kind entry_id seq at body"),
    "printer.care_meter_reading": _c("printer_id unit at total source"),
    "printer.care_record": _c("printer_id version document"),
    "printer.klipper_detection": _c("serial model_key system_key verified hostname reasons"),
    "printer.klipper_slot_map": _c("serial entries revision"),
    "printer.manual_map_offer": _c("serial share"),
    "printer.mapping_status": _c("serial doc"),
    "printer.observed_interval": _c("printer_ref started_at ended_at state"),
    "printer.observed_total": _c("printer_ref busy_seconds"),
    "printer.registry": _c("printer_id seq family body revision"),
    "printer.slot_map": _c("serial doc updated"),
    "printer.slot_rename_intent": _c("singleton doc unreadable"),
    "printer.slot_snapshot": _c("serial corrupt kind doc saved_at"),
    "production.admission_context": _c(
        "context_id origin_epoch owner_id project_key operation target_generation destination submission_key "
        "request_digest normalization_version issued_at expires_at"),
    "production.artifact": _c("artifact_id owner_id byte_length digest created_at project_key"),
    "production.artifact_access": _c("access_id actor_id artifact_id opened_at"),
    "production.artifact_approval": _c(
        "approval_id reference_id artifact_id owner_id project_key reviewer_id configuration_digest "
        "configuration_revision policy_revision approved_at expires_at"),
    "production.artifact_blob": _c("digest byte_length chunk_count created_at"),
    "production.artifact_blob_cleaned": _c("digest byte_length cleaned_at"),
    "production.artifact_blob_hold": _c("digest expected_byte_length reason detected_at resolved_at resolved_by evidence"),
    "production.artifact_chunk": _c("digest seq data chunk_sha256"),
    "production.artifact_reference": _c(
        "reference_id artifact_id owner_id project_key parser_revision policy_revision manifest_digest "
        "quarantined parser_manifest"),
    "production.assignment_decision": _c(
        "decision_id plate_id owner_id project_key pool_id rule_set_id rule_revision algorithm_revision mode "
        "event_epoch plate_revision required_mass_g input_snapshot excluded_factors active_weight_sum candidates "
        "recommended_printer_id selected_printer_id override_reason created_by created_at"),
    "production.assignment_outbox_cursor": _c("cursor_name event_epoch last_stream_sequence last_rule_set_digest processed_projection_ids updated_at"),
    "production.assignment_rule_set": _c(
        "rule_set_id logical_id revision owner_id project_key pool_id name status mode auto_start definition "
        "definition_digest created_by created_at published_by published_at event_epoch"),
    "production.attempt": _c(
        "attempt_id plate_id artifact_id approval_id owner_id project_key printer_id qualification_id "
        "configuration_digest configuration_revision revision state no_start_proven run_identity "
        "previous_known_state"),
    "production.automation_grant": _c(
        "grant_id owner_id project_key scope_kind scope_id pool_id printer_id allowed_actions job_class armed_by "
        "arm_generation policy_revision qualification_id exclusion_qualification_id window_start window_end "
        "armed_at revoked_at revoked_by revoke_reason"),
    "production.automation_latch": _c(
        "scope_kind scope_id owner_id project_key pool_id armed latch_generation active_grant_id disarmed_at "
        "disarmed_by disarm_reason"),
    "production.circuit_binding": _c("circuit_id revision member_id printer_id active max_input_w"),
    "production.circuit_guard": _c("circuit_id revision"),
    "production.circuit_profile": _c(
        "circuit_id revision usable_budget_w external_allowance_w member_list_complete reviewer_id reviewed_at "
        "site_evidence"),
    "production.command_intent": _c(
        "command_id attempt_id owner_id project_key actor_id claim_id claim_generation operation_key action state "
        "event_id created_at revision grant_id latch_generation origin delegated_by"),
    "production.command_outbox": _c(
        "command_id delivery_epoch lease_owner lease_until send_admitted_at acknowledged_at lease_generation "
        "readiness_id observation_id confirm_intervention expected_circuit_id expected_circuit_revision "
        "expected_configuration_revision admitted_event_id result_detail"),
    "production.control": _c("singleton event_epoch last_sequence recovery_hold admission_open enrollment_started_at admission_epoch"),
    "production.cost_basis_snapshot": _c(
        "attempt_id plate_id owner_id project_key captured_at effective_at authority_id source_spool_id "
        "registration_marker source_revision source_price source_unit priced_grams currency currency_revision "
        "price_per_g missing_reason usage_input_id rate_evidence retain_until"),
    "production.endpoint_binding": _c("endpoint_id printer_id owner_id revision enabled"),
    "production.endpoint_target_revision": _c("kind target_id generation changed_at"),
    "production.energy_allocation": _c(
        "allocation_id interval_id owner_id project_key attempt_id printer_id bucket attribution_kind energy_wh "
        "rate_per_kwh currency energy_cost calc_version uncertainty_note"),
    "production.energy_interval": _c(
        "interval_id owner_id project_key meter_id parent_meter_id binding_id binding_revision tariff_id "
        "tariff_revision start_utc end_utc local_zone dst_fold method source_total_wh start_counter_wh "
        "end_counter_wh start_power_w end_power_w gap_seconds known_seconds quality calibration_revision "
        "calc_version correction_of reviewer_id reason provisional_until recorded_at retain_until"),
    "production.execution_claim": _c("claim_id attempt_id printer_id generation lease_owner lease_until state"),
    "production.export_job": _c(
        "export_id owner_id project_key actor_id report_kind format filters row_count byte_size metric_version "
        "created_at expires_at"),
    "production.external_exclusion_qualification": _c(
        "exclusion_id printer_id qualification_id mode resident_queue_verified startup_macro_verified "
        "delayed_action_verified alternate_paths_inventory residual_limits evidence_digest reviewer_id "
        "reviewed_at invalidated_at invalidation_reason"),
    "production.external_run": _c(
        "run_id printer_id owner_id registry_generation project_id pool_id source_family started_at last_state "
        "ended_at"),
    "production.file_retention": _c("singleton keep_days counted_until run_at run_files run_bytes"),
    "production.gateway_client_binding": _c(
        "service_account_id owner_id client_kind allowed_endpoints allowed_projects allowed_profiles "
        "allowed_operations require_mtls max_requests_per_min revision enabled created_at revoked_at"),
    "production.gateway_endpoint": _c(
        "endpoint_id owner_id slug display_name kind physical_binding_id pool_id binding_digest revision enabled "
        "allowed_host native_enabled allowed_profile_ids"),
    "production.gateway_endpoint_profile": _c(
        "endpoint_id profile_id profile_revision allow_upload allow_status allow_control allow_camera "
        "allow_typed_gcode_start"),
    "production.gateway_media_ticket": _c("endpoint_id endpoint_revision principal_kind principal_id owner_id issued_at expires_at revoked_at"),
    "production.gateway_protocol_profile": _c(
        "profile_id profile_revision slicer_build slicer_sha256 source_commit plugin_version plugin_sha256 "
        "os_platform printer_family printer_model firmware_version printer_authorization_mode gateway_version "
        "auth_mode tls_mode acl_revision preserves_admission_context status evidence_level feature_results "
        "evidence_refs reviewer approved_at invalidated_reason invalidated_at"),
    "production.gateway_virtual_file": _c(
        "alias endpoint_id owner_id project_key artifact_id reference_id attempt_id job_id quarantine_only "
        "origin_epoch submission_key context_id display_name created_at expires_at"),
    "production.health_projection": _c("projection_id state reason created_at delivered_at shared_event_id"),
    "production.idempotency_receipt": _c(
        "receipt_id owner_id project_key operation submission_key origin_epoch context_id request_digest job_id "
        "original_outcome recorded_at retain_until"),
    "production.inventory_authority": _c("singleton authority_id backend generation snapshot_digest reviewed_at verified"),
    "production.inventory_epoch_review": _c(
        "generation previous_authority authority_id backend snapshot_digest reviewed_at writer_trust "
        "ca_fingerprint custody_reference"),
    "production.job": _c(
        "job_id owner_id artifact_id created_at project_key request_payload request_digest reference_id "
        "destination revision recovery_held recovery_disposition work_order_id priority due_at"),
    "production.job_review": _c("review_id job_id action actor reason digest revision evidence recorded_at expires_at"),
    "production.lifecycle_edge": _c("machine from_state to_state guard"),
    "production.lifecycle_fact": _c("fact_id machine subject_id from_state to_state revision actor evidence recorded_at"),
    "production.maintenance_counter": _c("printer_id counter_kind owner_id project_key total_value last_raw_reading last_source last_observed_at"),
    "production.maintenance_due": _c(
        "due_id schedule_id printer_id owner_id project_key due_at counter_at_due state override_reviewer "
        "override_reason override_expires_at completion_ref updated_at"),
    "production.maintenance_schedule": _c(
        "schedule_id owner_id project_key printer_id name trigger_kind interval_value checklist_version "
        "checklist_schema enforce_lock active revision last_service_counter last_service_at created_at updated_at"),
    "production.maintenance_service_log": _c(
        "log_id schedule_id printer_id owner_id project_key checklist_version checklist_result calibration_ref "
        "actor recorded_at"),
    "production.material_load_review": _c(
        "review_id qualification_id artifact_id source_index revision authority_id authority_generation snapshot "
        "channels requirements reviewer evidence reviewed_at valid_until"),
    "production.material_reservation": _c(
        "reservation_id attempt_id owner_id project_key channel authority_id spool_id registration_marker "
        "authority_generation mapping_revision source_revision remaining_lower_g reserved_g reconciled_g "
        "expires_at state review_id source_basis circuit_id circuit_revision source_review_id allocation_group "
        "spool_sequence live_reconciled_at live_source_revision discrepancy_reason"),
    "production.meter_binding": _c(
        "binding_id meter_id owner_id project_key target_kind target_id effective_from effective_to revision "
        "reviewer_id site_evidence recorded_at retain_until"),
    "production.meter_source": _c(
        "meter_id owner_id project_key pool_id parent_meter_id name protocol endpoint_ref unit counter_width_bits "
        "calibration_revision accuracy_envelope_pct read_only_verified enabled revision created_at updated_at"),
    "production.observation_checkpoint": _c(
        "printer_id owner_id registry_generation event_epoch producer_session family first_seen sampled_at "
        "last_report last_state current_run connectivity"),
    "production.operator_task": _c(
        "task_id owner_id project_key pool_id printer_id plate_id attempt_id work_order_id task_kind state "
        "printer_generation idle_epoch config_revision evidence assigned_to completed_by completed_at "
        "escalate_after escalated_at invalidated_at invalidation_reason revision created_at"),
    "production.plate": _c("plate_id job_id artifact_id owner_id project_key ordinal revision state source_index expected_quantity"),
    "production.printer_guard": _c(
        "printer_id generation idle_epoch ready_sample ready_report ready_session ready_enrollment ready_snapshot "
        "maintenance_locked maintenance_revision unsettled_claim"),
    "production.printer_profile": _c(
        "printer_id owner_id project_id pool_id registry_generation revision config_digest configuration_floor "
        "configuration_changed_at"),
    "production.private_event": _c(
        "event_id event_epoch stream_sequence kind owner_id project_id pool_id printer_id occurred_at received_at "
        "source source_key payload scope_project_key scope_pool_key"),
    "production.private_outbox": _c("event_id created_at delivered_at"),
    "production.profile_qualification": _c(
        "qualification_id printer_id registration_generation profile_revision configuration_revision "
        "configuration_digest evidence_digest reviewer_id reviewed_at station_policy"),
    "production.provisional_load_plan": _c(
        "load_plan_id plate_id owner_id project_key printer_id authority_id authority_generation channels status "
        "expires_at created_at"),
    "production.readiness": _c(
        "readiness_id printer_id plate_id owner_id project_key checker_id idle_generation configuration_revision "
        "circuit_id circuit_revision tool_slot checked_at expires_at consumed_at invalidated_at snapshot "
        "plate_revision qualification_id checklist"),
    "production.receipt_tombstone": _c("receipt_id owner_id project_key recovery_state recorded_at"),
    "production.report_rollup": _c(
        "rollup_id owner_id project_key scope_digest report_kind period_start period_end iana_timezone currency "
        "status version predecessor_id calc_version coverage metrics evidence_horizon_ok unavailable_reasons "
        "provisional_until recorded_at retain_until reviewer_id correction_reason"),
    "production.reservation_reconciliation_event": _c(
        "reconciliation_id reservation_id attempt_id owner_id project_key event_kind delta_g observed_lower_g "
        "source_revision discrepancy_reason actor_id evidence occurred_at"),
    "production.run_inspection": _c(
        "inspection_id attempt_id plate_id revision actor accepted rejected reason recorded_at correction_of "
        "uninspected material_lot qualification_id defect_codes checklist"),
    "production.run_observation": _c(
        "observation_id attempt_id printer_id generation run_identity observed_state identity_proof operation_id "
        "artifact_digest plate_id event_epoch enrollment occurred_at recorded_at"),
    "production.scope_context_resolution": _c("context_id owner_id project_key submission_key submitted_job"),
    "production.scope_deployment": _c("singleton enabled revision"),
    "production.scope_domain": _c("department_key site_key project_scope"),
    "production.scope_membership": _c("user_id department_key site_key project_scope pool_scope"),
    "production.scope_pool_map": _c("owner_id project_key pool_id pool_scope"),
    "production.scope_project_map": _c("owner_id project_key department_key site_key project_scope"),
    "production.shift_handoff": _c(
        "handoff_id owner_id project_key pool_id outgoing_actor incoming_actor snapshot notes created_at "
        "acknowledged_at"),
    "production.spool_guard": _c(
        "authority_id spool_id registration_marker observed_at stock_revision stock_generation stock "
        "outstanding_g uncertain_count"),
    "production.submission_archive": _c(
        "receipt_id owner_id project_key submission_key context_id origin_epoch request_digest job_id "
        "original_outcome recovery_state recorded_at retain_until"),
    "production.submission_question": _c("question_id owner_id project_key submission_key created_at"),
    "production.submission_review": _c("review_id context_id question_id actor resolution evidence recorded_at"),
    "production.tariff_version": _c(
        "tariff_id owner_id project_key name revision currency iana_timezone effective_from effective_to schedule "
        "reviewer_id recorded_at retain_until"),
    "production.telemetry_ingest_loss": _c(
        "loss_id owner_id project_key source_kind source_id window_start dropped_count late_count gap_count "
        "updated_at"),
    "production.telemetry_sample": _c(
        "sample_id owner_id project_key pool_id source_kind source_id provider acquisition_id boot_epoch "
        "source_sequence sequence_origin observed_at_utc received_at_utc time_origin quantity unit numeric_value "
        "counter_wh power_w quality null_reason calibration_revision binding_revision attempt_id schema_version "
        "retain_until"),
    "production.upload_chunk": _c("upload_id chunk_offset data chunk_sha256"),
    "production.upload_session": _c(
        "upload_id owner_id project_key filename digest byte_length received state expires_at next_sweep "
        "parser_manifest manifest_digest artifact_id"),
    "production.usage_input": _c(
        "usage_id attempt_id owner_id project_key authority_id source_key source_revision observed_at recorded_at "
        "consumed_g missing_reason correction_of reviewer_id reason provisional_until retain_until"),
    "production.usage_link": _c("evidence_id attempt_id owner_id project_key usage_id reviewer reason recorded_at"),
    "production.usage_receipt": _c("owner_id printer_id registry_generation family source_id source_run happened_at"),
    "production.usage_source": _c(
        "evidence_id owner_id project_key pool_id printer_id registry_generation enrollment event_epoch family "
        "source_id source_run source_revision observed_at recorded_at authority_id authority_generation spool_id "
        "registration_marker reported_g status"),
    "production.work_guard": _c("work_id printer_id state"),
    "production.work_order": _c(
        "work_order_id owner_id project_key title customer_ref priority aging_cap_bonus due_at requested_quantity "
        "routing_policy state revision created_at updated_at"),
    "profiles.build": _c("stamp manifest slicer has_orca created_at"),
    "profiles.build_file": _c("stamp tree name content sha256"),
    "profiles.build_held": _c("stamp tree name content sha256"),
    "profiles.document": _c("name body revision updated_at"),
    "profiles.library_control": _c("name body updated_at"),
    "profiles.library_entry": _c("dir path content sha256"),
    "profiles.library_local_entry": _c("entry_id body updated_at"),
    "profiles.library_version": _c("dir library_version index_doc installed_at"),
    "profiles.line": _c("line_id seq filament_id body revision"),
    "profiles.line_invalid": _c("seq raw"),
    "profiles.live_file": _c("tree rel_path content sha256"),
    "profiles.live_meta": _c("singleton body revision updated_at"),
    "profiles.live_system_file": _c("rel_path content sha256"),
    "restore_state.restore_pending": _c("singleton restore_id step dump_sha256 started_at"),
    "sw_meta.datastore_singleton": _c("singleton_id cutover_id generation epoch updated_at minimum_release"),
    "sw_meta.import_pending": _c("run_id target_table source_key seq digest"),
    "sw_meta.migration_run": _c(
        "run_id cutover_id earlier_mode state phase hashes_complete source_hashes domains report_revision choices "
        "seals started_at updated_at"),
}

WITHHELD: dict[str, dict[str, str]] = {     # table -> column -> why it is never written
    "auth.challenge": {"id_hash": TOKEN, "challenge": ONCE},
    "auth.code_grant": {"ref_hash": TOKEN},
    "auth.network_marker": {"key": TOKEN},
    "auth.pkce_code": {"code_hash": TOKEN, "code_challenge": ONCE},
    "auth.session": {"token_hash": TOKEN},
    "auth.session_seal": {"token_hash": TOKEN},
    "auth.signin_pending": {"ref_hash": TOKEN, "pkce_challenge": ONCE},
    "auth.signin_proof": {"ref_hash": TOKEN},
    "ctx.key": {"ikey": KEY, "okey": KEY},
    "delivery.pm_webhook_subscription": {"secret_fingerprint": TOKEN, "secret_sha256": TOKEN},
    "devices.connector_token": {"token_hash": TOKEN, "body": BODY},
    "devices.paired_device": {"token_hash": TOKEN},
    "devices.pairing_invite": {"code_hmac": TOKEN},
    "devices.pairing_spent_code": {"code_hmac": TOKEN},
    "devices.pc_sync_binding": {"session_hash": TOKEN},
    "devices.reader_token": {"token_sha256": TOKEN},
    "federation.oidc_flow": {"state_hash": TOKEN, "nonce": ONCE, "code_verifier": ONCE},
    "federation.oidc_logout_jti": {"jti_hash": TOKEN},
    "federation.scim_token": {"token_hash": TOKEN},
    "identity.credential_password": {"phc": PASSWORD},
    "identity.credential_totp": {"seed_enc": SEED},
    "identity.enrol_code": {"code_hash": TOKEN},
    "identity.recovery_code": {"code_hash": TOKEN},
    "identity.service_account": {"token_hash": TOKEN},
    "intake.read_stamp": {"ticket_hash": TOKEN},
    "inventory.write_gate": {"token": TOKEN},
    "ops.acme_account": {"key_enc": SEALED},
    "ops.sealed_secret": {c: SEALED for c in _c("store key value_enc updated_at updated_by")},
    "policy.config_secret": {"value_enc": SEALED},
    "production.gateway_media_ticket": {"ticket_hash": TOKEN},
    "sw_meta.import_pending": {"payload": "staged rows of a conversion, secrets among them"},
}
