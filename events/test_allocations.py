from datetime import timedelta
from unittest.mock import patch

from django.db import DatabaseError
from django.test import TestCase

from .allocations import apply_draw
from .draw import DrawResult, DrawStatus
from .models import (
    Allocation, AssignedPerson, CompletedDeadline, GroupAssignment, GroupMember, GuestRegistration,
    HostRegistration, Registration, Travel,
)
from .test_worker import create_event
from .worker import complete_deadline, due_deadlines


class AllocationTests(TestCase):
    def setUp(self):
        self.event = create_event()
        self.cutoff = self.event.registration_deadline

    def register(self):
        return Registration.objects.create(
            event=self.event, email_confirmed_at=self.cutoff - timedelta(seconds=1),
        )

    def group(self, size=1, travel=Travel.INDEPENDENT, seats=None):
        guest = GuestRegistration.objects.create(
            registration=self.register(), travel=travel, seats=seats,
        )
        for _ in range(size - 1):
            GroupMember.objects.create(guest=guest, first_name="Ada", last_name="Meyer")
        return guest.registration

    def close_registration(self):
        deadline, = due_deadlines([self.event], self.cutoff)
        complete_deadline(deadline)
        return CompletedDeadline.objects.get(event=self.event)

    def test_shortage_keeps_assigned_group_and_both_kinds_of_pending_cases(self):
        host = HostRegistration.objects.create(registration=self.register(), capacity=3)
        group = self.group(size=3)
        driver = self.group(travel=Travel.OFFER, seats=1)
        passenger = self.group(travel=Travel.REQUEST, seats=1)
        deadline = self.close_registration()
        host.capacity = 5
        host.save()

        apply_draw(deadline)
        assignments = Allocation.objects.get(deadline=deadline).assignments
        self.assertEqual(assignments.count(), 3)
        assigned = assignments.get(group__registration=group)
        self.assertEqual(assigned.host.registration, host.registration)
        self.assertCountEqual(
            assignments.pending_venues().values_list("group__registration_id", flat=True),
            [driver.pk, passenger.pk],
        )
        self.assertEqual(assignments.pending_rides().get().group.registration, passenger)
        self.assertEqual(assigned.identifier, "A")
        self.assertFalse(assignments.pending_venues().exclude(identifier=None).exists())
        self.assertFalse(AssignedPerson.objects.filter(assignment__host=None).exists())

    def test_guest_and_group_sequences_start_independently_for_each_host(self):
        first = HostRegistration.objects.create(registration=self.register(), capacity=6)
        second = HostRegistration.objects.create(registration=self.register(), capacity=3)
        guests = [self.group(), self.group(size=2), self.group(), self.group(size=2)]
        other = [self.group(size=2), self.group()]
        deadline = self.close_registration()
        frozen = dict(deadline.frozenregistration_set.values_list("registration_id", "pk"))
        venues = {frozen[guest.pk]: frozen[first.registration_id] for guest in guests}
        venues.update({frozen[guest.pk]: frozen[second.registration_id] for guest in other})
        result = DrawResult(DrawStatus.OPTIMAL, venues, {}, set(), set())
        with patch("events.allocations.draw", return_value=result):
            apply_draw(deadline)

        assignments = Allocation.objects.get(deadline=deadline).assignments
        identifiers = dict(assignments.values_list("group__registration_id", "identifier"))
        self.assertEqual([identifiers[g.pk] for g in guests], ["1", "A", "2", "B"])
        self.assertEqual([identifiers[g.pk] for g in other], ["A", "1"])

    def test_group_letters_continue_after_z(self):
        HostRegistration.objects.create(registration=self.register(), capacity=54)
        for _ in range(27):
            self.group(size=2)
        allocation = apply_draw(self.close_registration())
        identifiers = allocation.assignments.order_by("group__registration_id").values_list(
            "identifier", flat=True,
        )
        self.assertEqual(list(identifiers)[-3:], ["Y", "Z", "AA"])

    def test_person_numbers_survive_reload_and_removal_of_an_earlier_member(self):
        HostRegistration.objects.create(registration=self.register(), capacity=3)
        group = self.group(size=3)
        first, second = group.guestregistration.members.order_by("pk")
        deadline = self.close_registration()
        apply_draw(deadline)
        assignment = GroupAssignment.objects.get()
        self.assertEqual(
            list(assignment.people.order_by("number").values_list("number", "member_id")),
            [(1, None), (2, first.pk), (3, second.pk)],
        )
        first.delete()
        reloaded = apply_draw(deadline).assignments.get()
        self.assertEqual(reloaded.identifier, "A")
        self.assertEqual(reloaded.people.get(member=second).number, 3)

    def test_identifier_failure_rolls_back_allocation(self):
        HostRegistration.objects.create(registration=self.register(), capacity=2)
        self.group(size=2)
        deadline = self.close_registration()
        with patch("events.allocations.assign_identifiers", side_effect=DatabaseError):
            with self.assertRaises(DatabaseError):
                apply_draw(deadline)
        self.assertFalse(Allocation.objects.exists())
        self.assertFalse(GroupAssignment.objects.exists())
        self.assertEqual(apply_draw(deadline).assignments.get().identifier, "A")

    def test_ride_and_pending_requests_share_the_same_venue(self):
        host = HostRegistration.objects.create(registration=self.register(), capacity=7)
        driver = self.group(travel=Travel.OFFER, seats=4)
        group = self.group(size=4, travel=Travel.REQUEST, seats=4)
        first = self.group(travel=Travel.REQUEST, seats=1)
        second = self.group(travel=Travel.REQUEST, seats=1)

        assignments = apply_draw(self.close_registration()).assignments
        self.assertEqual(assignments.filter(host__registration=host.registration).count(), 4)
        self.assertEqual(assignments.get(group__registration=group).driver.registration, driver)
        self.assertCountEqual(
            assignments.pending_rides().values_list("group__registration_id", flat=True),
            [first.pk, second.pk],
        )
        self.assertFalse(assignments.pending_venues().exists())

    def test_empty_draw_is_saved_once(self):
        deadline = self.close_registration()
        allocation = apply_draw(deadline)
        self.assertFalse(allocation.assignments.exists())
        with patch("events.allocations.draw") as draw:
            self.assertEqual(apply_draw(deadline), allocation)
            draw.assert_not_called()

    def test_interrupted_draw_saves_nothing_and_can_retry(self):
        host = HostRegistration.objects.create(registration=self.register(), capacity=1)
        group = self.group()
        deadline = self.close_registration()
        frozen = deadline.frozenregistration_set
        group_id = frozen.get(registration=group).pk
        host_id = frozen.get(registration=host.registration).pk
        for status in (DrawStatus.FEASIBLE, DrawStatus.NO_SOLUTION):
            venues = {group_id: host_id} if status == DrawStatus.FEASIBLE else {}
            result = DrawResult(status, venues, {}, {group_id} - venues.keys(), set())
            with self.subTest(status=status), patch("events.allocations.draw", return_value=result):
                with self.assertRaisesRegex(RuntimeError, "Draw interrupted"):
                    apply_draw(deadline)
                self.assertFalse(Allocation.objects.exists())
                self.assertFalse(GroupAssignment.objects.exists())

        self.assertEqual(apply_draw(deadline).assignments.get().host_id, host_id)

    def test_failure_after_writing_assignments_rolls_back_the_entire_result(self):
        self.group()
        deadline = self.close_registration()
        insert = GroupAssignment.objects.bulk_create

        def fail_after_insert(rows):
            insert(rows)
            raise DatabaseError

        with patch.object(GroupAssignment.objects, "bulk_create", side_effect=fail_after_insert):
            with self.assertRaises(DatabaseError):
                apply_draw(deadline)
        self.assertFalse(Allocation.objects.exists())
        self.assertFalse(GroupAssignment.objects.exists())
        self.assertEqual(apply_draw(deadline).assignments.pending_venues().count(), 1)
