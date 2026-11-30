"""Parametric temperature profiles for every automotive library method.

Each method is described as a *recipe*: an ordered cycle of temperature levels
(each with a hold time and an optional transition time or gradient), an
optional tail after the last cycle (recovery / observation) and a cycle count.
Symbolic values the source leaves open (Tmin, Tmax, TmaxHS, RT, hold times,
cycle counts...) are operator parameters. Values the source states are only
pre-filled defaults; the operator may change any of them.

The result is an UNAPPROVED library template (never runnable as such). A copy
saved under the operator's own name runs through the normal chamber checks,
which refuse steps the chamber cannot do (range, gradients, run budget).
Humidity, thermal-shock transfer, splash/immersion, irradiance and DUT power
patterns are NOT represented; they are listed in the description.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from chamber_web.domain.profile import (
    MAX_STEPS, ParsedProfile, ProfileStep, UNAPPROVED_AUTOMOTIVE_TEMPLATE_PREFIX,
)
from chamber_web.services.automotive_family_profiles import family_methods, family_of
from chamber_web.services.automotive_profile_templates import find_method as _catalogue_method
from chamber_web.services.profile_editor import EditorDraft, validate_editor_profile

MAX_STEP_SECONDS = Decimal("2592000")   # editor bound per step (30 days)
MAX_REPEATS = 100


@dataclass(frozen=True)
class Param:
    key: str
    label: str
    kind: str                     # "temp" °C | "minutes" | "rate" °C/min | "count"
    default: Decimal | None = None
    optional: bool = False        # blank allowed (transitions: as fast as possible)
    hint: str = ""


@dataclass(frozen=True)
class Level:
    temp: str                     # parameter key or a literal number
    hold: str                     # parameter key (minutes) or a literal number
    transition: str | None = None  # parameter key: minutes to reach this level
    rate: str | None = None        # parameter key: gradient °C/min to reach it
    label: str = ""


@dataclass(frozen=True)
class Recipe:
    levels: tuple[Level, ...]
    params: tuple[Param, ...]
    tail: tuple[Level, ...] = ()
    not_represented: str = ""
    summary: str = ""
    extra: dict = field(default_factory=dict)


D = Decimal


def _t(key, label, default=None, hint=""):
    return Param(key, label, "temp", None if default is None else D(str(default)), hint=hint)


def _m(key, label, default=None, optional=False, hint=""):
    return Param(key, label, "minutes", None if default is None else D(str(default)),
                 optional=optional, hint=hint)


def _rate(key, label, default=None, optional=True, hint=""):
    return Param(key, label, "rate", None if default is None else D(str(default)),
                 optional=optional, hint=hint)


def _cycles(default=None, hint=""):
    return Param("cycles", "Cycles", "count", None if default is None else D(str(default)),
                 hint=hint)


_RT = _t("RT", "RT (room temperature) °C", 23)
_SHOCK = ("Thermal-shock transfer (two-zone / basket) is not available in a single "
          "chamber; transitions run at the chamber's own speed. ")
_DAMP = "Humidity (RH) is not controlled by temperature profiles. "


def _iso_small(hs: bool) -> Recipe:
    levels = [Level("Tmin", "hold_tmin", "tr_rt_tmin", label="Tmin"),
              Level("RT", "0", "tr_tmin_rt", label="RT"),
              Level("Tmax", "hold_tmax", "tr_rt_tmax", label="Tmax")]
    params = [_RT, _t("Tmin", "Tmin °C", -40, "DUT specification"),
              _t("Tmax", "Tmax °C", 85, "DUT specification")]
    if hs:
        levels += [Level("TmaxHS", "hold_tmaxhs", "tr_tmax_hs", label="TmaxHS"),
                   Level("Tmax", "hold_tmax2", "tr_hs_tmax", label="Tmax")]
        params += [_t("TmaxHS", "TmaxHS °C (hot soak)", None, "DUT specification")]
    levels += [Level("RT", "0", "tr_tmax_rt", label="RT")]
    params += [_m("tr_rt_tmin", "RT → Tmin transition (min)", 60, optional=True),
               _m("hold_tmin", "Hold at Tmin (min)", 90),
               _m("tr_tmin_rt", "Tmin → RT transition (min)", 60, optional=True),
               _m("tr_rt_tmax", "RT → Tmax transition (min)", 90, optional=True),
               _m("hold_tmax", "Hold at Tmax (min)", 60 if hs else 110)]
    if hs:
        params += [_m("tr_tmax_hs", "Tmax → TmaxHS transition (min)", 10, optional=True),
                   _m("hold_tmaxhs", "Hold at TmaxHS (min)", 30),
                   _m("tr_hs_tmax", "TmaxHS → Tmax transition (min)", 10, optional=True),
                   _m("hold_tmax2", "Second hold at Tmax (min)", 30)]
    params += [_m("tr_tmax_rt", "Tmax → RT transition (min)", 70, optional=True),
               _cycles(30)]
    return Recipe(tuple(levels), tuple(params),
                  summary="ISO 16750-4 temperature cycling profile, per cycle as published.",
                  not_represented="DUT operating mode switching is not represented. ")


def _iso_heavy() -> Recipe:
    return Recipe(
        (Level("Tmin", "hold_tmin", "tr_rt_tmin"), Level("RT", "0", "tr_tmin_rt"),
         Level("Tmax", "hold_tmax", "tr_rt_tmax"), Level("RT", "0", "tr_tmax_rt")),
        (_RT, _t("Tmin", "Tmin °C", -40), _t("Tmax", "Tmax °C", 85),
         _m("tr_rt_tmin", "RT → Tmin transition (min)", None, optional=True),
         _m("hold_tmin", "Hold at Tmin (min)", None, hint="> 30 min, from DUT equilibrium"),
         _m("tr_tmin_rt", "Tmin → RT transition (min)", None, optional=True),
         _m("tr_rt_tmax", "RT → Tmax transition (min)", None, optional=True),
         _m("hold_tmax", "Hold at Tmax (min)", None, hint="> 30 min, from DUT equilibrium"),
         _m("tr_tmax_rt", "Tmax → RT transition (min)", None, optional=True),
         _cycles(30)),
        summary="Heavy-DUT cycling: exposure times come from measured DUT equilibrium.")


def _two_level(tmin, tmax, hold_min, hold_max, transition=None, rate=None, cycles=None,
               *, fixed=False, shock=False, note="", min_label="Tmin", max_label="Tmax",
               tail=()) -> Recipe:
    params = []
    if not fixed:
        params += [_t("Tmin", f"{min_label} °C", tmin), _t("Tmax", f"{max_label} °C", tmax)]
    low, high = ("Tmin", "Tmax") if not fixed else (str(tmin), str(tmax))
    params += [_m("hold_tmin", f"Hold at {min_label} (min)", hold_min),
               _m("hold_tmax", f"Hold at {max_label} (min)", hold_max)]
    if rate is not None or (transition is None and not shock):
        params += [_rate("rate", "Ramp rate °C/min (blank = chamber max)", rate)]
        levels = (Level(low, "hold_tmin", rate="rate"), Level(high, "hold_tmax", rate="rate"))
    else:
        params += [_m("transition", "Transition time (min, blank = chamber max)",
                      transition, optional=True)]
        levels = (Level(low, "hold_tmin", "transition"), Level(high, "hold_tmax", "transition"))
    params += [_cycles(cycles)]
    tail_params, tail_levels = [], []
    for key, temp, label, minutes in tail:
        if temp == "RT":
            tail_params.append(_RT)
        tail_params.append(_m(key, label, minutes))
        tail_levels.append(Level(temp, key))
    return Recipe(levels, tuple(params + tail_params), tail=tuple(tail_levels),
                  not_represented=(_SHOCK if shock else "") + note)


def _damp_cycle(upper, cycles, tail=()) -> Recipe:
    params = [_t("Tlow", "Lower temperature °C", 25), _t("Tupper", "Upper severity °C", upper),
              _m("rise", "Rise to upper (min)", 180, optional=True, hint="2.5–3.5 h"),
              _m("hold_upper", "Hold at upper (min)", 540, hint="until ~12 h from cycle start"),
              _m("fall", "Fall to lower (min)", 240, optional=True, hint="3–6 h"),
              _m("hold_lower", "Hold at lower (min)", 480, hint="rest of the 24 h cycle"),
              _cycles(cycles)]
    tail_levels = []
    for key, label, minutes in tail:
        params.append(_m(key, label, minutes))
        tail_levels.append(Level("Tlow", key))
    return Recipe((Level("Tupper", "hold_upper", "rise"), Level("Tlow", "hold_lower", "fall")),
                  tuple(params), tail=tuple(tail_levels), not_represented=_DAMP,
                  summary="24 h damp-heat cycle (temperature part only).")


def _soak(temp, hours, *, fixed=True, note="", label="Temperature °C") -> Recipe:
    params = [] if fixed else [_t("T", label, temp)]
    params += [_m("hold", "Exposure (min)", None if hours is None else D(str(hours)) * 60),
               _cycles(1)]
    return Recipe((Level(str(temp) if fixed else "T", "hold"),), tuple(params),
                  not_represented=note)


def _recovery_cycle(recovery_c) -> Recipe:
    return Recipe(
        (Level("Thot", "hold_hot", "transition"), Level("Tcold", "hold_cold", "transition")),
        (_t("Thot", "Hot extreme °C", 60), _t("Tcold", "Cold extreme °C", -40),
         _m("hold_hot", "Hot hold (min)", 360, hint="≥ 6 h"),
         _m("hold_cold", "Cold hold (min)", 360, hint="≥ 6 h"),
         _m("transition", "Transfer time (min)", 30, optional=True, hint="within 30 min"),
         _cycles(5, hint="≥ 5"),
         _t("Trec", "Recovery temperature °C", recovery_c),
         _m("recovery", "Recovery (min)", 1440)),
        tail=(Level("Trec", "recovery"),),
        not_represented="The subsequent electrical cycle and observation are not represented. ")


_AEC_A4 = {"G0": (-55, 150, 1500), "G1": (-55, 150, 1000), "G2": (-55, 125, 1000),
           "G3": (-55, 125, 500)}
_AEC_A5 = {"G0": (-40, 150), "G1": (-40, 125), "G2": (-40, 105), "G3": (-40, 105)}


def _recipes() -> dict[str, Recipe]:
    r: dict[str, Recipe] = {
        "ISO-CYCLE-SMALL": _iso_small(False),
        "ISO-CYCLE-SMALL-HS": _iso_small(True),
        "ISO-CYCLE-HEAVY": _iso_heavy(),
        "ISO-RAPID-CHANGE": _two_level(-40, 85, None, None, cycles=None, shock=True),
        "IEC-SHOCK-METHOD": _two_level(None, None, None, None, cycles=None, shock=True),
        "IEC-DAMP-CYCLIC": _damp_cycle(40, None),
        "IEC-DAMP-STEADY": _soak(40, None, fixed=False, note=_DAMP, label="Severity °C"),
        "LV-K-04": _soak(None, None, fixed=False, label="Tmax (OEM-selected) °C"),
        "LV-K-05": _two_level(-40, 85, 20, 20, cycles=100, shock=True),
        "LV-K-08": _damp_cycle(55, 6),
        "LV-K-14": _soak(65, 751, fixed=False, note=_DAMP + "Verify the unusual 751 h value. "),
        "LV-K-16": _two_level(None, None, None, None, cycles=None, shock=True),
        "LV-L-02": _soak(85, 1536, fixed=False,
                         note="The 47 h on / 1 h off DUT power pattern is not represented. "),
        "LV-L-03": _two_level(-55, 85, 15, 15, rate=4, cycles=None,
                              note="Holds are counted after DUT stabilization; the source "
                                   "gives 840 h total, so set cycles to match. "),
        "AEC-Q200-CAP-EXAMPLE": _two_level(-40, 125, 15, 15, transition=1, cycles=1000,
                                           max_label="Upper category temperature"),
        "JEDEC-A104-METHOD": _two_level(None, None, 15, 15, rate=None, cycles=None,
                                        note="Soak mode 1/2/3/4 needs ≥ 1/5/10/15 min; "
                                             "interconnect ramps typically ≤ 15 °C/min. "),
        "GB-CELL-HEAT-LI": Recipe(
            (Level("Tpeak", "hold", rate="rate"), Level("RT", "observe")),
            (_RT, _t("Tpeak", "Peak °C", 130), _rate("rate", "Heating rate °C/min", 5),
             _m("hold", "Hold at peak (min)", 30), _m("observe", "Observe at ambient (min)", 60),
             _cycles(1))),
        "GB-CELL-HEAT-NIMH": Recipe(
            (Level("Tpeak", "hold", rate="rate"), Level("RT", "observe")),
            (_RT, _t("Tpeak", "Peak °C", 85), _rate("rate", "Heating rate °C/min", 5),
             _m("hold", "Hold at peak (min)", 120), _m("observe", "Observe at ambient (min)", 60),
             _cycles(1))),
        "GB-CELL-CYCLE": Recipe(
            (Level("Tcold", "hold_cold", "tr1"), Level("Tmid", "0", "tr2"),
             Level("Thot", "hold_hot", "tr3"), Level("Tmid", "0", "tr4")),
            (_t("Tmid", "Middle °C", 25), _t("Tcold", "Cold °C", -40), _t("Thot", "Hot °C", 85),
             _m("tr1", "25 → cold (min)", 60, optional=True), _m("hold_cold", "Hold cold (min)", 90),
             _m("tr2", "cold → 25 (min)", 60, optional=True),
             _m("tr3", "25 → hot (min)", 90, optional=True), _m("hold_hot", "Hold hot (min)", 110),
             _m("tr4", "hot → 25 (min)", 70, optional=True), _cycles(5),
             _m("observe", "Observe after cycles (min)", 60)),
            tail=(Level("Tmid", "observe"),)),
        "GB-PACK-DAMP": _damp_cycle(60, 5, tail=(("observe", "Observe (min)", 120),)),
        "GB-PACK-SHOCK": _two_level(-40, 60, 480, 480, transition=30, cycles=5,
                                    tail=(("observe", "RT", "Observe at RT (min)", 120),)),
    }
    for grade, (low, high, cycles) in _AEC_A4.items():
        r[f"AEC-Q100-A4-{grade}"] = _two_level(
            low, high, 15, 15, rate=None, cycles=cycles, fixed=True,
            note="Choose the JESD22-A104 soak mode, cycle rate and preconditioning. ")
    for grade, (low, high) in _AEC_A5.items():
        r[f"AEC-Q100-A5-{grade}"] = _two_level(
            low, high, 15, 15, rate=None, cycles=1000, fixed=True,
            note="The controlled power-dissipation pattern and junction-temperature "
                 "validation are not represented. ")
    for grade, temp in {"G0": 175, "G1": 150, "G2": 125, "G3": 125}.items():
        r[f"AEC-Q100-A6-{grade}"] = _soak(temp, 1000)
    for grade, temp in {"G0": 150, "G1": 125, "G2": 105, "G3": 85}.items():
        r[f"AEC-Q100-B1-{grade}"] = _soak(
            temp, 1000, note="Supply bias and junction-temperature criteria are not "
                             "represented. ")
    for key, temp, hours in (("THB", 85, 1000), ("HAST-130", 130, 96), ("HAST-110", 110, 264)):
        r[f"AEC-Q100-A2-{key}"] = _soak(temp, hours, note=_DAMP + "Powered bias is not "
                                                      "represented. ")
    for key, recovery in (("UN-R100-9B", 22), ("UN-R136-9B", 22), ("AIS-038-IXB", 22),
                          ("AIS-156-8B", 20)):
        r[key] = _recovery_cycle(recovery)
    return r


_SYMBOLS = ("TmaxHS", "Tmin", "Tmax", "RT")


def _generic(method) -> Recipe:
    """Fallback: levels from the temperatures text; every open value is a parameter."""
    text = method.temperatures or ""
    found = [s for s in re.findall(r"TmaxHS|Tmin|Tmax|RT", text)]
    seen: list[str] = []
    for symbol in found:
        if symbol not in seen:
            seen.append(symbol)
    if not seen:
        seen = ["T1"]
    params = [_RT if s == "RT" else _t(s, f"{s} °C" if s != "T1" else "Temperature °C")
              for s in seen]
    levels = []
    for s in seen:
        key = "hold_" + s.lower()
        params.append(_m(key, f"Hold at {s if s != 'T1' else 'temperature'} (min)"))
        levels.append(Level(s, key, "transition" if len(seen) > 1 else None))
    if len(seen) > 1:
        params.append(_m("transition", "Transition time (min, blank = chamber max)",
                         optional=True))
    count = D(method.cycles) if (method.cycles or "").isdigit() else D(1)
    params.append(_cycles(count))
    return Recipe(tuple(levels), tuple(params),
                  not_represented="The source does not define a numeric temperature "
                                  "sequence; set every value from the controlling document. ")


def find_method(method_id: str):
    """Extracted catalogue method or a generic test-family method."""
    try:
        return _catalogue_method(method_id)
    except ValueError:
        for method in family_methods():
            if method.id == method_id:
                return method
        raise


def _family_recipe(family) -> Recipe:
    """Generic family: every value from the controlling document (no defaults)."""
    note = family.not_represented + ("Every value comes from the controlling document. ")
    if family.key in ("COLD", "HOT", "SOLAR", "POWER"):
        label = {"COLD": "Low temperature °C", "HOT": "High temperature °C",
                 "SOLAR": "Elevated temperature °C", "POWER": "Ambient temperature °C"}
        return Recipe((Level("T", "hold"),),
                      (_t("T", label[family.key]), _m("hold", "Exposure (min)"), _cycles(1)),
                      not_represented=note, summary=family.label + ".")
    if family.key in ("CYCLE", "SHOCK"):
        recipe = _two_level(None, None, None, None, cycles=None,
                            shock=family.key == "SHOCK")
        return Recipe(recipe.levels, recipe.params, not_represented=note,
                      summary=family.label + ".")
    if family.key == "DAMP":
        return Recipe(
            (Level("Tupper", "hold_upper", "rise"), Level("Tlow", "hold_lower", "fall")),
            (_t("Tlow", "Lower temperature °C"), _t("Tupper", "Upper temperature °C"),
             _m("rise", "Rise to upper (min)", optional=True),
             _m("hold_upper", "Hold at upper (min)"),
             _m("fall", "Fall to lower (min)", optional=True),
             _m("hold_lower", "Hold at lower (min)"), _cycles()),
            not_represented=note, summary=family.label + ".")
    return Recipe(  # LEVELS
        tuple(Level(f"T{i}", f"hold_t{i}", "transition") for i in (1, 2, 3)),
        tuple([p for i in (1, 2, 3) for p in (_t(f"T{i}", f"Level {i} °C"),
                                               _m(f"hold_t{i}", f"Hold at level {i} (min)"))]
              + [_m("transition", "Transition time (min, blank = chamber max)",
                    optional=True), _cycles(1)]),
        not_represented=note, summary=family.label + ".")


_RECIPES: dict[str, Recipe] | None = None


def recipe_for(method_id: str) -> Recipe:
    global _RECIPES
    if _RECIPES is None:
        _RECIPES = _recipes()
    method = find_method(method_id)
    family = family_of(method_id)
    if family is not None:
        return _family_recipe(family)
    return _RECIPES.get(method_id) or _generic(method)


def parameter_defaults(method_id: str) -> dict[str, Decimal | None]:
    return {p.key: p.default for p in recipe_for(method_id).params}


def _value(spec: str, values: dict[str, Decimal]) -> Decimal:
    try:
        return D(spec)
    except InvalidOperation:
        return values[spec]


def _parse(params: tuple[Param, ...], supplied: dict) -> dict[str, Decimal | None]:
    values: dict[str, Decimal | None] = {}
    missing: list[str] = []
    for p in params:
        raw = supplied.get(p.key, p.default)
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            if p.optional:
                values[p.key] = None
                continue
            missing.append(p.label)
            continue
        if isinstance(raw, bool):
            raise ValueError(f"Invalid {p.label}")
        try:
            number = D(str(raw).strip())
        except InvalidOperation as exc:
            raise ValueError(f"Invalid {p.label}") from exc
        if not number.is_finite():
            raise ValueError(f"Invalid {p.label}")
        if number == number.to_integral_value():
            number = number.quantize(D(1))  # browser numbers arrive as floats (-40.0)
        if p.kind == "temp" and not D("-1000") <= number <= D("1000"):
            raise ValueError(f"{p.label} outside portable editor bounds")
        if p.kind in ("minutes",) and number < 0:
            raise ValueError(f"{p.label} cannot be negative")
        if p.kind == "rate" and number <= 0:
            raise ValueError(f"{p.label} must be positive")
        if p.kind == "count" and (number != number.to_integral_value() or number < 1):
            raise ValueError(f"{p.label} must be a whole number ≥ 1")
        values[p.key] = number
    if missing:
        raise ValueError("Set these parameters first: " + ", ".join(missing))
    return values


def _split_holds(seconds: Decimal) -> list[Decimal]:
    parts = []
    while seconds > MAX_STEP_SECONDS:
        parts.append(MAX_STEP_SECONDS)
        seconds -= MAX_STEP_SECONDS
    parts.append(seconds)
    return parts


def parametric_draft(method_id: str, parameters: dict, *, tolerance_c: object,
                     stabilize_s: object, reach_timeout_s: object) -> EditorDraft:
    """Build the method's profile from operator parameters (unapproved template)."""
    method = find_method(method_id)
    recipe = recipe_for(method_id)
    values = _parse(recipe.params, parameters or {})
    common = _parse((Param("tolerance", "Temperature tolerance °C", "rate"),
                     Param("stabilize", "Stabilization (s)", "minutes"),
                     Param("reach", "Reach timeout (s)", "rate")),
                    {"tolerance": tolerance_c, "stabilize": stabilize_s,
                     "reach": reach_timeout_s})
    tolerance, stabilize, reach = common["tolerance"], common["stabilize"], common["reach"]
    if reach < stabilize:
        raise ValueError("Reach timeout must cover stabilization")
    cycles = int(values.get("cycles") or 1)

    def build(levels, previous: Decimal | None) -> list[tuple]:
        out = []
        for level in levels:
            target = _value(level.temp, values)
            hold_minutes = _value(level.hold, values)
            if hold_minutes is None:
                hold_minutes = D(0)
            gradient = None
            ramp_seconds = D(0)
            if previous is not None and target != previous:
                delta = abs(target - previous)
                if level.rate and values.get(level.rate) is not None:
                    gradient = values[level.rate]
                elif level.transition and values.get(level.transition):
                    gradient = delta / values[level.transition]
                if gradient is not None:
                    gradient = gradient.quantize(D("0.001"))
                    if gradient <= 0:
                        gradient = D("0.001")
                    ramp_seconds = delta / gradient * 60
            up = gradient if gradient is not None and previous is not None and target > previous else None
            down = gradient if gradient is not None and previous is not None and target < previous else None
            step_reach = max(reach, D(math.ceil(ramp_seconds * D("1.5"))) + stabilize)
            for index, part in enumerate(_split_holds(hold_minutes * 60)):
                out.append((target, up if index == 0 else None, down if index == 0 else None,
                            part, min(step_reach, MAX_STEP_SECONDS),
                            level.label or level.temp))
            previous = target
        return out

    last_cycle_temp = _value(recipe.levels[-1].temp, values)
    cycle = build(recipe.levels, last_cycle_temp)   # cyclic: ramps from the previous level
    tail = build(recipe.tail, last_cycle_temp) if recipe.tail else []
    # Fit the cycle count into <=200 steps and <=100 repeats (unroll when needed).
    if tail:
        if len(cycle) * cycles + len(tail) > MAX_STEPS:
            raise ValueError(
                f"{cycles} cycles plus the final steps exceed {MAX_STEPS} profile steps; "
                "reduce cycles")
        rows, repeats = cycle * cycles + tail, 1
    else:
        copies = next((k for k in range(1, MAX_STEPS // max(1, len(cycle)) + 1)
                       if cycles % k == 0 and cycles // k <= MAX_REPEATS), None)
        if copies is None:
            raise ValueError(
                f"{cycles} cycles of {len(cycle)} steps cannot be expressed within "
                f"{MAX_STEPS} steps × {MAX_REPEATS} repeats; choose another cycle count")
        rows, repeats = cycle * copies, cycles // copies
    prefix = UNAPPROVED_AUTOMOTIVE_TEMPLATE_PREFIX + method.id
    steps = tuple(
        ProfileStep(index, True, target, up, down, tolerance, stabilize, dwell, step_reach,
                    f"{prefix} · {label} · step {index}/{len(rows)}", "ON")
        for index, (target, up, down, dwell, step_reach, label) in enumerate(rows, 1)
    )
    shown = ", ".join(
        f"{p.label.split(' (')[0]} = {values[p.key] if values[p.key] is not None else 'chamber max'}"
        for p in recipe.params if p.kind in ("temp", "rate", "count") or p.key.startswith("hold"))
    profile = ParsedProfile(
        steps,
        migration_warning=(prefix + " PARAMETRIC; built from operator parameters"),
        name=f"{method.id} (parametric)",
        repeat_count=repeats,
        description=(
            "UNAPPROVED / PARAMETRIC: built from operator parameters — "
            f"{shown}. {recipe.summary} "
            f"Not represented: {recipe.not_represented or 'nothing beyond temperature/time'} "
            f"Source: {method.standard} {method.method}, {method.source_url}. "
            f"Sequence: {method.sequence}. DUT: {method.dut_state}. "
            f"Equipment: {method.equipment}."
        )[:4096],
    )
    return EditorDraft(validate_editor_profile(profile), dirty=True)
