from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from security.models import SecurityKey


class HomePageTests(SimpleTestCase):
    def test_home_page_is_german_for_an_english_browser(self):
        response = self.client.get(reverse("home"), headers={"Accept-Language": "en-US"})

        self.assertContains(response, '<html lang="de">')
        self.assertContains(response, "Willkommen bei Orefta.")


class AdminAccessTests(TestCase):
    def test_anonymous_visitor_is_redirected_to_login(self):
        self.assertRedirects(
            self.client.get("/admin/"),
            "/admin/login/?next=/admin/",
        )

    def test_participant_cannot_access_admin_directly(self):
        participant = get_user_model().objects.create_user(username="participant")
        self.client.force_login(participant)
        self.assertRedirects(
            self.client.get("/admin/"),
            "/admin/login/?next=/admin/",
        )

    def test_inactive_staff_cannot_access_admin(self):
        staff = get_user_model().objects.create_user(
            username="inactive", is_staff=True, is_active=False
        )
        self.client.force_login(staff)
        self.assertRedirects(
            self.client.get("/admin/"),
            "/admin/login/?next=/admin/",
        )

    def test_password_alone_does_not_grant_admin_access(self):
        staff = get_user_model().objects.create_user(username="organizer", is_staff=True)
        self.client.force_login(staff)
        response = self.client.get("/admin/", follow=True, HTTP_HOST="localhost:8000")
        self.assertEqual(response.request["PATH_INFO"], "/admin/security-key/")
        self.assertContains(response, "Einmaliger Registrierungscode")

    def test_verified_staff_can_enter_admin_but_cannot_manage_users_or_groups(self):
        staff = get_user_model().objects.create_user(username="organizer", is_staff=True)
        self.client.force_login(staff)
        key = SecurityKey.objects.create(
            user=staff, credential_id=b"test", public_key=b"test", sign_count=0
        )
        session = self.client.session
        session["verified_key_id"] = key.pk
        session.save()
        self.assertEqual(self.client.get("/admin/").status_code, 200)
        for url in ("/admin/auth/user/", "/admin/auth/group/"):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)
