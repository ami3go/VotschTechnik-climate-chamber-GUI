"""Entry point: ``chamber_web.profile_libraries`` -> ``automotive``."""
from __future__ import annotations

from chamber_web.libraries.registry import ProfileLibrarySpec


def library_spec() -> ProfileLibrarySpec:
    from . import family, parametric, partial, templates
    return ProfileLibrarySpec(
        key="automotive",
        label="Automotive temperature standards",
        api_version=1,
        standards=templates.standard_templates,
        methods=templates.method_templates,
        recipe_for=parametric.recipe_for,
        candidate_draft=templates.candidate_draft,
        parametric_draft=parametric.parametric_draft,
        partial_method_ids=partial.PARTIAL_METHOD_IDS,
        assess_partial_coverage=partial.assess_partial_coverage,
        partial_candidate_draft=partial.partial_candidate_draft,
        generic_methods=family.family_methods,
        generic_methods_by_standard=family.family_methods_by_standard,
        description="Researched automotive temperature test standards (2026) with "
                    "extracted method templates. Templates are unapproved until reviewed.",
    )
