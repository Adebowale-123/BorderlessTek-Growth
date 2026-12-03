"""Scoring fixes, the daily-summary retry, the Reddit API reader, AI review, and the Calendly webhook."""

import hashlib
import hmac
import json
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.core.models import SiteSettings
from apps.finder import ai, scoring, services
from apps.finder.models import Opportunity, Source
from apps.leads import calendly
from apps.leads.models import Lead

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
HOT = "Looking for coding classes for my 10 year old son, any recommendations? Online is fine."


class ScoringFixTests(TestCase):
    def test_word_us_is_not_the_usa(self):
        self.assertFalse(scoring.detect("can anyone help us find something")["country"])
        self.assertTrue(scoring.detect("we live in the US")["country"])
        self.assertTrue(scoring.detect("we're in the USA")["country"])

    def test_unity_robots_and_steam_need_context(self):
        self.assertEqual(scoring.detect("family unity matters, my son loves robots and Steam")["skills"], [])
        self.assertIn("game design", scoring.detect("my son wants to learn Unity")["skills"])
        self.assertIn("robotics", scoring.detect("a robot club for my daughter")["skills"])
        self.assertIn("STEM", scoring.detect("STEM activities for my 8 year old")["skills"])

    def test_gifts_self_promotion_and_no_question_stay_out_of_the_reply_list(self):
        for text in ["Gift ideas for my 9 year old who loves coding? Any suggestions?",
                     "I made 60+ free online courses for kids (coding, python). My son tested them, any feedback?",
                     "My 10 year old son finished his first Scratch game today, so proud of him!"]:
            points, _ = scoring.score(text)
            self.assertLess(points, 45, text)

    def test_real_question_still_hot(self):
        self.assertGreaterEqual(scoring.score(HOT)[0], 75)


class DigestRetryTests(TestCase):
    def test_failed_summary_is_tried_again(self):
        SiteSettings.objects.update_or_create(pk=1, defaults={"digest_hour": 8})
        with mock.patch("apps.core.notify.notify", side_effect=[[], ["email"]]) as notify:
            first = services.send_digest(now=NOW)
            second = services.send_digest(now=NOW)
        self.assertEqual((first, second, notify.call_count), ([], ["email"], 2))
        self.assertEqual(SiteSettings.load().last_digest_on, NOW.date())


REDDIT_JSON = {"data": {"children": [{"data": {
    "name": "t3_xyz", "permalink": "/r/UKParenting/comments/xyz/coding/", "title": "Coding for my 10 year old?",
    "selftext": "My son wants to learn coding. Any recommendations for online classes?", "author": "kentdad",
    "subreddit": "UKParenting", "created_utc": NOW.timestamp() - 3600}}]}}


@override_settings(REDDIT_CLIENT_ID="id", REDDIT_CLIENT_SECRET="secret")
class RedditApiTests(TestCase):
    def setUp(self):
        services._reddit_token.update(value="", expires=0.0)
        SiteSettings.objects.update_or_create(pk=1, defaults={"booking_url": "https://calendly.com/bt/call"})
        Source.objects.create(name="Parents", kind="reddit", community="UKParenting", query="coding")

    def test_scan_uses_the_official_api(self):
        token = mock.Mock(status_code=200, json=lambda: {"access_token": "tok", "expires_in": 3600})
        listing = mock.Mock(status_code=200, json=lambda: REDDIT_JSON)
        with mock.patch("apps.finder.services.requests.post", return_value=token), \
                mock.patch("apps.finder.services.requests.get", return_value=listing) as get:
            summary = services.scan(now=NOW)
        self.assertEqual(summary["found"], 1)
        self.assertEqual(get.call_args.args[0], "https://oauth.reddit.com/r/UKParenting/search")
        self.assertEqual(get.call_args.kwargs["headers"]["Authorization"], "Bearer tok")
        opp = Opportunity.objects.get()
        self.assertEqual((opp.external_id, opp.author, opp.community), ("t3_xyz", "u/kentdad", "r/UKParenting"))
        self.assertIn(f"utm_content={opp.ref}", opp.draft_reply)

    def test_bad_keys_are_reported_on_the_source(self):
        with mock.patch("apps.finder.services.requests.post", return_value=mock.Mock(status_code=401, json=dict)):
            services.scan(now=NOW)
        self.assertIn("login failed", Source.objects.get().last_error)


class AnonymousRedditBlockedTests(TestCase):
    def test_blocked_feed_explains_what_to_do(self):
        Source.objects.create(name="Parents", kind="reddit", community="UKParenting", query="coding")
        with mock.patch("apps.finder.services.requests.get", return_value=mock.Mock(status_code=403)):
            services.scan(now=NOW)
        self.assertIn("Reddit API keys", Source.objects.get().last_error)


def fake_ai_response(data, stop="end_turn"):
    return SimpleNamespace(stop_reason=stop, content=[SimpleNamespace(type="text", text=json.dumps(data))])


