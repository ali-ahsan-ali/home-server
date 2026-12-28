#!/usr/bin/env python3
"""Tiny TCP relay: listen on LISTEN_HOST:LISTEN_PORT, forward to the first
reachable target. Used to reach the Mac mini's Screen Sharing (VNC) from the
phone through this server's Tailscale address.

Usage: tcp_relay.py LISTEN_HOST LISTEN_PORT TARGET_HOST:PORT [TARGET_HOST:PORT ...]
"""
import asyncio
import sys


async def pipe(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def handle(client_r, client_w, targets):
    peer = client_w.get_extra_info("peername")
    for host, port in targets:
        try:
            up_r, up_w = await asyncio.wait_for(asyncio.open_connection(host, port), 5)
        except (OSError, asyncio.TimeoutError):
            continue
        print(f"{peer} -> {host}:{port}", flush=True)
        await asyncio.gather(pipe(client_r, up_w), pipe(up_r, client_w))
        return
    print(f"{peer}: no target reachable", flush=True)
    client_w.close()


async def main():
    listen_host, listen_port = sys.argv[1], int(sys.argv[2])
    targets = [(t.rsplit(":", 1)[0], int(t.rsplit(":", 1)[1])) for t in sys.argv[3:]]
    server = await asyncio.start_server(lambda r, w: handle(r, w, targets), listen_host, listen_port)
    print(f"listening on {listen_host}:{listen_port} -> {targets}", flush=True)
    async with server:
        await server.serve_forever()


asyncio.run(main())
