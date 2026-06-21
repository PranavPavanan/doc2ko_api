from __future__ import annotations

from collections import defaultdict

from .models import Ticket


def pregroup_by_correct_ko(
    tickets: list[Ticket],
) -> tuple[list[Ticket], dict[str, list[Ticket]]]:
    grouped_candidates: dict[str, list[Ticket]] = defaultdict(list)
    ungrouped: list[Ticket] = []

    for ticket in tickets:
        ko = (ticket.correct_ko or "").strip()
        if ko:
            grouped_candidates[ko].append(ticket)
        else:
            ungrouped.append(ticket)

    ko_groups: dict[str, list[Ticket]] = {}
    for ko_label, ko_tickets in grouped_candidates.items():
        if len(ko_tickets) >= 2:
            ko_groups[ko_label] = ko_tickets
        else:
            ungrouped.extend(ko_tickets)

    return ungrouped, ko_groups
