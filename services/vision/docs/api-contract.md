# Spoolwarden Vision HTTP API, v1

This is the integration reference for the Vision source in this repository (API 1.1). Some detailed behaviours below describe the intended contract rather than verified release guarantees. Check `GET /v1/health` on your installed reader for its reported API version, capabilities and limits.

## Principles

- **Recognition and post-processing.** The module returns label readings in the Hub's item shape. The
  Hub owns all post-processing in one function shared with its cloud reader: existing-filament match and the
  values that win from it, `match` text, colour hex validation, `count` floor, product lines, the NFC tag rule,
  scale weight, order matching, the daily cap (cloud only). The module never sets `tag`, `scale`, `gross`,
  `match` or order fields.
- **JSON only.** Request and response bodies are `application/json; charset=utf-8`. (The daemon's older XML body,
  `?format=` switch and `image_paths` are not part of the contract; the Hub never uses them. `image_paths` lets a
  caller make the daemon open a local file by path and is not part of the network API.)
- **Unknown fields are ignored** by both sides. Additions never break the other side.
- **Default bind is `127.0.0.1:7915`.** The Hub's `local_intake.url` may point elsewhere (another machine with a
  GPU). Protecting that link is the user's choice: an optional bearer token, off by default.

## Versioning

- `api_version` is `"MAJOR.MINOR"`, currently `"1.1"` in this source.
- MINOR bumps add optional request fields, response fields, error codes or tiers. MAJOR bumps change or remove
  something; the path prefix becomes `/v2/` and the module serves `/v1/` alongside it for at least one module
  release.
- The Hub stores `min_api = "1.0"` and accepts any `1.x` with `x >= 0`. A `2.x`-only module is refused at install
  and at health check with a clear message ("local reader too new for this Hub; update the Hub").

## Authentication (optional)

- Off by default. When the module is installed with a token (install option `--token-file`), every route except
  `GET /v1/health` requires `Authorization: Bearer <token>`. Missing or wrong token: `401 unauthorized`.
- The Hub stores the token in its secrets file, never in logs, backups of settings or status output.
- `GET /v1/health` stays open so the Hub can tell "reader down" from "token wrong"; it reveals no personal data.

## GET /v1/health

Response `200`:

```json
{
  "service": "spoolwarden-vision",
  "api_version": "1.0",
  "module_version": "0.2.0",
  "status": "ok",
  "default_tier": "auto",
  "tiers": {
    "cpu": {"usable": true,  "reason": ""},
    "gpu": {"usable": false, "reason": "no CUDA device", "loaded": false}
  },
  "auth_required": false,
  "revise": true,
  "limits": {"max_photos": 8, "max_photo_bytes": 20971520, "max_body_bytes": 67108864},
  "started_at": "2026-11-12T16:40:00Z",
  "last_read_at": null
}
```

- `status`: `ok` (default tier usable) or `degraded` (default tier not usable, e.g. `gpu` chosen but the adapter or
  base model is missing; reads still work on the CPU tier where allowed). The Hub shows `degraded` with `reason`.
- `tiers.<name>.usable`: true when a read on that tier would run now (models present, device present).
  `reason`: one short sentence when not usable (`"no CUDA device"`, `"GPU adapter not installed"`,
  `"base model not downloaded"`, `"CUDA out of memory at load"`), else empty string `""`.
- `tiers.gpu.loaded`: the VLM is in VRAM now (it unloads after the idle timeout).
- `auth_required`: whether reads need the bearer token.
- `revise`: boolean, true if the `/v1/revise` endpoint is available.
- `last_read_at`: UTC time of the last successful read, or `null`. Used by the Hub's `status` / `doctor`.
- Must answer within 1 s and never load a model.

## POST /v1/read

Request:

```json
{
  "api_version": "1.0",
  "tier": "auto",
  "images_b64": ["<base64 JPEG/PNG/HEIC>", "..."],
  "hint": "user's note or the revise note, may be empty",
  "filaments": [ { "...": "Spoolman /filament objects, unchanged" } ],
  "vendors":   [ { "...": "Spoolman /vendor objects, unchanged" } ]
}
```

| Field | Required | Meaning |
|---|---|---|
| `api_version` | no | The version the Hub speaks. Absent = `"1.0"`. A higher MAJOR than the module knows: `400 unsupported_api_version`. |
| `tier` | no | `auto` (default: CPU first, GPU when unsure and usable), `cpu`, or `gpu`. Absent = the module's configured default tier. |
| `images_b64` | yes | 1 to `limits.max_photos` photos, standard base64, in the order the user took them. Photo index `i` in an item's `photos` refers to this list. |
| `hint` | no | Free text from the user (intake note, or the intake-history revise note). The GPU tier puts it in its prompt; the CPU tier MAY use it only to break ties between catalog candidates. Never echoed back. |
| `filaments`, `vendors` | no | The Hub's current inventory lists in Spoolman-compatible format, used only to propose `existing_filament_id` and canonical vendor names. The module does not store them. |

