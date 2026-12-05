# Changelog

All notable changes to the Climate Chamber web application. The version is
defined once in `chamber_web/__init__.py` (`__version__`, PEP 440). Versions
follow [Semantic Versioning](https://semver.org/); release candidates use the
`rcN` suffix.

A version entry records **software** changes only. Physical HIL qualification
(H01/H02), site acceptance and the signed R01 release decision are recorded
separately and are never implied by a version number.

## [Unreleased]

### Added
- Plugins: the Vötsch adapter and the automotive standards library load as
  plugins; an administrator **Plugins** page lists drivers and libraries with
  version, source and errors, and can check (never install) for updates.
  Hardware: H01 requalification is required for the changed adapter load path
  (#135).
- Signed backup, verification and staged restore of **all** application data
  (security, chamber catalogue, profiles, run journal): `--backup-data`,
  `--verify-data`, `--stage-restore-data` (#140, `docs/DATA_BACKUP.md`).
- Tag-triggered release build: `v*` tags (matching `chamber_web.__version__`)
  build and verify the unsigned pre-production Windows bundle (#142).

### Security
- Shipped `opentelemetry-api` upgraded 1.45.1 → 1.45.2 in the reviewed W02
  runtime closure (CVE-2026-126360: quadratic-time `traceparent` parsing).
  The dependency audit has no accepted advisories left.

### Fixed
- A frozen pre-production bundle outside a git checkout could not find its
  build-revision stamp, so its self-test failed and H02 permit binding failed
  closed (#142).
- The hardware test for refusing a command without the operator lease
  started the real chamber, because Start claims a free lease (#69); the
  operator now holds the lease first (#145).
- `scripts/hil_soak.py` can run soaks longer than 30 min: sessions are kept
  alive and renewed, the final direct STOP is retried until a fresh STOPPED
  readback, a device with a different serial is never commanded, and an
  unverified final state is never reported as PASSED (#124).

## [1.0.0rc1] — not yet released

First versioned NiceGUI web release candidate. Replaces the retired Tkinter
desktop application (GitHub release 0.5.0).

### Added
- Application version: `chamber_web.__version__`, `--version` on the server
  executable, version in the sidebar and in the server start-up log.
- Multi-chamber runtime: several chambers per server, live add/remove/reconnect
  from the **Chambers** page, pluggable driver adapters (#126).
- Group runs: one profile on several chambers, now or scheduled (#127).
- Profile library: runnable library templates, explorer tree with folders,
  parametric methods and generic test-family profiles (#128, #129, #131).
- Live "Now" marker on the profile temperature preview (#134).
- Administrator recovery for broken chamber connections (Reconnect) (#136).
- Administrator switch for physical chambers over LAN (#133).

### Changed
- Physical chambers are allowed over LAN by default; `CHAMBER_HIL_ALLOW_LAN=0`
  locks them off (#133).
- New physical chambers are added with full manual and profile control; the
  mode checkboxes were removed from the Add form (#132).
- A configured chamber that cannot come online is shown **OFFLINE** with its
  reason; the server no longer substitutes the simulator. The simulator is
  only created on a fresh installation with nothing configured (#137).

### Fixed
- A dashboard status poll racing START could latch the controller (UNKNOWN)
  and fail a good START while the chamber kept running (#138).
- Remove/Reconnect password dialog closed after about 2 s (#130).
- W02 freezer isolation and closure hardening (#117–#122, #123).

### Security
- Persisted NiceGUI cookie key validated before use (#105).
- Fresh verified STOPPED required before an administrator lab-profile
  takeover (#102); direct soak PIN-gated before any physical probe (#103).

### Known limitations
- No physical HIL has been run on this version (H01 #112 open).
- Factory credentials only warn; scheduled group runs are cancelled by a
  server restart.
