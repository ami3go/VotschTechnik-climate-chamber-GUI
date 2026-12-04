# Automotive temperature-test templates — NiceGUI integration

**Status:** Research/catalogue feature, **not** qualified test software.  
**Dataset snapshot:** 2026-11-21.  
**Sources:** [86-standard catalogue](AUTOMOTIVE_TEMPERATURE_TEST_STANDARDS.md), [60-method extraction](AUTOMOTIVE_TEMPERATURE_PROFILE_EXTRACTION.md), and the [standard-to-method index](data/automotive_temperature_profile_index_2026.csv).

## Scope

The **Profiles → Automotive Temperature Standards Library** panel exposes 86 catalogued ISO/IEC/SAE, OEM, AEC/JEDEC and battery standards. Where a public or secondary test method was extracted, selecting the standard shows its referenced method(s), numerical information, sequence, duty state, equipment requirement, evidence class, source URL and known missing parameters.

The application bundles exact research-source CSV snapshots at:

- `chamber_web/assets/automotive_temperature_profile_index_2026.csv`
- `chamber_web/assets/automotive_temperature_profile_methods_2026.csv`

The CSV data is **read-only catalogue content**, never dispatched to the chamber. Values labelled `public_vendor_example` are not an authorized substitute for the controlled OEM test plan.

## Actual G03 candidate generation

The current G03 schema represents a temperature setpoint followed by stabilization and a dwell. It does **not** represent timed ramp segments, humidity setpoints, hot/cold chamber transfers, water spray, condensation, DUT electrical switching, bath immersion or independent DUT temperature sensors.

Only the following research methods can currently become **unsaved editor drafts**:

| Method ID | Target | Dwell | Additional inputs |
|---|---:|---:|---|
| ISO-COLD-STORAGE | −40 °C | 24 h | Positive tolerance, DUT stabilization, reach watchdog |
| ISO-HOT-STORAGE | +85 °C | 48 h | Positive tolerance, DUT stabilization, reach watchdog |
| ISO-COLD-OP | user-selected `Tmin` | 24 h | Tmin and mandatory review inputs |
| ISO-HOT-OP | user-selected `Tmax` | 96 h | Tmax and mandatory review inputs |
| IEC-COLD-METHOD | customer-selected cold severity | customer-selected | Target, duration and mandatory review inputs |
| IEC-DRY-HEAT-METHOD | customer-selected dry-heat severity | customer-selected | Target, duration and mandatory review inputs |

All generated G03 steps use **null ramps** and leave auxiliary outputs unchanged. `chamber_run=ON` means **chamber control only**, not DUT power. The output step notes and metadata retain an explicit **unapproved** marker. Operator input is necessary; no values for tolerance, stabilization or reach-timeout are invented. Generating a candidate never writes SQLite, creates a hardware lease or starts a run.

## Conditional >=85% reported-temperature matching — (partially)

**No verified physical Vötsch facility specifications are available in the repository.** G04's reported temperature envelope is taken from the configured/authorized device limits and is *not* independently verified manufacturer performance; the default FakeBackend limit (-40…+130°C) is a simulator only.

The `Check partial (≥85%)` action on the NiceGUI profile library calculates the fraction of *explicitly enumerated temperature setpoint occurrences* supported by the currently reported chamber envelope. It requires >=85% **before any partially marked candidate can be drafted**, but this is **not** percent compliance with the full standard. Missing/extreme setpoints and non-thermal requirements remain prominently visible. There is no automatic substitution, rounding to a nearby setpoint, physical permission escalation, or chamber I/O.

| Additional method | Conditions | Incomplete / not controlled |
|---|---|---|
| ISO 16750-4 `ISO-STEP` | Operator must choose ISO Tmin and Tmax in 5°C increments around 20°C, plus explicit per-step dwell, stabilization, tolerance and watchdog; reported setpoint match >=85% | Requires DUT thermal equilibrium and external supply voltage/mode switching at specified points; timed ramps/functional checks absent |
| LV124 `LV-K-02` | Third-party -55…+85°C stepped example (5°C increments); operator selects 300..600 seconds per step; reported setpoint match >=85% | Vendor example is not a controlled OEM normative test, DUT functional checks missing |
| LV124 `LV-K-03` | Third-party -55°C / 48h example and reported range includes -55°C | DUT intermittent 12h/12h operation cannot be commanded, OEM revision not confirmed |

