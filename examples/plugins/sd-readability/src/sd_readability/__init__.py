"""Example plugins for Source Discovery.

Installed with pip, the plugins are found through entry points (see pyproject.toml).
Without installation, list the module in a profile instead::

    plugins:
      paths: [examples/plugins/sd-readability/src]
      modules: [sd_readability]

and :func:`register_plugins` is called with the plugin registry.
"""

from __future__ import annotations

from typing import Any

from sd_readability.readability import ReadabilityCriterion, ReadabilityProbe, text_statistics
from sd_readability.url_list import UrlListReporter

__all__ = ["ReadabilityCriterion", "ReadabilityProbe", "UrlListReporter", "register_plugins", "text_statistics"]
__version__ = "0.1.0"


def register_plugins(registry: Any) -> None:
    """Hook called for modules listed under ``plugins.modules`` in a profile."""
    for cls in (ReadabilityProbe, ReadabilityCriterion, UrlListReporter):
        registry.register(cls)
