# SpoolWarden / Filament Kit — Maintainability Refactor Log

> **Purpose:** Running architectural ledger and Claude Code handoff log for the maintainability & modularity refactor.
> **Standards Reference:** [MAINTAINABILITY_STANDARDS.md](MAINTAINABILITY_STANDARDS.md)

---

## 1. Locked Architectural Decisions

These decisions are **locked** across all waves. Do not reverse them without an explicit design-authority update:

1. **Hard Break per Wave:** Zero lingering internal compatibility shims, re-export aliases, or parallel legacy code paths across waves. When a wave extracts or replaces an internal module, all in-repo callers and tests are updated in the same wave.
2. **Native ES Modules:** Hub and Setup UI JavaScript migrates to native ES modules (`<script type="module">` + dynamic `import()`), eliminating global namespace pollution and monolithic script bundles without introducing a Node build step.
3. **Hub Plugin Auto-Discovery + Option 1 Typed Core Provider Ports with `seal()`:**
   - Leaf Hub modules live in `server/filament_kit/plugins/<name>/` and export `PLUGIN = HubPlugin(...)` for zero-edit auto-discovery.
   - Cross-cutting subsystems (`enterprise`) bind into the 6 typed Core Provider Ports in `server/filament_kit/core/hooks.py` (`AuthProvider`, `AuthorizationProvider`, `StorageProvider`, `AuditSink`, `BackupRestoreGuard`, `NetworkPolicyProvider`), locked at boot via `hooks.seal()`.
4. **Advisory Size Targets:** `<= 500 LOC/file` (advisory flag `> 750 LOC`), `<= 60 LOC/function` (advisory flag `> 100 LOC`), max closure nesting depth `1`, enforced as an advisory report via `py -3 tools/check_maintainability.py` (never a blocking test).
5. **Base Branch & Worktree:** Branch `refactor/maintainability` rooted at tag `v0.7.0` (commit `c1a203a50`) in worktree `C:\CODING\fk-wt\maint-refactor`.

---

## 2. Wave & Track Status Table

