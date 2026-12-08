# Vision source and release migration

## Scope and decisions

Move the integrated Vision reader from
[thompsonfabco/spoolwarden-vision](https://github.com/thompsonfabco/spoolwarden-vision)
to `services/vision/` at source commit
[`6e9a75a`](https://github.com/thompsonfabco/spoolwarden-vision/commit/6e9a75a0f398faa1444a542076771e3050c70671).
Import the tracked snapshot; the original repository retains history, tags, and released downloads.
This does not move the distinct Vision Server application.

Keep the reader a separate, optional process. No changes to the HTTP API, existing service
account, ports, paths, tokens, correction queue, supported tiers, or recognition behavior.
The Hub still supports manual intake with no reader installed, and an existing remote
reader still uses the same settings. Do not add Vision to the base Hub wheel or tarball.
Keep its Python environment, license, third-party notices, and tests separate.
Never commit model weights, private photographs, annotation datasets, or signing keys.

## Implementation and reviews

1. Import only tracked source at the recorded revision. Audit the diff and retain the
   original repository as provenance. Keep development from diverging: once merged,
   use the new directory for fixes and review. Do not archive the old repository.
2. Run Vision tests in an independent environment and add a path-scoped workflow.
   Leave the required Hub gate unchanged. Use separate branches or worktrees for
   unrelated Hub and Vision changes; test both sides when changing their contract.
3. Verify that the Vision builder works from a nested checkout. Its source bundle
   must contain only the component, with the existing top directory and filenames.
   CPU/GPU artifacts, version tags, manifest, checksums, and signing key stay unchanged.
   Build a fixture bundle in CI without production keys or weights.
4. Update source and maintainer references. Leave the installer download URL and
   signed release discovery unchanged for existing clients.

## Releasing Vision from the new source

Use a clean Hub checkout at the reviewed source commit. In `services/vision/`,
prepare the existing model artifacts in the builder's expected directories and use
the existing Vision signing key from outside the checkout. Build with
`python tools/build_release.py --version VERSION --key-file /path/to/key`.
Ship the generated code tarball, tier artifacts, manifest and signed checksums
together with the standalone `install/spoolwarden-vision.sh` asset.

Stage them in a **draft** `vVERSION` release in the existing
`thompsonfabco/spoolwarden-vision` repository. Record the full Hub source commit
in the release notes. Do not tag the Hub with a Vision version, change the signing
key, or replace any published release assets. Before publishing, verify the full
release text and qualify the exact draft assets from a local bundle on staging.
Publishing requires a separate release decision; there is no automatic publication
in the source move.

The old repository remains the active delivery channel: existing Hubs ask it for
`releases/latest` or `tags/vVERSION`, and standalones use the same repository.
Pointing those clients at Hub releases, or merely prefixing Vision tags in the
Hub, would break discovery. Any later delivery-channel move must retain old-client
compatibility until a tested migration exists.

## Acceptance and rollback

| Check | Expected result |
| --- | --- |
| Vision unit suite and nested build fixture | Existing tests pass; no unrelated Hub files or private/weight files enter the source bundle. |
| Hub intake tests and release build | Existing endpoints and signed update resolution pass; base tarball contains no Vision component. |
| Clean Linux CPU install in a disposable systemd VM | Existing standalone script and Hub Features install can verify and run the reader; health and a real fixture read succeed. |
| Upgrade against existing state | Nondefault token and settings, corrections, and endpoint survive; no duplicated service or account. |
| Uninstall and separate purge on staging | Ordinary uninstall preserves state; only explicit purge removes it. Test with existing reader and Hub installs. |
| Remote and GPU staging | Existing remote reader still handles health and read; verify GPU/Auto on a supported host. Do not infer these results from a package-only test. |

The source move itself needs no deployment or state migration. To back it out
before publication, revert the import and its wiring. After a Vision release,
use the established reader channel and retained artifacts to reinstall the verified
previous version on staging first; do not rename the service, move state, or change
the Hub's version to roll back Vision. Treat recognition changes and any improved
model provisioning as follow-up PRs.
