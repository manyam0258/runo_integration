import datetime
import hmac
from datetime import timezone
from urllib.parse import quote, urlparse

import frappe
import requests
from frappe.utils import add_days, convert_utc_to_system_timezone, now_datetime, today
from frappe.utils.password import get_decrypted_password

RUNO_API_URL = "https://api.runo.in/v1/call/logs"
RUNO_AI_URL = "https://api.runo.in/v1/call/analysis/result/"
# Until Runo's recordings land in our own storage (AWS S3), a call's "recording" is a link to
# the customer's call history on Runo's web portal, built from the payload's customerId.
RUNO_PORTAL_HOST = "web.runo.in"
RUNO_CUSTOMER_URL = "https://web.runo.in/customer/details/{}"

LOOKBACK_DAYS = 5     # stop chasing calls older than this
MAX_ATTEMPTS = 8      # give up after this many tries
MIN_DURATION = 10     # seconds; shorter calls have no analysis
BATCH_SIZE = 30       # keeps the job inside the scheduler's 300s timeout


# ---------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------

def _setting(fieldname):
    """Read a Password field from the Runo Settings single DocType.
    Reads from the encrypted store directly, so it also works for Guest requests."""
    return get_decrypted_password(
        "Runo Settings", "Runo Settings", fieldname, raise_exception=False
    )


def _runo_headers():
    api_key = _setting("api_key")
    if not api_key:
        frappe.throw("Runo API key is not set in Runo Settings")
    return {"Auth-Key": api_key, "Content-Type": "application/json"}


def _verify_secret():
    """Reject webhook calls that don't carry our shared secret."""
    if not frappe.db.get_single_value("Runo Settings", "enabled"):
        frappe.throw("Runo integration is disabled", frappe.AuthenticationError)

    expected = str(_setting("webhook_secret") or "")
    received = frappe.get_request_header("X-Runo-Secret") or ""
    if not expected or not hmac.compare_digest(expected.encode(), received.encode()):
        frappe.throw("Unauthorized", frappe.AuthenticationError)

    # Secret is valid: run the rest of this request as a trusted user.
    # Without this, Guest can't read DocType metadata or create the record.
    frappe.set_user("Administrator")


def _get_body():
    raw = frappe.request.get_data(as_text=True)
    if not raw:
        frappe.throw("Empty request body")
    data = frappe.parse_json(raw)
    if not isinstance(data, dict):
        frappe.throw("Payload must be a JSON object")
    return raw, data


def _epoch_to_system_dt(value):
    """Runo epoch (UTC) -> naive datetime in the site's timezone.
    Used by BOTH the webhook and the importer so times always match."""
    if not value:
        return None
    value = int(value)
    if value > 10**11:          # milliseconds -> seconds, just in case
        value //= 1000
    utc_dt = datetime.datetime.fromtimestamp(value, tz=timezone.utc).replace(tzinfo=None)
    return convert_utc_to_system_timezone(utc_dt).replace(tzinfo=None)


def _find_employee(name=None, phone=None):
    """Return an Employee ID only if exactly ONE active employee matches."""
    filters = {"status": "Active"}
    digits = "".join(c for c in str(phone or "") if c.isdigit())[-10:]
    if digits:
        filters["cell_number"] = ["like", f"%{digits}"]
    elif name:
        filters["employee_name"] = name
    else:
        return None
    matches = frappe.get_all("Employee", filters=filters, pluck="name", limit=2)
    return matches[0] if len(matches) == 1 else None


def _existing_call(call_id):
    return frappe.db.get_value("Runo Call Log", {"call_id": call_id}, "name")


def _only_real_fields(values):
    """Drop keys that aren't fields on the DocType and None values."""
    meta = frappe.get_meta("Runo Call Log")
    return {k: v for k, v in values.items() if v is not None and meta.has_field(k)}


def _is_runo_portal_url(url):
    """True for a link to Runo's web portal (the temporary stand-in), False for a real audio URL."""
    try:
        host = (urlparse(str(url or "").strip()).hostname or "").lower()
    except ValueError:
        return False
    return host == RUNO_PORTAL_HOST


