"""Perseus Vault Memory Provider Plugin for Hermes Agent.

Registers the MemoryProvider implementation via the plugin system.
"""

from .provider import PerseusVaultProvider, create_provider


def register(ctx):
    """Plugin entry point - registers the MemoryProvider instance."""
    ctx.register_memory_provider(create_provider())


__all__ = ["PerseusVaultProvider", "create_provider", "register"]