For example, **FakeBackend -40…+130°C** supports **26/29 = 89.7%** of the vendor-reported LV124 K-02 temperature levels; this **meets the 85% temperature-only threshold**, allowing an unapproved `(partially)` draft that omits −55, −50 and −45°C. A hypothetical reported range of **−30…+130°C** covers **24/29 = 82.8%** and is **blocked**. A range of −45…+130°C supports 27/29 = 93.1%, omitting −55 and −50°C. These are reported ranges, not certified chamber capabilities; a missing extreme remains a missing critical test condition, and none of these profiles imply standard compliance.

Methods needing *mandatory humidity, physical transfer/shock, water fixture, externally controlled electrical bias, certified battery-abuse facilities or more than 14 days of uninterrupted test time* remain inspection-only regardless of their temperature-setpoint overlap. A single-zone chamber reaching a shock test's hot and cold extremes is not equivalent to a certified thermal-shock apparatus.

Every partial candidate retains `AUTOMOTIVE_RESEARCH_TEMPLATE_UNAPPROVED:` in the ZIP metadata and step notes. Both web execution admission and the lower-level runner reject it, including in simulation. Site-authoritative physical capabilities, selected source revision, DUT power control, soak initiation rules and environmental tolerances must be verified separately.

The remaining **54 methods** are **research-only previews** for now, except the three explicitly enumerated conditional `(partially)` methods above. They can be inspected, but are not automatically transformed into executable tests. This includes IEC humidity methods, LV124 OEM vendor examples, JEDEC cycling and shock, battery approval sequences, thermal stress beyond the 14-day runtime limit, methods requiring external DUT operations or any profile without a verified sequence that the current runner can represent. Standards with no extracted method remain visible and explain the missing evidence.

## Execution safety / provenance

- Candidate generation produces a G03 `EditorDraft` with `profile_id=None` and `dirty=True`. A separate manual **Save Revision** action is required to archive the unapproved candidate for review.
- The candidate is **never automatically approved**. The original methodology, clause revision, test severity, DUT power/functional checks, soak start criterion, ambient recovery, sensor placement and actual equipment limits remain open for review.
- The persisted `ParsedProfile.migration_warning` starts with `AUTOMOTIVE_RESEARCH_TEMPLATE_UNAPPROVED:`; the same marker is embedded in the first step's notes to survive lossy canonical CSV export/import.
- **Both** `ProfileExecutionService.start()` and `ProfileRunner.start()` reject profiles carrying either marker, **before releasing manual control or acquiring the controller lease**. This includes simulation, lab and supervised modes.
- A deliberate, separately reviewed production-profile design/approval workflow is required to execute a standards-based method. **This PR does not implement approval**, and it does not certify a programmed chamber test as compliant with any OEM requirement.

### Using a library template as your own profile (2026-11-29, owner decision)

- **Load into editor** (Profiles → Automotive Temperature Standards Library) opens the template
  in the Profile Editor with every generated step, the temperature preview and all fields
  editable. The page pre-fills *editable starting values* (tolerance 2 °C, stabilization 300 s,
  reach watchdog 7200 s, and a target/dwell/Tmin/Tmax where the source leaves it to the test
  plan); the service functions still require explicit values, and every value is visible in the
  grid before saving.
- The loaded template itself still carries the marker and is still refused by both execution
  layers. **Save Revision** on a template opens **Save as new profile**, which requires a new
  name and calls `ProfileEditorService.adopt_library_draft`: the result is a **new** profile
  (never a revision of the template) whose marker is replaced by plain provenance
  (`Derived from library <method>; temperature steps only — not a qualified standard test`).
- That operator-named profile is a regular profile: it runs through exactly the same admission,
  envelope, lease, STOP and physical gates as any hand-written profile. Saving it is the
  operator's explicit approval of the steps for their use; it is **not** a claim of standard
  compliance.
- **Save as new…** is also available for ordinary profiles (copy under a new name).
- Generic existing profiles are not affected. Editing/clearing the source marker is not an approval process; operational controls, revision approval and user authorization must be enforced by a future explicit lifecycle feature.

