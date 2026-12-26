from unittest import TestCase

from .draw import assign_venues


class VenueAssignmentTests(TestCase):
    def test_group_cannot_split_across_two_hosts(self):
        self.assertEqual(assign_venues({1: 4}, {10: 2, 20: 2}), {})

    def test_group_fills_one_host_even_with_another_host_available(self):
        self.assertEqual(assign_venues({1: 4}, {10: 2, 20: 4}), {1: 20})

    def test_groups_share_capacity_and_count_people(self):
        assignments = assign_venues({1: 3, 2: 2, 3: 1}, {10: 4})
        self.assertEqual(assignments, {1: 10, 3: 10})

    def test_large_capacity_accepts_all_groups(self):
        self.assertEqual(assign_venues({1: 3, 2: 1}, {10: 10**30}), {1: 10, 2: 10})

    def test_empty_inputs(self):
        self.assertEqual(assign_venues({}, {10: 2}), {})
        self.assertEqual(assign_venues({1: 2}, {}), {})