Fields the Hub must NOT send (the Hub handles them itself): `tag`, `scale`, `orders`, `station_state`. If sent they
are ignored.

Response `200`:

```json
{
  "api_version": "1.0",
  "items": [
    {
      "photos": [0, 1],
      "existing_filament_id": 42,
      "vendor": "SUNLU",
      "name": "PLA Matte Charcoal",
      "material": "PLA",
      "line": "PLA Matte",
      "color_hex": "333333",
      "net": 1000,
      "tare": 135,
      "density": 1.24,
      "count": 1,
      "nozzle": 215,
      "bed": 55,
      "nozzle_range": "200-230",
      "bed_range": "50-60",
      "lot": null,
      "note": "box label; SKU read; colour hex estimated",
      "estimates": ["color_hex", "tare"],
      "sealed": true,
      "sealed_reason": "in box",
      "confidence": 0.86,
      "field_confidence": {"vendor": 0.97, "material": 0.99, "line": 0.81, "color": 0.74, "sealed": 0.93}
    }
  ],
  "questions": ["Is the colour Charcoal or Black?"],
  "reader": {
    "service": "spoolwarden-vision",
    "module_version": "0.2.0",
    "tier_used": "cpu",
    "escalated": false,
    "fallback_reason": null,
    "model": "cpu-hybrid rf-detr-n+mnv3s+rapidocr",
    "latency_ms": 312.4
  },
  "usage": {"model": "spoolwarden-vision/cpu", "input_tokens": 0, "cached": 0, "output_tokens": 0}
}
```

Item fields: exactly the Hub's `ITEM_PROPS` (`server/spoolwarden/intake.py`), all present, `null` where the Hub's
schema allows it, plus:

- `confidence` (0..1): the module's overall confidence for the item. The Hub shows it on the result screen and,
  with reader setting `local-then-cloud`, escalates to the cloud reader when any item is below its threshold
  (Hub setting, default 0.78) or `vendor` is `"Unknown"`.
- `field_confidence` (optional object, keys among `vendor`, `material`, `line`, `color`, `sealed`, `net`): per-field
  confidence for the edit screen's highlighting. Absent when the tier cannot tell.

Rules the module follows:
- `vendor` is `"Unknown"` and `note` starts with `"BRAND UNKNOWN:"` when the brand cannot be read or inferred.
- `color_hex`: 6 uppercase hex digits without `#`, or `null`.
- `existing_filament_id` is a suggestion from the passed `filaments` list (exact vendor + name or line + colour),
  else `null`. The Hub re-checks it and its values win, as for the cloud reader.
- `material` is the base polymer per the Hub's rule (every PLA variant is `PLA`, composites keep their code).
- `count >= 1`.
- Items are never empty on success: when nothing could be read, one item with `vendor` `"Unknown"`, low
  `confidence` and a question.
- `usage` keeps the Hub's existing shape (token counts 0) so history and logs need no special case.
- `reader.tier_used` is the tier that produced the items; `escalated` is true when `auto` ran the GPU after the CPU;
  `fallback_reason` is set when a requested tier could not run and `auto` fell back (never for an explicit tier).

## POST /v1/revise

Revises a previously read item using a user's text correction note (used for the Hub's intake-history revision feature).

Request:

```json
{
  "api_version": "1.0",
  "previous": { "...": "previous item dict from /v1/read" },
  "note": "brand is Bambu Lab, matte charcoal",
  "filaments": [ { "...": "Spoolman /filament objects, optional" } ],
  "vendors": [ { "...": "Spoolman /vendor objects, optional" } ]
}
```

Response `200`:

```json
{
  "api_version": "1.0",
  "item": {
    "vendor": "Bambu Lab",
    "material": "PLA",
    "line": "PLA Matte",
    "name": "PLA Matte Charcoal",
    "confidence": 0.95,
    "field_confidence": {"vendor": 0.95, "material": 0.98, "line": 0.90, "color": 0.90, "sealed": 0.93}
  }
}
```

## Errors

All errors: JSON body `{"error": {"code": "<code>", "message": "<one sentence, no personal data>"}}`.

| HTTP | `error` | When | Hub behaviour |
|---|---|---|---|
| 400 | `bad_request` | Body is not JSON, or a field has the wrong type | Bug: show message, no retry |
| 400 | `no_photos` | `images_b64` empty or missing | Same |
| 400 | `too_many_photos` | More than `limits.max_photos` | Same; the Hub should split batches first |
| 400 | `unsupported_api_version` | Request MAJOR higher than the module's | "Update the local reader" |
| 401 | `unauthorized` | Token required and missing/wrong | "Local reader token is wrong" |
| 413 | `too_large` | Body or a photo over the limits | Hub downsizes photos and retries once |
| 415 | `bad_image` | A photo cannot be decoded | Show which photo index in `message` |
| 503 | `tier_unavailable` | `tier` was `gpu` explicitly and the GPU tier is not usable | Hub falls back per its reader setting |
| 503 | `busy` | A GPU read is loading the model or the queue is full; `Retry-After` header in seconds | Hub retries once after `Retry-After` if under its timeout, else falls back |
| 500 | `read_failed` | Anything else; details only in the module's log | Hub falls back per its reader setting |

