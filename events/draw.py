from ortools.sat.python import cp_model


def assign_venues(
    group_sizes: dict[int, int], host_capacities: dict[int, int]
) -> dict[int, int]:
    """Return assigned group IDs mapped to host IDs for a fixed set of registrations."""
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

    model.maximize(
        sum(group_sizes[group_id] * choice for (group_id, _), choice in assigned.items())
    )
    solver = cp_model.CpSolver()
    if solver.solve(model) != cp_model.OPTIMAL:
        raise RuntimeError("Could not determine the maximum number of guests.")

    return {
        group_id: host_id
        for (group_id, host_id), choice in assigned.items()
        if solver.boolean_value(choice)
    }
