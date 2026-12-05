# Chamber driver adapters (MC-01)

Every chamber names a **driver adapter** by key. The server ships two:

| Key | Kind | Where | Driver |
|---|---|---|---|
| `simulator` | simulation | built-in (`chamber_web/adapters/fake.py`) | in-memory `FakeBackend` |
| `votsch` | hardware | **bundled plugin** (`plugins/votsch`, package `chamber-adapter-votsch`) | external [VotschTechnik-climate-chamber-Python](https://github.com/ami3go/VotschTechnik-climate-chamber-Python) driver via `VotschBackend` (the only module allowed to import it) |

### Updating the Vötsch adapter

The Vötsch adapter is a separate package with its own version
(`plugins/votsch/chamber_adapter_votsch/__init__.py`). The server loads the bundled copy by
default. To update it without changing GUI code, install a newer version into the server
environment and restart:

```bash
python -m pip install ./plugins/votsch          # or a reviewed chamber-adapter-votsch wheel
```

An installed copy takes precedence over the bundled one. The Chambers page shows which copy is
active (`bundled plugin` or `installed plugin`). The external driver itself stays pinned in
`requirements-hardware.txt`. Any change to a hardware adapter or driver is software-only until
H01 is re-run on the chamber with the operator PIN. Frozen Windows bundles (W02) contain the
adapter and can only be updated by rebuilding the bundle.

`chamber_web.adapters.votsch` remains as a compatibility alias of `chamber_adapter_votsch.backend`.

Other manufacturers are added as **separately installed Python packages**. The GUI code is not
changed, and a broken driver affects only the chambers that use it.

## Writing an adapter

1. Implement the vendor-neutral `ChamberBackend` port from `chamber_web/domain/chamber.py`:
   `connect, disconnect, identify, capabilities, read_status, set_temperature, start, stop,
   set_ramp_up, set_ramp_down, read_digital_output, set_digital_output`. Raise
   `UnsupportedCapability` for features the chamber lacks.
2. Declare what the backend is:
   - simulator: class attribute `simulation_only = True`, and `identify()` returns
     `is_simulation=True`;
   - hardware: `simulation_only = False`, `physical_authorized = True`, and `identify()` returns
     the chamber's real serial number. A hardware backend receives the validated
     `HilAuthorization` (private IPv4 address, expected serial, temperature envelope) in
     `AdapterContext.authorization` and must refuse a device whose serial differs.
3. Return an `AdapterSpec` from an entry point in the `chamber_web.adapters` group:

```python
# acme_chamber/adapter.py
from chamber_web.adapters.registry import AdapterSpec

def adapter_spec():
    from acme_chamber.backend import AcmeBackend
    return AdapterSpec(
        key="acme", label="ACME TC-200 (TCP/IP)", physical=True,
        factory=lambda ctx: AcmeBackend(ctx.config.chamber_id, ctx.config.address,
                                        authorization=ctx.authorization))
```

```toml
# acme_chamber/pyproject.toml
[project.entry-points."chamber_web.adapters"]
acme = "acme_chamber.adapter:adapter_spec"
```

   Optionally pass `discover=lambda network: [...]` for read-only network discovery (hardware
   adapters only). Each device needs `address` and `serial_number`; the Chambers page then
   preselects your driver for that device. Discovery must never connect a controller.
4. On the server, install the package and allow-list it: `CHAMBER_ADAPTER_PLUGINS=acme`. Only
   allow-listed entry points are loaded; the browser can choose only among registered keys and can
   never name a module.

## What the server enforces for every adapter

- Missing interface methods, a "simulator" that does not declare `simulation_only`, or a hardware
  driver without `physical_authorized` are refused when the chamber is created.
- A hardware driver is only created with a validated authorization (same rules as the Vötsch
  chamber: private IPv4, serial pin, envelope, person-present or lab/operational acknowledgement,
  LAN opt-in).
- A plugin that fails to import is listed as *unavailable* on the Chambers page with its error;
  chambers using it are shown offline. The server and other chambers keep running.
- Every adapter call runs on that chamber's own G04 worker thread with a deadline. An exception or
  timeout makes only that chamber UNKNOWN/FAULT and latches its STOP fence.
- An adapter that **hangs forever** inside a call cannot be pre-empted by Python. Its chamber
  stays latched UNKNOWN and keeps its device lock, and the other chambers continue. Write
  adapters with socket timeouts.

## Qualification

A new hardware adapter is software until qualified: run the H01 procedure (#112) on the real
chamber with the operator-issued PIN before any physical use.
