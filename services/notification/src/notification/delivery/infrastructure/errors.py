"""Translate PostgreSQL integrity failures without exposing payloads."""

from psycopg.errors import UniqueViolation
from sqlalchemy.exc import IntegrityError

from notification.delivery.application import ports


def constraint(error: IntegrityError) -> str | None:
    if isinstance(error.orig, UniqueViolation):
        return error.orig.diag.constraint_name
    return None


def translate(error: IntegrityError) -> RuntimeError:
    if constraint(error) == "uq_delivery_jobs_source_event_id":
        return ports.DuplicateSourceEventError()
    return ports.ConcurrentNotificationUpdateError()
