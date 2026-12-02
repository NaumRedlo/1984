from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger, Column, DateTime, Float, ForeignKey,
    Index, Integer, String, UniqueConstraint,
)

from db.database import Base


class PlayerSnapshot(Base):
    """Daily standing snapshot per Player, independent of Telegram chats."""

    __tablename__ = "player_snapshots"

    id = Column(Integer, primary_key=True, autoincrement=True)
    player_id = Column(Integer, ForeignKey("players.id"), nullable=False, index=True)
    period_key = Column(String(16), nullable=False, index=True)
    captured_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)

    player_pp = Column(Float, nullable=True)
    global_rank = Column(Integer, nullable=True)
    country_rank = Column(Integer, nullable=True)
    accuracy = Column(Float, nullable=True)
    play_count = Column(Integer, nullable=True)
    play_time = Column(Integer, nullable=True)
    ranked_score = Column(BigInteger, nullable=True)
    total_hits = Column(BigInteger, nullable=True)

    __table_args__ = (
        UniqueConstraint("player_id", "period_key", name="uq_player_snapshot_period"),
        Index("ix_player_snapshots_player_captured", "player_id", "captured_at"),
    )

    def __repr__(self):
        return (
            f"<PlayerSnapshot(player_id={self.player_id}, "
            f"period={self.period_key}, pp={self.player_pp}, rank={self.global_rank})>"
        )
