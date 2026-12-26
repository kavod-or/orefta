from random import Random
from unittest import TestCase
from unittest.mock import patch

from ortools.sat.python import cp_model

from .draw import DrawStatus, assign_venues, draw


class VenueAssignmentTests(TestCase):
    def test_group_cannot_split_across_two_hosts(self):
        result = draw({1: 4}, {10: 2, 20: 2}, offered_seats={}, requested_seats={})
        self.assertEqual(result.status, DrawStatus.OPTIMAL)
        self.assertEqual(result.venues, {})
        self.assertEqual(result.pending_venues, {1})
        self.assertEqual(result.pending_rides, set())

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


class RideAssignmentTests(TestCase):
    def test_three_passengers_cannot_split_between_two_cars(self):
        result = draw(
            {1: 3, 2: 1, 3: 1}, {10: 5},
            offered_seats={2: 2, 3: 2}, requested_seats={1: 3},
        )
        self.assertEqual(result.venues, {1: 10, 2: 10, 3: 10})
        self.assertEqual(result.rides, {})
        self.assertEqual(result.pending_venues, set())
        self.assertEqual(result.pending_rides, {1})

    def test_request_uses_one_car_with_enough_seats_at_the_same_host(self):
        result = draw(
            {1: 3, 2: 1, 3: 1}, {10: 4, 20: 1},
            offered_seats={2: 2, 3: 3}, requested_seats={1: 3},
        )
        self.assertEqual(result.rides, {1: 3})
        self.assertEqual(result.venues, {1: 10, 2: 20, 3: 10})

    def test_two_suitable_drivers_serve_the_request_only_once(self):
        result = draw(
            {1: 2, 2: 1, 3: 1}, {10: 4},
            offered_seats={2: 2, 3: 2}, requested_seats={1: 2},
        )
        self.assertIn(result.rides[1], {2, 3})

    def test_driver_and_passenger_at_different_hosts_cannot_share_a_ride(self):
        result = draw(
            {1: 1, 2: 1}, {10: 1, 20: 1},
            offered_seats={2: 1}, requested_seats={1: 1},
        )
        self.assertEqual(len(result.venues), 2)
        self.assertEqual(result.rides, {})

    def test_groups_without_a_venue_cannot_share_a_ride(self):
        result = draw(
            {1: 1, 2: 1}, {},
            offered_seats={2: 1}, requested_seats={1: 1},
        )
        self.assertEqual(result.status, DrawStatus.OPTIMAL)
        self.assertEqual(result.rides, {})
        self.assertEqual(result.pending_venues, {1, 2})
        self.assertEqual(result.pending_rides, {1})

    def test_only_requested_seats_count_for_a_partial_group_request(self):
        result = draw(
            {1: 3, 2: 1}, {10: 4},
            offered_seats={2: 1}, requested_seats={1: 1},
        )
        self.assertEqual(result.venues, {1: 10, 2: 10})
        self.assertEqual(result.rides, {1: 2})

    def test_driver_with_two_seats_takes_two_of_three_individuals(self):
        result = draw(
            {1: 1, 2: 1, 3: 1, 4: 1}, {10: 4},
            offered_seats={1: 2}, requested_seats={2: 1, 3: 1, 4: 1},
        )
        self.assertEqual(result.venues, {1: 10, 2: 10, 3: 10, 4: 10})
        self.assertEqual(len(result.rides), 2)
        self.assertEqual(set(result.rides.values()), {1})
        self.assertEqual(result.pending_rides, {2, 3, 4} - result.rides.keys())

    def test_shared_car_counts_requested_seats_across_groups(self):
        result = draw(
            {1: 1, 2: 4, 3: 1, 4: 2}, {10: 8},
            offered_seats={1: 3}, requested_seats={2: 2, 3: 1, 4: 2},
        )
        self.assertIn(3, result.rides)
        self.assertEqual(len(result.rides), 2)
        self.assertEqual(set(result.rides.values()), {1})

    def test_each_driver_has_a_separate_seat_limit(self):
        result = draw(
            {1: 1, 2: 1, 3: 1, 4: 1, 5: 1, 6: 1}, {10: 6},
            offered_seats={1: 1, 2: 2}, requested_seats={3: 1, 4: 1, 5: 1, 6: 1},
        )
        self.assertCountEqual(result.rides.values(), [1, 2, 2])


