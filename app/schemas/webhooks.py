"""Response models for webhook endpoints."""

from __future__ import annotations

from pydantic import BaseModel

from app.models import EventStatus


class WebhookAccepted(BaseModel):
    """A delivery that is durably stored, whether new or duplicate."""

    event_id: int
    status: EventStatus
    duplicate: bool