def _resolve_recording_url(payload):
    """The recording link for one Runo call payload (webhook or call-logs API item), or None.

    1. A real audio URL (`recordingUrl` / `recording`) wins -- what S3 recordings will send.
    2. Otherwise the customer's page on Runo's portal, from `customerId` / `customer_id`.
    3. Otherwise None: Runo sends no customerId for calls that never connected.
    """
    payload = payload or {}
    audio = payload.get("recordingUrl") or payload.get("recording")
    if isinstance(audio, str) and audio.strip():
        return audio.strip()

    customer_id = str(payload.get("customerId") or payload.get("customer_id") or "").strip()
    if customer_id:
        return RUNO_CUSTOMER_URL.format(quote(customer_id, safe=""))
    return None


def _recording_url_to_store(current, new):
    """What an UPDATE of an existing call log should write to recording_url, or None to leave it.

    Fills an empty field, and lets a real audio URL replace a temporary Runo portal link.
    A real audio URL already stored is never replaced, least of all by a portal link.
    """
    if not new or new == current:
        return None
    if not current:
        return new
    if _is_runo_portal_url(current) and not _is_runo_portal_url(new):
        return new
    return None


def get_ai_summary(call_id):
    """Return the summary text, or None if Runo doesn't have it yet."""
    res = requests.get(f"{RUNO_AI_URL}{call_id}", headers=_runo_headers(), timeout=8)
    if res.status_code != 200:
        return None
    data = res.json()
    if data.get("statusCode") != 0:
        return None
    summary = (data.get("data") or {}).get("analysis", {}).get("summary", "")
    return summary or None


# ---------------------------------------------------------------
# Opportunity linking
# ---------------------------------------------------------------

def _last_10_digits(phone):
    digits = "".join(c for c in str(phone or "") if c.isdigit())
    return digits[-10:] if len(digits) >= 10 else ""


def _find_opportunity_for_phone(phone):
    """Return (opportunity, sales_person) for the deal whose number matches `phone`, or (None, None).

    Matches the last 10 digits against the deal's phone and alternate phone. An open deal
    (its Opportunity Stage not `is_closed`) beats a closed one; among equals the most recently
    modified wins. The sales person is the deal's Sales Team Member, else its Opportunity Owner.
    """
    if not frappe.db.exists("DocType", "Tridasa Opportunity"):
        return None, None

    last_10 = _last_10_digits(phone)
    if not last_10:
        return None, None

    if frappe.db.has_column("Tridasa Opportunity", "phone_key"):
        # tridasa_re stores the last 10 digits of each number in indexed key columns
        where = "o.phone_key = %(key)s or o.alternate_phone_key = %(key)s"
        params = {"key": last_10}
    else:
        where = "o.phone like %(like)s or o.alternate_phone like %(like)s"
        params = {"like": f"%{last_10}"}

    rows = frappe.db.sql(
        f"""
        select o.name, o.sales_team_member, o.opportunity_owner
        from `tabTridasa Opportunity` o
        left join `tabOpportunity Stage` s on s.name = o.stage
        where {where}
        order by ifnull(s.is_closed, 0) asc, o.modified desc
        limit 1
        """,
        params,
        as_dict=True,
    )
    if not rows:
        return None, None
    row = rows[0]
    return row.name, (row.sales_team_member or row.opportunity_owner or None)


def _opportunity_values(phone):
    opportunity, sales_person = _find_opportunity_for_phone(phone)
    return {"opportunity": opportunity, "sales_person": sales_person}


# ---------------------------------------------------------------
# 1) LIVE: webhook for same-day calls
#    URL: /api/method/runo_integration.api.receive_runo_webhook
#    Runo times out after 5s, so the request only checks and queues;
#    the record is written by a background job.
# ---------------------------------------------------------------

