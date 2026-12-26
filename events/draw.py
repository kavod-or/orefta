from dataclasses import dataclass
from enum import StrEnum
from random import Random

from ortools.sat.python import cp_model


class DrawStatus(StrEnum):
    OPTIMAL = "optimal"
    FEASIBLE = "feasible"
    NO_SOLUTION = "no_solution"


@dataclass
class DrawResult:
    status: DrawStatus
    venues: dict[int, int]
    rides: dict[int, int]
    pending_venues: set[int]
    pending_rides: set[int]


def assign_venues(
    group_sizes: dict[int, int], host_capacities: dict[int, int]
) -> dict[int, int]:
    """Return assigned group IDs mapped to host IDs for a fixed set of registrations."""
    result = draw(group_sizes, host_capacities, offered_seats={}, requested_seats={})
    if result.status != DrawStatus.OPTIMAL:
        raise RuntimeError("Could not determine an optimal venue assignment.")
    return result.venues


def draw(
    group_sizes: dict[int, int],
    host_capacities: dict[int, int],
    *,
    offered_seats: dict[int, int],
    requested_seats: dict[int, int],
    rng: Random | None = None,
) -> DrawResult:
    """Return assignments and pending group IDs for the best available solution.

    Only OPTIMAL confirms that every pass, including the lottery, finished.
    NO_SOLUTION means the solver stopped before finding a valid assignment.
    """
    if not group_sizes or not host_capacities:
        return DrawResult(
            status=DrawStatus.OPTIMAL,
            venues={},
            rides={},
            pending_venues=set(group_sizes),
            pending_rides=set(requested_seats),
        )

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
    occupied_hosts = []
    for host_id, capacity in host_capacities.items():
        occupied = model.new_bool_var(f"occupied_{host_id}")
        assignments = [assigned[group_id, host_id] for group_id in group_sizes]
        model.add_max_equality(occupied, assignments)
        occupied_hosts.append(occupied)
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

    guest_count = sum(
        group_sizes[group_id] * choice for (group_id, _), choice in assigned.items()
    )
    passenger_count = sum(
        requested_seats[passenger] * ride for (passenger, _), ride in rides.items()
    )
    host_count = sum(occupied_hosts)

    # Each lower priority must keep the proven maxima of all higher priorities.
    objectives = [guest_count]
    if rides:
        objectives.append(passenger_count)
    objectives.append(host_count)

    # Only allocations preserving all three maxima can compete in the draw.
    choices = [*assigned.values(), *rides.values()]
    (rng or Random()).shuffle(choices)
    objectives.append(sum(rank * choice for rank, choice in enumerate(choices, start=1)))

    status = DrawStatus.NO_SOLUTION
    solution = None
    for objective in objectives:
        model.maximize(objective)
        solver = cp_model.CpSolver()
        outcome = solver.solve(model)
        if outcome == cp_model.UNKNOWN:
            # An interrupted later pass can still use the last valid assignment.
            break
        if outcome not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            raise RuntimeError(f"Draw failed: {solver.status_name(outcome)}")
        solution = solver
        status = DrawStatus.FEASIBLE
        if outcome == cp_model.FEASIBLE:
            break
        model.add(objective == solver.value(objective))
    else:
        status = DrawStatus.OPTIMAL

    venues = {}
    assigned_rides = {}
    if solution is not None:
        venues = {
            group_id: host_id
            for (group_id, host_id), choice in assigned.items()
            if solution.boolean_value(choice)
        }
        assigned_rides = {
            passenger: driver
            for (passenger, driver), ride in rides.items()
            if solution.boolean_value(ride)
        }
    return DrawResult(
        status=status,
        venues=venues,
        rides=assigned_rides,
        pending_venues=group_sizes.keys() - venues.keys(),
        pending_rides=requested_seats.keys() - assigned_rides.keys(),
    )
