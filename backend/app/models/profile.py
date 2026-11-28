import uuid
from datetime import datetime, timezone
from sqlalchemy import Column, String, Boolean, DateTime, ForeignKey
from sqlalchemy.orm import relationship
from app.database import Base, GUID

class Profile(Base):
    __tablename__ = "profiles"

    profile_id = Column(
        GUID,
        primary_key=True,
        default=uuid.uuid4,
        index=True
    )
    user_id = Column(
        GUID,
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
        index=True
    )
    display_name = Column(String, nullable=False)
    avatar_url = Column(String, nullable=True)
    is_kids_profile = Column(Boolean, default=False, nullable=False)
    language_pref = Column(String, default="en", nullable=False)
    pin = Column(String(100), nullable=True)  # bcrypt hash (legacy rows may hold plaintext)
    
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False
    )

    # Back-reference relationship to parent User
    user = relationship("User", back_populates="profiles")

    @property
    def has_pin(self) -> bool:
        return bool(self.pin)
