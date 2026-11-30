"""Generic test-family profiles for library standards without extracted methods.

64 of the 86 researched standards publish no reliable numeric schedule (OEM
controlled documents, grade/component-dependent severities). Their records do
name the test FAMILIES (cold, dry heat, temperature cycling, thermal shock,
damp heat...). For each family a standard lists, this module offers a generic
parametric profile whose every temperature, time and cycle count is an
operator parameter to be taken from the controlling document. No numeric value
is invented: there are no defaults except structural ones (one exposure).
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

from chamber_web.services.automotive_profile_templates import (
    MethodTemplate, standard_templates,
)


@dataclass(frozen=True)
class Family:
    key: str
    label: str
    sequence: str
    not_represented: str = ""


FAMILIES: dict[str, Family] = {f.key: f for f in (
    Family("COLD", "Cold soak (low temperature)",
           "Hold at the specified low temperature for the specified exposure time."),
    Family("HOT", "Heat soak / dry heat / ageing",
           "Hold at the specified high temperature for the specified exposure time."),
    Family("CYCLE", "Temperature cycling",
           "Alternate between the low and high temperature with the specified holds "
           "and transition times for the specified number of cycles."),
    Family("SHOCK", "Thermal shock (single-chamber approximation)",
           "Alternate between the low and high temperature as fast as possible.",
           "Two-zone / basket transfer is not available in a single chamber; "
           "transitions run at the chamber's own speed. "),
    Family("DAMP", "Damp-heat cycle (temperature part)",
           "Rise to the upper temperature, hold, fall to the lower temperature, hold; "
           "repeat for the specified cycles.",
           "Humidity (RH) is not controlled by temperature profiles. "),
    Family("SOLAR", "Elevated-temperature soak (solar test, temperature part)",
           "Hold at the specified elevated temperature for the specified time.",
           "Solar irradiance is not represented. "),
    Family("POWER", "Ambient soak for power / current cycling",
           "Hold the chamber at the specified ambient temperature while the DUT is "
           "power- or current-cycled externally.",
           "DUT power / current cycling is not controlled by the chamber profile. "),
    Family("LEVELS", "Performance at several temperatures",
           "Hold at each specified temperature level for the specified time "
           "(delete levels you do not need)."),
)}
_ORDER = ("COLD", "HOT", "CYCLE", "SHOCK", "DAMP", "SOLAR", "POWER", "LEVELS")
_HOT_WORDS = ("hot", "heat", "high temp", "high-temp", "ageing", "aging", "durability",
              "storage", "operating life", "operational stress", "endurance", "elevated")


def classify(test_family: str) -> tuple[str, ...]:
    """Families named in a standard's test-family text (generic set if none)."""
    found: set[str] = set()
    for phrase in (p.strip().lower() for p in
                   test_family.replace(";", ",").replace(" and ", ",").split(",")):
        if not phrase:
            continue
        damp = "humid" in phrase or "damp" in phrase
        if "shock" in phrase:
            found.add("SHOCK")
        if damp:
            found.add("DAMP")
        if "solar" in phrase:
            found.add("SOLAR")
        if "power cycl" in phrase or "power cycling" in phrase or "current cycle" in phrase \
                or "temperature-power" in phrase:
            found.add("POWER")
        if "cycl" in phrase and not damp and not phrase.startswith(("active power",
                                                                      "current cycle")):
            found.add("CYCLE")
        if any(w in phrase for w in ("performance", "specified temperatures",
                                     "ambient temperatures", "temperature-dependent")):
            found.add("LEVELS")
        if any(w in phrase for w in ("hot/cold", "high/low", "cold/hot", "hot and cold")):
            found.update(("HOT", "COLD"))
        if not damp and ("cold" in phrase or "low temp" in phrase or "low-temp" in phrase
                         or phrase.startswith("low")):
            found.add("COLD")
        if not damp and "solar" not in phrase and (
                any(w in phrase for w in _HOT_WORDS) or phrase.startswith("high")):
            found.add("HOT")
    if not found:
        found = {"COLD", "HOT", "CYCLE"}
    return tuple(key for key in _ORDER if key in found)


@lru_cache(maxsize=1)
def family_methods() -> tuple[MethodTemplate, ...]:
    records = []
    for standard in standard_templates():
        if standard.method_ids:
            continue
        for key in classify(standard.test_family):
            family = FAMILIES[key]
            records.append(MethodTemplate(
                f"{standard.id}-{key}", standard.standard, family.label,
                "operator-defined from the controlling document", family.sequence, "",
                "per the controlling document", "temperature chamber",
                standard.extraction_state, standard.source_url,
                "every temperature, time and cycle count (no public numeric schedule)",
                standard.comment,
            ))
    return tuple(records)


@lru_cache(maxsize=1)
def family_methods_by_standard() -> dict[str, tuple[str, ...]]:
    grouped: dict[str, list[str]] = {}
    for method in family_methods():
        grouped.setdefault(method.id.rsplit("-", 1)[0], []).append(method.id)
    return {key: tuple(value) for key, value in grouped.items()}


def family_of(method_id: str) -> Family | None:
    if not isinstance(method_id, str) or "-" not in method_id:
        return None
    if method_id not in {m.id for m in family_methods()}:
        return None
    return FAMILIES[method_id.rsplit("-", 1)[1]]
