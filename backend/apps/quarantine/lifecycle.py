"""Cycle de vie d'un suivi sanitaire : en cours, à régulariser, prolongé, terminé.

La date de fin (`expected_end_on`) est fixée à l'ouverture selon le protocole de
la maladie et repoussée en cas de prolongation : c'est elle, et non une durée
codée en dur, qui dit si un suivi est échu.
"""

from __future__ import annotations

from django.db.models import Q

from .models import QuarantineStatus

OPEN_STATUSES = (QuarantineStatus.ACTIVE, QuarantineStatus.EXTENDED)
CLOSED_STATUSES = (
    QuarantineStatus.COMPLETED,
    QuarantineStatus.BROKEN,
    QuarantineStatus.CANCELLED,
)

# Alertes « check-in manqué » (opérationnelles, jamais médicales) :
# companion.detect_missed_checkins (MISS-<id>-<date>) et l'ancien
# quarantine.detect_missed_checks.
MISSED_CHECKIN_ALERT_PREFIX = "MISS-"
LEGACY_MISSED_CHECK_ALERT_CODE = "quarantine_missed_check"
# Les anciennes alertes portent un statut en majuscules (cf. normalize_alert_case).
UNRESOLVED_ALERT_STATUSES = ("open", "ack", "investigating", "OPEN", "ACK", "INVESTIGATING")

TABS = ("en_cours", "a_regulariser", "prolonges", "termines", "tous")


def in_progress_q(today) -> Q:
    """Suivi ouvert dont la date de fin n'est pas dépassée."""
    return Q(status__in=OPEN_STATUSES, expected_end_on__gte=today)


def overdue_q(today) -> Q:
    """Suivi toujours ouvert après sa date de fin : à clôturer ou à revoir."""
    return Q(status__in=OPEN_STATUSES, expected_end_on__lt=today)


def tab_q(tab: str, today) -> Q:
    if tab == "a_regulariser":
        return overdue_q(today)
    if tab == "prolonges":
        return Q(status=QuarantineStatus.EXTENDED, expected_end_on__gte=today)
    if tab == "termines":
        return Q(status__in=CLOSED_STATUSES)
    if tab == "tous":
        return Q()
    return in_progress_q(today)


def missed_checkin_q(cutoff) -> Q:
    """Aucun check-in depuis la date `cutoff` (un suivi qui vient de débuter n'est
    pas « manqué »). Requiert l'annotation `last_check_date`."""
    return Q(last_check_date__lt=cutoff) | Q(
        last_check_date__isnull=True,
        started_on__lt=cutoff,
    )


REVIEW_REASON_LABELS = {
    "critical_symptom_present": "symptôme critique déclaré",
    "positive_lab_result": "résultat de laboratoire positif",
}


def review_reason_label(reason: str) -> str:
    """Motif lisible d'une revue sanitaire (clôture automatique bloquée)."""
    if reason.startswith("too_many_missed_"):
        return f"{reason.rsplit('_', 1)[-1]} check-ins manqués"
    return REVIEW_REASON_LABELS.get(reason, reason)