@frappe.whitelist(allow_guest=True, methods=["POST"])
def receive_runo_webhook():
    _verify_secret()
    _raw, data = _get_body()

    call_id = str(data.get("callId") or "")
    if not call_id:
        frappe.throw("callId is required")

    frappe.enqueue(
        "runo_integration.api._process_runo_webhook",
        queue="short",
        data=data,
        enqueue_after_commit=True,
    )
    return {"status": "queued", "call_id": call_id}


def _process_runo_webhook(data):
    """Background job: create or update the Runo Call Log for one webhook payload."""
    call_id = str((data or {}).get("callId") or "")
    try:
        status = _save_webhook_call(call_id, data)
        frappe.db.commit()
        return status
    except Exception:
        frappe.db.rollback()
        frappe.log_error(
            title=f"Runo webhook processing failed: {call_id or 'no callId'}",
            message=frappe.get_traceback() + "\n\nPayload:\n" + frappe.as_json(data),
        )


def _save_webhook_call(call_id, data):
    if not call_id:
        raise ValueError("callId is required")

    values = _only_real_fields({
        "caller_id": data.get("callerId"),
        "called_by": data.get("calledBy"),
        "customer_name": data.get("name"),
        "phone_number": data.get("phoneNumber"),
        "start_time": _epoch_to_system_dt(data.get("startTime") or data.get("createdAt")),
        "duration": int(data.get("duration") or 0),
        "call_type": data.get("type"),
        "tag": data.get("tag"),
        "recording_url": _resolve_recording_url(data),
        "employee": _find_employee(name=data.get("calledBy")),
        "raw_payload": frappe.as_json(data),
        **_opportunity_values(data.get("phoneNumber")),
    })

    existing = _existing_call(call_id)
    if existing:
        doc = frappe.get_doc("Runo Call Log", existing)
        recording_url = _recording_url_to_store(doc.recording_url, values.pop("recording_url", None))
        if recording_url:
            values["recording_url"] = recording_url
        doc.update(values)              # never touches ai_summary
        doc.save(ignore_permissions=True)
        return "updated"

    doc = frappe.get_doc({
        "doctype": "Runo Call Log",
        "call_id": call_id,
        "ai_summary_status": "Pending",
        **values,
    })
    try:
        doc.insert(ignore_permissions=True)
        return "created"
    except frappe.DuplicateEntryError:   # webhook retry / race with importer
        return "duplicate"


# ---------------------------------------------------------------
# 2) DAILY: backfill safety net (Runo's API only serves up to yesterday)
# ---------------------------------------------------------------

@frappe.whitelist()
def sync_runo_calls(target_date=None):
    frappe.only_for("System Manager")   # manual trigger: admins only

    if not target_date:
        target_date = add_days(today(), -1)    # Runo rejects today's date

    headers = _runo_headers()
    page = 1
    synced = 0

    while True:
        params = {"date": target_date, "pageNo": page, "isLatestOnly": "false"}
        res = requests.get(RUNO_API_URL, headers=headers, params=params, timeout=30)

        if res.status_code != 200:
            frappe.log_error(res.text, "Runo Sync Failed")
            break

        calls = (res.json().get("data") or {}).get("data", [])
        if not calls:
            break

        for item in calls:
            call_id = str(item.get("callId"))
            existing = _existing_call(call_id)

            if existing:
                # already created by the webhook: only fill gaps, don't overwrite
                current = frappe.db.get_value(
                    "Runo Call Log", existing, ["recording_url", "opportunity"], as_dict=True
                )
                gaps = {}
                recording_url = _recording_url_to_store(
                    current.recording_url, _resolve_recording_url(item)
                )
                if recording_url:
                    gaps["recording_url"] = recording_url
                if not current.opportunity:
                    link = _opportunity_values(item.get("phoneNumber"))
                    if link["opportunity"]:
                        gaps.update(link)
                if gaps:
                    frappe.db.set_value("Runo Call Log", existing, gaps)
                continue

            values = _only_real_fields({
                "caller_id": item.get("callerId"),
                "called_by": item.get("calledBy"),
                "customer_name": item.get("name"),
                "phone_number": item.get("phoneNumber"),
                "start_time": _epoch_to_system_dt(item.get("startTime") or item.get("createdAt"))
                or now_datetime(),
                "duration": int(item.get("duration") or 0),
                "call_type": item.get("type") or "Unknown",
                "tag": item.get("tag"),
                "recording_url": _resolve_recording_url(item),
                "employee": _find_employee(name=item.get("calledBy")),
                **_opportunity_values(item.get("phoneNumber")),
            })

            try:
                frappe.get_doc({
                    "doctype": "Runo Call Log",
                    "call_id": call_id,
                    "ai_summary_status": "Pending",   # the sweep fills the summary
                    **values,
                }).insert(ignore_permissions=True)
                synced += 1
            except frappe.DuplicateEntryError:
                continue

        frappe.db.commit()
        page += 1

    return f"Successfully synced {synced} calls for {target_date}."


