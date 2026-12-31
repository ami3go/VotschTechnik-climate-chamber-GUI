# chamber-adapter-votsch

Vötsch climate chamber adapters, packaged as a plugin for the chamber GUI.
The bundled plugin exposes two explicit adapter keys:

- `votsch`: physical chamber adapter. Requires the existing validated HIL
  authorization, expected serial, operator controls and H01 qualification.
- `votsch-simulator`: Docker simulator adapter. Uses only the public Python
  driver and requires a SIMULATED model marker plus a SIM-* serial. It is
  nonphysical and never falls back to the physical adapter.

The driver is pinned in the GUI's `requirements-hardware.txt`. Installing it
does not authorize physical I/O. The in-memory `simulator` adapter remains
available without the driver.

See [docs/CHAMBER_DRIVER_ADAPTERS.md](../../docs/CHAMBER_DRIVER_ADAPTERS.md)
for deployment and safety boundaries.

Bump `__version__` in `chamber_adapter_votsch/__init__.py` with every change.