## Watchdogs and acceptance boundaries

User-supplied reach timeout is mandatory even for research drafts, and must cover the selected DUT stabilization interval. No generated gradient is sent to G04; the normal runner continues to impose step deadlines and an absolute 14-day run watchdog on independent future approved profiles. Software-only test work should be bounded by `scripts/h02_watchdog_command.py` or the CI job's `timeout-minutes`. **Process timeout does not mean physical STOP**; hardware access continues to require the current PIN and verified STOP procedure, and no energized HIL run was carried out here.

The NiceGUI application has no new instrument-communication path: all production chamber I/O remains delegated to the Vötsch Python driver via existing G04 services.

## Software verification

- `python -m pytest -q tests/test_automotive_profile_templates.py`
- `python -m unittest discover -s tests -p "test_profile_*.py" -v`
- `python -m pytest -q tests/test_web_profiles_ui.py`
- `python -m ruff check chamber_web tests/test_automotive_profile_templates.py --select E4,E7,E9,F`

The 86-to-60 mapping, duplicate IDs, HTTPS source fields and `execution_approved=false` flags are checked when the catalogue is loaded. Tests verify the six candidate conversions, required/invalid inputs, canonical ZIP/CSV provenance, SQLite non-mutation before manual save and execution denial on the simulated backend. Physical HIL acceptance remains **not performed**.

## Every method loads; open values are parameters (2026-11-29, owner decision)

All 60 library methods can now be loaded into the editor. The owner decided
that showing every profile is more useful than hiding most of them, and that
the chamber check — not the library — decides whether a profile may run.

- **ready** (6 single-soak methods) and **partial** (ISO-STEP, LV-K-02, LV-K-03)
  load as before, except that partial methods now keep *every* extracted
  setpoint. The ≥85 % coverage figure is shown for information only; it no
  longer prevents loading (`partial_candidate_draft(..., keep_unsupported=True)`).
- **parameters** (all other methods): `services/automotive_parametric_profiles.py`
  describes each method as a recipe — an ordered cycle of temperature levels
  with a hold time and an optional transition time or gradient, an optional
  tail run once after the cycles (recovery / observation) and a cycle count.
  Symbolic values (Tmin, Tmax, TmaxHS, RT, holds, cycles) are operator
  parameters; values the source states are pre-filled defaults. Methods whose
  source has no numeric sequence fall back to a generic recipe whose every
  value is a required parameter.
  - Transition times become gradients (|ΔT| / minutes); a blank transition
    means no gradient (chamber's own speed).
  - Holds above the 30-day step limit are split across steps; cycle counts
    above 100 repeats are unrolled into copies of the cycle (≤200 steps).
  - Humidity, thermal-shock transfer, splash/immersion, irradiance and DUT
    power patterns are NOT represented and are listed in the description.
- All library templates still carry the research marker and never run. A copy
  saved under the operator's own name is a regular profile. The Profile Run
  panel shows, before Run, every step this chamber cannot do (range,
  gradients, outputs) and keeps Run disabled; the runner's start preflight
  re-checks the same against live capabilities.

## Generic test-family profiles for the other 64 standards (2026-11-29)

64 of the 86 standards have no public numeric schedule (OEM-controlled or
grade/component-dependent). `services/automotive_family_profiles.py` reads each
record's test-family text and offers one **generic** profile per family it
names: cold soak, heat soak / ageing, temperature cycling, thermal shock
(single-chamber approximation), damp-heat cycle (temperature part),
elevated-temperature soak (solar, temperature part), ambient soak for
power/current cycling, and multi-temperature levels. Vague records get the
generic set (cold, heat, cycling). 148 profiles in total.

No value is invented: every temperature, hold time and cycle count is an empty
required parameter to be taken from the controlling document (the only default
is the structural "one exposure" for soaks). What a family cannot represent
(humidity, shock transfer, irradiance, DUT power) is stated in the description.
They behave like the other library templates: marked unapproved, never run,
and a copy saved under the operator's own name is checked against the chamber.

The explorer filter now matches a node's whole path, so typing a standard or
folder name shows everything inside it.
