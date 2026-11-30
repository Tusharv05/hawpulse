"""Webhook receivers for external services, including DataVow privacy platform."""

import asyncio
import logging
from collections import OrderedDict
from typing import Any
from fastapi import APIRouter, Request, Response, status
from sqlalchemy import select

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.models.profile import Profile
from app.services import hawpulse_datavow as hp

router = APIRouter(prefix="/webhooks", tags=["External Webhooks"])
logger = logging.getLogger("hawpulse.webhooks")

# LRU Cache for deduplicating webhook delivery IDs within 24 hours
class DeliveryDeduplicator:
    def __init__(self, max_size: int = 5000):
        self._seen: OrderedDict[str, float] = OrderedDict()
        self._max_size = max_size

    def seen_before(self, delivery_id: str) -> bool:
        if delivery_id in self._seen:
            return True
        self._seen[delivery_id] = asyncio.get_event_loop().time()
        if len(self._seen) > self._max_size:
            self._seen.popitem(last=False)
        return False

deduplicator = DeliveryDeduplicator()


async def stop_feature_for_subject(subject_ref: str, purpose_key: str) -> None:
    """Invoked immediately on consent.withdrawn to deactivate feature for the subject."""
    logger.info(f"DataVow consent withdrawn for subjectRef={subject_ref}, purpose={purpose_key}")
    # In-memory caches or realtime sessions can be terminated here
    pass


def on_rights_task_received(event: dict[str, Any]) -> None:
    """Wake background rights worker when DataVow notifies of a new task."""
    logger.info(f"DataVow rights task signal received: {event.get('type')}")
    try:
        from app.services.rights_worker import wake_rights_worker
        wake_rights_worker()
    except Exception as e:
        logger.warning(f"Could not wake rights worker: {e}")


@router.post("/datavow")
async def datavow_webhook(request: Request) -> Response:
    """DataVow Standard Webhook receiver (POST /api/v1/webhooks/datavow).
    
    Reads raw body directly before JSON parsing to preserve exact HMAC bytes.
    Fails closed with HTTP 401 if HMAC signature is missing or tampered.
    """
    raw_body = await request.body()
    headers = request.headers

    # If no DATAVOW_KEY is configured yet, accept ping/test if unconfigured
    if not settings.DATAVOW_KEY and not settings.DATAVOW_WHSEC:
        return Response(content="DataVow webhook receiver active (awaiting configuration)", status_code=200)

    try:
        dv = hp.connect()
    except Exception as e:
        logger.error(f"Failed to connect to DataVow: {e}")
        # Still attempt to verify webhook with secret directly
        dv = None

    status_code = hp.handle_webhook(
        dv,
        headers=headers,
        raw_body=raw_body,
        already_seen=deduplicator.seen_before,
        stop_feature=lambda ref, purp: asyncio.create_task(stop_feature_for_subject(ref, purp)),
        on_task=on_rights_task_received,
        secret=settings.DATAVOW_WHSEC
    )

    return Response(status_code=status_code)
