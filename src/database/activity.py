"""Captured window sessions, kept apart from timesheet data so they are easy to purge."""

from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

from sqlalchemy import Boolean, DateTime, Integer, String, create_engine, delete, event, select, update
from sqlalchemy.engine import URL
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column


class ActivityBase(DeclarativeBase):
    pass


class ActivitySession(ActivityBase):
    __tablename__ = "activity_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    app: Mapped[str] = mapped_column(String)
    label: Mapped[str] = mapped_column(String)
    started_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    ended_at: Mapped[datetime] = mapped_column(DateTime, index=True)


class ActivityPreference(ActivityBase):
    __tablename__ = "activity_preferences"

    name: Mapped[str] = mapped_column(String, primary_key=True)
    value: Mapped[bool] = mapped_column(Boolean)


class Span(NamedTuple):
    app: str
    label: str
    start: datetime
    end: datetime


def _stored(value: datetime) -> datetime:
    return value.astimezone(timezone.utc).replace(tzinfo=None)


class ActivityStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.engine = create_engine(URL.create("sqlite", database=str(path)))
        # Overwrite deleted rows so that deleting captured data leaves nothing readable.
        event.listen(
            self.engine, "connect",
            lambda connection, _: connection.execute("PRAGMA secure_delete=ON"),
        )
        ActivityBase.metadata.create_all(self.engine)

    def __enter__(self) -> "ActivityStore":
        return self

    def __exit__(self, *error) -> None:
        self.engine.dispose()

    def preference(self, name: str) -> bool:
        with Session(self.engine) as session:
            row = session.get(ActivityPreference, name)
            return bool(row and row.value)

    def set_preferences(self, **values: bool) -> None:
        with Session(self.engine) as session, session.begin():
            for name, value in values.items():
                session.merge(ActivityPreference(name=name, value=value))

    def add(self, app: str, label: str, moment: datetime) -> int:
        row = ActivitySession(
            app=app, label=label, started_at=_stored(moment), ended_at=_stored(moment)
        )
        with Session(self.engine) as session, session.begin():
            session.add(row)
            session.flush()
            return row.id

    def set_end(self, session_id: int, end: datetime) -> bool:
        """Return False if the session no longer exists, for example after deletion."""
        with Session(self.engine) as session, session.begin():
            return session.execute(
                update(ActivitySession)
                .where(ActivitySession.id == session_id)
                .values(ended_at=_stored(end))
            ).rowcount == 1

    def spans(self, start: datetime, end: datetime) -> list[Span]:
        with Session(self.engine) as session:
            rows = session.scalars(
                select(ActivitySession)
                .where(
                    ActivitySession.ended_at > _stored(start),
                    ActivitySession.started_at < _stored(end),
                )
                .order_by(ActivitySession.started_at)
            ).all()
            return [
                Span(
                    row.app, row.label, row.started_at.replace(tzinfo=timezone.utc),
                    row.ended_at.replace(tzinfo=timezone.utc),
                )
                for row in rows
            ]

    def delete_sessions(self, ended_before: datetime | None = None) -> None:
        statement = delete(ActivitySession)
        if ended_before is not None:
            statement = statement.where(ActivitySession.ended_at < _stored(ended_before))
        with Session(self.engine) as session, session.begin():
            session.execute(statement)
