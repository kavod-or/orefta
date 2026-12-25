from django.test import SimpleTestCase
from django.urls import reverse


class HomePageTests(SimpleTestCase):
    def test_home_page_is_german_for_an_english_browser(self):
        response = self.client.get(reverse("home"), headers={"Accept-Language": "en-US"})

        self.assertContains(response, '<html lang="de">')
        self.assertContains(response, "Willkommen bei Orefta.")
