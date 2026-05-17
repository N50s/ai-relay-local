#!/usr/bin/env python3
"""
Small TCP forwarder that connects to a target through a SOCKS5 proxy.

This is useful for rootless Tailscale userspace networking, where regular
programs do not get a system TUN route but can reach tailnet addresses through
the local SOCKS5 listener exposed by tailscaled.
"""

from __future__ import annotations

import argparse
import asyncio
import socket
import struct


async def socks5_connect(
    socks_host: str,
    socks_port: int,
    target_host: str,
    target_port: int,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    reader, writer = await asyncio.open_connection(socks_host, socks_port)
    writer.write(b"\x05\x01\x00")
    await writer.drain()
    greeting = await reader.readexactly(2)
    if greeting != b"\x05\x00":
        raise OSError(f"SOCKS5 proxy rejected no-auth method: {greeting!r}")

    try:
        packed_host = socket.inet_pton(socket.AF_INET, target_host)
        address = b"\x01" + packed_host
    except OSError:
        encoded_host = target_host.encode("idna")
        if len(encoded_host) > 255:
            raise OSError("Target hostname is too long")
        address = b"\x03" + bytes([len(encoded_host)]) + encoded_host

    writer.write(b"\x05\x01\x00" + address + struct.pack("!H", target_port))
    await writer.drain()

    header = await reader.readexactly(4)
    if header[0] != 5 or header[1] != 0:
        raise OSError(f"SOCKS5 connect failed: {header!r}")

    atyp = header[3]
    if atyp == 1:
        await reader.readexactly(4)
    elif atyp == 3:
        length = (await reader.readexactly(1))[0]
        await reader.readexactly(length)
    elif atyp == 4:
        await reader.readexactly(16)
    else:
        raise OSError(f"SOCKS5 proxy returned unknown address type: {atyp}")
    await reader.readexactly(2)
    return reader, writer


async def pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
    finally:
        writer.close()


async def handle_client(
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    args: argparse.Namespace,
) -> None:
    try:
        upstream_reader, upstream_writer = await socks5_connect(
            args.socks_host,
            args.socks_port,
            args.target_host,
            args.target_port,
        )
    except Exception:
        client_writer.close()
        await client_writer.wait_closed()
        raise

    await asyncio.gather(
        pipe(client_reader, upstream_writer),
        pipe(upstream_reader, client_writer),
        return_exceptions=True,
    )


async def run(args: argparse.Namespace) -> None:
    server = await asyncio.start_server(
        lambda reader, writer: handle_client(reader, writer, args),
        args.listen_host,
        args.listen_port,
    )
    sockets = ", ".join(str(sock.getsockname()) for sock in server.sockets or [])
    print(
        f"Forwarding {sockets} -> {args.target_host}:{args.target_port} "
        f"via SOCKS5 {args.socks_host}:{args.socks_port}",
        flush=True,
    )
    async with server:
        await server.serve_forever()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Forward TCP through a SOCKS5 proxy.")
    parser.add_argument("--listen-host", default="127.0.0.1")
    parser.add_argument("--listen-port", type=int, required=True)
    parser.add_argument("--socks-host", default="127.0.0.1")
    parser.add_argument("--socks-port", type=int, default=1055)
    parser.add_argument("--target-host", required=True)
    parser.add_argument("--target-port", type=int, required=True)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    asyncio.run(run(args))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
