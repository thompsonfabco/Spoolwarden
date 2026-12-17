## Detector evidence

The Hub can receive a binary warning from an explicitly enrolled paired station's local detector. Enter the detector threshold and firmware reference and choose the maximum report age. A fresh low starts one warning episode. A fresh clear ends it. When reports expire, the current state becomes unknown and the last reported low remains visible. The threshold is a configuration reference. The Hub has no battery voltage, percentage or runtime measurement from this report.

The shipped air panel has no qualified battery-report producer. Qualification for a CH572D receiver requires an authenticated binding to the individual transmitter, observed threshold and recovery behaviour, an identified firmware revision, and replay handling across restarts. An unauthenticated broadcast address provides insufficient identity evidence.

### Location door evidence

The air panel measures temperature and humidity. The Hub labels environmental changes as possible openings and suppresses that inference during recorded drying. A paired station with an explicitly enrolled local switch can report an opened or closed transition through shared ingress. The Hub binds each transition to the station, firmware, enrollment epoch, source sequence, bounded age and effective location. A switch event supersedes inference for that location and sample interval. Unobserved intervals remain uncertain. No shipped station firmware or physical switch has completed qualification for this path.

### Captured-source fixtures

The offline decoder accepts one recorded six-byte SHT4x response or one extracted BTHome v2 binary battery object. It preserves the original humidity conversion at sensor boundaries and distinguishes it from the clipped display value. CRC failures have no accepted measurement. Sensor calibration, transmitter identity, timing, firmware and radio qualification require independent evidence.

Run `python -m spoolwarden.plugins.environment_monitoring.source_fixture --sht40 BEEF92000081 --heater off` or `python -m spoolwarden.plugins.environment_monitoring.source_fixture --battery 1501` from the installed environment. Both commands print local evidence without writing Hub history. The conversion and CRC come from the [Sensirion SHT4x datasheet](https://sensirion.com/media/documents/33FD6951/6A7C10A0/HT_DS_Datasheet_SHT4x_V7.3.pdf), and the binary object follows the [BTHome v2 object table](https://bthome.io/format/).

### Replay captured advertisements

The offline fixture reader accepts service-data hex (including the little-endian service UUID) for one selected transmitter, in capture order. Save an object with `address` and `records` and run `python -m spoolwarden.plugins.environment_monitoring.source_fixture --radio-capture trace.json`. Each record has `address` (lowercase hex), `receiver`, `received_s` (ordered capture seconds) and `service_hex`. For example, `d2fc4000ff02c40903bf131500` contains packet ID 255, 25 °C, 50.55 %RH and a clear battery flag. Absent fields stay absent. The 15-second duplicate window groups repeat receptions from different receivers. A changed payload under the same packet ID inside the window is ambiguous. A public advertisement supplies neither trusted measurement time nor a durable source identity.

Encrypted bench vectors also supply `fixture_key` (a disposable 16-byte hex key) and `counter_floor` (the last verified counter for that key, or −1 for a new fixture enrollment). The checker verifies the MIC, refuses a changed encryption mode and returns the new counter floor for the next capture. Restart checks use that prior floor. A reset under the same key requires re-enrollment with a new key before the counter starts again. Keep production enrollment secrets out of capture fixtures. The decoder supports the candidate packet-ID, temperature, humidity and binary battery objects. [BTHome v2 format](https://bthome.io/format/) and [encrypted reference vector](https://bthome.io/encryption/)

### Storage exposure bands

A material or variant policy can specify two storage temperature limits in °C and its existing humidity clear and warning levels. The report totals seconds for each observed humidity and temperature band combination by station, binding, location and policy revision. Humidity at the clear level counts in the low band and humidity at the warning level counts in the high band. Both temperature limits belong to the middle band. Within each qualified sample pair the report uses the earlier measurement up to the next observation and splits time at recorded moves and policy changes. Earlier humidity-only policies retain their humidity history and contribute unknown time to the combined report.

### Retention and physical qualification

Shared raw history has a global 10,000-scalar budget by default. The five-minute, 100-device, two-scalar fixture therefore has about four hours and ten minutes of global raw capacity. For direct paired observations, the Hub also keeps the inputs needed to reproduce environmental projections for up to 30 days by default. The shared telemetry cursor commits their page reference with the observation. Each device and UTC day can retain 1,024 observations per metric. The current calibrated value, quality, binding and receipt/measurement times remain associated. Scoped policy revisions and effective times determine which intervals count. High-rate overflow or missing evidence reduces coverage. The 30-day selector describes the requested interval. It cannot guarantee a continuous observation record. Daily counts and extrema alone cannot reconstruct an excursion.

Qualification of a genuine SHT40-AD1B-R2 on the selected CH572D board requires a dated bench record associated with the exact board revision, firmware build, enclosure, supply configuration, receiver build and placement.

- Cross-check the schematic, PCB netlist, assembly and firmware power mode for the selected supply and I²C sensor. Capture reference and DUT readings at low and ordinary humidity, including reference uncertainty, temperature, sensor placement, settling time and heater recovery. Preserve original six-byte frames, both CRC results and unclipped humidity near the endpoints.
- Measure fresh and aged cell voltage under sleep, sensor conversion and radio transmission, with current traces, resets, detector settling, trip and clear thresholds, hysteresis and repeatability. Record ambient temperature and cell chemistry. A binary low flag does not establish voltage, remaining runtime or a discharge curve.
- Collect timestamped over-the-air captures in the intended closed storage location. Record actual measurement cadence, repeated advertisements, receiver outages, packet loss, two-receiver overlap and both device restarts. For encrypted enrollment, verify receiver binding, counter persistence, rejected downgrade and failed MIC, plus rekey and restore behavior on the actual devices.
- Run the existing telemetry qualifier on representative target storage and capture actual input rate, retained rows, limits, latency and recovery. Exercise interrupted power on disposable hardware and verify retained history against acknowledged writes. Testbox throughput and a clean reopen cover separate software properties.

## Workshop history in multi-user mode

Workshop readings, drying sessions and policies keep their workshop owner when multi-user sign-in is enabled.
Administrators can switch to **Workshop records** in the Environment card and can re-enrol existing workshop sensors there.
The default view remains **My records**. Re-enrolment starts a new calibration epoch and keeps earlier observations
under their existing owner. Disabling multi-user sign-in makes the normal Home workshop view available again;
personal records stay in their own scopes and return when their owners sign in again.

Environment management is exclusive to Hub Setup. Re-enrolment keeps the existing owner, and a signed-in administrator can transfer a
workshop sensor to an active account after enabling multi-user login. Confirmation starts a new enrollment
epoch for the recipient. Prior readings and calibration revisions stay in the workshop. Only administrators
can see that workshop history in multi-user mode. If a historical device has evidence under more than one scope, the Hub shows
only observations from that scope's enrolled revisions and omits per-device daily totals that could mix scopes.
