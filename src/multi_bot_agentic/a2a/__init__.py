"""Serve the agent to other agents over the Agent2Agent (A2A) protocol, version 1.0."""

from multi_bot_agentic.a2a.protocol import PROTOCOL_VERSION, A2AError
from multi_bot_agentic.a2a.server import A2AServer, ServeError, ServerConfig
from multi_bot_agentic.a2a.service import RunSettings, TaskService

__all__ = ["PROTOCOL_VERSION", "A2AError", "A2AServer", "RunSettings", "ServeError", "ServerConfig", "TaskService"]
