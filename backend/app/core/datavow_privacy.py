"""DataVow privacy SDK for Python servers - DataVow API v1.

For a company's own BACK END: it holds the API key, so it must never reach a
browser. For a web page, use the consent widget (`/sdk/datavow-consent.js`)
with a token this SDK gets for you. Standard library only: nothing to install
beyond this file, Python 3.9 or later.

    from datavow_privacy import DataVowPrivacy

    privacy = DataVowPrivacy(base_url="https://api.example", api_key=os.environ["DATAVOW_KEY"])

    # Before using someone's data: may we?
    d = privacy.check_purpose(identifier_type="email", identifier=user.email,
                              actor="service:crm", action="contact", purpose="MARKETING",
                              data_categories=["contact"])
    if d["decision"] not in ("allow", "restrict"):
        return                      # deny and escalate: do not proceed

    # Ask someone, through the widget on your page:
    req = privacy.create_consent_request(identifier_type="email", identifier=user.email,
                                         notice_key="PATIENT_PORTAL")
    # The page calls DataVowConsent.open({token}).
    render("signup.html", consent_token=req["token"])

The purpose check FAILS CLOSED: if it cannot get an answer - a timeout, an
outage, a refused key - `check_purpose` returns a deny rather than raising, so a
caller that forgets a try/except still cannot treat silence as consent.
Everything else raises `DataVowPrivacyError` with the API's reason.

Keyword arguments are written in Python's snake_case and sent in the API's
camelCase; answers come back exactly as the API sends them (camelCase dicts).
Identifiers (an email, a phone) are only ever sent in request bodies, never in
URLs, and the platform keeps only a keyed hash of them.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from datetime import datetime
from typing import Any

__all__ = ["VERSION", "DataVowPrivacy", "DataVowPrivacyError", "verify_webhook"]

VERSION = "1.0.0"
USER_AGENT = f"datavow-privacy-python/{VERSION}"


class DataVowPrivacyError(Exception):
    """A refusal from the API, or a webhook that does not verify.

    `status` is the HTTP status (None when there was no answer at all),
    `reason` the API's machine-readable reason (e.g. `permission_denied`),
    `correlation_id` the id to quote when asking for help.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        reason: str | None = None,
        body: Any = None,
        correlation_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.body = body
        self.correlation_id = correlation_id


def _camel(name: str) -> str:
    head, *rest = name.split("_")
    return head + "".join(word[:1].upper() + word[1:] for word in rest)


def _body(fields: Mapping[str, Any]) -> dict[str, Any]:
    """snake_case keyword arguments -> the API's camelCase JSON, dropping None.
    Keys already in camelCase pass through unchanged."""
    return {_camel(k): v for k, v in fields.items() if v is not None}


def _quote(value: str) -> str:
    return urllib.parse.quote(str(value), safe="")


def _unavailable(err: Exception) -> dict[str, Any]:
    """No answer from the purpose check: a deny, never an exception."""
    return {
        "id": None,
        "decision": "deny",
        "reasons": [
            {
                "code": "CHECK_UNAVAILABLE",
                "severity": "deny",
                "message": "No answer from the purpose check, so the use must not go ahead.",
            }
        ],
        "obligations": [],
        "permittedCategories": [],
        "unavailable": True,
        # The HTTP status when there was one (a refused key is 403);
        # None for a timeout or a network failure.
        "status": err.status if isinstance(err, DataVowPrivacyError) else None,
        "error": str(err),
    }


