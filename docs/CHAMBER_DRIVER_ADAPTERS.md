# Chamber driver adapters (MC-01)

Every chamber names a **driver adapter** by key. The server ships an in-memory
simulator and two Vötsch adapters:

| Key | Kind | Where | Driver |
|---|---|---|---|
| `simulator` | simulation | built-in (`chamber_web/adapters/fake.py`) | in-memory `FakeBackend` |
| `votsch` | physical hardware | **bundled plugin** (`plugins/votsch`) | external Python driver via `VotschBackend` |
| `votsch-simulator` | Docker software simulator | **bundled plugin** (`plugins/votsch`) | same external Python driver via `VotschSimulatorBackend` |

The physical and simulator adapters share the public
[Vötsch Python driver](https://github.com/ami3go/VotschTechnik-climate-chamber-Python).
Neither GUI code nor the plugin implements S!MPAC framing. The Docker simulator
is a separate service owned by the Python driver repository.

## Vötsch Docker simulator setup

1. Deploy the standalone simulator using the Python driver's Docker Compose
   instructions. The S!MPAC listener defaults to TCP/2049.
2. Install the GUI's pinned Python driver in the same interpreter as NiceGUI.
   The current exact revision is recorded in `requirements-hardware.txt`.
3. In **Chambers → Add chamber**, select **Vötsch Docker simulator** and enter
   its host, S!MPAC port, and driver temperature envelope. The default host is
   `127.0.0.1`; use a different address only when the simulator service is
   intentionally hosted elsewhere.
4. Save the chamber. The GUI connects through `ClimateChamber` in the Python
   driver. It accepts the endpoint only when the driver's read-only identity
   reports a model containing `SIMULATED` and a serial beginning `SIM-`.
5. The chamber is marked as simulated. No HIL authorization is created or
   inferred. A failed connection remains offline; there is no fallback to the
   physical Vötsch adapter or the in-memory simulator.

The GUI uses only the public driver API for chamber operations. Digital-output
names and states are simulator-defined data and do not describe physical wiring.
Fault injection and simulator administration remain outside the GUI and outside
the S!MPAC command set. The Docker simulator can be restarted independently; the driver
connection then fails and the GUI's normal reconnect path retries the same
explicit simulator endpoint.

Do not configure the simulator adapter with a physical chamber address. If an
endpoint responds with a physical or otherwise unexpected identity, the adapter
disconnects and refuses control. No physical HIL has been performed as part of
this software integration.

### Driver installation and setup modes

The Vötsch driver is needed by both the physical adapter and the Docker
simulator adapter. The driver's installation is pure Python; installing it
does not authorize physical I/O. `setup_environment.py --no-driver` leaves
only the built-in in-memory simulator available and disables both Vötsch
adapters. The default setup installs the pinned driver.

## Updating the Vötsch adapter

The Vötsch adapter is a separate package with its own version
(`plugins/votsch/chamber_adapter_votsch/__init__.py`). The server loads the
bundled copy by default. To update it without changing GUI code, install a
newer version into the server environment and restart:

```bash
python -m pip install ./plugins/votsch
```

An installed copy takes precedence over the bundled one. The Chambers page
shows which copy is active (`bundled plugin` or `installed plugin`). The
external driver itself stays pinned in `requirements-hardware.txt`. Any
change to the physical hardware adapter or driver remains software-only until
H01 is re-run on the chamber with the operator PIN. Frozen Windows bundles
(W02) contain the adapter and can only be updated by rebuilding the bundle.

`chamber_web.adapters.votsch` remains a compatibility alias of
`chamber_adapter_votsch.backend`.

Other manufacturers are added as separately installed Python packages. The
GUI code is not changed, and a broken driver affects only the chambers that
use it.

## Writing an adapter

1. Implement the vendor-neutral `ChamberBackend` port from
   `chamber_web/domain/chamber.py`: `connect, disconnect, identify,
   capabilities, read_status, set_temperature, start, stop, set_ramp_up,
   set_ramp_down, read_digital_output, set_digital_output`. Raise
   `UnsupportedCapability` for features the chamber lacks.
2. Declare what the backend is:
   - simulator: `simulation_only = True`, and `identify()` returns
     `is_simulation=True`;
   - hardware: `simulation_only = False`, `physical_authorized = True`, and
     `identify()` returns the chamber's real serial number. A hardware
     backend receives the validated `HilAuthorization` in
     `AdapterContext.authorization` and must refuse a device whose serial
     differs.
3. Return an `AdapterSpec` from an entry point in the
   `chamber_web.adapters` group. Optionally pass a `discover` callback for
   read-only network discovery (hardware adapters only). Discovery must never
   connect a controller.
4. On the server, install the package and allow-list it with
   `CHAMBER_ADAPTER_PLUGINS`. Only allow-listed entry points are loaded; the
   browser can choose only among registered keys and can never name a module.

## What the server enforces for every adapter

- Missing interface methods, a simulator that does not declare
  `simulation_only`, or a hardware driver without `physical_authorized` are
  refused when the chamber is created.
- A hardware driver is only created with validated HIL authorization (private
  IPv4 address, expected serial, temperature envelope, person-present or
  lab/operational acknowledgement, LAN opt-in).
- The Vötsch simulator adapter is explicitly nonphysical, requires a SIMULATED
  model marker and SIM-* serial, and refuses identity changes during a session.
- A plugin that fails to import is listed as unavailable; chambers using it
  are shown offline. The server and other chambers keep running.
- Every adapter call runs on that chamber's own G04 worker thread with a
  deadline. An exception or timeout makes only that chamber UNKNOWN/FAULT and
  latches its STOP fence.
- An adapter that hangs forever inside a call cannot be pre-empted by Python.
  Its chamber stays latched UNKNOWN and keeps its device lock, and other
  chambers continue. Write adapters with socket timeouts.

## Qualification

A new physical hardware adapter is software until qualified: run the H01
procedure (#112) on the real chamber with the operator-issued PIN before any
physical use. The Vötsch Docker simulator is software-only and does not qualify
or authorize physical HIL.
