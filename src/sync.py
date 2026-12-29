"""Sync alliance territory ownership into defence schedules."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import DATABASE_URL
from src.database import (
    AllianceBinding,
    Schedule,
    get_engine,
    get_session_maker,
)
from src.scheduler import calculate_next_send_time
from src.territory_fetch import fetch_alliance_territories, fetch_live_territories

logger = logging.getLogger(__name__)

DAILY_SYNC_SECONDS = 24 * 60 * 60


def _parse_territory_schedule(territory: dict[str, Any]) -> Optional[tuple[int, int, int, str]]:
    """Return (day_of_week_python, hour, minute, name) or None if incomplete."""
    day = territory.get("defence_weekday_python")
    hour = territory.get("defence_hour")
    minute = territory.get("defence_minute")
    name = territory.get("name")
    if day is None or hour is None or not name:
        return None
    return int(day), int(hour), int(minute or 0), str(name)


async def sync_alliance(
    session: AsyncSession,
    binding: AllianceBinding,
    rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Sync schedules for one alliance binding. Returns a summary dict."""
    territories = await asyncio.to_thread(
        fetch_alliance_territories,
        binding.server,
        binding.tag,
        binding.region,
        rows,
    )

    result = await session.execute(
        select(Schedule).where(Schedule.alliance_id == binding.id)
    )
    existing = {s.territory_id: s for s in result.scalars().all() if s.territory_id is not None}

    seen_ids: set[int] = set()
    added = 0
    updated = 0
    skipped = 0
    synced: list[dict[str, Any]] = []

    for territory in territories:
        tid = int(territory["territory_id"])
        parsed = _parse_territory_schedule(territory)
        if not parsed:
            skipped += 1
            logger.warning(
                "Skipping territory %s for %s/%s — missing defence schedule meta",
                tid,
                binding.server,
                binding.tag,
            )
            continue

        day, hour, minute, name = parsed
        seen_ids.add(tid)
        synced.append(
            {
                "name": name,
                "day": territory.get("defence_weekday_name"),
                "time": territory.get("defence_time_utc"),
                "tier": territory.get("tier"),
            }
        )

        schedule = existing.get(tid)
        tier = territory.get("tier")
        next_send = calculate_next_send_time(
            day, hour, minute, "UTC", binding.advance_notice_minutes
        )

        if schedule is None:
            schedule = Schedule(
                guild_id=binding.guild_id,
                alliance_id=binding.id,
                territory_id=tid,
                channel_id=binding.channel_id,
                role_id=binding.role_id,
                territory_name=name,
                tier=tier,
                day_of_week=day,
                hour=hour,
                minute=minute,
                timezone="UTC",
                template_id=binding.template_id,
                advance_notice_minutes=binding.advance_notice_minutes,
                enabled=True,
                next_send=next_send,
            )
            session.add(schedule)
            added += 1
        else:
            changed = (
                schedule.territory_name != name
                or schedule.day_of_week != day
                or schedule.hour != hour
                or schedule.minute != minute
                or schedule.channel_id != binding.channel_id
                or schedule.role_id != binding.role_id
                or schedule.template_id != binding.template_id
                or schedule.advance_notice_minutes != binding.advance_notice_minutes
            )
            schedule.territory_name = name
            schedule.tier = tier
            schedule.day_of_week = day
            schedule.hour = hour
            schedule.minute = minute
            schedule.channel_id = binding.channel_id
            schedule.role_id = binding.role_id
            schedule.template_id = binding.template_id
            schedule.advance_notice_minutes = binding.advance_notice_minutes
            schedule.enabled = True
            if changed or schedule.next_send is None:
                schedule.next_send = next_send
                updated += 1

    removed = 0
    for tid, schedule in existing.items():
        if tid not in seen_ids:
            await session.delete(schedule)
            removed += 1

    await session.commit()

    summary = {
        "server": binding.server,
        "tag": binding.tag,
        "region": binding.region,
        "total": len(synced),
        "added": added,
        "updated": updated,
        "removed": removed,
        "skipped": skipped,
        "territories": synced,
    }
    logger.info(
        "Synced %s/%s: %s owned, +%s ~%s -%s skip=%s",
        binding.server,
        binding.tag,
        summary["total"],
        added,
        updated,
        removed,
        skipped,
    )
    return summary


async def sync_alliances(
    session: AsyncSession,
    bindings: list[AllianceBinding],
) -> list[dict[str, Any]]:
    """Sync multiple alliances, sharing one live ownership download."""
    if not bindings:
        return []
    rows = await asyncio.to_thread(fetch_live_territories)
    summaries = []
    for binding in bindings:
        summaries.append(await sync_alliance(session, binding, rows=rows))
    return summaries


async def sync_alliance_by_id(alliance_id: int) -> dict[str, Any]:
    engine = get_engine(DATABASE_URL)
    SessionLocal = get_session_maker(engine)
    try:
        async with SessionLocal() as session:
            result = await session.execute(
                select(AllianceBinding).where(AllianceBinding.id == alliance_id)
            )
            binding = result.scalar_one_or_none()
            if not binding:
                raise ValueError(f"Alliance binding {alliance_id} not found")
            return await sync_alliance(session, binding)
    finally:
        await engine.dispose()


async def sync_guild_alliances(
    guild_id: int,
    server: int | None = None,
    tag: str | None = None,
) -> list[dict[str, Any]]:
    engine = get_engine(DATABASE_URL)
    SessionLocal = get_session_maker(engine)
    try:
        async with SessionLocal() as session:
            query = select(AllianceBinding).where(AllianceBinding.guild_id == guild_id)
            if server is not None:
                query = query.where(AllianceBinding.server == server)
            if tag is not None:
                query = query.where(AllianceBinding.tag == tag.upper())
            result = await session.execute(query)
            bindings = list(result.scalars().all())
            return await sync_alliances(session, bindings)
    finally:
        await engine.dispose()


async def sync_all_alliances() -> list[dict[str, Any]]:
    engine = get_engine(DATABASE_URL)
    SessionLocal = get_session_maker(engine)
    try:
        async with SessionLocal() as session:
            result = await session.execute(select(AllianceBinding))
            bindings = list(result.scalars().all())
            return await sync_alliances(session, bindings)
    finally:
        await engine.dispose()


async def daily_sync_task():
    """Background task: sync all alliances once per day."""
    logger.info("Starting daily territory sync task")
    # Brief delay so the bot can finish connecting
    await asyncio.sleep(15)
    while True:
        try:
            summaries = await sync_all_alliances()
            logger.info("Daily sync complete (%s alliances)", len(summaries))
        except Exception as e:
            logger.error("Error in daily sync task: %s", e, exc_info=True)
        await asyncio.sleep(DAILY_SYNC_SECONDS)


def start_daily_sync():
    """Start the daily sync background task."""
    asyncio.create_task(daily_sync_task())
    logger.info("Daily territory sync started")
