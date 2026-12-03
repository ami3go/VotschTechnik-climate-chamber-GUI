# chamber-library-automotive

Automotive temperature test standards library, packaged as a profile-library
plugin for the chamber GUI. It is bundled with the GUI and loaded by default.

- `data/` holds the researched standards index and the extracted methods (2026).
- `templates.py`, `parametric.py`, `partial.py` and `family.py` (generic test-family
  profiles) turn a method into an editor draft.
- Every draft must carry the unapproved-template marker. The GUI refuses drafts
  without it, so a template runs only after an operator saves it as a new profile.

Bump `__version__` in `chamber_library_automotive/__init__.py` with every change.
