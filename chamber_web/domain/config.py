"""Typed backend-neutral single-chamber configuration for v1."""
import math
from dataclasses import dataclass

from chamber_web.domain.chamber import ChamberSafetyError, validate_chamber_id


@dataclass(frozen=True)
class ChamberConfig:
    chamber_id: str
    backend_id: str
    address: str | None = None
    port: int = 2049
    temperature_min_c: float = -40.0
    temperature_max_c: float = 130.0

    def __post_init__(self) -> None:
        validate_chamber_id(self.chamber_id)
        if not isinstance(self.backend_id, str) or not self.backend_id:
            raise ChamberSafetyError("backend_id must be a nonempty registry key")
        if self.address is not None and (
            not isinstance(self.address, str) or not self.address.strip()
            or len(self.address) > 255
        ):
            raise ChamberSafetyError("Endpoint format invalid")
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ChamberSafetyError("Endpoint port must be an integer in 1..65535")
        if (isinstance(self.temperature_min_c, bool) or
                isinstance(self.temperature_max_c, bool) or
                not isinstance(self.temperature_min_c, (int, float)) or
                not isinstance(self.temperature_max_c, (int, float)) or
                not math.isfinite(float(self.temperature_min_c)) or
                not math.isfinite(float(self.temperature_max_c)) or
                not self.temperature_min_c < self.temperature_max_c):
            raise ChamberSafetyError("Temperature envelope must be finite and increasing")
