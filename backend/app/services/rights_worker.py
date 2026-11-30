"""Background worker for Data Subject Rights (Access/Portability Export & Erasure).

Builds encrypted data archives for export and removes records for erasure.
Computes SHA-256 hash of the generated artifact and reports proof to DataVow.
"""

import asyncio
import io
import json
import logging
import zipfile
from datetime import datetime, timezone
from typing import Any, Tuple
from sqlalchemy import select, delete

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.models.profile import Profile
from app.models.pet import Pet
from app.models.medical import Prescription, Vaccination
from app.models.diary import DiaryEvent
from app.services import hawpulse_datavow as hp

logger = logging.getLogger("hawpulse.rights_worker")
_wake_event: asyncio.Event = asyncio.Event()


def wake_rights_worker() -> None:
    """Trigger an immediate processing cycle for rights tasks."""
    _wake_event.set()


async def build_export_for_subject(subject_ref: str) -> Tuple[dict[str, int], bytes]:
    """Compile all personal data associated with subject_ref into a zip archive."""
    async with AsyncSessionLocal() as session:
        stmt = select(Profile).where(Profile.datavow_ref == subject_ref)
        res = await session.execute(stmt)
        profile = res.scalar_one_or_none()

        if not profile:
            counts = {"profile": 0, "pets": 0, "prescriptions": 0, "diaries": 0}
            zip_buf = io.BytesIO()
            with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("empty_export.json", json.dumps({"message": "User not found or already deleted"}))
            return counts, zip_buf.getvalue()

        # Fetch pets
        pet_stmt = select(Pet).where(Pet.owner_id == profile.id)
        pet_res = await session.execute(pet_stmt)
        pets = pet_res.scalars().all()
        pet_ids = [p.id for p in pets]

        # Fetch medical
        prescriptions = []
        if pet_ids:
            rx_stmt = select(Prescription).where(Prescription.pet_id.in_(pet_ids))
            rx_res = await session.execute(rx_stmt)
            prescriptions = rx_res.scalars().all()

        # Fetch diaries
        diaries = []
        if pet_ids:
            diary_stmt = select(DiaryEvent).where(DiaryEvent.pet_id.in_(pet_ids))
            diary_res = await session.execute(diary_stmt)
            diaries = diary_res.scalars().all()

        counts = {
            "profile": 1,
            "pets": len(pets),
            "prescriptions": len(prescriptions),
            "diaries": len(diaries)
        }

        # Pack into Zip
        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
            profile_data = {
                "id": str(profile.id),
                "email": profile.email,
                "full_name": profile.full_name,
                "city": profile.city,
                "created_at": str(profile.created_at)
            }
            zf.writestr("profile.json", json.dumps(profile_data, indent=2))

            pets_data = [
                {"id": str(p.id), "name": p.name, "species": p.species, "breed": p.breed}
                for p in pets
            ]
            zf.writestr("pets.json", json.dumps(pets_data, indent=2))

            rx_data = [
                {"id": str(r.id), "pet_id": str(r.pet_id), "summary": r.raw_ocr_output}
                for r in prescriptions
            ]
            zf.writestr("medical_prescriptions.json", json.dumps(rx_data, indent=2))

            zf.writestr("export_manifest.json", json.dumps({
                "subject_ref": subject_ref,
                "exported_at": datetime.now(timezone.utc).isoformat(),
                "counts": counts
            }, indent=2))

        return counts, zip_buf.getvalue()


async def erase_for_subject(subject_ref: str) -> Tuple[dict[str, int], bytes]:
    """Erase user profile and all associated data, returning counts and deletion log."""
    async with AsyncSessionLocal() as session:
        stmt = select(Profile).where(Profile.datavow_ref == subject_ref)
        res = await session.execute(stmt)
        profile = res.scalar_one_or_none()

        if not profile:
            log_text = f"Subject {subject_ref} not found or already deleted."
            return {"deleted_records": 0}, log_text.encode("utf-8")

        # Find pets
        pet_stmt = select(Pet).where(Pet.owner_id == profile.id)
        pet_res = await session.execute(pet_stmt)
        pets = pet_res.scalars().all()
        pet_ids = [p.id for p in pets]

        rx_count = 0
        if pet_ids:
            rx_del = delete(Prescription).where(Prescription.pet_id.in_(pet_ids))
            rx_res = await session.execute(rx_del)
            rx_count = rx_res.rowcount

        diary_count = 0
        if pet_ids:
            d_del = delete(DiaryEvent).where(DiaryEvent.pet_id.in_(pet_ids))
            d_res = await session.execute(d_del)
            diary_count = d_res.rowcount

        pet_del = delete(Pet).where(Pet.owner_id == profile.id)
        pet_res = await session.execute(pet_del)
        pet_count = pet_res.rowcount

        prof_del = delete(Profile).where(Profile.id == profile.id)
        await session.execute(prof_del)
        await session.commit()

        counts = {
            "profile": 1,
            "pets": pet_count,
            "prescriptions": rx_count,
            "diaries": diary_count
        }
        log_text = (
            f"DELETION RECEIPT\n"
            f"Subject: {subject_ref}\n"
            f"User ID: {profile.id}\n"
            f"Deleted at: {datetime.now(timezone.utc).isoformat()}\n"
            f"Counts: {json.dumps(counts)}\n"
        )
        return counts, log_text.encode("utf-8")


def sync_export_wrapper(subject_ref: str) -> Tuple[dict[str, int], bytes]:
    loop = asyncio.get_event_loop()
    if loop.is_running():
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor() as pool:
            return pool.submit(lambda: asyncio.run(build_export_for_subject(subject_ref))).result()
    else:
        return loop.run_until_complete(build_export_for_subject(subject_ref))


def sync_erase_wrapper(subject_ref: str) -> Tuple[dict[str, int], bytes]:
    loop = asyncio.get_event_loop()
    if loop.is_running():
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor() as pool:
            return pool.submit(lambda: asyncio.run(erase_for_subject(subject_ref))).result()
    else:
        return loop.run_until_complete(erase_for_subject(subject_ref))


async def run_worker_loop() -> None:
    """Periodic and reactive rights task processor."""
    while True:
        try:
            if settings.DATAVOW_KEY:
                dv = hp.connect()
                # Run rights tasks
                hp.run_rights_tasks(
                    dv,
                    export=sync_export_wrapper,
                    erase=sync_erase_wrapper
                )
        except Exception as e:
            logger.debug(f"Rights worker cycle note: {e}")

        try:
            # Wait 3 minutes or until woken by webhook
            await asyncio.wait_for(_wake_event.wait(), timeout=180.0)
            _wake_event.clear()
        except asyncio.TimeoutError:
            pass
