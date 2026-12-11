# Clean-machine QA

Two repeatable scripts check a release candidate the way an operator meets it:
on a machine that has nothing from the development environment.

| Platform | Script | What is installed |
| --- | --- | --- |
| Windows 10/11 | `scripts/windows_bundle_qa.ps1` ([guide](WINDOWS_BUNDLE_QA.md)) | the unsigned offline bundle (ZIP) from the release workflow |
| Linux | `scripts/linux_install_qa.sh` | the tagged source via the documented `python3 setup_environment.py` |

Both run the application's **simulator** on `127.0.0.1`; no chamber, network
device or credential is used. They are software QA, not HIL.

## Linux: `scripts/linux_install_qa.sh`

Meant for a pristine container or VM. With `distrobox`, give the container its
**own empty home**, otherwise it shares yours and is not clean:

```bash
distrobox create --name chamber-clean --image docker.io/library/ubuntu:24.04 \
    --home ~/.distrobox-homes/chamber-clean --yes
distrobox enter chamber-clean -- bash /path/to/linux_install_qa.sh \
    --ref v1.0.0rc1 --expect-sha dc9cf7f --tests
# results: ~/.distrobox-homes/chamber-clean/qa-results/<timestamp>/ (log.txt, results.tsv, DONE.txt, logs)
distrobox rm --force chamber-clean            # when finished
```

Options: `--ref` (tag or branch to clone), `--expect-sha` (the commit the tag must
point at), `--tests` (also install the test dependencies and run the offline
suite on the installed copy, about 8 minutes), `--out DIR`. It needs network
(apt, GitHub, PyPI) and uses `sudo` only for `apt-get`.

It checks, in order: no earlier installation data; prerequisites (python3,
venv, git); a supported Python (3.10 to 3.12); the clone and the commit; the
documented install and the pinned driver; `pip check`; the installed version
equals the tag; then with fresh data: `/login` served, application name, the
icon sprite, path-traversal refusal, no dashboard content for an unauthenticated
visitor, a loopback-only listener, private data directories (0700) and
credential files (0600), `--backup-data` / `--verify-data` without secret key
files, restart after `kill -9`, and (with `--tests`) the full offline suite.

## Recorded runs

| Date | Machine | Artifact | Result |
| --- | --- | --- | --- |
| 2026-12-11 | Ubuntu 24.04.5 `distrobox`, Python 3.12.3, empty home | tag `v1.0.0rc1` (`dc9cf7f`) | **23 checks, 0 failed**; offline suite 1197 passed, 1 skipped |
| 2026-12-11 | Windows 11 Enterprise LTSC (build 26100) in a **freshly installed** Docker/dockur VM, administrator, network connected | unsigned `1.0.0rc1` bundle from the tag's release build | **32 checks, 0 failed** (`windows_bundle_qa.ps1`) |
| 2026-12-11 | same VM, **network adapters disabled** (no ping, DNS or HTTPS; verified before the run, restored after) | same bundle, copied into the VM before disconnecting | **32 checks, 0 failed** |

## Limits

- Containers share the host kernel and are not a bare-metal install; Python 3.13
  and distributions other than Ubuntu were not tested.
- Windows: the same limits as in [WINDOWS_BUNDLE_QA.md](WINDOWS_BUNDLE_QA.md).
- These runs are engineering evidence. The signed clean-machine acceptance
  (disconnected, on the site's own machines) and the independent security review
  are separate, human-signed gates (see `CHAMBER_EXECUTION_TRACKER.md`).
