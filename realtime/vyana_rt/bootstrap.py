"""Create the NATS stream, key bucket and QuestDB tables. Safe to run repeatedly."""

import asyncio

from . import common
from .questdb_schema import create_tables


async def run() -> None:
    nc = await common.connect("bootstrap")
    await common.ensure_stream_and_bucket(nc.jetstream())
    await nc.drain()
    create_tables(common.QUESTDB_HTTP)
    print("stream VYANA_SEALED, bucket VYANA_KEYS and QuestDB tables ready")


if __name__ == "__main__":
    asyncio.run(run())
