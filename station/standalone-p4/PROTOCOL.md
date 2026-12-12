# Firmware contract for a P4 Hub

This page describes the client contract. The Hub now has an inspection-only P4 session service: enrollment, polling, tag lookup, bounded JPEG grants/uploads with decoded-image validation, recognition, label review and gross-weight preview. The Hub also serves bounded speech output from the existing Piper/espeak settings when the required local tools are installed. Existing non-checked-out spool weight confirmation and atomic submission are implemented for explicitly migrated native v2 stores only. Default v1 and contributed inventories stay inspection-only. Speech input and coordinated phone handoff are not implemented yet. Durable receipt lookup is available for explicitly migrated native inventories, through the authenticated owning station and current inventory generation, including after reboot. Missing or generation-mismatched receipts remain unresolved, not rejected. The service does not authorize new-spool or return writes, and never fabricates receipts. The native database now has an explicit version-2 receipt migration and an internal atomic existing-spool weight operation; default stores remain version 1. The Hub submits the reviewed existing-spool weight through the private native loopback service. A 30-second hold binds the current session, tag, inventory record, epoch, placement, unit and gross reading; stale records are durably rejected by the native transaction. Committed weight receipts currently remain effects_pending. No automatic migration or production deployment is provided. The native service also supports an internal, reviewed new-spool plan: the Hub's existing placement and tare rules prepare it against a bounded catalog snapshot; the inventory transaction compares that snapshot and atomically creates the catalog records, spool, NFC link and receipt. Public P4 new-spool confirmation is not yet wired to that operation. Post-commit effects, fenced operator reconciliation, public new-spool submission, returns and qualification remain required before production use. See `tests/controller/test.c` for executable client examples.

## Enrollment and snapshots

Use the existing station v2 commitment, reveal and poll routes before attempting the new service. Approved requests use HTTPS with an exact certificate pin and a station bearer token. The following paths are relative to `/api/station/p4/v1`. Session traffic uses `X-Session`. The station has no inbound HTTP service.

| Request | Client behavior |
|---|---|
| POST `/session` | Send version 1.0, profile `crowpanel-p4-5-v1`, subtype `intake-station-p4`, firmware version, nonce, USB profile flag, audio availability and photo limits. Return a complete snapshot. |
| GET `/events?after=7&wait=0` | Poll with the last cursor. Return a full snapshot or 204 for no change. Full snapshots replace prior state. Deltas are unsupported. |
| POST `/events` | Send an ordered intent. Return a complete snapshot including any photo, microphone, speech, hold or confirmation grant. |
| PUT `/photos/{photo_id}` | Upload one original JPEG with content length, `X-Flow`, `X-Revision` and lowercase `X-SHA256`. Return a new snapshot and count. |
| GET `/speech/{phrase_id}` | Obtain the current station-owned phrase as mono signed 16-bit little-endian PCM at 16 kHz, at most 320,000 bytes. Requires the current session. A muted Hub responds 204; stale phrases expire. |
| PUT `/speech/{request_id}` | Planned microphone input; not yet implemented on the Hub. |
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
