# Firmware contract for a P4 Hub

The Hub implements paired P4 sessions, tag lookup, validated JPEG upload, recognition, label review, weight confirmation, and local speech output when the configured synthesis tools are installed. Explicitly migrated native v2 inventories support existing-spool weighing, atomic new-spool creation with NFC linking, and weighed or unweighed checkout returns. Default v1 and contributed inventories stay inspection-only. The Hub reviews placement against the native catalog and current storage rules, then submits through the private native service. A 30-second hold binds the session, reviewed spool or catalog, inventory generation, placement and weight proof; unweighed returns use a distinct confirmation with no weight. Inventory and receipt commit together. Receipt recovery uses the authenticated owning station and current generation, including after reboot; missing or generation-mismatched receipts remain unresolved. Post-commit audit, intake-history, profile and printer effects remain pending, as does production qualification. Coordinated phone label handoff uses the Hub Devices page. Optional local microphone corrections are limited to the label review stage. An administrator can check the physical spool and current inventory, then run `sudo spoolwarden inventory reconcile-station DEVICE_ID ACTION_ID` with the action ID displayed on the station. The native transaction returns any existing same-generation receipt unchanged or records a durable rejection that prevents a delayed request from applying; it refuses an existing receipt from another generation. This command never adjusts inventory and requires explicit operator confirmation. Native v2 provisioning is explicit: `sudo spoolwarden inventory enable-station-receipts` retains a verified backup, then performs the upgrade as the inventory owner under maintenance leases. Older releases cannot open the v2 database. No automatic migration or production deployment is provided. Signed OTA delivery supports root-staged per-station packages; see OTA.md. See `tests/controller/test.c` for executable client examples.

## Enrollment and snapshots

Use the existing station v2 commitment, reveal and poll routes before attempting the new service. Approved requests use HTTPS with an exact certificate pin and a station bearer token. The following paths are relative to `/api/station/p4/v1`. Session traffic uses `X-Session`. The station has no inbound HTTP service.

| Request | Client behavior |
|---|---|
| POST `/session` | Send version 1.0, profile `crowpanel-p4-5-v1`, subtype `intake-station-p4`, firmware version, nonce, USB profile flag, speaker and microphone availability and photo limits. Return a complete snapshot. |
| GET `/events?after=7&wait=0` | Poll with the last cursor. Return a full snapshot or 204 for no change. Full snapshots replace prior state. Deltas are unsupported. |
| POST `/events` | Send an ordered intent. Return a complete snapshot including any photo, microphone, speech, hold or confirmation grant. |
| PUT `/photos/{photo_id}` | Upload one original JPEG with content length, `X-Flow`, `X-Revision` and lowercase `X-SHA256`. Return a new snapshot and count. |
| GET `/speech/{phrase_id}` | Obtain the current station-owned phrase as mono signed 16-bit little-endian PCM at 16 kHz, at most 320,000 bytes. Requires the current session. A muted Hub responds 204; stale phrases expire. |
| PUT `/speech/{request_id}` | Single-use review grant. Send mono signed 16-bit little-endian PCM at 16 kHz, 3,200–320,000 bytes, `application/octet-stream`, content length, `X-Flow` and `X-Revision`. A grant expires after 60 seconds or a review change. The Hub returns the revised label or an unchanged review with a retry message. |
| POST `/actions` | Accept a confirmed inventory intent only. Return a durable receipt or leave the result unresolved. |
| GET `/actions/{action_id}` | Look up the previous result using the station credential, even after reboot. Never resubmit the intent. |

A snapshot after weighing might look like this.

```json
{
  "version": {"major": 1, "minor": 0},
  "session_id": "S",
  "flow_id": "F",
  "revision": 3,
  "cursor": 7,
  "max_photo_bytes": 2097152,
  "projection": {
    "stage": "ready",
    "title": "Ocean blue PETG",
    "details": "Spool #42   /   Shelf B3\nEmpty spool   155 g\nRemaining   745 g",
    "min_g": 20,
    "checked_out": false,
    "actions": ["weigh", "confirm_save"],
    "hold_id": "H",
    "confirmation_id": "C"
  }
}
```

