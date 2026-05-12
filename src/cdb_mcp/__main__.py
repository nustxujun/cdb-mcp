import argparse
import os


def main():
    parser = argparse.ArgumentParser(description="CDB MCP Server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "sse", "streamable-http"],
        default=os.environ.get("CDB_MCP_TRANSPORT", "stdio"),
        help="MCP transport mode (default: stdio)",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="Host to bind for SSE/streamable-http (overrides config.json mcp_host)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Port to bind for SSE/streamable-http (overrides config.json mcp_port)",
    )
    parser.add_argument(
        "--ai-cli-command",
        default=None,
        help="Claude CLI command (overrides AI_CLI_COMMAND env var, default: claude)",
    )
    parser.add_argument(
        "--ai-cli-extra-args",
        default=None,
        help="Extra CLI arguments for claude (overrides AI_CLI_EXTRA_ARGS env var)",
    )
    parser.add_argument(
        "--ai-allowed-tools",
        default=None,
        help="Pre-authorized tools for claude (overrides AI_ALLOWED_TOOLS env var)",
    )
    args = parser.parse_args()

    # Set AI-related environment variables so AiChatManager picks them up
    if args.ai_cli_command is not None:
        os.environ["AI_CLI_COMMAND"] = args.ai_cli_command
    if args.ai_cli_extra_args is not None:
        os.environ["AI_CLI_EXTRA_ARGS"] = args.ai_cli_extra_args
    if args.ai_allowed_tools is not None:
        os.environ["AI_ALLOWED_TOOLS"] = args.ai_allowed_tools

    from cdb_mcp.server import mcp, state_manager, log as _server_log

    if args.host is not None:
        mcp.settings.host = args.host
    if args.port is not None:
        mcp.settings.port = args.port

    # If CLI overrode host/port, update the MCP URL (already set from config in server.py)
    if args.host is not None or args.port is not None:
        _host = mcp.settings.host
        _port = mcp.settings.port
        _client_host = "localhost" if _host == "0.0.0.0" else _host
        state_manager.mcp_url = f"http://{_client_host}:{_port}/mcp"

    # Log the MCP address
    _server_log.warning("MCP URL: %s", state_manager.mcp_url)
    if args.transport in ("sse", "streamable-http"):
        _host = mcp.settings.host
        _port = mcp.settings.port
        if args.transport == "sse":
            _server_log.warning(
                "MCP SSE endpoint: http://%s:%d/sse", _host, _port
            )
        else:
            _server_log.warning(
                "MCP Streamable HTTP endpoint: http://%s:%d/mcp", _host, _port
            )
    else:
        _server_log.warning("MCP transport: stdio")

    mcp.run(transport=args.transport)


if __name__ == "__main__":
    main()
