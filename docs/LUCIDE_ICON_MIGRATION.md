# Lucide icon migration

## Status

The NiceGUI runtime uses locally bundled Lucide SVGs for functional icons.
This is a GUI-only presentation change. Chamber-driver communication, control
semantics, authorization, safety interlocks, profile execution and persistence
are unchanged.

## Pinned source and license

- Lucide release: **1.88.0**
- Upstream: https://github.com/lucide-icons/lucide/tree/1.88.0
- Vendored assets: `chamber_web/assets/lucide/*.svg`
- License: `chamber_web/assets/lucide/LICENSE` (ISC)

The pinned subset contains 61 SVG files, covering all currently rendered GUI icons. SVG files retain
Lucide's `currentColor` stroke and 24×24 viewBox. No runtime npm, CDN,
Google Fonts, Material Icons font or network dependency is used.

## Rendering architecture

`chamber_web/icons.py` is the single icon registry and compatibility layer.

- `lucide_icon(name)` validates a legacy semantic key or a pinned Lucide
  filename against an explicit allowlist and returns a Quasar `svguse:`
  reference into one sprite, `/_lucide/sprite.svg#<name>|0 0 24 24`.
- `register_lucide_assets(app)` mounts the vendored directory (the individual
  SVGs and the sprite) through NiceGUI's `app.add_static_files` exactly once.
- `ui.icon`, `ui.button` and `ui.dropdown_button` receive validated local
  icon references. This preserves existing NiceGUI/Quasar button behavior and
  styling while replacing the glyph renderer.
- The profile tree continues to use its existing `q-icon` slot, but its node
  data now contains validated local Lucide references. Node icon values are
  produced by the same registry, not interpolated from browser-supplied data.
- Quasar's `.q-icon` wrapper remains intentionally used for layout and sizing;
  it no longer relies on Material font glyphs.

### Why a sprite and not `img:` files

An icon loaded as `<img src="x.svg">` cannot see the page's text colour, so
its `stroke="currentColor"` falls back to **black**. That made the sidebar and
top-bar icons nearly invisible on the dark background (1.7–2.4:1 contrast),
turned coloured status icons (for example the red "no chamber online" icon)
black, and made icons on filled buttons black instead of white. An `svguse:`
icon is inline SVG, so `currentColor` inherits the surrounding text colour and
every icon follows the sidebar, button, status and `color=` styling, as the
Material font icons did.

`chamber_web/assets/lucide/sprite.svg` is **generated** from the vendored SVGs
by `scripts/build_lucide_sprite.py`; do not edit it. After changing an icon or
the allowlist, run `python scripts/build_lucide_sprite.py`. The test suite
fails (`--check`) if the committed sprite is stale, if a symbol uses a literal
colour, or if any `img:` icon source appears in `chamber_web/`.

The Windows freezer already collects package data for `chamber_web`. The
offline bundle manifest now additionally requires the Lucide ISC license and
a representative SVG asset, so missing static data fails packaging validation.

## Legacy identifier mapping

All prior functional icon identifiers are translated centrally. The following
table records the compatibility mapping; repeated legacy names intentionally
share one Lucide asset.

| Legacy identifier | Lucide SVG |
|---|---|
| `account_tree`, `folder_special` | `folder-tree.svg` |
| `add` | `plus.svg` |
| `admin_panel_settings`, `health_and_safety`, `security` | `shield-check.svg` |
| `arrow_downward` | `arrow-down.svg` |
| `arrow_forward` | `arrow-right.svg` |
| `arrow_upward` | `arrow-up.svg` |
| `block` | `ban.svg` |
| `cancel` | `circle-x.svg` |
| `check_circle` | `circle-check.svg` |
| `cloud_off` | `cloud-off.svg` |
| `content_copy` | `copy.svg` |
| `create_new_folder` | `folder-plus.svg` |
| `dashboard` | `layout-dashboard.svg` |
| `delete`, `delete_outline`, `delete_sweep` | `trash.svg` |
| `description` | `file-text.svg` |
| `drive_file_move` | `folder-input.svg` |
| `drive_file_rename_outline`, `edit_note` | `file-pen.svg` |
| `error` | `circle-exclamation-point.svg` |
| `extension` | `puzzle.svg` |
| `fact_check` | `clipboard-check.svg` |
| `filter_list` | `funnel.svg` |
| `folder` | `folder.svg` |
| `folder_delete` | `folder-x.svg` |
| `group_add`, `person_add` | `user-plus.svg` |
| `help` | `circle-question-mark.svg` |
| `history` | `clock-arrow-up.svg` |
| `inbox` | `inbox.svg` |
| `lan` | `network.svg` |
| `list_alt` | `list.svg` |
| `lock`, `lock_open` | `lock.svg`, `lock-open.svg` |
| `lock_reset` | `key-round.svg` |
| `logout` | `log-out.svg` |
| `manage_accounts`, `person` | `user-round.svg` |
| `menu_book` | `book-open.svg` |
| `open_in_new` | `external-link.svg` |
| `pause` | `pause.svg` |
| `pin` | `pin.svg` |
| `play_arrow`, `play_circle`, `play_circle_outline` | `play.svg`, `circle-play.svg` |
| `portable_wifi_off` | `wifi-off.svg` |
| `power_settings_new` | `power.svg` |
| `precision_manufacturing` | `factory.svg` |
| `refresh`, `update` | `refresh-cw.svg` |
| `restore` | `rotate-ccw.svg` |
| `save` | `save.svg` |
| `science` | `flask-conical.svg` |
| `search` | `search.svg` |
| `settings` | `settings.svg` |
| `show_chart` | `chart-line.svg` |
| `stop` | `square.svg` |
| `storage` | `database.svg` |
| `swap_horiz` | `arrow-left-right.svg` |
| `thermostat` | `thermometer.svg` |
| `travel_explore` | `compass.svg` |
| `undo` | `undo-2.svg` |
| `upload`, `download` | `upload.svg`, `download.svg` |
| `verified_user` | `badge-check.svg` |
| `visibility` | `eye.svg` |
| `wifi_find` | `radar.svg` |

