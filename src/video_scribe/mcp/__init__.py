"""Built-in zero-dependency MCP Server (JSON-RPC 2.0 over binary stdio)."""

from video_scribe.mcp.server import (
    MAX_MESSAGE_BYTES,
    SUPPORTED_PROTOCOL_VERSIONS,
    MCPToolError,
    VideoScribeMCPServer,
)

__all__ = [
    "MAX_MESSAGE_BYTES",
    "MCPToolError",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "VideoScribeMCPServer",
]
