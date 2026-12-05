"""Compatibility alias: moved to the bundled profile-library plugin.

``chamber_web.services.automotive_profile_templates`` *is* ``chamber_library_automotive.templates``
(same module object, so imports and test patches keep working). New code goes
through ``chamber_web.libraries.registry`` instead.
"""
import importlib
import sys

from chamber_web import plugin_support
from chamber_web.libraries.registry import BUNDLED_LIBRARIES

plugin_support.ensure_bundled_paths(v[0] for v in BUNDLED_LIBRARIES.values())

sys.modules[__name__] = importlib.import_module("chamber_library_automotive.templates")