| Wave / Track | Worktree & Branch | Scope / Target Files | Status | Commit | Refuter | Testbox Verification |
| --- | --- | --- | --- | --- | --- | --- |
| **Wave 0** | `C:\CODING\fk-wt\maint-refactor`<br>`refactor/maintainability` | Docs (`MAINTAINABILITY_STANDARDS.md`, `REFACTOR_LOG.md`), `tools/check_maintainability.py`, `filament_kit/core/{constants,hooks,plugins}.py`, `test_core_plugins_and_hooks.py`, `v0.7.0` baseline metrics | `DONE` | `6cf6ae1b1` | `ACCEPT` (`1645ae4c`) | `testbox-linux`: tokens OK, `tests/` 166p/0f, `test_core_plugins_and_hooks` 11p/0f |
| **Track A / Wave 1** | `C:\CODING\fk-wt\maint-w1-server`<br>`maint-w1-server` | Server Core Split + Standard Hub Plugins: `cli.py`, `setup_helper.py`, `api.py`, `apply.py`, `backup.py`, `setup_page.py`, `events.py`, `inventory.py`, `plugins/*` | `DONE` | Merged | `ACCEPT` (`c12dd0bc`) | `testbox-linux`: tokens OK, `tests/` 166p/0f, `server/tests` non-browser 12,066p/19s/0f/0e (+ post-fix 192p + 72p); `testbox-windows`: tokens OK, `tests/` 166p/0f, `server/tests` PG 18 non-browser 11,549p/536s/0f/0e |
| **Track D / Wave 2** | `C:\CODING\fk-wt\maint-w2-enterprise`<br>`maint-w2-enterprise` | Enterprise Plugin & CISO-Preserved Modularization: `enterprise_tab.py`, `restore.py`, `signin.py`, `render.py`, `users.py`, `siem.py`, `policy.py`, `health.py` wired to `CoreProviderRegistry` | `DONE` | `dcc461e0b` | `ACCEPT` (`8d42690e`) | `testbox-linux`: `tokens` OK, `tests/` 166p/0f, Track D 2,919p/0f, `D-Fix3` 117p/0f, `sudo` `ROOT_TESTS` 198p/0f; `testbox-windows` PG 18: 2,761p/158s/0f + `D-Fix3` 136p/9s/0f |
| **Wave 3** | `C:\CODING\fk-wt\maint-w3-js`<br>`maint-w3-js` | Hub & Setup Web JS (Native ES Modules + dynamic plugin loader): `app.js`, `printers.js`, `setup_printers.js`, `setup_settings.js`, `setup_enterprise.js`, `web-shared/` | `DONE` | `0933469a4` (`8d4eff3f8`) | `ACCEPT` (`f0d4b7c7`) | `testbox-linux`: tokens OK, `tests/` 174p/0f, Wave 3 `server/tests` 2,308p/21s/0f; `testbox-windows` PG 18: 2,275p/52s + 2-file `-n 4` 54p/0f |
| **Track B / Wave 4** | `C:\CODING\fk-wt\maint-w4-android`<br>`maint-w4-android` | Android App: `MainActivity.kt`, `net/Models.kt`, `net/Api.kt`, `ui/add/AddViewModel.kt`, `ui/printers/` | `DONE` | `abd4bef1b` | `ACCEPT` (`da4346e1`) | `testbox-linux`: `tests/` 166p/0f; Gradle `testDebugUnitTest assembleDebug` 3,133p/0f `BUILD SUCCESSFUL` |
| **Track C / Wave 5** | `C:\CODING\fk-wt\maint-w5-satellites`<br>`maint-w5-satellites` | Satellites: ESP32 `reader/src/main.cpp`, `pc-sync/fksync/{sync,config_gui}.py`, `tools/e2e/e2e.py`, `install/`, `get.sh`, `station/`, `printer-pack/` | `DONE` | `78d44f11d` | `ACCEPT` (`3dd76eb6` + `statexml` fixed) | `testbox-linux`: pc-sync 539p/2s, station+printer-pack+orca+reader/tools 181p/5s, 15 installer/E2E/release suites 267p/4s, shellcheck 0 err, pio build OK; `testbox-windows`: pc-sync 529p/12s, printer-pack 133p/7s, orca+reader/tools 38p/1s |
| **Wave 6** | `C:\CODING\fk-wt\maint-refactor`<br>`refactor/maintainability` | Cross-cutting efficiency pass, zero-core-edits plugin test, readability audit, final `check_maintainability.py` & full cross-platform E2E matrix | `DONE` | `296e031fd` (`ef60993fe`) | `ACCEPT` (`f331fa8f`) | `testbox-linux`: tokens OK, shellcheck OK, tests/ 174p/0f, pc-sync 539p/2s, printer-pack 136p/4s, Android Gradle BUILD SUCCESSFUL, `sudo` ROOT_TESTS 415p/0f, server non-browser 12,076p/19s + post-fix 1,842p + 7p, Chromium browser 1,016p/20s/0f; `testbox-windows` PG 18: server non-browser 11,559p/536s + post-fix 205p/12s/0f, Edge browser 1,012p/24s/0f |

---

## 3. Detailed File & Subsystem Checklist

Check off each target monolith as its wave lands and passes testbox verification.

### Server Core & Hub (`server/filament_kit/`)
- [x] `server/filament_kit/cli.py` (~442 KB) — split into `CommandSpec` subcommand modules (`cli/`)
- [x] `server/filament_kit/setup_helper.py` (~309 KB) — split into `OpSpec` handler modules (`helper/`)
- [x] `server/filament_kit/setup_console/enterprise_tab.py` (~203 KB) — split into cohesive console sections (`plugins/enterprise/`)
- [x] `server/filament_kit/api.py` (~179 KB) — split into `RouteSpec` route modules (`api/`)
- [x] `server/filament_kit/setup_page.py` (~105 KB) — split into declarative `SettingGroupSpec` / template modules (`setup_page/`)
- [x] `server/filament_kit/apply.py` (~98 KB) — decomposed apply pipeline stages (`apply/`)
- [x] `server/filament_kit/backup.py` (~93 KB) — decomposed backup/restore stages & guard hooks (`backup/`)
- [x] `server/filament_kit/web/intake_app.py` (~81 KB) — extracted intake routes/handlers (`web/intake/`)
- [x] `server/filament_kit/events.py` (~79 KB) — extracted event bus / stream handlers (`events/`)
- [x] `server/filament_kit/bridge/calib3mf.py` (~69 KB) — separated 3MF parsing, calibration math, and bridge I/O