Use opaque identifiers of 1–64 ASCII letters, digits, underscore or hyphen. Optional unused identifiers should be absent or null. Include a flow outside idle. Increment revision for a changed decision and when issuing a hold. Do not change authority behind an existing revision. Require the prior revision on every nonduplicate request. A snapshot carries the entire current view, including actions. Title, message and details have UTF-8 byte limits of 99, 255 and 319 respectively. Total control JSON is limited to 16 KiB. Duplicate keys, excess nesting, mismatched sessions, backward cursor or revision, malformed permissions and unsupported major versions are rejected.

The stage names are `idle`, `lookup`, `camera`, `recognizing`, `review`, `weigh`, `ready`, `return_check`, `saving`, `uncertain`, `partial`, `done`, `phone` and `error`. Optional fields include `message`, `photo_count`, `capture_ms`, `photo_id`, `request_id` and `phrase_id`. The default photo limit is 2 MiB. The Hub can negotiate up to 3 MiB per JPEG at session start. It holds up to eight originals. Enforce ownership, ordinal, generation, expiry, hash, length and decoded size server-side. A capture grant is single use.

## Hub device management and speech preferences

The authenticated session handshake registers the outbound-only P4 transport on the station's existing pairing. An established inbound Linux station credential cannot be converted to P4; use a separate pairing. Registered embedded devices remain visible when offline. Live status comes from authenticated sessions, with a 45-second presence window; it does not contain tag IDs, images, session grants or inventory records. The Hub does not probe an embedded device's IP address, expose a legacy station page, compare firmware against the Hub's version or issue a remote restart.

The existing Hub Voice group controls speech, model, speaker, speed and volume for both transports. A P4-only installation does not require a legacy station URL. Hub volume scales PCM before the station applies its local volume. The Hub requires FFmpeg plus a configured speech engine. Select an online idle embedded station on Devices to queue the fixed test phrase; a queued response is not proof of playback. Embedded OTA still requires local approval. Revoking a device in the Hub clears its volatile session and leaves durable inventory receipts intact.

## Pending transaction follow-up

`sudo spoolwarden inventory station-pending` lists durable current-generation receipts whose inventory changes committed but whose separate follow-up effects are still pending. The page includes the station ID and action ID even after a device is unpaired, and supports `--limit 1–100` and `--after DEVICE/ACTION`. Ordering is by identity, not transaction time. Listing never performs a save, return, profile rebuild or printer command and does not mark any effect complete. Older-generation receipts are not actionable in the current inventory. The v2 receipt schema does not retain replayable effect payloads. After installing a compatible Hub, `sudo spoolwarden inventory enable-station-effects` explicitly upgrades v2 to v3 under the existing maintenance leases after a verified, isolated backup drill. Version 1 remains the default; enable v2 receipts first. Older releases cannot open v3. No prior v2 receipts are backfilled. New v3 commits store bounded audit, history, profile and return evidence in the same SQLite transaction as the spool and receipt, with no raw NFC IDs, media or credentials. `sudo spoolwarden inventory station-effects` lists individual effect states. The Hub's periodic loop coalesces pending profile rebuild requests, writes the existing rebuild-request file, then acknowledges only those queue requests. An acknowledgement does not mean a build or PC sync finished. A failure leaves the request pending; repeating the coalesced rebuild request is safe. The Hub also reconciles pending product-line effects against the current filament using the existing profile line store, then requests a fresh rebuild before acknowledging the effect. Conflicting owner-selected parents and missing or changed products remain pending for review; the worker rotates through bounded pages. Audit, history and printer delivery are still pending and are not replayed automatically.

## Phone label handoff

Select Use phone on the station, then open that device on the Hub Devices page using the Hub's normal LAN login or setup-code protection. Continue intake opens the active handoff. The phone may capture JPEGs, remove the last image, run the same label recognizer, correct the four supported review fields, retake photos, cancel or resume on the station. The server serializes these commands with panel events using the current flow and revision. A stale, canceled, offline, revoked or replaced session rejects further commands. The phone does not receive station credentials, hold IDs or confirmation grants.

