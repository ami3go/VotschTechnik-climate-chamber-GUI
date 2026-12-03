"""The test runner's REAL home directory, captured in-process before isolation.

``tests/conftest.py`` moves ``$HOME`` to a temporary directory so tests never
share durable state. The operator's HIL PIN state, however, lives in the real
home (``chamber_web.hil.pin.state_path()``). The root conftest stores the real
home here at import time, before redirecting ``$HOME``, so hardware tests can
verify the operator PIN against the operator's actual state file.

Deliberately a module attribute set by the root conftest, NOT an environment
variable: the PIN state location must not gain a new externally settable knob.
"""
REAL_HOME: str | None = None