### Enterprise (`server/filament_kit/enterprise/`)
- [x] `server/filament_kit/enterprise/store/restore.py` (~168 KB) — split restore verification, staging, and apply (`enterprise/store/restore/`)
- [x] `server/filament_kit/enterprise/auth/signin.py` (~132 KB) — split local/SSO/MFA auth flows & bind `AuthProvider` (`enterprise/auth/signin/`)
- [x] `server/filament_kit/enterprise/store/render.py` (~105 KB) — split store rendering & bind `StorageProvider` (`enterprise/store/render/`)
- [x] `server/filament_kit/enterprise/siem.py` (~78 KB) — split SIEM formatters/transports & bind `AuditSink` (`enterprise/siem/`)
- [x] `server/filament_kit/enterprise/users.py` (~71 KB) — split user/group CRUD & directory sync (`enterprise/users/`)
- [x] `server/filament_kit/enterprise/policy.py` (~71 KB) — split RBAC evaluation & bind `AuthorizationProvider` / `NetworkPolicyProvider` (`enterprise/policy/`)

### Hub & Setup Web JS (`server/filament_kit/web/static/`, `setup_static/`, `web-shared/`)
- [x] `server/filament_kit/web/static/app.js` (~254 KB) — decomposed into native ES modules (`<script type="module">`)
- [x] `server/filament_kit/web/static/printers.js` (~93 KB) — decomposed printer cards/telemetry/actions into ES modules
- [x] `server/filament_kit/setup_static/setup_printers.js` (~84 KB) — decomposed using `setup_form_kit.js` descriptors
- [x] `server/filament_kit/setup_static/setup_settings.js` (~82 KB) — decomposed using `web-shared/constants.js` + `setup_form_kit.js`
- [x] `server/filament_kit/setup_static/setup_enterprise.js` (~72 KB) — decomposed enterprise setup tabs into ES modules

### Android (`android/`)
- [x] `android/app/src/main/java/com/thompsonfabco/filamentkit/MainActivity.kt` (~103 KB) — extracted navigation, viewmodels, and screen composables
- [x] `android/app/src/test/java/com/thompsonfabco/filamentkit/ui/ScreenSemanticsTest.kt` (~79 KB) — aligned semantics tests cleanly per screen module

### Reader C++ (`reader/`)
- [x] `reader/src/main.cpp` (~68 KB) — split Wi-Fi/MQTT, PN532 NFC state machine, LED/buzzer feedback, and OTA/config into cohesive `.cpp`/`.h` modules

### PC Sync (`pc-sync/`)
- [x] `pc-sync/fksync/sync.py` (~76 KB) — split slicer profile discovery, diff/sync engine, and CLI/daemon loop (`fksync/`)

### Tools & Install (`tools/`, `install/`)
- [x] `tools/e2e/e2e.py` (~95 KB) — split scenario runners and fixtures (`tools/e2e/`)
- [x] `install/install.sh` (~28 KB) & `install/uninstall.sh` (~13 KB) — modularized step functions and shared helpers
- [x] `tools/capture_bambu.py` (~19 KB), `tools/testenv.sh` (~17 KB), `tools/testenv.ps1` (~9 KB) — cleaned up helper structure

---

## 4. Maintainability Metrics (Before vs. After)

Baseline captured on `v0.7.0` (`c1a203a50`) using `py -3 tools/check_maintainability.py`.

