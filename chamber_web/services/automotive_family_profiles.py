"""Compatibility alias: moved to the bundled profile-library plugin.

``chamber_web.services.automotive_family_profiles`` *is* ``chamber_library_automotive.family``
(same module object, so imports and test patches keep working). New code goes
through ``chamber_web.libraries.registry`` instead.
"""
import sys

from chamber_web import plugin_support
from chamber_web.libraries.registry import BUNDLED_LIBRARIES

plugin_support.ensure_bundled_paths(v[0] for v in BUNDLED_LIBRARIES.values())

from chamber_library_automotive import family as _module

sys.modules[__name__] = _module
