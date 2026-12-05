# Lucide icon migration

## Goal

Replace functional Material/Quasar icon usage in the NiceGUI application with
Lucide icons. Lucide is the GUI's single default icon family after this work.
This is a presentation-only migration: chamber-driver communication, control
semantics, authorization, safety interlocks, and profile execution must not change.

## Repository inventory

The current web UI uses Quasar/Material icon names in these locations:

| File | Current use | Migration scope |
|---|---|---|
| `chamber_web/ui_pages.py` | Sidebar navigation, empty/error states, search/filter/download actions | All |
| `chamber_web/main.py` | Panel headings, dashboard/manual-control actions, identity and admin actions | All |
| `chamber_web/pages/chambers.py` | Chamber status, add/remove/reconnect, discovery and group-run actions | All |
| `chamber_web/pages/chamber_config.py` | Chamber configuration navigation | All |
| `chamber_web/pages/dashboard_profiles.py` | Profile status and run controls | All |
| `chamber_web/pages/plugins.py` | Plugin/library status and update actions | All |
| `chamber_web/pages/profiles.py` | Profile editor actions, toolbar, tree and status nodes | All |
| `chamber_web/assets/style.css` | Quasar `.q-icon` styling and responsive icon sizing | Replace icon-specific selectors as needed |

The profile tree currently renders its node icon with a Quasar `q-icon` in
`_TREE_HEADER`; this template must be included, not overlooked.

## Proposed Lucide mapping

Use the closest semantic Lucide icon, not a literal visual approximation.

| Existing icon concept | Lucide name |
|---|---|
| dashboard | `layout-dashboard` |
| chambers / manufacturing | `factory` |
| profiles / description | `file-text` |
| history | `history` |
| logs / list | `list` |
| settings | `settings` |
| plugins / extension | `puzzle` |
| admin / security | `shield-check` |
| search | `search` |
| download / export | `download` |
| filter | `filter` |
| refresh / reconnect | `refresh-cw` |
| add / create | `plus` |
| delete / remove | `trash-2` |
| save | `save` |
| edit / rename | `pencil` |
| duplicate / copy | `copy` |
| upload / import | `upload` |
| visibility / view | `eye` |
| restore | `rotate-ccw` |
| play / start | `play` |
| pause | `pause` |
| stop | `square` |
| resume | `play-circle` |
| cancel | `x-circle` |
| lock / unlock | `lock` / `lock-open` |
| user / add user | `user` / `user-plus` |
| password reset | `key-round` |
| network / LAN | `network` |
| Wi-Fi / discovery | `wifi` / `radar` |
| offline / unavailable | `wifi-off` |
| warning / help | `alert-triangle` / `help-circle` |
| inbox / empty state | `inbox` |
| cloud unavailable | `cloud-off` |
| library / documentation | `book-open` |
| temperature | `thermometer` |
| science / laboratory | `flask-conical` |
| forward / next | `arrow-right` |
| move up / down | `arrow-up` / `arrow-down` |
| verified / safety | `badge-check` / `shield-check` |

The final implementation must validate every icon name against the installed
Lucide release. Where the table's name is unavailable in the pinned release,
choose an existing semantically equivalent Lucide icon and update this table.

## Implementation requirements

1. Add one central GUI-only icon renderer/registry. Page modules must not embed
   Lucide SVG markup or load icons from ad-hoc CDNs.
2. Vendor or bundle the required Lucide SVG assets locally. The web UI must work
   without internet access and in the offline Windows packaging workflow.
3. Preserve accessible names: icon-only buttons need an accessible label/title;
   decorative icons must be hidden from assistive technology.
4. Preserve current icon sizing, alignment, status colors and responsive layout
   unless a visual regression demonstrates an improvement.
5. Migrate every functional icon, including icons passed to `ui.button`,
   `ui.icon`, profile-tree node templates and any CSS selectors targeting
   Quasar icon elements.
6. Keep vendor logos and domain-specific technical drawings as documented
   exceptions; do not convert text glyphs that are data or measurement symbols.
7. Add a repository rule: new functional GUI icons use the central Lucide
   renderer. Exceptions require a short comment explaining why Lucide is not
   suitable.
8. Do not add any dependency or import to the Python chamber driver repository.
9. Include the Lucide ISC license and required copyright notice for vendored
   assets in the GUI distribution.

## Acceptance criteria

- [ ] All functional icons in the inventory are Lucide.
- [ ] No remaining Material/Quasar icon names are used by application pages.
- [ ] No runtime CDN/network access is required to render icons.
- [ ] Profile tree icons render correctly for folders, profiles, valid, warning,
      parameterized and generic nodes.
- [ ] Icon-only actions retain accessible labels and tooltips.
- [ ] Desktop and narrow/mobile layouts have no clipping or alignment regressions.
- [ ] Login, dashboard, chambers, profile editor, plugins, history, logs, settings
      and admin pages pass their UI tests.
- [ ] Existing control actions and authorization tests remain unchanged and pass.
- [ ] Offline Windows build includes the icon assets and license.
- [ ] Driver repository and driver API remain untouched.

## Verification and long-task watchdog

Run focused UI tests first, then the complete test suite and the offline Windows
packaging checks. CI jobs that execute the full suite or packaging must declare
an explicit `timeout-minutes`; long-running local verification must run under a
watchdog that records the command, start time, last output, exit code and timeout
result. A timeout is a failed/incomplete verification, never a pass.

Suggested sequence:

1. Inventory/asset validation and icon-registry unit tests.
2. Profile-tree and page-level NiceGUI tests.
3. Full Python test suite.
4. Offline Windows packaging and artifact-content inspection.
5. Final source scan for legacy icon identifiers and remote icon URLs.

Do not run physical chamber HIL for this visual-only change. No physical hardware
authorization is required or implied.