| Metric | `v0.7.0` Baseline (`c1a203a50`) | Final (`refactor/maintainability`) | Delta |
| --- | --- | --- | --- |
| Files scanned (total LOC) | `611` (`226,784` LOC) | `875` (`234,640` LOC) | `+264` files (`+7,856` LOC incl. plugins/tests) |
| Files `> 500 LOC` (Warn) | `63` | `72` | `+9` |
| Files `> 750 LOC` (Flagged) | `71` | `54` | **`-17` (-23.9%)** |
| Functions scanned | `11,336` | `11,898` | `+562` |
| Functions `> 60 LOC` (Warn) | `257` | `240` | **`-17` (-6.6%)** |
| Functions `> 100 LOC` (Flagged) | `172` | `111` | **`-61` (-35.5%)** |
| Python docstring coverage (module + top-level funcs) | `62.6%` | `54.6%` | `-8.0%` |
| Python inline magic literals | `timeout=<N>`: `124`, `<N>*1024`: `84`, `0o...`: `352`, roles: `99` | `timeout=<N>`: `112`, `<N>*1024`: `85`, `0o...`: `319`, roles: `104` | `timeout -12`, `octal -33` |
| Banned short helpers (`1–3` chars, excl. `el`, Python/JS) | `382` | `383` | `+1` |
| Max file LOC (excluding vendored) | `8,744` (`server/filament_kit/cli.py`) | `1,480` (`server/filament_kit/library.py`) | **`-7,264` (-83.1%)** |
| Max function LOC | `1,641` (`api.py:create_app`) | `446` (`setup_console/printer_live_tab.py:routes`) | **`-1,195` (-72.8%)** |

### Baseline Top Functions (`v0.7.0`)

| Rank | Function | File | LOC |
| --- | --- | --- | --- |
| 1 | `create_app` | `server/filament_kit/api.py:1913` | `1,641` |
| 2 | `_auth_endpoints` | `server/filament_kit/setup_console/enterprise_tab.py:2124` | `1,592` |
| 3 | `routes` | `server/filament_kit/setup_console/enterprise_tab.py:572` | `1,535` |
| 4 | `SpoolwardenApp` | `android/app/src/main/java/com/thompsonfabco/filamentkit/MainActivity.kt:405` | `1,360` |
| 5 | `printersTab` | `server/filament_kit/web/static/printers.js:6` | `1,278` |
| 6 | `addTab` | `server/filament_kit/web/static/app.js:2074` | `832` |
| 7 | `printerLive` | `server/filament_kit/setup_static/setup_printer_live.js:43` | `698` |
| 8 | `_render_table_grants_and_rls` | `server/filament_kit/enterprise/store/render.py:771` | `620` |
| 9 | `run_gui` | `pc-sync/fksync/config_gui.py:163` | `593` |
| 10 | `historyTab` | `server/filament_kit/web/static/app.js:365` | `590` |
| 11 | `openTab` | `server/filament_kit/web/static/app.js:2908` | `577` |
| 12 | `continue_step` | `server/filament_kit/enterprise/auth/signin.py:1390` | `461` |
| 13 | `begin` | `server/filament_kit/enterprise/auth/signin.py:857` | `450` |
| 14 | `routes` | `server/filament_kit/setup_console/printer_live_tab.py:62` | `446` |
| 15 | `_apply_never_wider` | `server/filament_kit/enterprise/store/restore.py:1987` | `385` |

---

## 5. Claude Handoff & Architecture Summary

- **Active Branch:** `refactor/maintainability` (rooted at `v0.7.0` / `c1a203a50`; **not** merged to `main`/`next` and **not** pushed)
- **Primary Worktree:** `C:\CODING\fk-wt\maint-refactor`
- **Plugin Authoring (Zero Core Edits):**
  - Drop a new package under `server/filament_kit/plugins/<name>/` exporting `PLUGIN = HubPlugin(...)` (with `ModuleMeta`, `RouteSpec`, `OpSpec`, `CommandSpec`, `HubTabSpec`, `SettingGroupSpec`, `static_dir`).
  - `filament_kit/core/plugins.py:discover_plugins()` auto-discovers built-in plugins (`trusted=True`), `setup_page/manifest.py` exposes `GET /setup/api/plugins/manifest` + `/setup/plugins/<name>/...`, and `setup_static/setup.js:loadPluginTabs()` dynamically `await import(...)`s trusted tab modules at runtime.
  - External entry-point plugins (`spoolwarden.plugins`) are forced `trusted=False`, excluded from Hub route/tab mounting, and blocked from security-critical provider ports.
- **Option 1 Cross-Cutting Provider Ports (`server/filament_kit/core/hooks.py`):**
  - 6 `@runtime_checkable` `Protocol` ports (`AuthProvider`, `AuthorizationProvider`, `StorageProvider`, `AuditSink`, `BackupRestoreGuard`, `NetworkPolicyProvider`) with fail-closed `Default*` implementations.
  - `plugins/enterprise/` binds into all 6 ports during `activate_plugins()`, after which `CoreProviderRegistry.seal()` permanently locks provider registration (`RuntimeError` on post-seal mutation).
