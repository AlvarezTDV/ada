"""Replaceable capability implementations; construction performs no I/O."""

import os

from .memory_sqlite import SqliteMemoryAdapter
from .reasoning_adapters import GroqChainReasoningAdapter, OllamaReasoningAdapter
from .voice_adapters import EdgeLocalTTSAdapter, WhisperPushToTalkAdapter
from .browser_navigation_adapter import BrowserUseNavigationAdapter

__all__ = [
    "GroqChainReasoningAdapter", "OllamaReasoningAdapter", "SqliteMemoryAdapter",
    "WhisperPushToTalkAdapter", "EdgeLocalTTSAdapter", "BrowserUseNavigationAdapter",
    "register_default_adapters",
]


def register_default_adapters(registry, *, provider="groq", voice_factory=None, browser_runner=None):
    """Register the reasoning catalog and all current capabilities without I/O.

    ``provider`` is ``groq`` or ``local``. Injected voice factories run only on
    first speech use; browser runners run only for an explicit navigation call.
    STT and TTS own separate lazy engines so either may degrade independently.
    """
    reasoning_type = {"groq": GroqChainReasoningAdapter, "local": OllamaReasoningAdapter}[provider]
    for adapter_type in (GroqChainReasoningAdapter, OllamaReasoningAdapter):
        registry.register(adapter_type.manifest, adapter_type)
    preferred = reasoning_type.manifest
    _, enabled = registry.provider_catalog(preferred.capability)
    if preferred in enabled:
        registry.set_preferred_provider(preferred.capability, preferred.extension_id)
    registry.register(SqliteMemoryAdapter.manifest, SqliteMemoryAdapter)
    for adapter in (
        WhisperPushToTalkAdapter(voice_factory=voice_factory),
        EdgeLocalTTSAdapter(voice_factory=voice_factory),
        BrowserUseNavigationAdapter(browser_runner=browser_runner),
    ):
        registry.register(adapter.manifest, lambda adapter=adapter: adapter, probe=adapter.probe)
    if os.getenv("OPENCODE_SERVER_PASSWORD"):
        from .opencode_adapter import OpenCodeAgentAdapter

        registry.register(OpenCodeAgentAdapter.manifest, OpenCodeAgentAdapter, probe=OpenCodeAgentAdapter.probe)
