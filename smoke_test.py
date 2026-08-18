import asyncio

from fastmcp import Client


async def main() -> None:
    async with Client("server.py") as client:
        tools = await client.list_tools()
        print(f"MCP handshake OK: {len(tools)} tools")
        for tool in tools:
            print(tool.name)


if __name__ == "__main__":
    asyncio.run(main())
