# ChatGPT and Claude app connectors

Boundary Atlas is free and needs no key, so remote-connector clients can add it directly:

- **Claude (claude.ai or the desktop app):** Settings → Connectors → Add custom connector, URL `https://boundarymcp.com/mcp`.
- **ChatGPT (on the web):** Plugins → the plus button → Add custom MCP server, Server URL `https://boundarymcp.com/mcp`, No authentication.

If paid access comes back later, these clients need OAuth 2.1 rather than a static `Authorization` header. The MCP
Python SDK (`mcp.server.auth`) ships the provider interfaces for that.
