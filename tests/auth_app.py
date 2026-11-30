"""Tiny server for auth tests: one read tool, one write tool, real HTTP transport."""

import sys

from fastmcp import FastMCP

from isovalent_mcp.auth import REQUIRE_WRITE, HashedTokenVerifier

app = FastMCP("auth-test", auth=HashedTokenVerifier(sys.argv[1]))


@app.tool
def read_something() -> str:
    return "read ok"


@app.tool(auth=REQUIRE_WRITE)
def change_something() -> str:
    return "write ok"


if __name__ == "__main__":
    app.run(transport="http", host="127.0.0.1", port=int(sys.argv[2]), show_banner=False)
