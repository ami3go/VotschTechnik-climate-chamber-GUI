"""Entry point: ``chamber_web.adapters`` -> ``votsch``."""
from __future__ import annotations

from chamber_web.adapters.registry import AdapterContext, AdapterSpec


def _factory(context: AdapterContext):
    from .backend import VotschBackend
    return VotschBackend(context.config.chamber_id, context.config.address or "",
                         hil=context.authorization,
                         hil_driver_factory=context.hil_driver_factory,
                         gradient_writes=context.gradient_writes)


def _discover(network: str | None = None):
    # Resolved at call time so tests can patch ``backend.discover_votsch_chambers``.
    from . import backend
    return backend.discover_votsch_chambers(network)


def adapter_spec() -> AdapterSpec:
    return AdapterSpec(
        "votsch", "Vötsch climate chamber (TCP/IP)", True, _factory,
        description="External VotschTechnik-climate-chamber-Python driver",
        discover=_discover, driver_distribution="VotschTechnikClimateChamber")
