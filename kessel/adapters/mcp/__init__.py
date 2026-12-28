"""Kessel as a Model Context Protocol server (``kessel serve-mcp``): JSON-RPC 2.0 over stdio, stdlib only."""

from kessel.adapters.mcp.runner import MtpRunner
from kessel.adapters.mcp.server import SUPPORTED_PROTOCOL_VERSIONS, TOOL_DEFINITIONS, McpServer, serve

__all__ = ["McpServer", "MtpRunner", "serve", "SUPPORTED_PROTOCOL_VERSIONS", "TOOL_DEFINITIONS"]
