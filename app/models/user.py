from __future__ import annotations

from datetime import datetime

from flask_login import UserMixin
from sqlalchemy import JSON, Boolean, Column, ForeignKey, Index, Integer, String, Table, func
from sqlalchemy.orm import Mapped, mapped_column, relationship
from werkzeug.security import check_password_hash, generate_password_hash

from ..extensions import db
from .enums import Role
from .mixins import TimestampMixin, UTCDateTime, utcnow

user_departments = Table(
    "user_department",
    db.metadata,
    Column("user_id", ForeignKey("app_user.id", ondelete="CASCADE"), primary_key=True),
    Column("department_id", ForeignKey("department.id"), primary_key=True),
)


class User(UserMixin, TimestampMixin, db.Model):
    """Named account. Users are disabled, never deleted (FR-02)."""
    __tablename__ = "app_user"
    __audit__ = True
    __audit_exclude__ = {"password_hash", "failed_logins", "last_login_at", "last_seen_ip", "updated_at"}
    __audit_label__ = "username"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(64), nullable=False)
    full_name: Mapped[str] = mapped_column(String(120), nullable=False)
    email: Mapped[str | None] = mapped_column(String(200))
    phone: Mapped[str | None] = mapped_column(String(30))
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False, default=Role.STAFF.value)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    must_change_password: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    failed_logins: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(UTCDateTime)
    last_login_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    last_seen_ip: Mapped[str | None] = mapped_column(String(64))
    password_changed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # Bumped on disable / password reset so every open session for this user ends.
    session_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # EAMS FRS 9.1: skills / certifications; work needing a skill is assigned only to holders.
    skills: Mapped[list | None] = mapped_column(JSON, default=list)

    departments = relationship("Department", secondary=user_departments, lazy="selectin",
                               order_by="Department.name")

    __table_args__ = (Index("uq_app_user_username_ci", func.lower(username), unique=True),)

    # --- Flask-Login -------------------------------------------------------
    @property
    def is_active(self) -> bool:  # type: ignore[override]
        return bool(self.active)

    def get_id(self) -> str:
        return f"{self.id}:{self.session_version}"

    # --- helpers -----------------------------------------------------------
    @property
    def role_enum(self) -> Role:
        return Role(self.role)

    @property
    def role_label(self) -> str:
        return self.role_enum.label

    @property
    def department_ids(self) -> set[int]:
        return {d.id for d in self.departments}

    def set_password(self, raw: str, *, temporary: bool) -> None:
        self.password_hash = generate_password_hash(raw)
        self.must_change_password = temporary
        self.password_changed_at = utcnow()

    def check_password(self, raw: str) -> bool:
        return check_password_hash(self.password_hash, raw)

    def is_locked(self, now: datetime | None = None) -> bool:
        return bool(self.locked_until and self.locked_until > (now or utcnow()))

    def __repr__(self) -> str:
        return f"<User {self.username}>"
