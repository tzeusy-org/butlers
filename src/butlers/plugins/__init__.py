"""Extensible DomainPlugin architecture for the unified Super-Butler runtime."""

from butlers.plugins.db import PluginDatabaseManager
from butlers.plugins.ingress import (
    DirectIngressDispatcher,
    DirectIngressResult,
    infer_domain_hints,
)
from butlers.plugins.registry import (
    PluginRegistry,
    PluginRuntimeEntry,
    PluginToolInfo,
    namespace_job_name,
    namespace_schedule_name,
)
from butlers.plugins.spec import (
    DomainPlugin,
    PluginConfig,
    PluginToml,
    discover_plugins,
    load_plugin_config,
)
from butlers.plugins.tools import register_plugin_discovery_tools

__all__ = [
    "DirectIngressDispatcher",
    "DirectIngressResult",
    "DomainPlugin",
    "PluginConfig",
    "PluginDatabaseManager",
    "PluginRegistry",
    "PluginRuntimeEntry",
    "PluginToml",
    "PluginToolInfo",
    "discover_plugins",
    "infer_domain_hints",
    "load_plugin_config",
    "namespace_job_name",
    "namespace_schedule_name",
    "register_plugin_discovery_tools",
]
