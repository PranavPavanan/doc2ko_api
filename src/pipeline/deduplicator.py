from __future__ import annotations

from .models import Ticket


def _ticket_rank(ticket: Ticket) -> tuple[int, int]:
    """Higher rank wins when duplicate incident IDs are encountered."""
    has_correct_ko = 1 if (ticket.correct_ko or "").strip() else 0
    text_len = len(ticket.ticket_text.strip())
    return has_correct_ko, text_len


def dedup_tickets(tickets: list[Ticket]) -> list[Ticket]:
    # Keep the first-seen incident order but retain the best row per ID.
    first_seen_order: list[str] = []
    best_by_incident: dict[str, Ticket] = {}

    for ticket in tickets:
        incident_id = ticket.incident_id.strip()
        if not ticket.ticket_text.strip():
            continue

        if incident_id not in best_by_incident:
            first_seen_order.append(incident_id)
            best_by_incident[incident_id] = ticket
            continue

        if _ticket_rank(ticket) > _ticket_rank(best_by_incident[incident_id]):
            best_by_incident[incident_id] = ticket

    deduped = [best_by_incident[incident_id] for incident_id in first_seen_order]

    return deduped
