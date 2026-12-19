"""Modal cloud MCP server for Sandflow's Dust 3D code-generation model.

Fits into MCPX as a standalone Modal deployment (`modal/dust_3d/app.py`) exposing a
CPU-only stateless Streamable HTTP MCP endpoint (`/mcp`), an HMAC-signed artifact
download endpoint (`/files/<id>.<ext>`), a scale-to-zero vLLM GPU inference class
(`DustModel`), and an ephemeral networkless CPU Sand3D execution sandbox.
"""
