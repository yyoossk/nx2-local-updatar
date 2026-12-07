"""Application version.

Development builds keep VERSION = "0". For a release build, this file
is rewritten so VERSION matches the release tag (YYYYMMDD-HHMM) before
PyInstaller runs; the auto-update check compares VERSION against the
latest GitHub release tag as plain strings (the tag format sorts
chronologically).
"""

VERSION = "20261208-0426"
