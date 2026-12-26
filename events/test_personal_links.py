from base64 import urlsafe_b64decode
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from smtplib import SMTPRecipientsRefused
from unittest.mock import patch
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from django.conf import settings
from django.core import mail
from django.test import TestCase

from .email_delivery import deliver_pending_emails
from .models import EmailJob, Event, PersonalLink, Registration
from .personal_links import issue_personal_link, queue_personal_link, registration_for_token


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

        self.assertEqual(url.geturl(), f"{self.origin}/access/#{url.fragment}")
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


    def test_retry_keeps_the_encrypted_copy_until_success(self):
        registration = Registration.objects.create(event=self.event)
        job = queue_personal_link(registration, "guest@example.org", self.origin)
        job.refresh_from_db()
        encrypted = bytes(job.encrypted_link)
        link = Fernet(settings.LINK_DELIVERY_KEY).decrypt(encrypted).decode()
        token = urlsplit(link).fragment
        self.assertNotIn(token.encode(), encrypted)
        self.assertEqual(registration_for_token(token), registration)

        now = self.event.registration_deadline
        with patch("events.email_delivery.EmailMessage.send", side_effect=OSError):
            self.assertEqual(deliver_pending_emails(now), 0)
        job.refresh_from_db()
        self.assertEqual(job.status, EmailJob.Status.PENDING)
        self.assertEqual(bytes(job.encrypted_link), encrypted)

        self.assertEqual(deliver_pending_emails(now + timedelta(minutes=1)), 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(link, mail.outbox[0].body)
        self.assertEqual(mail.outbox[0].to, ["guest@example.org"])
        job.refresh_from_db()
        self.assertEqual(job.status, EmailJob.Status.SENT)
        self.assertIsNone(job.encrypted_link)
        self.assertEqual(registration_for_token(token), registration)

    def test_final_failure_removes_the_encrypted_copy(self):
        registration = Registration.objects.create(event=self.event)
        job = queue_personal_link(registration, "guest@example.org", self.origin)
        refusal = SMTPRecipientsRefused({job.recipient: (550, b"Rejected")})
        with patch("events.email_delivery.EmailMessage.send", side_effect=refusal):
            deliver_pending_emails(self.event.registration_deadline)
        job.refresh_from_db()
        self.assertEqual(job.status, EmailJob.Status.FAILED)
        self.assertIsNone(job.encrypted_link)

    def test_exhausted_retries_remove_the_encrypted_copy(self):
        registration = Registration.objects.create(event=self.event)
        job = queue_personal_link(registration, "guest@example.org", self.origin)
        now = self.event.registration_deadline
        with patch("events.email_delivery.EmailMessage.send", side_effect=OSError):
            for minutes in (0, 1, 6, 21):
                deliver_pending_emails(now + timedelta(minutes=minutes))
        job.refresh_from_db()
        self.assertEqual(job.status, EmailJob.Status.FAILED)
        self.assertIsNone(job.encrypted_link)

    def test_unreadable_copy_fails_without_sending(self):
        registration = Registration.objects.create(event=self.event)
        job = queue_personal_link(registration, "guest@example.org", self.origin)
        job.encrypted_link = b"invalid"
        job.save(update_fields=["encrypted_link"])
        self.assertEqual(deliver_pending_emails(self.event.registration_deadline), 0)
        job.refresh_from_db()
        self.assertEqual(job.status, EmailJob.Status.FAILED)
        self.assertIsNone(job.encrypted_link)

    def test_failed_queue_write_rolls_back_the_link(self):
        registration = Registration.objects.create(event=self.event)
        with patch.object(EmailJob.objects, "create", side_effect=ValueError):
            with self.assertRaises(ValueError):
                queue_personal_link(registration, "guest@example.org", self.origin)
        self.assertFalse(PersonalLink.objects.exists())

    def test_deleting_a_registration_removes_only_its_jobs(self):
        registration = Registration.objects.create(event=self.event)
        queue_personal_link(registration, "guest@example.org", self.origin)
        unrelated = EmailJob.objects.create(
            event=self.event, recipient="host@example.org", trigger="task_allocation"
        )
        registration.delete()
        self.assertEqual(EmailJob.objects.get(), unrelated)
        self.assertFalse(PersonalLink.objects.exists())