class DataVowPrivacy:
    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        timeout: float = 3.0,
        opener: urllib.request.OpenerDirector | None = None,
        cache_decisions: bool = False,
    ) -> None:
        if not base_url:
            raise ValueError("DataVowPrivacy needs base_url")
        if not api_key or not api_key.startswith("ak_"):
            raise ValueError("DataVowPrivacy needs an API key (ak_...)")
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        #: A sandbox company's key (ak_test_...): nothing it does touches live data.
        self.is_test = api_key.startswith("ak_test_")
        self.timeout = timeout
        self._opener = opener or urllib.request.build_opener()
        #: With cache_decisions: answers reused until their `validUntil`. Call
        #: forget() on consent.changed, notice.published or principal.came_of_age.
        self._cache: dict[str, tuple[float, dict[str, Any]]] | None = (
            {} if cache_decisions else None
        )

    # -- transport ---------------------------------------------------------------

    def _request(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        idempotency_key: str | None = None,
        query: Mapping[str, Any] | None = None,
    ) -> Any:
        url = self.base_url + path
        if query:
            url += "?" + urllib.parse.urlencode(
                {_camel(k): v for k, v in query.items() if v is not None}
            )
        headers = {
            "X-API-Key": self.api_key,
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                raw = response.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as err:
            raw = err.read()
            try:
                payload = json.loads(raw) if raw else None
            except ValueError:
                payload = None
            payload_dict = payload if isinstance(payload, dict) else {}
            raise DataVowPrivacyError(
                payload_dict.get("message") or f"{err.code} {err.reason}",
                status=err.code,
                reason=payload_dict.get("reason"),
                body=payload,
                correlation_id=payload_dict.get("correlationId")
                or err.headers.get("X-Correlation-ID"),
            ) from None

    # -- keys ------------------------------------------------------------------------

    def current_key(self) -> dict[str, Any]:
        """The key in use: its company, scopes, effective scopes today, and owner.
        Call it once at start-up to prove the key works."""
        return self._request("GET", "/api/v1/api-keys/current")

    # -- consent -----------------------------------------------------------------------

    def create_consent_request(
        self, *, idempotency_key: str | None = None, **fields: Any
    ) -> dict[str, Any]:
        """Ask a person about a notice's purposes. Returns `token` (for the widget),
        `purposes`, `suppressed`, `alreadyGiven`, `notice`, ...

        fields: identifier_type + identifier, or subject_ref; notice_key; channel; language.

        Retry-safe with `idempotency_key`: a retry returns the same request with a
        fresh token, and the earlier token stops working (the token is never stored)."""
        return self._request(
            "POST",
            "/api/v1/privacy/consent-requests",
            _body(fields),
            idempotency_key=idempotency_key,
        )

    def consent_request(self, request_id: str) -> dict[str, Any]:
        """A consent request: what was asked, what was not, and whether it was answered."""
        return self._request("GET", f"/api/v1/privacy/consent-requests/{_quote(request_id)}")

    def record_consent(
        self,
        *,
        choices: list,
        channel: str = "api",
        idempotency_key: str | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        """Record choices made in your own UI. `choices`: [{"purpose": KEY, "action":
        "give" | "deny" | "withdraw"}]. Returns `subjectRef` and a receipt per choice."""
        return self._request(
            "POST",
            "/api/v1/privacy/consent-events",
            _body({**fields, "choices": choices, "channel": channel}),
            idempotency_key=idempotency_key,
        )

    def acknowledge_notice(
        self,
        *,
        channel: str = "api",
        idempotency_key: str | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        """Record that a person was shown a notice version (not consent: the record
        of being told). fields: identifier_type + identifier, or subject_ref; and
        notice_key or notice_version_id; language, proof_ref, client_time."""
        return self._request(
            "POST",
            "/api/v1/privacy/notice-acknowledgements",
            _body({**fields, "channel": channel}),
            idempotency_key=idempotency_key,
        )

    def withdraw(
        self,
        consent_id: str,
        *,
        channel: str = "api",
        idempotency_key: str | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        """Withdraw one consent, by its id. As easy as giving it."""
        return self._request(
            "POST",
            f"/api/v1/privacy/consents/{_quote(consent_id)}/withdraw",
            _body({**fields, "channel": channel}),
            idempotency_key=idempotency_key,
        )

    def consent_state(self, **fields: Any) -> dict[str, Any]:
        """What a person has agreed to now: identifier_type + identifier, or
        subject_ref; optionally `purposes=[...]`."""
        return self._request("POST", "/api/v1/privacy/consent-state", _body(fields))

    def consents(self, **filters: Any) -> dict[str, Any]:
        """Current consent states, a page at a time: subject_ref, purpose, state,
        limit (max 200), offset. Returns {"items": [...], "meta": {...}}."""
        return self._request("GET", "/api/v1/privacy/consents", query=filters)

    def consent(self, consent_id: str) -> dict[str, Any]:
        """One consent and its full history."""
        return self._request("GET", f"/api/v1/privacy/consents/{_quote(consent_id)}")

    def receipt(self, event_id: str) -> dict[str, Any]:
        """A receipt: the sentence the person is given, and the same facts machine-readable."""
        return self._request("GET", f"/api/v1/privacy/consent-events/{_quote(event_id)}/receipt")

    def channel_choices(self, **fields: Any) -> dict[str, Any]:
        """A person's channel choices per purpose (email, sms, phone, post, push)."""
        return self._request("POST", "/api/v1/privacy/preferences/lookup", _body(fields))

    def set_channel_choices(
        self, *, purpose: str, media: Mapping[str, bool], **fields: Any
    ) -> dict[str, Any]:
        """Switch channels on or off for a purpose the person consented to."""
        return self._request(
            "PUT",
            "/api/v1/privacy/preferences",
            _body({**fields, "purpose": purpose, "media": dict(media)}),
        )

    def set_jurisdiction(self, subject_ref: str, jurisdiction: str | None) -> dict[str, Any]:
        """Record the law a person is handled under (None: the company's home law)."""
        return self._request(
            "PUT",
            f"/api/v1/privacy/principals/{_quote(subject_ref)}/jurisdiction",
            {"jurisdiction": jurisdiction},
        )

    # -- purpose checks ----------------------------------------------------------------

    def check_purpose(self, **fields: Any) -> dict[str, Any]:
        """May this use go ahead? `decision` is allow | restrict | escalate | deny.

        fields: identifier_type + identifier (or subject_ref), actor, action,
        purpose, data_categories, and optionally processing_activity, system,
        destination, medium, context. NEVER raises: no answer is a deny, with
        `unavailable: True` and reason code CHECK_UNAVAILABLE. With
        cache_decisions, an answer is reused until its `validUntil`."""
        body = _body(fields)
        key = json.dumps(body, sort_keys=True, default=str)
        if self._cache is not None:
            hit = self._cache.get(key)
            if hit and hit[0] > time.time():
                return hit[1]
        try:
            answer = self._request("POST", "/api/v1/privacy/authorize-processing", body)
        except Exception as err:
            return _unavailable(err)
        self._remember(key, answer)
        return answer

    def check_purposes(self, checks: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """Up to 100 checks in one call (each as for check_purpose), answered in
        order. NEVER raises: no answer is a deny for every check."""
        try:
            out = self._request(
                "POST", "/api/v1/privacy/authorize-processing/batch",
                {"checks": [_body(c) for c in checks]},
            )
        except Exception as err:
            return [_unavailable(err) for _ in checks]
        return list(out.get("decisions", []))

    def _remember(self, key: str, answer: dict[str, Any]) -> None:
        if self._cache is None or not answer.get("validUntil"):
            return
        until = datetime.fromisoformat(answer["validUntil"].replace("Z", "+00:00")).timestamp()
        if until > time.time():
            self._cache[key] = (until, answer)

    def forget(self) -> None:
        """Drop cached answers: call it on consent.changed, notice.published or
        principal.came_of_age (each decision lists them in `invalidatedBy`)."""
        if self._cache is not None:
            self._cache.clear()

    def decision(self, decision_id: str) -> dict[str, Any]:
        """A purpose-check answer, read back as evidence."""
        return self._request("GET", f"/api/v1/privacy/decisions/{_quote(decision_id)}")

    def record_age(self, *, idempotency_key: str | None = None, **fields: Any) -> dict[str, Any]:
        """Record a person's age, or their declaration of it (e.g. 18 or older).
        fields: subject_ref or identifier_type + identifier; status (adult | child);
        basis (declared by default); and optionally date_of_birth, adult_on, verification_ref."""
        return self._request("POST", "/api/v1/privacy/principal-ages", _body(fields),
                             idempotency_key=idempotency_key)

    def age_of(self, **who: Any) -> dict[str, Any]:
        """The age on record for a person (in the body, never the URL)."""
        return self._request("POST", "/api/v1/privacy/principal-ages/lookup", _body(who))

    def withdrawals(self, *, open_only: bool = False, limit: int = 50) -> dict[str, Any]:
        """Withdrawals of the last 30 days and whether each reached every system."""
        return self._request("GET", "/api/v1/privacy/withdrawals",
                             query={"open": str(open_only).lower(), "limit": limit})

    def verify_ledger(self) -> dict[str, Any]:
        """Walk the consent ledger's hash chain end to end."""
        return self._request("GET", "/api/v1/privacy/consent-ledger/verify")

    def evidence_pack(self, subject_ref: str) -> dict[str, Any]:
        """One person's evidence pack: notices, consents, chain, checks, withdrawals,
        requests and their evidence."""
        return self._request(
            "GET", f"/api/v1/privacy/principals/{_quote(subject_ref)}/evidence-pack"
        )

    # -- purposes and notices ------------------------------------------------------------

    def purposes(self) -> list:
        """The company's specified purposes."""
        return self._request("GET", "/api/v1/privacy/purposes")

    def notice(
        self, key: str, *, language: str | None = None, channel: str | None = None
    ) -> dict[str, Any]:
        """The current published text of a notice, with its seal (`contentSha256`)."""
        return self._request(
            "GET",
            f"/api/v1/privacy/notices/current/{_quote(key)}",
            query={"language": language, "channel": channel},
        )

    # -- rights requests ---------------------------------------------------------------

    def create_rights_request(
        self,
        *,
        kind: str,
        channel: str = "api",
        idempotency_key: str | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        """Record a request made in your own app: kind is access, correction,
        erasure, portability, ... fields: identifier_type + identifier (or
        subject_ref), details, verification_method, notify_email, jurisdiction."""
        return self._request(
            "POST",
            "/api/v1/privacy/rights-requests",
            _body({**fields, "kind": kind, "channel": channel}),
            idempotency_key=idempotency_key,
        )

    def rights_request(self, request_id: str) -> dict[str, Any]:
        """A rights request, its status, and what has been said about it."""
        return self._request("GET", f"/api/v1/privacy/rights-requests/{_quote(request_id)}")

    # For a "my privacy requests" page in your own app. `who` is the signed-in
    # person: subject_ref, or identifier_type + identifier. A request that is not
    # theirs is not found (404).

    def rights_requests_for(self, **who: Any) -> list[dict[str, Any]]:
        """One person's requests, as they may see them, newest first. Each says
        whether it can still be withdrawn (`can_withdraw`) or appealed (`can_appeal`)."""
        return self._request("POST", "/api/v1/privacy/rights-requests/lookup", _body(who))

    def rights_request_view(self, request_id: str) -> dict[str, Any]:
        """One request as its person sees it: the request, and `history` - what
        was said to and by them, never internal notes."""
        return self._request(
            "GET", f"/api/v1/privacy/rights-requests/{_quote(request_id)}/principal"
        )

    def withdraw_rights_request(
        self, request_id: str, *, idempotency_key: str | None = None, **who: Any
    ) -> dict[str, Any]:
        """The person takes their request back. Its open tasks are cancelled."""
        return self._request(
            "POST",
            f"/api/v1/privacy/rights-requests/{_quote(request_id)}/principal/withdraw",
            _body(who),
            idempotency_key=idempotency_key,
        )

    def appeal_rights_request(
        self, request_id: str, *, reason: str, idempotency_key: str | None = None, **who: Any
    ) -> dict[str, Any]:
        """The person appeals the decision on their request (at least 10 characters)."""
        return self._request(
            "POST",
            f"/api/v1/privacy/rights-requests/{_quote(request_id)}/principal/appeal",
            _body({**who, "reason": reason}),
            idempotency_key=idempotency_key,
        )

    def reply_to_rights_request(
        self, request_id: str, *, body: str, idempotency_key: str | None = None, **who: Any
    ) -> dict[str, Any]:
        """The person writes about their request - say, answering the company's
        question. If the company was waiting on them, the deadline runs again."""
        return self._request(
            "POST",
            f"/api/v1/privacy/rights-requests/{_quote(request_id)}/principal/messages",
            _body({**who, "body": body}),
            idempotency_key=idempotency_key,
        )

    def open_tasks(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """For your system: the rights tasks it may act on now, oldest first.
        A key bound to a connector sees only that connector's tasks."""
        return self._request("GET", f"/api/v1/privacy/rights-tasks?limit={int(limit)}")

    def task(self, task_id: str) -> dict[str, Any]:
        """For your system: what a rights task asks it to do, and for whom."""
        return self._request("GET", f"/api/v1/privacy/rights-tasks/{_quote(task_id)}")

    def report_task_result(
        self,
        task_id: str,
        *,
        status: str,
        result_note: str | None = None,
        records_affected: int | None = None,
        evidence: Mapping[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Say a rights task is done or failed. A done export, correction,
        erasure or restriction carries `evidence` - never personal data:
        {"records_by_category": {"profile": 1, "chats": 120},
         "artifact_sha256": "<sha256 of the export or deletion record>",
         "artifact_ref": "export-881", "method": "hard delete"}."""
        return self._request(
            "POST",
            f"/api/v1/privacy/rights-tasks/{_quote(task_id)}/result",
            _body(
                {
                    "status": status,
                    "result_note": result_note,
                    "records_affected": records_affected,
                    "evidence": _body(evidence) if evidence is not None else None,
                }
            ),
            idempotency_key=idempotency_key,
        )

    # -- retention and erasure -----------------------------------------------------------

    def report_activity(
        self, subject_ref: str, *, at: str | None = None, idempotency_key: str | None = None
    ) -> dict[str, Any]:
        """The person was active (signed in, bought something): resets retention clocks."""
        return self._request(
            "POST",
            "/api/v1/privacy/principals/activity",
            _body({"subject_ref": subject_ref, "at": at}),
            idempotency_key=idempotency_key,
        )

    def report_erasure_result(
        self,
        run_id: str,
        *,
        status: str,
        records_affected: int | None = None,
        note: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Answer an erasure your system was asked to do: done or failed."""
        return self._request(
            "POST",
            f"/api/v1/privacy/erasure-runs/{_quote(run_id)}/result",
            _body({"status": status, "records_affected": records_affected, "note": note}),
            idempotency_key=idempotency_key,
        )

    # -- security signals ----------------------------------------------------------------

    def report_signal(
        self, *, title: str, idempotency_key: str | None = None, **fields: Any
    ) -> dict[str, Any]:
        """Send a possible incident for triage: title, kind, severity, external_ref,
        source_system, systems, data_categories, principals_estimate, ..."""
        return self._request(
            "POST",
            "/api/v1/privacy/privacy-events/ingest",
            _body({**fields, "title": title}),
            idempotency_key=idempotency_key,
        )

    # -- processors --------------------------------------------------------------------

    def processors(self, *, status: str | None = None) -> list[dict[str, Any]]:
        """The processor register: who handles personal data for the company."""
        return self._request("GET", "/api/v1/privacy/processors", query={"status": status})

    def register_processor(
        self, *, name: str, service: str, idempotency_key: str | None = None, **fields: Any
    ) -> dict[str, Any]:
        """Register a service you send personal data to. It starts as a draft:
        people assess and approve it. fields: service_kind (hosting, database,
        storage, email, messaging, ai_provider, analytics, payments, maps,
        support, other), ai_models (AI providers only), purpose_ids,
        data_category_ids, locations, legal_name, agreement_ref, ..."""
        return self._request(
            "POST",
            "/api/v1/privacy/processors",
            _body({**fields, "name": name, "service": service}),
            idempotency_key=idempotency_key,
        )

    def processor(self, processor_id: str) -> dict[str, Any]:
        """One processor: scope, contract, assessments, subprocessors, incidents."""
        return self._request("GET", f"/api/v1/privacy/processors/{_quote(processor_id)}")

    def update_processor(self, processor_id: str, **changes: Any) -> dict[str, Any]:
        """Change a processor. New purposes, data, places or AI models on an
        approved one make its review due now."""
        return self._request(
            "PATCH", f"/api/v1/privacy/processors/{_quote(processor_id)}", _body(changes)
        )

    # -- webhooks ----------------------------------------------------------------------

    def acknowledge(self, delivery_id: str, note: str | None = None) -> dict[str, Any]:
        """Confirm your system acted on a webhook delivery (e.g. stopped using
        withdrawn data). The delivery id is the `webhook-id` header."""
        return self._request(
            "POST",
            f"/api/v1/webhooks/deliveries/{_quote(delivery_id)}/ack",
            {"note": note} if note else {},
        )

    @staticmethod
    def verify_webhook(
        *,
        secret: str,
        headers: Mapping[str, str],
        body: Any,
        tolerance_seconds: int = 300,
        now: int | None = None,
    ) -> dict[str, Any]:
        return verify_webhook(
            secret=secret, headers=headers, body=body, tolerance_seconds=tolerance_seconds, now=now
        )


def verify_webhook(
    *,
    secret: str,
    headers: Mapping[str, str],
    body: Any,
    tolerance_seconds: int = 300,
    now: int | None = None,
) -> dict[str, Any]:
    """Check a webhook DataVow sent you (Standard Webhooks) and return the parsed
    event, with its delivery `id`. Raises DataVowPrivacyError if a header is
    missing, the signature does not match, or it is more than
    `tolerance_seconds` old. Pass the RAW body exactly as received (bytes or
    str), before any JSON parsing. Keep the returned `id` and drop any delivery
    whose id you have already seen."""
    lower = {str(k).lower(): v for k, v in headers.items()}
    msg_id = lower.get("webhook-id")
    timestamp = lower.get("webhook-timestamp")
    signatures = lower.get("webhook-signature")
    if not (msg_id and timestamp and signatures):
        raise DataVowPrivacyError("missing webhook headers")
    if not re.fullmatch(r"\d+", str(timestamp)):
        raise DataVowPrivacyError("webhook timestamp is not a number")
    current = int(time.time()) if now is None else now
    if abs(current - int(timestamp)) > tolerance_seconds:
        raise DataVowPrivacyError("webhook timestamp outside tolerance")
    if not secret or not secret.startswith("whsec_"):
        raise DataVowPrivacyError("a webhook secret starts with whsec_")
    raw = body.encode("utf-8") if isinstance(body, str) else bytes(body)
    key = base64.b64decode(secret[len("whsec_") :])
    expected = base64.b64encode(
        hmac.new(key, f"{msg_id}.{timestamp}.".encode() + raw, hashlib.sha256).digest()
    ).decode("ascii")
    for candidate in str(signatures).split(" "):
        version, _, value = candidate.partition(",")
        if version == "v1" and value and hmac.compare_digest(value, expected):
            return {"id": msg_id, **json.loads(raw)}
    raise DataVowPrivacyError("webhook signature does not match")