def sync_yesterday_calls():
    """Scheduler entry point (daily)."""
    sync_runo_calls(add_days(today(), -1))


# ---------------------------------------------------------------
# 3) FREQUENT: fill in AI summaries once Runo has generated them
# ---------------------------------------------------------------

def sync_pending_ai_summaries():
    rows = frappe.get_all(
        "Runo Call Log",
        filters={
            "ai_summary": ["is", "not set"],
            "start_time": [">", add_days(now_datetime(), -LOOKBACK_DAYS)],
            "duration": [">=", MIN_DURATION],
            "ai_summary_status": ["not in", ["Done", "Not Available"]],
        },
        fields=["name", "call_id", "ai_summary_attempts"],
        order_by="start_time desc",
        limit=BATCH_SIZE,
    )

    for row in rows:
        attempts = (row.ai_summary_attempts or 0) + 1
        update = {"ai_summary_attempts": attempts, "ai_summary_checked_on": now_datetime()}
        try:
            summary = get_ai_summary(row.call_id)
            if summary:
                update.update({"ai_summary": summary, "ai_summary_status": "Done"})
            elif attempts >= MAX_ATTEMPTS:
                update["ai_summary_status"] = "Not Available"
        except Exception:
            frappe.log_error(title=f"Runo AI summary failed: {row.call_id}")
            update["ai_summary_status"] = "Not Available" if attempts >= MAX_ATTEMPTS else "Failed"

        frappe.db.set_value("Runo Call Log", row.name, update, update_modified=False)
        frappe.db.commit()

# ---------------------------------------------------------------
# 4) Opportunity call logs: backfill + the deal's Call Logs tab
# ---------------------------------------------------------------

@frappe.whitelist()
def backfill_opportunity_links(batch_size=200):
    """Link every existing Runo Call Log without an opportunity to its deal, in batches."""
    frappe.only_for("System Manager")
    batch_size = max(1, min(int(batch_size or 200), 2000))

    checked = linked = 0
    last_name = ""
    while True:
        rows = frappe.get_all(
            "Runo Call Log",
            filters={
                "opportunity": ["is", "not set"],
                "phone_number": ["is", "set"],
                "name": [">", last_name],
            },
            fields=["name", "phone_number"],
            order_by="name asc",
            limit=batch_size,
        )
        if not rows:
            break

        for row in rows:
            checked += 1
            link = _opportunity_values(row.phone_number)
            if link["opportunity"]:
                frappe.db.set_value("Runo Call Log", row.name, link, update_modified=False)
                linked += 1
        last_name = rows[-1].name
        frappe.db.commit()

    return {"checked": checked, "linked": linked}


@frappe.whitelist()
def get_opportunity_call_logs(opportunity):
    """Every Runo Call Log linked to a Tridasa Opportunity, newest first."""
    if not opportunity:
        return []
    frappe.get_doc("Tridasa Opportunity", opportunity).check_permission("read")

    return frappe.get_all(
        "Runo Call Log",
        filters={"opportunity": opportunity},
        fields=[
            "name", "call_id", "start_time", "called_by", "sales_person", "call_type",
            "duration", "phone_number", "tag", "recording_url", "ai_summary", "ai_summary_status",
        ],
        order_by="start_time desc",
        ignore_permissions=True,   # the deal's read permission was checked above
    )
