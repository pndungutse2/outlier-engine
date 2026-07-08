"""Seed tracked channels from seeds.yaml.

Usage (local, with docker compose db running):
    uv run python -m app.seed

Against production: run the same command with DATABASE_URL + YOUTUBE_API_KEY
set to production values in your shell (one-off), or hit POST /jobs/seed.
"""

import asyncio
from pathlib import Path

import yaml

from app.db import SessionLocal
from app.ingest import seed_channels
from app.youtube import YouTubeClient


async def main() -> None:
    cfg = yaml.safe_load(Path("seeds.yaml").read_text())
    yt = YouTubeClient()
    try:
        async with SessionLocal() as db:
            for entry in cfg["niches"]:
                n = await seed_channels(db, yt, entry["channels"], entry["niche"])
                print(f"Seeded {n} channels in niche '{entry['niche']}'")
        print(f"Total quota used: {yt.quota_used}")
    finally:
        await yt.close()


if __name__ == "__main__":
    asyncio.run(main())
