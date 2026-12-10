from datetime import datetime, timezone

from sqlalchemy import Column, Integer, BigInteger, Float, String, Boolean, DateTime, ForeignKey, Index, UniqueConstraint

from db.database import Base

class UserMapAttempt(Base):
    __tablename__ = "user_map_attempts"

    id = Column(Integer, primary_key=True, autoincrement=True)
    player_id = Column(Integer, ForeignKey("players.id"), nullable=False, index=True)
    score_id = Column(BigInteger, nullable=False)
    beatmap_id = Column(Integer, nullable=False, index=True)
    beatmapset_id = Column(Integer, nullable=True)
    score = Column(BigInteger, nullable=True)
    score_client = Column(String(8), nullable=True)
    client_score = Column(BigInteger, nullable=True)
    pp = Column(Float, nullable=False)
    pp_estimated = Column(Float, nullable=True)
    accuracy = Column(Float, nullable=True)
    max_combo = Column(Integer, nullable=True)
    rank = Column(String(10), nullable=True)
    mods = Column(String(255), nullable=True)
    artist = Column(String(255), nullable=True)
    title = Column(String(255), nullable=True)
    version = Column(String(255), nullable=True)
    creator = Column(String(255), nullable=True)
    star_rating = Column(Float, nullable=True)
    ar = Column(Float, nullable=True)
    eff_sr = Column(Float, nullable=True)

    bpm = Column(Float, nullable=True)
    length = Column(Integer, nullable=True)
    map_max_combo = Column(Integer, nullable=True)
    count_300 = Column(Integer, nullable=True)
    count_100 = Column(Integer, nullable=True)
    count_50 = Column(Integer, nullable=True)
    count_miss = Column(Integer, nullable=True)
    total_objects = Column(Integer, nullable=True)
    is_fc = Column(Boolean, nullable=True)
    status = Column(String(20), nullable=True)
    ranked_date = Column(DateTime, nullable=True)
    passed = Column(Boolean, nullable=True)
    played_at = Column(DateTime, nullable=True)
    ruleset = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)

    __table_args__ = (
        UniqueConstraint("player_id", "score_id", name="uq_user_map_attempts_player_score"),
        Index("ix_user_map_attempts_beatmap_player_pp", "beatmap_id", "player_id", "pp"),
    )

    def __repr__(self):
        return f"<UserMapAttempt(id={self.id}, player_id={self.player_id}, beatmap_id={self.beatmap_id}, pp={self.pp})>"
