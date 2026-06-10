# SPDX-License-Identifier: AGPL-3.0-or-later
"""Orca settings integration — populated as needed by factory/fallback.

Helpers for reading/writing `~/.local/share/orca/user-settings.conf` in a
way that's safe to call from `fallback.py` (atomic write + backup before
overwrite, never partial-write the operator's settings).
"""