The device stays in the phone stage during recognition. Returning to the panel requires a new local review or weighing; neither the phone nor its image can confirm an inventory mutation. An existing weight hold is discarded on entry. A standard firmware image can use the phone for photos but still cannot obtain USB-scale weight. Phone JPEGs share the negotiated per-image and per-flow limits, the two-upload admission limit and the 96 MiB staging budget across sessions and running jobs. Existing intake history retention still applies to completed recognition reads.

## Optional local microphone corrections

The Hub offers `request_id` only during label review when the client reports an available microphone and the local recognizer is configured. Install the optional `station-stt` extra in the Hub's Python environment. Set `SPOOLWARDEN_P4_STT_MODEL` in the Hub service environment to an administrator-installed, absolute Vosk model directory (for example, `vosk-model-small-en-us-0.15` from https://alphacephei.com/vosk/models). Keep it read-only to the service. No model or recording is downloaded or sent to a cloud provider. Removing the setting and restarting disables input.

Hold the microphone button and say "correct name to ocean blue", "correct vendor to polymaker", or "correct material to PETG". The result remains in review; inspect and accept it by touch. Spoken save, return, weight, tare and acceptance commands are not supported. Use Edit → Use phone for the phone fallback while the microphone button is present. No raw recordings or transcripts are retained by the Hub. A replaced flow or revoked token discards the inference result. An unavailable engine leaves the ordinary touch workflow intact.

## Intents and receipts

The envelope below shows a synthetic confirmation. Each new intent gets a fresh unpredictable action ID. The Hub must independently authorize every request and validate all state, including phone interactions and untrusted readings.

```json
{
  "version": {"major": 1, "minor": 0},
  "type": "confirm_save",
  "session_id": "S",
  "sequence": 3,
  "flow_id": "F",
  "revision": 3,
  "action_id": "3194c72a-6e06-4f37-9462-a017593950ac",
  "payload": {
    "hold_id": "H",
    "confirmation_id": "C",
    "proof": {
      "epoch": 1,
      "placement_id": 1,
      "sample_sequence": 3,
      "age_ms": 8,
      "unit": 2,
      "gross_g": 900,
      "status": "stable"
    }
  }
}
```

- `nfc` has `uid`. `capture` requests a grant. `remove_last` drops the last Hub photo. `recognize` submits the accepted image set. With zero images the device first requests a capture, waits for an acknowledged count increase, then recognizes. `correct` sends `field` and `value` as strings. The server must validate name, vendor, material and tare. `accept`, `reject`, `phone` and `cancel` use an empty object.
- `weigh` carries `proof`. Require a later `ready` revision in the same flow plus hold and confirmation identifiers. A weighted commit checks the local placement again. `confirm_save` and `confirm_weighed_return` send updated proof. `return_without_weight` only requests a review. `confirm_unweighed_return` requires a checked-out spool and a new confirmation ID, and omits weight and hold.
- Only `/actions` can mutate inventory. Persist the opaque ID before the POST. Check the authorized station, dataset and durable duplicate before executing a new intent. The Hub must atomically record inventory and outcome. Keep printer notification and other subsequent work separate. An HTTP success code alone proves nothing.
- A receipt needs matching `action_id`, boolean `durable` set to true and `outcome`. Use `committed`, `effects_pending` or `partial` with a positive integer `spool_id`. Use `rejected` for a final no-write refusal. Optional `message` carries result details. A partial create needs link repair for the existing spool. Do not create a second spool.
- A missing, in-flight, unauthenticated or malformed result keeps the station locked. If power fails after the local journal write but before the request reaches the Hub, an authorized operator must establish and fence a definitive outcome on the Hub. A missing ID alone cannot resolve that case. Wi-Fi repair preserves the origin, pin and token. Never erase a pending reference to bypass this guard.

The client serializes transfers. Its short poll normally requests a snapshot about once per second, or later if the previous answer was 204 or a request is busy. A new connection epoch invalidates active authority. It has no offline mutation queue. A phone can request assistance through the Hub. Final weighted confirmation is local in this version. The Hub must provide its own permission enforcement, job deduplication, timeouts, receipt recovery and operator reconciliation before this can be enabled on real inventory.
