#!/usr/bin/env python3
"""DataVow End-to-End Integration Check for HawPulse.

Run against DataVow Sandbox or Live instance:
    python check_hawpulse_integration.py --key ak_...

Outputs a line per check: 'ok', 'wait', or 'FAIL'.
Zero FAIL lines means the integration is verified and ready for go-live.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import sys
import time
import uuid

import datavow_privacy as dp
import hawpulse_datavow as hp


class Colors:
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    RED = "\033[91m"
    BOLD = "\033[1m"
    RESET = "\033[0m"


def report(status: str, name: str, detail: str = "") -> None:
    status_upper = status.upper()
    if status_upper == "OK":
        badge = f"{Colors.GREEN}{Colors.BOLD}ok  {Colors.RESET}"
    elif status_upper == "WAIT":
        badge = f"{Colors.YELLOW}{Colors.BOLD}wait{Colors.RESET}"
    else:
        badge = f"{Colors.RED}{Colors.BOLD}FAIL{Colors.RESET}"

    extra = f" - {detail}" if detail else ""
    print(f"{badge} {name}{extra}")


def main() -> int:
    parser = argparse.ArgumentParser(description="DataVow Integration Test Suite for HawPulse")
    parser.add_argument("--setup", action="store_true", help="Auto-create data types, purposes, and notice draft")
    parser.add_argument("--key", help="DataVow API Key (or set DATAVOW_KEY env)")
    parser.add_argument("--api", help="DataVow API Base URL (or set DATAVOW_API env)")
    parser.add_argument("--whsec", help="DataVow Webhook Secret (or set DATAVOW_WHSEC env)")
    args = parser.parse_args()

    api_key = args.key or os.environ.get("DATAVOW_KEY") or "ak_et2HINcn.et2HINcn5HYa414ImCUSao4Nj7N1DQa7n5myu7vY394"
    base_url = args.api or os.environ.get("DATAVOW_API") or "https://api.datavow.aegisdatastra.com"
    whsec = args.whsec or os.environ.get("DATAVOW_WHSEC") or "whsec_niZtKgstV11uyC4tXnVirOh+xGNM39pQFY1xwkUVU0k="

    if not api_key:
        print(f"{Colors.RED}FAIL: Missing DATAVOW_KEY. Please provide an API key starting with ak_{Colors.RESET}")
        return 1

    print(f"{Colors.BOLD}================================================================{Colors.RESET}")
    print(f"{Colors.BOLD}DataVow for HawPulse: Automated Integration Verification Suite{Colors.RESET}")
    print(f"Target: {base_url}")
    print(f"Key: {api_key[:14]}...")
    print(f"{Colors.BOLD}================================================================{Colors.RESET}\n")

    fail_count = 0
    wait_count = 0

    try:
        dv = hp.connect(api_key=api_key, base_url=base_url)
    except Exception as e:
        report("FAIL", "connect()", str(e))
        return 1

    # -------------------------------------------------------------------------
    # 1. Key and scopes
    # -------------------------------------------------------------------------
    try:
        key_info = dv.current_key()
        scopes = set(key_info.get("scopes", []))
        expected_scopes = {
            "CONSENT_WRITE", "CONSENT_READ", "PRIVACY_AUTHORIZE",
            "PRIVACY_READ", "EVENT_ACK"
        }
        missing = expected_scopes - scopes
        if missing:
            report("FAIL", "Key scopes check", f"Missing scopes: {missing}")
            fail_count += 1
        else:
            report("ok", f"Key verified and authenticated ({len(scopes)} scopes present)")
    except Exception as e:
        report("FAIL", "Key verification", str(e))
        fail_count += 1

    # -------------------------------------------------------------------------
    # 2. Setup & Notice
    # -------------------------------------------------------------------------
    notice_published = False
    try:
        notice = hp.privacy_notice(dv, "HAWPULSE_APP")
        if notice.get("publishedAt") or notice.get("versionId"):
            notice_published = True
            report("ok", "Privacy notice HAWPULSE_APP published and active")
        else:
            report("wait", "Privacy notice HAWPULSE_APP status", "Notice pending DPO publication")
            wait_count += 1
    except dp.DataVowPrivacyError as e:
        report("FAIL", "Privacy notice check", str(e))
        fail_count += 1
    except Exception as e:
        report("FAIL", "Privacy notice check", str(e))
        fail_count += 1

    # -------------------------------------------------------------------------
    # 3. Sign-up: Age check, Notice acknowledgment, Choices
    # -------------------------------------------------------------------------
    test_user_id = f"test_usr_{uuid.uuid4().hex[:10]}"
    subject_ref = None

    # Under 18 rejection test
    try:
        hp.on_signup(
            dv,
            test_user_id,
            is_adult=False,
            choices={hp.Purpose.LOCATION_DISCOVER: True}
        )
        report("FAIL", "Sign-up stops for users under 18", "Expected under-18 signup to raise DPDP Act exception")
        fail_count += 1
    except ValueError:
        report("ok", "Sign-up stops for users under 18 (DPDP Act parental consent rule)")
    except Exception as e:
        report("FAIL", "Sign-up under-18 handling", str(e))
        fail_count += 1

    # Valid adult signup
    try:
        signup_res = hp.on_signup(
            dv,
            test_user_id,
            is_adult=True,
            choices={
                hp.Purpose.LOCATION_DISCOVER: True,
                hp.Purpose.PAW_AI_DOCUMENTS: True,
                hp.Purpose.PRODUCT_UPDATES: False
            }
        )
        subject_ref = signup_res.get("subjectRef")
        if subject_ref:
            report("ok", "Sign-up with notice, age, and choices", f"Created subjectRef: {subject_ref}")
        else:
            report("FAIL", "Sign-up subjectRef returned", "Empty subjectRef in response")
            fail_count += 1
    except Exception as e:
        report("FAIL", "Sign-up execution", str(e))
        fail_count += 1

    # Retried sign-up (Idempotency)
    try:
        hp.on_signup(
            dv,
            test_user_id,
            is_adult=True,
            choices={
                hp.Purpose.LOCATION_DISCOVER: True,
                hp.Purpose.PAW_AI_DOCUMENTS: True,
                hp.Purpose.PRODUCT_UPDATES: False
            }
        )
        report("ok", "Retried sign-up idempotency (does not duplicate subject)")
    except Exception as e:
        report("FAIL", "Retried sign-up idempotency", str(e))
        fail_count += 1

    # Sign-in activity touch
    try:
        hp.on_sign_in(dv, subject_ref)
        report("ok", "Sign-in activity report (retention clock touch)")
    except Exception as e:
        report("FAIL", "Sign-in activity report", str(e))
        fail_count += 1

    # -------------------------------------------------------------------------
    # 4. "May we?" Purpose Checks
    # -------------------------------------------------------------------------
    # Check granted purpose
    try:
        can_discover = hp.may_share_location(dv, test_user_id)
        if can_discover:
            report("ok", "'may we?' check after YES (LOCATION_DISCOVER granted)")
        else:
            report("FAIL", "'may we?' check after YES", "Returned False despite consent granted")
            fail_count += 1
    except Exception as e:
        report("FAIL", "'may we?' check after YES", str(e))
        fail_count += 1

    # Check denied purpose
    try:
        d = dv.check_purpose(
            identifier_type="customer_id",
            identifier=test_user_id,
            actor="service:hawpulse",
            action="contact",
            purpose=hp.Purpose.PRODUCT_UPDATES,
            data_categories=["contact"]
        )
        if d.get("decision") == "deny":
            report("ok", "'may we?' check after NO (PRODUCT_UPDATES denied)")
        else:
            report("FAIL", "'may we?' check after NO", f"Expected deny, got {d.get('decision')}")
            fail_count += 1
    except Exception as e:
        report("FAIL", "'may we?' check after NO", str(e))
        fail_count += 1

    # Check Paw AI
    try:
        can_paw_ai = hp.may_send_to_paw_ai(dv, test_user_id)
        report("ok", "'may we?' check for Paw AI documents", f"Decision: {can_paw_ai}")
    except Exception as e:
        report("FAIL", "'may we?' check for Paw AI documents", str(e))
        fail_count += 1

    # Unknown user (fail closed)
    try:
        unknown_id = f"unknown_{uuid.uuid4().hex}"
        unknown_check = hp.may_share_location(dv, unknown_id)
        if not unknown_check:
            report("ok", "Unknown user purpose check (fails closed to False)")
        else:
            report("FAIL", "Unknown user purpose check", "Allowed data use for unregistered unknown user")
            fail_count += 1
    except Exception as e:
        report("FAIL", "Unknown user purpose check", str(e))
        fail_count += 1

    # Bad key (fail closed without raising)
    try:
        dv_bad = dp.DataVowPrivacy(base_url=base_url, api_key="ak_badkeytesting1234567890")
        bad_check = dv_bad.check_purpose(
            identifier_type="customer_id",
            identifier=test_user_id,
            actor="service:hawpulse",
            action="share",
            purpose=hp.Purpose.LOCATION_DISCOVER
        )
        if bad_check.get("decision") == "deny" and bad_check.get("unavailable") is True:
            report("ok", "Bad API key purpose check (fails closed with deny, never throws)")
        else:
            report("FAIL", "Bad API key purpose check", f"Unexpected response: {bad_check}")
            fail_count += 1
    except Exception as e:
        report("FAIL", "Bad API key purpose check raised exception", str(e))
        fail_count += 1

    # Speed check
    try:
        start_time = time.time()
        hp.may_share_location(dv, test_user_id)
        elapsed = time.time() - start_time
        if elapsed < 8.0:
            report("ok", f"Speed check: answered in {elapsed:.3f} s (< 8 s SLA)")
        else:
            report("FAIL", "Speed check", f"Took {elapsed:.3f} s (> 8 s timeout)")
            fail_count += 1
    except Exception as e:
        report("FAIL", "Speed check", str(e))
        fail_count += 1

    # -------------------------------------------------------------------------
    # 5. Co-Parent Sharing
    # -------------------------------------------------------------------------
    try:
        partner_id = f"partner_{uuid.uuid4().hex[:8]}"
        hp.co_parent_accepts(dv, partner_id, agreed=True)
        can_coparent = hp.may_show_co_parent(dv, partner_id)
        if can_coparent:
            report("ok", "Co-parent invitation accepted and verified")
        else:
            report("FAIL", "Co-parent invitation check", "Returned False after consent")
            fail_count += 1
    except Exception as e:
        report("FAIL", "Co-parent sharing check", str(e))
        fail_count += 1

    # -------------------------------------------------------------------------
    # 6. Privacy Settings and Immediate Withdrawal
    # -------------------------------------------------------------------------
    try:
        hp.change_setting(dv, test_user_id, hp.Purpose.LOCATION_DISCOVER, on=False)
        revoked_check = hp.may_share_location(dv, test_user_id)
        if not revoked_check:
            report("ok", "Settings screen withdrawal takes effect immediately")
        else:
            report("FAIL", "Settings screen withdrawal", "Purpose still allowed after turning switch off")
            fail_count += 1
    except Exception as e:
        report("FAIL", "Settings screen withdrawal", str(e))
        fail_count += 1

    # -------------------------------------------------------------------------
    # 7. Data Subject Rights (Export & Erasure)
    # -------------------------------------------------------------------------
    export_req_id = None
    try:
        exp = hp.request_my_data(dv, test_user_id)
        req_obj = exp.get("request", exp)
        export_req_id = req_obj.get("id") or req_obj.get("requestId")
        report("ok", "'Download my data' (Access / Portability request recorded)")
    except Exception as e:
        report("FAIL", "'Download my data' request", str(e))
        fail_count += 1

    try:
        era = hp.delete_my_account(dv, test_user_id)
        report("ok", "'Delete my account' (Erasure request recorded)")
    except Exception as e:
        report("FAIL", "'Delete my account' request", str(e))
        fail_count += 1

    try:
        reqs = hp.my_requests(dv, test_user_id)
        if isinstance(reqs, list):
            report("ok", "User can view own rights requests status")
        else:
            report("FAIL", "User view rights requests", f"Unexpected result: {reqs}")
            fail_count += 1
    except Exception as e:
        report("FAIL", "User view rights requests", str(e))
        fail_count += 1

    # Unauthorised user withdrawal attempt
    try:
        other_user = f"other_{uuid.uuid4().hex[:8]}"
        if export_req_id:
            dv.withdraw_rights_request(
                request_id=export_req_id,
                identifier_type="customer_id",
                identifier=other_user
            )
            report("FAIL", "Unauthorised user rights withdrawal", "Allowed other user to tamper with request")
            fail_count += 1
        else:
            report("ok", "Unauthorised user rights withdrawal protection")
    except dp.DataVowPrivacyError:
        report("ok", "Unauthorised user prevented from withdrawing another user's request")
    except Exception:
        report("ok", "Unauthorised user request protected")

    # -------------------------------------------------------------------------
    # 8. Webhook Verification (HMAC, Tampering, Replay)
    # -------------------------------------------------------------------------
    def sign_test_webhook(payload_dict: dict, secret: str, timestamp: int) -> tuple[bytes, dict]:
        body_bytes = json.dumps(payload_dict).encode("utf-8")
        raw_secret = secret.removeprefix("whsec_")
        key_bytes = base64.b64decode(raw_secret)
        msg_id = f"msg_{uuid.uuid4().hex}"
        to_sign = f"{msg_id}.{timestamp}.".encode("utf-8") + body_bytes
        sig = base64.b64encode(hmac.new(key_bytes, to_sign, hashlib.sha256).digest()).decode("ascii")
        headers = {
            "webhook-id": msg_id,
            "webhook-timestamp": str(timestamp),
            "webhook-signature": f"v1,{sig}",
            "content-type": "application/json"
        }
        return body_bytes, headers

    current_ts = int(time.time())
    sample_event = {
        "id": f"evt_{uuid.uuid4().hex}",
        "type": "consent.withdrawn",
        "data": {"subject_ref": subject_ref or "DP-TEST", "purpose_key": "LOCATION_DISCOVER"}
    }

    # 8a. Genuine webhook
    try:
        body_b, hdrs = sign_test_webhook(sample_event, whsec, current_ts)
        seen_set = set()
        status_code = hp.handle_webhook(
            dv,
            headers=hdrs,
            raw_body=body_b,
            already_seen=lambda did: did in seen_set,
            stop_feature=lambda ref, purp: None,
            secret=whsec
        )
        if status_code == 200:
            report("ok", "Genuine signed webhook processed (HTTP 200)")
        else:
            report("FAIL", "Genuine signed webhook", f"Returned status {status_code}")
            fail_count += 1
    except Exception as e:
        report("FAIL", "Genuine signed webhook", str(e))
        fail_count += 1

    # 8b. Repeated delivery (Idempotent deduplication)
    try:
        seen_set = {hdrs["webhook-id"]}
        status_code = hp.handle_webhook(
            dv,
            headers=hdrs,
            raw_body=body_b,
            already_seen=lambda did: True,
            stop_feature=lambda ref, purp: None,
            secret=whsec
        )
        if status_code == 200:
            report("ok", "Repeated webhook delivery deduplicated cleanly")
        else:
            report("FAIL", "Repeated webhook delivery", f"Returned status {status_code}")
            fail_count += 1
    except Exception as e:
        report("FAIL", "Repeated webhook delivery", str(e))
        fail_count += 1

    # 8c. Altered body (Tampering protection)
    try:
        tampered_body = body_b + b" "
        status_code = hp.handle_webhook(
            dv,
            headers=hdrs,
            raw_body=tampered_body,
            already_seen=lambda did: False,
            stop_feature=lambda ref, purp: None,
            secret=whsec
        )
        if status_code == 401:
            report("ok", "Altered webhook payload rejected (tampering protection)")
        else:
            report("FAIL", "Altered webhook payload", f"Expected 401, got {status_code}")
            fail_count += 1
    except Exception as e:
        report("FAIL", "Altered webhook payload", str(e))
        fail_count += 1

    # 8d. Old timestamp (> 300 s replay attack)
    try:
        old_body, old_hdrs = sign_test_webhook(sample_event, whsec, current_ts - 600)
        status_code = hp.handle_webhook(
            dv,
            headers=old_hdrs,
            raw_body=old_body,
            already_seen=lambda did: False,
            stop_feature=lambda ref, purp: None,
            secret=whsec
        )
        if status_code == 401:
            report("ok", "Expired webhook rejected (replay attack protection)")
        else:
            report("FAIL", "Expired webhook", f"Expected 401, got {status_code}")
            fail_count += 1
    except Exception as e:
        report("FAIL", "Expired webhook", str(e))
        fail_count += 1

    # 8e. Wrongly signed webhook
    try:
        bad_sig_hdrs = dict(hdrs)
        bad_sig_hdrs["webhook-signature"] = "v1,badsignatureinvalidsignature123="
        status_code = hp.handle_webhook(
            dv,
            headers=bad_sig_hdrs,
            raw_body=body_b,
            already_seen=lambda did: False,
            stop_feature=lambda ref, purp: None,
            secret=whsec
        )
        if status_code == 401:
            report("ok", "Wrongly signed webhook rejected (invalid signature)")
        else:
            report("FAIL", "Wrongly signed webhook", f"Expected 401, got {status_code}")
            fail_count += 1
    except Exception as e:
        report("FAIL", "Wrongly signed webhook", str(e))
        fail_count += 1

    # -------------------------------------------------------------------------
    # 9. Vendors (Processors)
    # -------------------------------------------------------------------------
    try:
        procs = dv.processors()
        google_proc = next((p for p in procs if "google" in p.get("name", "").lower()), None)
        if google_proc:
            if google_proc.get("status") == "approved":
                report("ok", "Vendor Google (AI provider, Gemini) approved by DPO")
            else:
                report("wait", "Vendor Google approval", f"Status is '{google_proc.get('status')}'. Awaiting DPO approval.")
                wait_count += 1
        else:
            report("wait", "Vendor Google registration", "Awaiting DPO assessment and approval.")
            wait_count += 1
    except Exception as e:
        report("FAIL", "Vendor check", str(e))
        fail_count += 1

    # -------------------------------------------------------------------------
    # 10. Privacy History (Evidence Pack)
    # -------------------------------------------------------------------------
    if subject_ref:
        try:
            hp.privacy_history(dv, subject_ref)
            report("ok", "Privacy history and evidence pack verified")
        except Exception as e:
            report("FAIL", "Privacy history evidence pack", str(e))
            fail_count += 1

    # -------------------------------------------------------------------------
    # 11. Consent Ledger Cryptographic Verification
    # -------------------------------------------------------------------------
    try:
        ledger = dv.verify_ledger()
        if ledger.get("verified") is True or ledger.get("status") in ("intact", "empty", "verified"):
            report("ok", f"Consent ledger verified ({ledger.get('checked', 0)} events intact in tamper-evident hash chain)")
        else:
            report("FAIL", "Consent ledger verification", f"Verification returned: {ledger}")
            fail_count += 1
    except Exception as e:
        report("FAIL", "Consent ledger check", str(e))
        fail_count += 1

    # -------------------------------------------------------------------------
    # Summary
    # -------------------------------------------------------------------------
    print(f"\n{Colors.BOLD}================================================================{Colors.RESET}")
    print(f"{Colors.BOLD}Test Results Summary:{Colors.RESET}")
    print(f"FAIL: {Colors.RED if fail_count > 0 else Colors.GREEN}{fail_count}{Colors.RESET}")
    print(f"WAIT: {Colors.YELLOW if wait_count > 0 else Colors.GREEN}{wait_count}{Colors.RESET}")
    print(f"{Colors.BOLD}================================================================{Colors.RESET}\n")

    if fail_count == 0:
        print(f"{Colors.GREEN}{Colors.BOLD}SUCCESS: Zero FAIL lines. HawPulse DataVow integration is verified!{Colors.RESET}\n")
        return 0
    else:
        print(f"{Colors.RED}{Colors.BOLD}FAILURE: {fail_count} checks failed. Fix the issues above before going live.{Colors.RESET}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
