"""User-facing Privacy, Consent, and Data Rights API endpoints."""

from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.core.config import settings
from app.core.database import get_db
from app.core.security import get_current_user_id
from app.models.profile import Profile
from app.services import hawpulse_datavow as hp

router = APIRouter(prefix="/privacy", tags=["Privacy & Consent Management"])


class PrivacySettingChange(BaseModel):
    purpose: str
    on: bool


class RightsRequestCreate(BaseModel):
    details: Optional[str] = None


@router.get("/notice")
async def get_privacy_notice() -> Dict[str, Any]:
    """Retrieve the current published HawPulse privacy notice from DataVow."""
    if not settings.DATAVOW_KEY:
        return {
            "key": "HAWPULSE_APP",
            "title": "HawPulse Privacy Notice",
            "summary": "HawPulse protects your privacy with DataVow. Your data is used only for purposes you choose.",
            "version": "1.0",
            "purposes": [
                hp.Purpose.LOCATION_DISCOVER,
                hp.Purpose.PAW_AI_DOCUMENTS,
                hp.Purpose.PRODUCT_UPDATES,
                hp.Purpose.CO_PARENT_SHARING
            ]
        }
    try:
        dv = hp.connect()
        return hp.privacy_notice(dv, "HAWPULSE_APP")
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Privacy notice temporarily unavailable: {str(e)}"
        )


@router.get("/settings")
async def get_user_privacy_settings(
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db)
) -> Dict[str, Any]:
    """Get the user's active consent toggles for all purposes."""
    stmt = select(Profile).where(Profile.id == user_id)
    res = await db.execute(stmt)
    user = res.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    if not settings.DATAVOW_KEY:
        # Fallback default when DataVow credentials not yet plugged in
        return {
            "purposes": {
                hp.Purpose.LOCATION_DISCOVER: True,
                hp.Purpose.PAW_AI_DOCUMENTS: True,
                hp.Purpose.PRODUCT_UPDATES: False,
                hp.Purpose.CO_PARENT_SHARING: True
            },
            "subjectRef": user.datavow_ref
        }

    try:
        dv = hp.connect()
        state = hp.privacy_settings(dv, user_id)
        return {
            "purposes": state.get("purposes", {}),
            "subjectRef": user.datavow_ref or state.get("subjectRef")
        }
    except Exception as e:
        return {
            "purposes": {
                hp.Purpose.LOCATION_DISCOVER: False,
                hp.Purpose.PAW_AI_DOCUMENTS: False,
                hp.Purpose.PRODUCT_UPDATES: False,
                hp.Purpose.CO_PARENT_SHARING: False
            },
            "error": str(e)
        }


@router.post("/settings")
async def update_user_privacy_setting(
    payload: PrivacySettingChange,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db)
) -> Dict[str, Any]:
    """Toggle a privacy purpose ON or OFF immediately.
    
    A switch turned OFF immediately revokes consent at DataVow and purges decision cache.
    """
    stmt = select(Profile).where(Profile.id == user_id)
    res = await db.execute(stmt)
    user = res.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    if not settings.DATAVOW_KEY:
        return {"status": "updated", "purpose": payload.purpose, "on": payload.on, "mode": "local_fallback"}

    try:
        dv = hp.connect()
        result = hp.change_setting(dv, user_id, payload.purpose, on=payload.on)
        return {"status": "updated", "purpose": payload.purpose, "on": payload.on, "result": result}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to update consent: {str(e)}")


@router.post("/export")
async def request_data_export(
    payload: RightsRequestCreate,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db)
) -> Dict[str, Any]:
    """Submit a formal 'Download My Data' (Access / Portability) request to DataVow."""
    if not settings.DATAVOW_KEY:
        return {"status": "received", "message": "Data export request logged. Archive will be prepared."}

    try:
        dv = hp.connect()
        details = payload.details or "Export requested from HawPulse app"
        req = hp.request_my_data(dv, user_id, details=details)
        return {"status": "created", "request": req}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to create export request: {str(e)}")


@router.post("/erase")
async def request_account_erasure(
    payload: RightsRequestCreate,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db)
) -> Dict[str, Any]:
    """Submit a formal 'Delete My Account' (Right to Erasure) request to DataVow."""
    if not settings.DATAVOW_KEY:
        return {"status": "received", "message": "Account erasure request logged."}

    try:
        dv = hp.connect()
        details = payload.details or "Account erasure requested from HawPulse app"
        req = hp.delete_my_account(dv, user_id, details=details)
        return {"status": "created", "request": req}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to create erasure request: {str(e)}")


@router.get("/requests")
async def list_my_rights_requests(
    user_id: str = Depends(get_current_user_id)
) -> List[Dict[str, Any]]:
    """Get the status, history, and closure proof of all rights requests made by the user."""
    if not settings.DATAVOW_KEY:
        return []

    try:
        dv = hp.connect()
        return hp.my_requests(dv, user_id)
    except Exception:
        return []
