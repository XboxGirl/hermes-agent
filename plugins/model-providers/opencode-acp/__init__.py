"""OpenCode ACP provider profile.

OpenCode is driven as an external agent process over ACP stdio.  The main
turn loop is ``api_mode=opencode_acp`` (agent/opencode_runtime.py); this
profile supplies the launch spec and a one-shot ACP client for auxiliary
calls/model discovery, mirroring the built-in copilot-acp profile.
"""

from typing import Any

from providers import register_provider
from providers.base import ProviderProfile


class OpencodeACPProfile(ProviderProfile):
    """OpenCode ACP — external process, no REST model endpoint."""

    def create_client(self, **client_kwargs: Any) -> Any:
        # Use the shared ACP/OpenAI bridge for auxiliary calls (titles,
        # compression, judges). The main worker turn is handled by the
        # opencode_acp runtime, which keeps the opencode session alive.
        from agent.copilot_acp_client import CopilotACPClient

        client_kwargs.setdefault("command", "opencode")
        client_kwargs.setdefault("args", ["acp"])
        return CopilotACPClient(**client_kwargs)


opencode_acp = OpencodeACPProfile(
    name="opencode-acp",
    aliases=("opencode", "opencode-acp-agent"),
    display_name="OpenCode (ACP)",
    description="OpenCode CLI as a Hermes agent runtime over ACP stdio",
    api_mode="opencode_acp",
    env_vars=(),
    base_url="acp://opencode",
    auth_type="external_process",
    supports_health_check=False,
    supports_model_listing=False,
    process_command="opencode",
    process_args=("acp",),
    process_command_env_vars=("HERMES_OPENCODE_ACP_COMMAND", "OPENCODE_BIN"),
    process_args_env_var="HERMES_OPENCODE_ACP_ARGS",
    fallback_models=("opencode",),
)

register_provider(opencode_acp)