Hub maps transport failures (connection refused, timeout) to its existing `ReadError("unreachable", ...)`.

## Timing

- Recognition time depends on hardware, model loading, the selected tier and the number of photos. See the [reported evaluation results](../README.md#training-data--held-out-accuracy) for measured examples, not latency guarantees.
- Hub timeout for `/v1/read`: 120 s (setting). `/v1/health`: 3 s.
- Concurrency: the module serialises GPU reads; CPU reads may run in parallel. It answers `503 busy` rather than
  queueing beyond 4 waiting reads.

## Privacy

- Ordinary recognition does not require cloud processing. The recognition API does not persist photos or inventory lists as training feedback by default.
- Opt-in feedback is separate: it stores sanitized images and corrections locally and sends them to the configured endpoint only on explicit submission. See the feedback endpoints below.

## Contract tests

From `services/vision/`, using the [development environment](../README.md#local-development--cli), run the existing daemon and feedback tests:

```bash
python -m pytest tests/test_pipeline_and_daemon.py tests/test_feedback_and_text_parser.py
```

These tests do not certify every deployment or installed release.

## Opt-in Training Feedback Endpoints (`api_version: "1.1"`, additive)

Disabled by default (`feedback_opt_in = false` in `service_config.xml`). When disabled, `POST /v1/feedback` and `POST /v1/feedback/submit/reviewed` return `403 feedback_disabled`.

- `POST /v1/feedback` — Queue a user-corrected spool (`images_b64`, `predicted`, `corrected`, optional `note` and `replaces`). `replaces` names the queued entry that this one takes the place of: it keeps that entry's `id` with the next `revision`, so a recipient that already has the older one can tell that both are the same correction. Strips all EXIF/ICC/GPS metadata, resizes images to `max_side <= 1024`, and writes `data/feedback_queue/pending_feedback.xml`.
- `GET /v1/feedback` — Return `opt_in`, `endpoint_configured`, `count`, `bundle_mb`, and queued entry summaries. Each entry has a `revision` (from 1, raised when the entry is replaced) and a `digest`: SHA-256 over its values, its note and the bytes of its photos. `photo_digests` lists the SHA-256 of each photo behind that digest (`null` for a photo whose file is gone), so a caller can check that `GET /v1/feedback/<id>/image?index=<n>` gave it the photo a send would carry.
- `DELETE /v1/feedback/<id>` — Remove a queued entry and its JPEG files before upload. `409 send_running` while a running send has the entry in its package.
- `GET /v1/feedback/bundle.zip` — Download the sanitized `.zip` archive locally for inspection or manual sharing.
- `POST /v1/feedback/submit/reviewed` — Send exactly the reviewed entries. Body: `send_id` (chosen by the caller, one per send) and `selection`, a list of `{"id", "revision", "digest"}` as `GET /v1/feedback` gave them. The reader checks every entry and photo against its digest and fixes the package (`<= 25 MB`) before it answers `202`, then POSTs it to the configured write-only Google Apps Script endpoint (`feedback_endpoint`). Entries queued or changed later are not sent and stay queued. The sent entries leave the queue upon `{"ok": true}`. A send fails for certain, with `state` `failed` and `error_code` `upload_failed`, only when no connection to the recipient was made or its final HTTP 2xx reply is `{"ok": false}` without `"uncertain": true`: with that a recipient promises that it kept nothing. A recipient that fails after it began to write answers `{"ok": false, "uncertain": true}`: the result is then unknown, whatever `ok` says, and readers up to v0.8.2, which take every answer but `ok: false` as a receipt, keep the corrections. Everything else leaves the result unknown (`upload_unknown`), because the package may have arrived: an HTTP error, also one behind a redirect, a lost reply, or a reply that is empty, unreadable or without a boolean `ok`. The corrections stay queued in both cases. Asking again with the same `send_id` starts nothing and returns that send's state.
  - `409 selection_changed`: an entry is gone or no longer matches its digest. Nothing is sent.
  - `409 send_running`: another send is running. Nothing is sent by this one.
- `GET /v1/feedback/submit` — State of the latest send: `send_id`, `state` (`idle`, `running`, `completed`, `failed`), `submitted_count`, `error`, `error_code`. It is kept in memory only: after a restart it is `idle`, so a caller that finds another `send_id` must treat its own send as unknown.
- `POST /v1/feedback/submit` — Refused with `400 selection_required`. It used to send the whole queue. A reader from before reviewed sends answers `404` on `/submit/reviewed`, so neither mix of versions sends entries nobody reviewed.