Lucide 1.88.0 does not contain a `history`, `x-circle`, or `trash-2`
filename. The migration uses the current release's `clock-arrow-up`,
`circle-x`, and `trash` filenames instead. Every registry target is checked
against the vendored asset directory.

## GUI coverage

The migrated runtime surfaces are:

- `chamber_web/ui_pages.py`: navigation, read-only views, empty states,
  search, filtering and evidence download.
- `chamber_web/main.py`: dashboard, manual-control headings/actions, LAN and
  administrator controls.
- `chamber_web/pages/chambers.py`: chamber tiles, offline state, discovery,
  reconnect and group-run actions.
- `chamber_web/pages/chamber_config.py`: chamber settings navigation.
- `chamber_web/pages/dashboard_profiles.py`: profile run controls and status.
- `chamber_web/pages/plugins.py`: plugin/library and status indicators.
- `chamber_web/pages/profiles.py` and `profile_tree.py`: editor actions,
  folder operations, tree node types and status.

## Audited call-site inventory

The source inventory was audited against the GUI modules on 2026-12-05.
Counts below are source occurrences before conversion: standalone `ui.icon`
calls, `icon=` properties, calls/declaration of the profile toolbar's
`icon_button` helper, profile-tree node icon data, and the tree's `q-icon`
template. This is a reproducible source inventory, not a count of rendered
runtime instances.

| Runtime surface | `ui.icon` | `icon=` | `icon_button` | Tree node keys | `q-icon` template | Total |
|---|---:|---:|---:|---:|---:|---:|
| `chamber_web/ui_pages.py` | 2 | 5 | 0 | 0 | 0 | 7 |
| `chamber_web/main.py` | 3 | 16 | 0 | 0 | 0 | 19 |
| `chamber_web/pages/chambers.py` | 2 | 12 | 0 | 0 | 0 | 14 |
| `chamber_web/pages/chamber_config.py` | 0 | 1 | 0 | 0 | 0 | 1 |
| `chamber_web/pages/dashboard_profiles.py` | 1 | 5 | 0 | 0 | 0 | 6 |
| `chamber_web/pages/plugins.py` | 2 | 1 | 0 | 0 | 0 | 3 |
| `chamber_web/pages/profiles.py` | 1 | 26 | 6 | 0 | 1 | 34 |
| `chamber_web/pages/profile_tree.py` | 0 | 0 | 0 | 7 | 0 | 7 |
| **Total** | **11** | **66** | **6** | **7** | **1** | **91** |

The CSS contains two `.q-icon` selectors for sizing/alignment; these remain
because Quasar QIcon is still the host component for local SVG images. The
source-audit regression test ensures runtime icon calls continue to use the
central registry rather than introducing new direct Material icon props.

## Accessibility and visual behavior

- Standalone decorative `ui.icon` elements and the profile-tree icon are
  marked `aria-hidden="true"`.
- Icon-only navigation, profile-tree toolbar and reload actions retain their
  existing accessible labels and tooltips.
- Text-bearing buttons retain their visible text as their accessible name.
- SVGs use `currentColor`, preserving Quasar state colors and the existing
  Visteon palette.
- Existing `.q-icon` sizing rules remain because QIcon is still the host
  component; image sizing is normalized for the local SVG assets.

## Automated verification

`tests/test_lucide_icons.py` checks:

1. Exact version pin and one-to-one equality between the allowlist and shipped
   SVG filenames.
2. XML validity, viewBox and currentColor on every asset.
3. Every legacy alias resolves to a vendored file.
4. Unknown names fail closed.
5. Static route registration is idempotent.
6. All UI icon calls use the central renderer.
7. All profile-tree node types resolve to local Lucide URLs and decorative icons are hidden from assistive technology.

The H01 Chromium browser suite also verifies that local SVG images load on the dashboard, chambers, profiles and plugins pages at desktop and mobile viewport sizes. It publishes desktop/mobile dashboard screenshots as a CI artifact. The NiceGUI and Chromium jobs have finite job-level watchdogs (25 and 20 minutes respectively).
The Windows offline bundle manifest also checks for the vendor license and
SVG assets. A timeout is a failed/incomplete verification, never a pass.

No physical chamber HIL is appropriate for this presentation-only migration.
The Python driver repository and driver API are intentionally untouched.
