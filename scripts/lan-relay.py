#!/usr/bin/env python3
"""Zero-dependency async TCP relay for HARVIS Mobile -> local harvis-tui API.

Forwards 0.0.0.0:<listen_port> (default 18801) to 127.0.0.1:<target_port> (default 18791)
so HARVIS Mobile can reach the desktop server over LAN/Tailscale without needing socat.
"""
import asyncio
import os


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except Exception:
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def _handle(client_r: asyncio.StreamReader, client_w: asyncio.StreamWriter) -> None:
    target_host = os.environ.get("HARVIS_RELAY_TARGET_HOST", "127.0.0.1")
    target_port = int(os.environ.get("HARVIS_RELAY_TARGET_PORT", "18791"))
    try:
        srv_r, srv_w = await asyncio.open_connection(target_host, target_port)
    except Exception:
        client_w.close()
        return
    await asyncio.gather(_pipe(client_r, srv_w), _pipe(srv_r, client_w))


async def main() -> None:
    listen_host = os.environ.get("HARVIS_RELAY_LISTEN_HOST", "0.0.0.0")
    listen_port = int(os.environ.get("HARVIS_RELAY_LISTEN_PORT", "18801"))
    server = await asyncio.start_server(_handle, listen_host, listen_port, reuse_address=True)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
