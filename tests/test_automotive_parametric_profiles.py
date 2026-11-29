"""Parametric library profiles: every method loads; open values are parameters."""
from __future__ import annotations

from decimal import Decimal

import pytest

from chamber_web.domain.chamber import ChamberCapabilities
from chamber_web.domain.profile import is_unapproved_automotive_template
from chamber_web.persistence.profiles import ProfileStore
from chamber_web.services.automotive_parametric_profiles import (
    parametric_draft, recipe_for,
)
from chamber_web.services.automotive_partial_profiles import (
    PARTIAL_METHOD_IDS, partial_candidate_draft,
)
from chamber_web.services.automotive_profile_templates import method_templates
from chamber_web.services.profile_editor import ProfileEditorService, compatibility_warnings

COMMON = {"tolerance_c": 2, "stabilize_s": 60, "reach_timeout_s": 7200}
SAMPLE = {"temp": -30, "minutes": 45, "count": 3, "rate": 2}


def _required(method_id):
    values = {}
    for param in recipe_for(method_id).params:
        if param.default is None and not param.optional:
            values[param.key] = (90 if param.kind == "temp" and any(
                word in param.key.lower() for word in ("max", "hot", "upper"))
                else SAMPLE[param.kind])
    return values


def _research_ids():
    return [m.id for m in method_templates()
            if not m.can_make_draft and m.id not in PARTIAL_METHOD_IDS]


@pytest.mark.parametrize("method_id", _research_ids())
def test_every_research_method_builds_an_unapproved_valid_template(method_id):
    draft = parametric_draft(method_id, _required(method_id), **COMMON)
    assert is_unapproved_automotive_template(draft.profile)
    assert 1 <= len(draft.profile.steps) <= 200
    assert 1 <= draft.profile.repeat_count <= 100


def test_iso_cycle_uses_published_times_and_operator_temperatures():
    draft = parametric_draft("ISO-CYCLE-SMALL", {"Tmin": -30, "Tmax": 70}, **COMMON)
    steps = draft.profile.steps
    assert [s.target_temperature_c for s in steps] == [-30, 23, 70, 23]
    assert [s.dwell_s for s in steps] == [5400, 0, 6600, 0]
    # RT -> Tmin in 60 min: 53 K / 60 min; from the cycle's last level (RT).
    assert steps[0].ramp_down_c_per_min == Decimal("0.883")
    assert steps[2].ramp_up_c_per_min == Decimal("0.522")
    assert draft.profile.repeat_count == 30


def test_blank_optional_transition_means_no_gradient():
    draft = parametric_draft("ISO-CYCLE-SMALL", {"tr_rt_tmin": ""}, **COMMON)
    assert draft.profile.steps[0].ramp_down_c_per_min is None


def test_open_values_must_be_set_before_loading():
    with pytest.raises(ValueError, match="Set these parameters first: .*Hold at Tmin"):
        parametric_draft("ISO-CYCLE-HEAVY", {}, **COMMON)
    with pytest.raises(ValueError, match="Cycles"):
        parametric_draft("ISO-CYCLE-SMALL", {"cycles": 2.5}, **COMMON)


def test_many_cycles_unroll_into_steps_times_repeats():
    draft = parametric_draft("AEC-Q100-A4-G0", {}, **COMMON)  # 1500 cycles
    assert len(draft.profile.steps) * draft.profile.repeat_count // 2 == 1500
    with pytest.raises(ValueError, match="cannot be expressed"):
        parametric_draft("AEC-Q100-A4-G0", {"cycles": 10007}, **COMMON)  # prime


def test_long_exposure_is_split_and_tail_runs_once():
    soak = parametric_draft("AEC-Q100-A6-G0", {}, **COMMON)  # 1000 h > 30-day step limit
    assert sum(s.dwell_s for s in soak.profile.steps) == 1000 * 3600
    un = parametric_draft("UN-R100-9B", {}, **COMMON)  # 5 cycles + 24 h recovery
    assert un.profile.repeat_count == 1
    assert [s.target_temperature_c for s in un.profile.steps][-1] == 22
    assert len(un.profile.steps) == 11


def test_saved_copy_is_runnable_profile_and_chamber_limits_show_as_blockers(tmp_path):
    editor = ProfileEditorService(ProfileStore(tmp_path / "p.sqlite3"), "chamber-A")
    template = parametric_draft("GB-PACK-SHOCK", {}, **COMMON)
    saved = editor.save_as(template, "Pack shock")
    assert not is_unapproved_automotive_template(saved.profile)
    assert saved.profile.description.startswith("Based on automotive library template")
    caps = ChamberCapabilities(-20, 100, True, True, True)
    issues = compatibility_warnings(saved.profile, caps)
    assert any("target outside reported chamber temperature range" in i for i in issues)


def test_partial_method_keeps_every_setpoint_without_coverage_gate():
    caps = ChamberCapabilities(-40, 180, True, True, True)
    draft = partial_candidate_draft("LV-K-03", caps, dwell_s=172800, tolerance_c=2,
                                    stabilize_s=300, reach_timeout_s=7200,
                                    keep_unsupported=True)
    assert [s.target_temperature_c for s in draft.profile.steps] == [-55]
    assert "outside: -55" in draft.profile.description
    with pytest.raises(ValueError, match=">=85% is required"):
        partial_candidate_draft("LV-K-03", caps, dwell_s=172800, tolerance_c=2,
                                stabilize_s=300, reach_timeout_s=7200)
    no_caps = partial_candidate_draft("LV-K-02", None, dwell_s=600, tolerance_c=2,
                                      stabilize_s=300, reach_timeout_s=7200,
                                      keep_unsupported=True)
    assert len(no_caps.profile.steps) == 29


# ---- generic test-family profiles for standards without extracted methods ----
from chamber_web.services.automotive_family_profiles import (  # noqa: E402
    classify, family_methods, family_methods_by_standard,
)
from chamber_web.services.automotive_profile_templates import standard_templates  # noqa: E402


def test_every_standard_without_methods_gets_generic_family_profiles():
    by_standard = family_methods_by_standard()
    without = [s.id for s in standard_templates() if not s.method_ids]
    assert len(without) == 64
    assert set(by_standard) == set(without)
    assert all(by_standard[s] for s in without)


@pytest.mark.parametrize("method_id", [m.id for m in family_methods()])
def test_generic_family_profile_invents_no_values_and_builds_once_set(method_id):
    recipe = recipe_for(method_id)
    defaults = {p.key: p.default for p in recipe.params if p.default is not None}
    assert set(defaults) <= {"cycles"}  # only the structural "one exposure"
    with pytest.raises(ValueError, match="Set these parameters first"):
        parametric_draft(method_id, {}, **COMMON)
    draft = parametric_draft(method_id, _required(method_id), **COMMON)
    assert is_unapproved_automotive_template(draft.profile)
    assert draft.profile.description.startswith("UNAPPROVED / PARAMETRIC")


def test_family_classification_examples():
    assert classify("Thermal shock") == ("SHOCK",)
    assert classify("Climatic tests; cold/hot/cycles") == ("COLD", "HOT", "CYCLE")
    assert classify("Temperature/humidity climate cycling") == ("DAMP",)
    assert classify("Solar radiation with elevated temperature") == ("SOLAR",)
    assert classify("Performance testing under different ambient temperatures") == ("LEVELS",)
    assert classify("Temperature tests listed in accredited lab schedule") == (
        "COLD", "HOT", "CYCLE")  # vague text: the generic set
