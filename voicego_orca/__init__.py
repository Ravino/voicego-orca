# SPDX-License-Identifier: AGPL-3.0-or-later
"""voicego_orca — Orca speech-server plugin for voicego.

Orca's `--speech-system NAME` argument and the `speechServerFactory`
setting both take a top-level module name; Orca then looks for a
`SpeechServer` attribute on that module. So this package re-exports
`SpeechServer` from `voicego_orca.factory` so Orca finds it as
`voicego_orca.SpeechServer` (the same shape `speechdispatcherfactory`
ships).

Invocation: `orca --replace --speech-system=voicego_orca`
"""

from voicego_orca.factory import SpeechServer

__all__ = ["SpeechServer"]
__version__ = "0.1.0"
