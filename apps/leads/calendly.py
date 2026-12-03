"""
Calendly webhook: when a parent books (or cancels) the onboarding call, update the Leads board by itself.

Calendly sends invitee.created / invitee.canceled with the booking link's UTM tags. Reply links carry
utm_content=<Opportunity.ref>, so the booking is matched to the post the parent came from. Webhooks need a paid
Calendly plan; set CALENDLY_SIGNING_KEY to the webhook's signing key (unset = endpoint switched off).
"""

import hashlib
import hmac
import json
import logging
import time

from django.conf import settings
from django.http import HttpResponse, HttpResponseBadRequest, HttpResponseForbidden, HttpResponseNotFound
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from apps.finder.models import Opportunity

from .models import Lead, LeadEvent

log = logging.getLogger("apps.leads")
MAX_AGE_SECONDS = 5 * 60  # reject replayed deliveries


def signature_ok(header, body, key, now=None):
    """Calendly-Webhook-Signature: t=<unix time>,v1=<hex HMAC-SHA256 of "t.body">."""
    parts = dict(p.split("=", 1) for p in (header or "").split(",") if "=" in p)
    t, v1 = parts.get("t", ""), parts.get("v1", "")
    if not t.isdigit() or not v1:
        return False
    if abs((now or time.time()) - int(t)) > MAX_AGE_SECONDS:
        return False
    expected = hmac.new(key.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, v1)


def handle(event, payload):
    """Apply one Calendly event. Returns the Lead touched (or None)."""
    tracking = payload.get("tracking") or {}
    ref = (tracking.get("utm_content") or "")[:12]
    opp = Opportunity.objects.filter(ref=ref).first() if ref else None
    email = (payload.get("email") or "")[:254]
    name = (payload.get("name") or "").strip()[:120] or email or "New booking"
    start = parse_datetime((payload.get("scheduled_event") or {}).get("start_time") or "")

    lead = None
    if opp:
        lead = opp.leads.order_by("-created_at").first()
    if not lead and email:
        lead = Lead.objects.filter(email__iexact=email).order_by("-created_at").first()

    if event == "invitee.canceled":
        if lead and lead.stage == Lead.Stage.CALL_BOOKED:
            lead.stage, lead.call_at = Lead.Stage.TALKING, None
            lead.save(update_fields=["stage", "call_at", "updated_at"])
            LeadEvent.objects.create(lead=lead, text="Cancelled the onboarding call in Calendly")
        return lead

    if not lead:
        channel = Lead.Channel.REDDIT if opp and "reddit.com" in opp.url else \
            Lead.Channel.FORUM if opp else Lead.Channel.WEBSITE
        lead = Lead(parent_name=name, channel=channel, opportunity=opp,
                    profile_url=opp.url[:600] if opp else "",
                    child_age=opp.child_age if opp else None, interests=opp.skill if opp else "")
    lead.email = lead.email or email
    lead.stage, lead.call_at = Lead.Stage.CALL_BOOKED, start
    lead.next_follow_up = None  # no chasing once the call is booked
    lead.save()
    when = f" for {timezone.localtime(start):%a %d %b, %H:%M}" if start else ""
    LeadEvent.objects.create(lead=lead, text=f"Booked the onboarding call in Calendly{when}"[:300])
    if opp and opp.status != Opportunity.Status.LEAD:
        opp.status = Opportunity.Status.LEAD
        opp.save(update_fields=["status"])
    try:
        from apps.core.notify import notify

        notify("📞 Onboarding call booked", [f"{name}{when}", f"From: {opp.url if opp else 'booking page'}"])
    except Exception:  # a failed alert must not make Calendly retry the webhook
        log.exception("Booking alert failed")
    return lead


@csrf_exempt
@require_POST
def webhook(request):
    key = settings.CALENDLY_SIGNING_KEY
    if not key:
        return HttpResponseNotFound("Calendly webhook is not set up")
    if not signature_ok(request.headers.get("Calendly-Webhook-Signature"), request.body, key):
        return HttpResponseForbidden("bad signature")
    try:
        data = json.loads(request.body)
    except ValueError:
        return HttpResponseBadRequest("bad json")
    event = data.get("event", "")
    if event in ("invitee.created", "invitee.canceled"):
        handle(event, data.get("payload") or {})
    return HttpResponse("ok", content_type="text/plain")
