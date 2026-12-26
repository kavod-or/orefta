from collections import defaultdict


def group_letters(number):
    letters = ""
    while number:
        number, index = divmod(number - 1, 26)
        letters = chr(ord("A") + index) + letters
    return letters


def assign_identifiers(assignments, member_model, person_model):
    """Number a new allocation in registration order, including during data migration."""
    assigned = list(
        assignments.filter(host__isnull=False).select_related("group")
        .order_by("group__registration_id")
    )
    if not assigned:
        return

    members = defaultdict(list)
    registration_ids = [row.group.registration_id for row in assigned]
    for registration_id, member_id in (
        member_model.objects.using(assignments.db).filter(guest__registration_id__in=registration_ids)
        .order_by("pk").values_list("guest__registration_id", "pk")
    ):
        members[registration_id].append(member_id)

    guests = defaultdict(int)
    groups = defaultdict(int)
    people = []
    for row in assigned:
        if row.group.group_size == 1:
            guests[row.host_id] += 1
            row.identifier = str(guests[row.host_id])
            continue

        member_ids = members[row.group.registration_id]
        if len(member_ids) + 1 != row.group.group_size:
            raise RuntimeError("Group membership differs from the frozen registration.")
        groups[row.host_id] += 1
        row.identifier = group_letters(groups[row.host_id])
        people.append(person_model(assignment=row, number=1))
        for number, member_id in enumerate(member_ids, start=2):
            people.append(person_model(assignment=row, member_id=member_id, number=number))

    assignments.bulk_update(assigned, ["identifier"])
    person_model.objects.using(assignments.db).bulk_create(people)