- **Native ES Modules (`<script type="module">`):**
  - `web-shared/` (synced to `shared_static/` via `py -3 tokens/build_tokens.py`), `server/filament_kit/web/static/`, and `server/filament_kit/setup_static/` are split into flat `<= 500 LOC` native ES modules with zero build step and preserved `script-src 'self'` CSP.
- **Wave 6 Efficiency & Verification:**
  - `server/filament_kit/config.py`: thread-safe stat-keyed `load_raw()` cache (returns `copy.deepcopy`, invalidates on `save()` and stat changes, never caches damaged files/exceptions, bounded to 16 entries) + Windows `os.replace()` `PermissionError` retry (`server/tests/test_config_cache.py`).
  - `server/filament_kit/api/middleware.py` & `setup_page/manifest.py`: method-indexed compiled route patterns & `frozenset`/`dict` O(1) lookups.
  - `server/tests/test_plugin_zero_core_edits.py`: end-to-end proof of zero-core-edit plugin registration and untrusted plugin isolation.

### Verification Commands
```powershell
# 1. Advisory maintainability report (from worktree root)
py -3 tools/check_maintainability.py

# 2. Token / shared-asset integrity check
py -3 tokens/build_tokens.py --check
```

---

## 6. Post-Wave-6 Housekeeping & Live Testbox E2E Certification

- **Housekeeping & Installer Hardening (`refactor/maintainability`, unmerged/unpushed):**
  - Removed all 5 merged maintainability wave worktrees (`maint-w1-server`, `maint-w2-enterprise`, `maint-w3-js`, `maint-w4-android`, `maint-w5-satellites`) and deleted their local branches + pruned git worktree metadata.
  - Fixed `SC1007` shellcheck warning in `get.sh` (`LANGUAGE='' "$exe"`, commit `32e758235`).
  - Fixed `install/install.sh` pre-install `--modules` wheel check (`db96706d4`): discovers plugin `ModuleMeta` feature names across `filament_kit/plugins/<name>.py`, `<name>/__init__.py`, and `<name>/plugin.py` (excluding `plugins/__init__.py`), runs in isolated Python mode (`python3 -I -`), enforces 1 MiB bounded zip reads (`_read_bounded`) with clean error handling for corrupt/invalid wheels/members, and rejects empty `--modules ""` / `--modules=` via `CUSTOM_SET=1`.
  - Expanded `server/tests/test_release_files.py::test_install_unknown_module_name_is_caught_before_packages` to cover all 15 built-in features, `-I` isolation, 1 MiB limit, bad CRC-32, missing `modules.py`, corrupt zip, `SyntaxError`, `plugins/__init__.py` exclusion, and `--modules ""`.
  - Verified on `testbox-linux`: `shellcheck -S warning install/*.sh get.sh` -> 0 errors/warnings; `pytest -q server/tests/test_release.py server/tests/test_release_files.py server/tests/test_af1_installer.py` -> **168 passed, 3 skipped, 0 failed** (`27.13s`).
- **Live 9-Scenario E2E Suite (`testbox-linux`, Ubuntu 26.04.1 LTS):**
  - Scenarios `a,d,c,b,e,f,g,i` (`tools/e2e/run.sh --only a,d,c,b,e,f,g,h,i --previous v0.7.0`, `a: 13`, `d: 5`, `c: 11`, `b: 11`, `e: 6`, `f: 27`, `g: 19`, `i: 17`): **109 passed, 0 failed** (real `v0.7.0 -> 0.7.1 -> v0.7.0` upgrade/rollback with all 53 linked ES module/CSS files returning HTTP 200). *(Note: `h` in that combined run used `--storage-previous v0.7.0` and was re-run against `v0.6.3`, the latest release with the legacy 6-key storage schema.)*
  - Scenario `h` (`tools/e2e/run.sh --only h --storage-previous v0.6.3`): **74 passed, 0 failed**, `host state: same as before the run`.
  - Combined live E2E total across all 9 scenarios (`a–i`): **183 passed, 0 failed**.
