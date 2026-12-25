from base64 import urlsafe_b64decode
from datetime import UTC, datetime
from hashlib import sha256
from urllib.parse import urlsplit

from django.test import TestCase

from .models import Event, PersonalLink, Registration
from .personal_links import issue_personal_link, registration_for_token


class PersonalLinkTests(TestCase):
    def setUp(self):
        self.event = Event.objects.create(
            title="Christmas 2027",
            registration_deadline=datetime(2027, 12, 1, tzinfo=UTC),
            task_deadline=datetime(2027, 12, 10, tzinfo=UTC),
            announcement_at=datetime(2027, 12, 22, tzinfo=UTC),
            starts_at=datetime(2027, 12, 24, tzinfo=UTC),
        )
        self.origin = "https://orefta.example.org"

    def test_link_keeps_the_256_bit_token_in_the_fragment_and_stores_only_its_hash(self):
        registration = Registration.objects.create(event=self.event)
        url = urlsplit(issue_personal_link(registration, self.origin))

        self.assertEqual(url.geturl(), f"{self.origin}/zugang/#{url.fragment}")
        self.assertEqual(len(urlsafe_b64decode(url.fragment + "=")), 32)
        link = PersonalLink.objects.get(registration=registration)
        self.assertEqual(link.token_hash, sha256(url.fragment.encode()).hexdigest())

    def test_each_token_resolves_only_to_its_own_registration(self):
        first = Registration.objects.create(event=self.event)
        second = Registration.objects.create(event=self.event)
        first_token = urlsplit(issue_personal_link(first, self.origin)).fragment
        second_token = urlsplit(issue_personal_link(second, self.origin)).fragment

        self.assertNotEqual(first_token, second_token)
        self.assertEqual(registration_for_token(first_token), first)
        self.assertEqual(registration_for_token(second_token), second)
        self.assertEqual(registration_for_token(first_token), first)

        replacement = "A" if first_token[0] != "A" else "B"
        self.assertIsNone(registration_for_token(replacement + first_token[1:]))
        self.assertIsNone(registration_for_token(""))
