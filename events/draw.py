from dataclasses import dataclass

from ortools.sat.python import cp_model


@dataclass
class DrawResult:
    venues: dict[int, int]
    rides: dict[int, int]


def assign_venues(
    group_sizes: dict[int, int], host_capacities: dict[int, int]
) -> dict[int, int]:
    """Return assigned group IDs mapped to host IDs for a fixed set of registrations."""
    return draw(group_sizes, host_capacities, offered_seats={}, requested_seats={}).venues


def draw(
    group_sizes: dict[int, int],
    host_capacities: dict[int, int],
    *,
    offered_seats: dict[int, int],
    requested_seats: dict[int, int],
) -> DrawResult:
    """Map group IDs to hosts and requesting group IDs to drivers."""
    model = cp_model.CpModel()
    assigned = {
        (group_id, host_id): model.new_bool_var(f"group_{group_id}_host_{host_id}")
        for group_id in group_sizes
        for host_id in host_capacities
    }

    for group_id in group_sizes:
        model.add_at_most_one(assigned[group_id, host_id] for host_id in host_capacities)

    # Registration accepts capacities larger than the solver's integer range.
    total_guests = sum(group_sizes.values())
    for host_id, capacity in host_capacities.items():
        guests = sum(
            size * assigned[group_id, host_id] for group_id, size in group_sizes.items()
        )
        model.add(guests <= min(capacity, total_guests))

    rides = {}
    seats_by_driver = {driver: [] for driver in offered_seats}
    for passenger, needed in requested_seats.items():
        choices = []
        for driver, available in offered_seats.items():
            if available < needed:
                continue
            ride = model.new_bool_var(f"ride_{passenger}_{driver}")
            rides[passenger, driver] = ride
            choices.append(ride)
            seats_by_driver[driver].append(needed * ride)

            # A selected driver must follow the passenger group's host assignment.
            for host in host_capacities:
                same_host = assigned[passenger, host] == assigned[driver, host]
                model.add(same_host).only_enforce_if(ride)
        # A group has at most one host, so this also limits it to one car.
        venues = sum(assigned[passenger, host] for host in host_capacities)
        model.add(sum(choices) <= venues)

    for driver, available in offered_seats.items():
        model.add(sum(seats_by_driver[driver]) <= available)

    solver = cp_model.CpSolver()
    guest_count = sum(
        group_sizes[group_id] * choice for (group_id, _), choice in assigned.items()
    )
    model.maximize(guest_count)
    if solver.solve(model) != cp_model.OPTIMAL:
        raise RuntimeError("Could not determine the maximum number of guests.")

    if rides:
        model.add(guest_count == solver.value(guest_count))
        passenger_count = sum(
            requested_seats[passenger] * ride for (passenger, _), ride in rides.items()
        )
        model.maximize(passenger_count)
        if solver.solve(model) != cp_model.OPTIMAL:
            raise RuntimeError("Could not determine the maximum number of passengers.")

    return DrawResult(
        venues={
            group_id: host_id
            for (group_id, host_id), choice in assigned.items()
            if solver.boolean_value(choice)
        },
        rides={
            passenger: driver
            for (passenger, driver), ride in rides.items()
            if solver.boolean_value(ride)
        },
    )