@override_settings(ANTHROPIC_API_KEY="test-key")
class AiTests(TestCase):
    def setUp(self):
        SiteSettings.objects.update_or_create(pk=1, defaults={"booking_url": "https://calendly.com/bt/call",
                                                              "team_member_name": "Ada"})

    def patch_ai(self, **kwargs):
        fake = mock.Mock()
        fake.beta.messages.create.side_effect = kwargs.get("side_effect")
        fake.beta.messages.create.return_value = kwargs.get("return_value")
        return mock.patch.object(ai, "client", return_value=fake), fake

    def test_ai_score_and_reply_are_used(self):
        patcher, fake = self.patch_ai(return_value=fake_ai_response({
            "relevant": True, "score": 88, "reason": "Parent asking for online coding classes for a 10-year-old.",
            "child_age": 10, "skill": "coding", "reply": "Scratch is a lovely start. (I work with BorderlessTek.)"}))
        with patcher:
            opp = services.add_manual("https://facebook.com/groups/x/1", HOT)
        self.assertEqual(opp.score, 88)
        self.assertTrue(opp.signals["reasons"][0].startswith("AI:"))
        self.assertIn("Scratch is a lovely start", opp.draft_reply)
        self.assertIn(f"utm_content={opp.ref}", opp.draft_reply)  # link added when the model left it out
        kwargs = fake.beta.messages.create.call_args.kwargs
        self.assertEqual(kwargs["output_config"]["format"]["type"], "json_schema")
        self.assertIn("https://calendly.com/bt/call", kwargs["system"])

    def test_not_relevant_is_pushed_down(self):
        patcher, _ = self.patch_ai(return_value=fake_ai_response({
            "relevant": False, "score": 70, "reason": "A gift question.", "child_age": 9, "skill": "coding",
            "reply": "should be dropped"}))
        with patcher:
            opp = services.add_manual("https://facebook.com/groups/x/2", HOT)
        self.assertLessEqual(opp.score, 30)
        self.assertIn("Full disclosure", opp.draft_reply)  # falls back to the template reply

    def test_failures_fall_back_to_keywords(self):
        import anthropic

        error = anthropic.APIConnectionError(request=mock.Mock())
        for patcher, _ in (self.patch_ai(side_effect=error),
                           self.patch_ai(return_value=fake_ai_response({}, stop="refusal"))):
            with patcher:
                opp = services.add_manual(f"https://facebook.com/groups/x/{id(patcher)}", HOT)
            self.assertGreaterEqual(opp.score, 75)
            self.assertIn("Full disclosure", opp.draft_reply)

    @override_settings(ANTHROPIC_API_KEY="")
    def test_off_without_a_key(self):
        self.assertIsNone(ai.review("t", "b"))


def signed(body, key="sign-key", t=None):
    t = str(int(t or time.time()))
    v1 = hmac.new(key.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={t},v1={v1}"


@override_settings(CALENDLY_SIGNING_KEY="sign-key")
class CalendlyTests(TestCase):
    def setUp(self):
        self.opp = Opportunity.objects.create(external_id="t3_abc", url="https://www.reddit.com/r/x/abc/",
                                              title="Coding for my 9 year old?", score=80,
                                              signals={"skills": ["coding"], "ages": [9]})
        self.url = reverse("calendly_webhook")

    def post(self, event, payload, header=None):
        body = json.dumps({"event": event, "payload": payload}).encode()
        return self.client.post(self.url, body, content_type="application/json",
                                headers={"Calendly-Webhook-Signature": header or signed(body)})

    def test_booking_creates_a_lead_from_the_post(self):
        with mock.patch("apps.core.notify.notify") as notify:
            r = self.post("invitee.created", {"name": "Sam", "email": "sam@example.com",
                                              "scheduled_event": {"start_time": "2026-12-05T10:00:00Z"},
                                              "tracking": {"utm_content": self.opp.ref}})
        self.assertEqual(r.status_code, 200)
        lead = Lead.objects.get()
        self.assertEqual((lead.stage, lead.email, lead.child_age, lead.interests, lead.channel),
                         ("call_booked", "sam@example.com", 9, "coding", "reddit"))
        self.assertEqual(lead.opportunity, self.opp)
        self.assertIsNotNone(lead.call_at)
        self.opp.refresh_from_db()
        self.assertEqual(self.opp.status, "lead")
        notify.assert_called_once()

    def test_existing_lead_moves_and_cancel_moves_back(self):
        lead = Lead.objects.create(parent_name="kentmum", opportunity=self.opp, stage="talking")
        with mock.patch("apps.core.notify.notify"):
            self.post("invitee.created", {"name": "Kim", "email": "kim@example.com",
                                          "tracking": {"utm_content": self.opp.ref}})
        lead.refresh_from_db()
        self.assertEqual((lead.stage, lead.parent_name, Lead.objects.count()), ("call_booked", "kentmum", 1))
        self.post("invitee.canceled", {"email": "kim@example.com", "tracking": {}})
        lead.refresh_from_db()
        self.assertEqual(lead.stage, "talking")

    def test_bad_or_old_signature_is_refused(self):
        body = b'{"event": "invitee.created", "payload": {}}'
        self.assertEqual(self.post("invitee.created", {}, header="t=1,v1=abc").status_code, 403)
        self.assertFalse(calendly.signature_ok(signed(body, t=time.time() - 3600), body, "sign-key"))
        self.assertFalse(calendly.signature_ok(signed(body, key="other"), body, "sign-key"))
        self.assertEqual(Lead.objects.count(), 0)

    @override_settings(CALENDLY_SIGNING_KEY="")
    def test_switched_off_without_a_key(self):
        self.assertEqual(self.client.post(self.url, b"{}", content_type="application/json").status_code, 404)


class SettingsReadinessTests(TestCase):
    def test_settings_page_lists_what_is_switched_on(self):
        admin = get_user_model().objects.create_superuser("admin", "a@example.com", "pw")
        self.client.force_login(admin)
        r = self.client.get(reverse("core:settings"))
        self.assertContains(r, "switched on")
        self.assertContains(r, "Reddit API keys")
