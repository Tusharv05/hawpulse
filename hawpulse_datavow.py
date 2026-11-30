"""DataVow Integration Module for HawPulse.

Implements all privacy and consent touchpoints according to
'DataVow for HawPulse: integration steps':
- Sign-up (Notice seen, Age declared, Consent choices)
- Location Discovery gating ('may_share_location')
- Paw AI Vet Document gating ('may_send_to_paw_ai')
- Co-Parent Sharing gating ('may_show_co_parent', 'co_parent_accepts')
- In-app Privacy Settings & Instant Revocation
- Data Subject Rights (Export & Erasure) with SHA-256 evidence
- Webhook HMAC verification and deduplicated processing
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from typing import Any, Callable, Mapping, Optional

# Ensure datavow_privacy can be imported whether run from root or within backend
try:
    from app.core.datavow_privacy import DataVowPrivacy, DataVowPrivacyError, verify_webhook
except ImportError:
    try:
        from datavow_privacy import DataVowPrivacy, DataVowPrivacyError, verify_webhook
    except ImportError:
        import sys
        sys.path.append(os.path.dirname(__file__))
        from datavow_privacy import DataVowPrivacy, DataVowPrivacyError, verify_webhook


class Purpose:
    """Registered DataVow purpose keys for HawPulse."""
    LOCATION_DISCOVER = "LOCATION_DISCOVER"
    PAW_AI_DOCUMENTS = "PAW_AI_DOCUMENTS"
    PRODUCT_UPDATES = "PRODUCT_UPDATES"
    CO_PARENT_SHARING = "CO_PARENT_SHARING"
    HAWPULSE_ACCOUNT = "HAWPULSE_ACCOUNT"


def connect(
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    timeout: float = 8.0,
    cache_decisions: bool = True
) -> DataVowPrivacy:
    """Connect to DataVow platform with 8-second timeout and fail-closed security.
    
    If DATAVOW_KEY is not passed, checks environment variable DATAVOW_KEY,
    then FastAPI settings.
    """
    key = api_key or os.environ.get("DATAVOW_KEY")
    if not key:
        try:
            from app.core.config import settings
            key = settings.DATAVOW_KEY
        except Exception:
            key = None

    url = base_url or os.environ.get("DATAVOW_API")
    if not url:
        try:
            from app.core.config import settings
            url = settings.DATAVOW_API
        except Exception:
            url = None

    url = url or "https://api.datavow.aegisdatastra.com"

    if not key:
        raise ValueError("DATAVOW_KEY is required to connect to DataVow.")

    return DataVowPrivacy(
        base_url=url,
        api_key=key,
        timeout=timeout,
        cache_decisions=cache_decisions
    )


def privacy_notice(dv: DataVowPrivacy, notice_key: str = "HAWPULSE_APP") -> dict[str, Any]:
    """Retrieve the current published privacy notice from DataVow."""
    return dv.notice(notice_key)


def on_signup(
    dv: DataVowPrivacy,
    user_id: Any,
    is_adult: bool,
    choices: Mapping[str, bool],
    notice_key: str = "HAWPULSE_APP"
) -> dict[str, Any]:
    """Record notice display, age declaration, and consent choices at sign-up.
    
    Under India's DPDP Act, users under 18 require verifiable parental consent.
    HawPulse halts onboarding for minors until parental consent flows exist.
    """
    uid_str = str(user_id)

    if not is_adult:
        raise ValueError("Under-18 users require verifiable parental consent under the DPDP Act.")

    # 1. Record declared adult status
    dv.record_age(
        identifier_type="customer_id",
        identifier=uid_str,
        status="adult",
        basis="declared",
        idempotency_key=f"age-{uid_str}"
    )

    # 2. Record notice acknowledgment
    dv.acknowledge_notice(
        identifier_type="customer_id",
        identifier=uid_str,
        notice_key=notice_key,
        channel="api",
        idempotency_key=f"notice-{uid_str}"
    )

    # 3. Record consent choices (starts unticked by default)
    choices_payload = [
        {"purpose": str(purpose), "action": "give" if granted else "deny"}
        for purpose, granted in choices.items()
    ]

    res = dv.record_consent(
        identifier_type="customer_id",
        identifier=uid_str,
        notice_key=notice_key,
        choices=choices_payload,
        channel="api",
        idempotency_key=f"signup-{uid_str}"
    )

    subject_ref = res.get("subjectRef") or res.get("subject_ref")
    return {"subjectRef": subject_ref, "raw": res}


def on_sign_in(dv: DataVowPrivacy, subject_ref: Optional[str]) -> None:
    """Signal user activity on each sign-in to restart DataVow retention clocks."""
    if not subject_ref:
        return
    try:
        dv.report_activity(subject_ref=subject_ref)
    except Exception:
        pass


def may_share_location(dv: DataVowPrivacy, user_id: Any) -> bool:
    """Check if HawPulse is permitted to show this user in Discover / Radar.
    
    Fails closed: returns False on deny, escalation, timeout, or outage.
    """
    d = dv.check_purpose(
        identifier_type="customer_id",
        identifier=str(user_id),
        actor="service:hawpulse",
        action="share",
        purpose=Purpose.LOCATION_DISCOVER,
        data_categories=["location"]
    )
    return d.get("decision") in ("allow", "restrict")


def may_send_to_paw_ai(dv: DataVowPrivacy, user_id: Any, destination_country: Optional[str] = None) -> bool:
    """Check if a vet document may be sent to Paw AI / Gemini multimodal service.
    
    Fails closed: returns False if permission denied or awaiting cross-border review.
    """
    country = destination_country or os.environ.get("PAW_AI_COUNTRY")
    if not country:
        try:
            from app.core.config import settings
            country = settings.PAW_AI_COUNTRY
        except Exception:
            country = "IN"

    kwargs = {
        "identifier_type": "customer_id",
        "identifier": str(user_id),
        "actor": "service:paw_ai",
        "action": "infer",
        "purpose": Purpose.PAW_AI_DOCUMENTS,
        "data_categories": ["pet_records"]
    }
    if country:
        kwargs["destination"] = country

    d = dv.check_purpose(**kwargs)
    return d.get("decision") in ("allow", "restrict")


def co_parent_accepts(dv: DataVowPrivacy, partner_id: Any, agreed: bool = True, notice_key: str = "HAWPULSE_APP") -> dict[str, Any]:
    """Record consent when an invited partner accepts co-parent sharing."""
    action = "give" if agreed else "deny"
    return dv.record_consent(
        identifier_type="customer_id",
        identifier=str(partner_id),
        notice_key=notice_key,
        choices=[{"purpose": Purpose.CO_PARENT_SHARING, "action": action}],
        channel="api",
        idempotency_key=f"coparent-{partner_id}"
    )


def may_show_co_parent(dv: DataVowPrivacy, partner_id: Any) -> bool:
    """Check if co-parent details may be shown to household members."""
    d = dv.check_purpose(
        identifier_type="customer_id",
        identifier=str(partner_id),
        actor="service:hawpulse",
        action="share",
        purpose=Purpose.CO_PARENT_SHARING,
        data_categories=["contact"]
    )
    return d.get("decision") in ("allow", "restrict")


def privacy_settings(dv: DataVowPrivacy, user_id: Any) -> dict[str, Any]:
    """Retrieve current consent switches state for the user in Privacy Settings."""
    return dv.consent_state(identifier_type="customer_id", identifier=str(user_id))


def change_setting(dv: DataVowPrivacy, user_id: Any, purpose: str, on: bool = True, notice_key: str = "HAWPULSE_APP") -> dict[str, Any]:
    """Turn a privacy purpose ON or OFF immediately.
    
    Turning OFF immediately withdraws consent in DataVow and purges decision cache.
    """
    action = "give" if on else "withdraw"
    res = dv.record_consent(
        identifier_type="customer_id",
        identifier=str(user_id),
        notice_key=notice_key,
        choices=[{"purpose": str(purpose), "action": action}],
        channel="api"
    )
    dv.forget()
    return res


def request_my_data(
    dv: DataVowPrivacy,
    user_id: Any,
    details: str = "User requested complete data archive from HawPulse app"
) -> dict[str, Any]:
    """Submit a formal Data Subject Access / Portability request."""
    return dv.create_rights_request(
        identifier_type="customer_id",
        identifier=str(user_id),
        kind="access",
        details=details,
        verification_method="known_account",
        channel="api",
        idempotency_key=f"export-{user_id}"
    )


def delete_my_account(
    dv: DataVowPrivacy,
    user_id: Any,
    details: str = "User requested account and data erasure from HawPulse app"
) -> dict[str, Any]:
    """Submit a formal Right to Erasure request."""
    return dv.create_rights_request(
        identifier_type="customer_id",
        identifier=str(user_id),
        kind="erasure",
        details=details,
        verification_method="known_account",
        channel="api",
        idempotency_key=f"erasure-{user_id}"
    )


def my_requests(dv: DataVowPrivacy, user_id: Any) -> list[dict[str, Any]]:
    """List all open and past rights requests for the user."""
    return dv.rights_requests_for(identifier_type="customer_id", identifier=str(user_id))


def handle_webhook(
    dv: Optional[DataVowPrivacy],
    *,
    headers: Mapping[str, str],
    raw_body: bytes,
    already_seen: Callable[[str], bool],
    stop_feature: Callable[[str, str], Any],
    on_task: Optional[Callable[[dict[str, Any]], Any]] = None,
    secret: Optional[str] = None
) -> int:
    """Verify, deduplicate, and process incoming DataVow webhooks.
    
    Handles:
    - consent.withdrawn -> invokes stop_feature(subject_ref, purpose)
    - rights.task.created / erasure.notice -> wakes rights worker
    - Acknowledges delivery to DataVow
    """
    whsec = secret or os.environ.get("DATAVOW_WHSEC")
    if not whsec:
        try:
            from app.core.config import settings
            whsec = settings.DATAVOW_WHSEC
        except Exception:
            whsec = None

    if not whsec:
        return 500

    try:
        event = verify_webhook(secret=whsec, headers=headers, body=raw_body)
    except DataVowPrivacyError:
        return 401
    except Exception:
        return 400

    delivery_id = event.get("id")
    event_type = event.get("type")
    data = event.get("data", {})

    # Deduplicate repeated deliveries within 24 hours
    if delivery_id and already_seen(delivery_id):
        return 200

    if event_type == "consent.withdrawn":
        ref = data.get("subject_ref") or data.get("subjectRef")
        purpose = data.get("purpose_key") or data.get("purpose")
        if ref and purpose:
            stop_feature(ref, purpose)
            if dv:
                dv.forget()

    elif event_type in ("rights.task.created", "erasure.notice", "rights.task.cancelled"):
        if on_task:
            on_task(event)

    elif event_type == "decision.reviewed":
        if dv:
            dv.forget()

    # Acknowledge receipt to avoid redelivery alerts
    if delivery_id and dv:
        try:
            dv.acknowledge(delivery_id, note="Processed by HawPulse webhook handler")
        except Exception:
            pass

    return 200


def run_rights_tasks(
    dv: DataVowPrivacy,
    export: Optional[Callable[[str], tuple[dict[str, int], bytes]]] = None,
    erase: Optional[Callable[[str], tuple[dict[str, int], bytes]]] = None
) -> int:
    """Process pending access and erasure rights tasks.
    
    Generates SHA-256 cryptographic proof of the produced archive or deletion log,
    and reports closure to DataVow.
    """
    tasks = dv.open_tasks()
    closed_count = 0

    for t in tasks:
        task_id = t.get("id")
        action = t.get("action")
        subject_ref = t.get("subjectRef") or t.get("subject_ref")

        if not task_id or not subject_ref:
            continue

        if action in ("export", "access", "portability") and export:
            try:
                counts, zip_bytes = export(subject_ref)
                sha256 = hashlib.sha256(zip_bytes).hexdigest()
                dv.report_task_result(
                    task_id=task_id,
                    status="done",
                    records_affected=sum(counts.values()),
                    evidence={
                        "recordsByCategory": counts,
                        "artifactSha256": sha256,
                        "method": "encrypted zip export"
                    }
                )
                closed_count += 1
            except Exception as e:
                dv.report_task_result(
                    task_id=task_id,
                    status="failed",
                    result_note=f"Export failed: {str(e)}"
                )

        elif action in ("erase", "delete", "erasure") and erase:
            try:
                counts, log_bytes = erase(subject_ref)
                sha256 = hashlib.sha256(log_bytes).hexdigest()
                dv.report_task_result(
                    task_id=task_id,
                    status="done",
                    records_affected=sum(counts.values()),
                    evidence={
                        "recordsByCategory": counts,
                        "artifactSha256": sha256,
                        "method": "hard delete"
                    }
                )
                closed_count += 1
            except Exception as e:
                dv.report_task_result(
                    task_id=task_id,
                    status="failed",
                    result_note=f"Erasure failed: {str(e)}"
                )

    return closed_count


def register_vendor(
    dv: DataVowPrivacy,
    name: str,
    service: str,
    service_kind: str = "ai_provider",
    ai_models: Optional[list[str]] = None
) -> dict[str, Any]:
    """Register an external processor (vendor) for Data Protection Officer review."""
    kwargs = {"name": name, "service": service, "service_kind": service_kind}
    if ai_models and service_kind == "ai_provider":
        kwargs["ai_models"] = ai_models
    return dv.register_processor(**kwargs)


def vendor_is_approved(dv: DataVowPrivacy, processor_id: str) -> bool:
    """Check if an external processor has been reviewed and approved by the DPO."""
    try:
        proc = dv.processor(processor_id)
        return proc.get("status") == "approved"
    except Exception:
        return False


def privacy_history(dv: DataVowPrivacy, subject_ref: str) -> dict[str, Any]:
    """Fetch complete immutable privacy evidence pack for auditing or complaint resolution."""
    return dv.evidence_pack(subject_ref)
