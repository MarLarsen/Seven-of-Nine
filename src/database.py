"""
Database models for Seven of Nine territory defense scheduler.
"""

import logging
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Integer,
    inspect,
    String,
    UniqueConstraint,
    select,
    text,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

logger = logging.getLogger(__name__)


def utc_now() -> datetime:
    """
    Get current UTC time as naive datetime for database storage.

    Returns naive datetime to maintain consistency with SQLAlchemy's DateTime
    column behavior, which stores naive UTC datetimes by convention.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    """Base class for all models."""

    pass


class AllianceBinding(Base):
    """Per-guild alliance configuration (server + tag → channel/role/template)."""

    __tablename__ = "alliance_bindings"
    __table_args__ = (
        UniqueConstraint("guild_id", "server", "tag", name="uq_alliance_guild_server_tag"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    guild_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    server: Mapped[int] = mapped_column(Integer, nullable=False)
    tag: Mapped[str] = mapped_column(String, nullable=False)
    region: Mapped[str] = mapped_column(String, nullable=False, default="US")
    channel_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    role_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    template_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    advance_notice_minutes: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, onupdate=utc_now)


class MessageTemplate(Base):
    """Message template for territory defense reminders."""

    __tablename__ = "message_templates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    content: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)


class Schedule(Base):
    """Territory defense schedule."""

    __tablename__ = "schedules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    guild_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    alliance_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    territory_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True, index=True)
    channel_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    role_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    tier: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    territory_name: Mapped[str] = mapped_column(String, nullable=False)
    day_of_week: Mapped[int] = mapped_column(Integer, nullable=False)  # 0=Monday, 6=Sunday
    hour: Mapped[int] = mapped_column(Integer, nullable=False)  # 0-23
    minute: Mapped[int] = mapped_column(Integer, nullable=False)  # 0-59
    timezone: Mapped[str] = mapped_column(String, default="UTC")
    template_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    advance_notice_minutes: Mapped[int] = mapped_column(Integer, default=0)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_sent: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    next_send: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, onupdate=utc_now)


class DailyOverview(Base):
    """Discord message holding the current calendar day for a channel."""

    __tablename__ = "daily_overviews"

    channel_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    message_id: Mapped[int] = mapped_column(BigInteger)
    signature: Mapped[str] = mapped_column(String)


class SentReminder(Base):
    """A temporary message to delete after the defense window."""

    __tablename__ = "sent_reminders"

    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    channel_id: Mapped[int] = mapped_column(BigInteger)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)


def get_engine(database_url: str):
    """Get database engine."""
    return create_async_engine(database_url, echo=False)


def get_session_maker(engine):
    """Get session maker."""
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def init_db(engine):
    """Initialize database."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        columns = await conn.run_sync(lambda connection: inspect(connection).get_columns("schedules"))
        if not any(column["name"] == "tier" for column in columns):
            await conn.execute(text("ALTER TABLE schedules ADD COLUMN tier INTEGER"))


async def ensure_default_templates(session: AsyncSession):
    """Ensure default message templates exist."""
    result = await session.execute(select(MessageTemplate))
    existing_templates = result.scalars().all()

    if not existing_templates:
        english_template = MessageTemplate(
            name="English Default",
            content=(
                "**🛸 Territory Defense Notification: {system_name}**\n\n"
                "{role_mention}\n\n"
                "A Territory Defense is scheduled for **<t:{timestamp}:F>** (<t:{timestamp}:R>).\n\n"
                "— Transmission complete."
            ),
        )
        session.add(english_template)

        german_template = MessageTemplate(
            name="German Default",
            content=(
                "**🛸 Benachrichtigung zur Gebietsverteidigung: {system_name}**\n\n"
                "{role_mention}\n\n"
                "Eine Gebietsverteidigung ist geplant für **<t:{timestamp}:F>** (<t:{timestamp}:R>).\n\n"
                "— Übertragung beendet."
            ),
        )
        session.add(german_template)

        await session.commit()
        logger.info("Initialized default message templates")


async def get_template_by_language(session: AsyncSession, language: str) -> Optional[MessageTemplate]:
    """Resolve English/German language choice to a MessageTemplate."""
    name = "German Default" if language.lower().startswith("german") else "English Default"
    result = await session.execute(select(MessageTemplate).where(MessageTemplate.name == name))
    template = result.scalar_one_or_none()
    if template:
        return template
    # Fallback: any template
    result = await session.execute(select(MessageTemplate).limit(1))
    return result.scalar_one_or_none()