class DrawPriorityTests(TestCase):
    def test_guest_count_takes_priority_over_a_ride(self):
        result = draw(
            {1: 3, 2: 1, 3: 1}, {10: 3},
            offered_seats={2: 1}, requested_seats={3: 1},
        )
        self.assertEqual(result.venues, {1: 10})
        self.assertEqual(result.rides, {})
        self.assertEqual(result.pending_venues, {2, 3})
        self.assertEqual(result.pending_rides, {3})

    def test_more_passengers_take_priority_over_more_requests(self):
        result = draw(
            {1: 1, 2: 4, 3: 1, 4: 1}, {10: 7},
            offered_seats={1: 4}, requested_seats={2: 4, 3: 1, 4: 1},
        )
        self.assertEqual(result.venues, {1: 10, 2: 10, 3: 10, 4: 10})
        self.assertEqual(result.rides, {2: 1})
        self.assertEqual(result.pending_rides, {3, 4})

    def test_ride_takes_priority_over_using_both_hosts(self):
        result = draw(
            {1: 1, 2: 1}, {10: 2, 20: 2},
            offered_seats={1: 1}, requested_seats={2: 1},
        )
        self.assertEqual(result.rides, {2: 1})
        self.assertEqual(result.venues[1], result.venues[2])

    def test_use_more_hosts_when_guest_and_passenger_counts_are_equal(self):
        result = draw(
            {1: 1, 2: 1, 3: 1}, {10: 3, 20: 3},
            offered_seats={1: 1}, requested_seats={2: 1},
        )
        self.assertEqual(result.rides, {2: 1})
        self.assertEqual(result.venues[1], result.venues[2])
        self.assertNotEqual(result.venues[1], result.venues[3])

    def test_independent_guests_use_both_hosts(self):
        assignments = assign_venues({1: 1, 2: 1}, {10: 2, 20: 2})
        self.assertCountEqual(assignments.values(), [10, 20])


class DrawLotTests(TestCase):
    def test_either_equally_suitable_host_can_receive_the_guest(self):
        hosts = []
        for seed in (0, 1):
            result = draw(
                {1: 1}, {10: 2, 20: 2},
                offered_seats={}, requested_seats={}, rng=Random(seed),
            )
            hosts.append(result.venues[1])
        self.assertCountEqual(hosts, [10, 20])

    def test_either_equally_suitable_driver_can_take_the_passenger(self):
        drivers = []
        for seed in (0, 1):
            result = draw(
                {1: 1, 2: 1, 3: 1}, {10: 3},
                offered_seats={1: 1, 2: 1}, requested_seats={3: 1}, rng=Random(seed),
            )
            drivers.append(result.rides[3])
        self.assertCountEqual(drivers, [1, 2])

    def test_draw_preserves_all_three_maxima(self):
        for seed in range(10):
            with self.subTest(seed=seed):
                result = draw(
                    {1: 1, 2: 1, 3: 1, 4: 1}, {10: 3, 20: 3},
                    offered_seats={1: 1}, requested_seats={2: 1, 3: 1}, rng=Random(seed),
                )
                self.assertEqual(len(result.venues), 4)
                self.assertEqual(len(result.rides), 1)
                self.assertEqual(set(result.venues.values()), {10, 20})


class DrawStatusTests(TestCase):
    def test_interruption_without_a_solution_keeps_every_request_pending(self):
        with patch.object(cp_model.CpSolver, "solve", return_value=cp_model.UNKNOWN):
            result = draw(
                {1: 1, 2: 1}, {10: 2},
                offered_seats={1: 1}, requested_seats={2: 1},
            )
        self.assertEqual(result.status, DrawStatus.NO_SOLUTION)
        self.assertEqual(result.venues, {})
        self.assertEqual(result.rides, {})
        self.assertEqual(result.pending_venues, {1, 2})
        self.assertEqual(result.pending_rides, {2})

    def test_feasible_solution_stops_optimization_without_claiming_optimality(self):
        solve = cp_model.CpSolver.solve

        def interrupted(solver, model):
            solve(solver, model)
            return cp_model.FEASIBLE

        with patch.object(
            cp_model.CpSolver, "solve", autospec=True, side_effect=interrupted
        ) as solve_mock:
            result = draw({1: 1}, {10: 1}, offered_seats={}, requested_seats={})
        solve_mock.assert_called_once()
        self.assertEqual(result.status, DrawStatus.FEASIBLE)
        self.assertEqual(result.venues, {1: 10})
        self.assertEqual(result.pending_venues, set())

    def test_interruption_during_lottery_keeps_previous_solution(self):
        solve = cp_model.CpSolver.solve
        outcomes = iter([cp_model.OPTIMAL] * 3 + [cp_model.UNKNOWN])

        def interrupted(solver, model):
            if next(outcomes) == cp_model.UNKNOWN:
                return cp_model.UNKNOWN
            return solve(solver, model)

        with patch.object(cp_model.CpSolver, "solve", interrupted):
            result = draw(
                {1: 1, 2: 1}, {10: 2},
                offered_seats={1: 1}, requested_seats={2: 1},
            )
        self.assertEqual(result.status, DrawStatus.FEASIBLE)
        self.assertEqual(result.venues, {1: 10, 2: 10})
        self.assertEqual(result.rides, {2: 1})
        self.assertEqual(result.pending_rides, set())

    def test_venue_only_api_rejects_an_incomplete_calculation(self):
        with patch.object(cp_model.CpSolver, "solve", return_value=cp_model.UNKNOWN):
            with self.assertRaises(RuntimeError):
                assign_venues({1: 1}, {10: 1})
