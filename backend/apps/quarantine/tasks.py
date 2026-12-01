"""Tâches Celery du module quarantaine."""

from __future__ import annotations

from datetime import timedelta

from celery import shared_task
from django.utils import timezone

from apps.surveillance.services import trigger_alert

from .models import QuarantineRecord


@shared_task(name="quarantine.send_daily_reminders")
def send_daily_reminders():
    """Alias historique → `companion.send_daily_checkin_reminders`.

    L'ancienne version envoyait un SMS par dossier de quarantaine, sans
    consentement ni idempotence (doublon avec le rappel companion si une
    ancienne PeriodicTask pointe encore ici). La délégation garantit un seul
    rappel par voyageur et par jour, sous la garde anti SMS pumping.
    """
    from apps.companion.tasks import send_daily_checkin_reminders

    return send_daily_checkin_reminders.run()


@shared_task(name="quarantine.detect_missed_checks")
def detect_missed_checks(grace_hours: int = 36):
    """Alerte si un voyageur en cours de suivi n'a pas fait son check quotidien.

    Ni pour un suivi échu (date de fin dépassée), ni en double : une seule
    alerte non résolue par dossier.
    """
    from apps.surveillance.models import HealthAlert

    from .lifecycle import (
        LEGACY_MISSED_CHECK_ALERT_CODE,
        UNRESOLVED_ALERT_STATUSES,
        in_progress_q,
    )

    today = timezone.now().date()
    threshold = today - timedelta(days=1)
    qs = QuarantineRecord.objects.filter(in_progress_q(today)).select_related("traveler")
    raised = 0
    for qr in qs.iterator(chunk_size=500):
        last_check = qr.daily_checks.order_by("-check_date").first()
        if last_check is not None and last_check.check_date >= threshold:
            continue
        if last_check is None and qr.started_on >= threshold:
            continue
        if HealthAlert.objects.filter(
            code=LEGACY_MISSED_CHECK_ALERT_CODE,
            target_id=str(qr.pk),
            status__in=UNRESOLVED_ALERT_STATUSES,
        ).exists():
            continue
        trigger_alert(
            code=LEGACY_MISSED_CHECK_ALERT_CODE,
            title=f"Suivi manqué - {qr.traveler.public_id}",
            description=f"Aucun check depuis {grace_hours}h pour la quarantaine {qr.uuid}.",
            severity="medium",
            disease=qr.disease,
            target=qr,
        )
        raised += 1
    return {"alerts_raised": raised}


@shared_task(name="quarantine.auto_close_completed")
def auto_close_completed():
    """Alias historique → `medical.auto_close_completed_followups`.

    L'ancienne version clôturait tout suivi échu sans regarder les symptômes
    critiques ni les résultats de laboratoire : un dossier non résolu doit au
    contraire partir en revue sanitaire.
    """
    from apps.medical.tasks import auto_close_completed_followups

    return auto_close_completed_followups.run()
