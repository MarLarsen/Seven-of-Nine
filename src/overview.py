"""Maintain one daily territory overview and expire individual reminders."""

import logging
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import discord
from sqlalchemy import select

from src.database import AllianceBinding, DailyOverview, MessageTemplate, Schedule, SentReminder

logger = logging.getLogger(__name__)
DURATIONS = {1: 30, 2: 45, 3: 60}
OVERVIEW_TIMEZONE = ZoneInfo(os.getenv("TERRITORY_OVERVIEW_TIMEZONE", "Europe/Copenhagen"))
ENABLED_GUILDS = set(os.getenv("TERRITORY_OVERVIEW_GUILDS", "").replace(",", " ").split())


def enabled(guild_id):
    return str(guild_id) in ENABLED_GUILDS


def timestamp(utc_time):
    return int(utc_time.replace(tzinfo=timezone.utc).timestamp())


def event_end(start, tier):
    minutes = DURATIONS.get(tier)
    return start + timedelta(minutes=minutes) if minutes else None


def occurrence_on(schedule, local_date):
    """Return the UTC start on the given local calendar date, if any."""
    for offset in (-1, 0, 1):
        day = local_date + timedelta(days=offset)
        if day.weekday() != schedule.day_of_week:
            continue
        start = datetime(day.year, day.month, day.day, schedule.hour, schedule.minute, tzinfo=timezone.utc)
        if start.astimezone(OVERVIEW_TIMEZONE).date() == local_date:
            return start.replace(tzinfo=None)
    return None


async def discard_message(bot, channel_id, message_id):
    channel = bot.get_channel(channel_id)
    try:
        if channel is None:
            channel = await bot.fetch_channel(channel_id)
        await channel.get_partial_message(message_id).delete()
    except discord.NotFound:
        return


async def expire_reminders(bot, session, now):
    reminders = (await session.scalars(
        select(SentReminder).where(SentReminder.expires_at <= now)
    )).all()
    for reminder in reminders:
        try:
            await discard_message(bot, reminder.channel_id, reminder.message_id)
        except discord.HTTPException:
            logger.warning("Could not delete expired reminder %s", reminder.message_id)
            continue
        await session.delete(reminder)
        await session.commit()


async def refresh_overviews(bot, session, now):
    local_date = now.replace(tzinfo=timezone.utc).astimezone(OVERVIEW_TIMEZONE).date()
    bindings = (await session.scalars(select(AllianceBinding))).all()
    channels = {row.channel_id: [] for row in bindings if enabled(row.guild_id)}
    if channels:
        rows = (await session.execute(
            select(Schedule, AllianceBinding.tag)
            .join(AllianceBinding, Schedule.alliance_id == AllianceBinding.id)
            .where(Schedule.enabled.is_(True), Schedule.channel_id.in_(channels))
        )).all()
        for schedule, tag in rows:
            start = occurrence_on(schedule, local_date)
            if start:
                channels[schedule.channel_id].append((start, tag, schedule.territory_name))

    existing = {row.channel_id: row for row in (await session.scalars(select(DailyOverview))).all()}
    for channel_id, row in existing.items():
        if channel_id in channels:
            continue
        try:
            await discard_message(bot, channel_id, row.message_id)
        except discord.HTTPException:
            logger.warning("Could not remove obsolete overview in %s", channel_id)
            continue
        await session.delete(row)
        await session.commit()

    for channel_id, events in channels.items():
        channel = bot.get_channel(channel_id)
        if channel is None:
            continue
        lines = [
            f"<t:{timestamp(start)}:t> · **{discord.utils.escape_markdown(tag)}** · "
            f"{discord.utils.escape_markdown(name)}"
            for start, tag, name in sorted(events)
        ]
        description = "\n".join(lines) or "No territory defenses scheduled."
        if len(description) > 4000:
            description = description[:4000].rsplit("\n", 1)[0] + "\n…"
        title = f"Territory Schedule · {local_date:%d %b %Y}"
        signature = f"{title}\n{description}"
        row = existing.get(channel_id)
        posted_today = (
            row is not None
            and discord.utils.snowflake_time(row.message_id).astimezone(OVERVIEW_TIMEZONE).date()
            == local_date
        )
        if posted_today and row.signature == signature:
            continue
        embed = discord.Embed(title=title, description=description, color=discord.Color.blue())
        try:
            if posted_today:
                try:
                    await channel.get_partial_message(row.message_id).edit(
                        embed=embed, allowed_mentions=discord.AllowedMentions.none()
                    )
                except discord.NotFound:
                    message = await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
                    row.message_id = message.id
                row.signature = signature
            else:
                message = await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
                if row is None:
                    session.add(DailyOverview(channel_id=channel_id, message_id=message.id, signature=signature))
                else:
                    # Keep the old ID until deletion succeeds, even across a restart.
                    session.add(SentReminder(
                        message_id=row.message_id, channel_id=channel_id, expires_at=now
                    ))
                    row.message_id = message.id
                    row.signature = signature
            await session.commit()
        except discord.HTTPException:
            logger.warning("Could not update territory overview in %s", channel_id)


async def send_temporary_reminder(bot, session, schedule, start, end):
    channel = bot.get_channel(schedule.channel_id)
    if channel is None:
        logger.warning("Reminder channel %s is unavailable", schedule.channel_id)
        return
    binding = await session.get(AllianceBinding, schedule.alliance_id) if schedule.alliance_id else None
    language = await session.get(MessageTemplate, schedule.template_id) if schedule.template_id else None
    german = language is not None and language.name == "German Default"
    heading = "Gebietsverteidigung" if german else "Territory Defense"
    tier = f"T{schedule.tier} " if schedule.tier in DURATIONS else ""
    if binding:
        heading = f"{discord.utils.escape_markdown(binding.tag)} · {heading}"

    start_timestamp = timestamp(start)
    embed = discord.Embed(title=heading, color=discord.Color.blue())
    embed.add_field(
        name="Gebiet" if german else "Territory",
        value=f"{tier}{discord.utils.escape_markdown(schedule.territory_name)}",
        inline=False,
    )
    embed.add_field(
        name="Beginn" if german else "Starts",
        value=f"<t:{start_timestamp}:F>\n<t:{start_timestamp}:R>",
        inline=True,
    )
    if end is not None:
        minutes = (end - start) // timedelta(minutes=1)
        embed.add_field(
            name="Dauer" if german else "Duration",
            value=f"{minutes} {'Minuten' if german else 'minutes'}",
            inline=True,
        )
    role = channel.guild.get_role(schedule.role_id) if schedule.role_id else None
    content = role.mention if role and not role.is_default() else None
    if role and not role.is_default() and not role.mentionable:
        member = channel.guild.me
        if member and not channel.permissions_for(member).mention_everyone:
            logger.warning("Bot cannot ping role %s in channel %s", role.id, channel.id)
    try:
        message = await channel.send(
            content=content,
            embed=embed,
            allowed_mentions=discord.AllowedMentions(everyone=False, users=False, roles=[role] if content else False),
        )
    except discord.HTTPException:
        logger.exception("Could not send reminder in channel %s", channel.id)
        return
    if end is None:
        logger.warning("Reminder %s has no expiry because the territory tier is unknown", message.id)
        return
    session.add(SentReminder(message_id=message.id, channel_id=channel.id, expires_at=end))
    await session.commit()
