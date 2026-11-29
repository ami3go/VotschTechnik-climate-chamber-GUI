"""Compatibility alias for the Vötsch adapter, now the bundled plugin in ``plugins/votsch``.

``chamber_web.adapters.votsch`` *is* ``chamber_adapter_votsch.backend`` (same
module object), so existing imports and test patches keep working. New code
should go through the adapter registry instead.
"""
import sys

from chamber_web.adapters.registry import ensure_bundled_plugin_paths

ensure_bundled_plugin_paths()

from chamber_adapter_votsch import backend as _backend

sys.modules[__name__] = _backend
