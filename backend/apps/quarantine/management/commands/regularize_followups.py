"""Régularise les suivis échus et les alertes de check-in devenues obsolètes.

Simulation par défaut : rien n'est modifié, un bilan est affiché.

    python manage.py regularize_followups              # simulation
    python manage.py regularize_followups --apply      # demande « APPLIQUER »
    python manage.py regularize_followups --apply --confirm APPLIQUER

Application (idempotente, rejouable) :
  - suivi ouvert dont la date de fin est atteinte : clôturé s'il remplit les
    règles de clôture du protocole de sa maladie, sinon orienté vers une revue
    sanitaire et laissé ouvert. Aucun message au voyageur.
  - alertes « check-in manqué » non résolues (MISS-…, quarantine_missed_check) :
    résolues si le suivi n'est plus en cours, et seule la plus récente est gardée
    pour un suivi en cours.
Aucune donnée n'est supprimée ; les autres alertes (médicales, arrivée depuis un
pays à risque…) ne sont jamais modifiées.
"""

from __future__ import annotations

from collections import Counter

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.quarantine.lifecycle import (
    LEGACY_MISSED_CHECK_ALERT_CODE,
    MISSED_CHECKIN_ALERT_PREFIX,
    OPEN_STATUSES,
    UNRESOLVED_ALERT_STATUSES,
    in_progress_q,
)
from apps.quarantine.models import QuarantineRecord

CONFIRMATION_WORD = "APPLIQUER"
RESOLVED_REASONS = {
    "followup_ended": "suivi terminé ou échu : plus de check-in attendu",
    "superseded": "remplacée par une alerte plus récente pour le même suivi",
}


def _checkin_alerts():
    from apps.surveillance.models import HealthAlert

    return HealthAlert.objects.filter(status__in=UNRESOLVED_ALERT_STATUSES).filter(
        Q(code__startswith=MISSED_CHECKIN_ALERT_PREFIX) | Q(code=LEGACY_MISSED_CHECK_ALERT_CODE),
    )


def _obsolete_alerts(today) -> dict[int, str]:
    """{id d'alerte: motif} des alertes de check-in à résoudre."""
    ongoing = QuarantineRecord.objects.filter(in_progress_q(today))
    ongoing_travelers = {str(pk) for pk in ongoing.values_list("traveler_id", flat=True)}
    ongoing_records = {str(pk) for pk in ongoing.values_list("pk", flat=True)}
    plan: dict[int, str] = {}
    seen: set[tuple[str, str]] = set()
    rows = (
        _checkin_alerts()
        .order_by("target_id", "-created_at", "-pk")
        .values_list(
            "pk",
            "code",
            "target_id",
        )
    )
    for pk, code, target in rows.iterator(chunk_size=5000):
        legacy = code == LEGACY_MISSED_CHECK_ALERT_CODE
        still_followed = target in (ongoing_records if legacy else ongoing_travelers)
        key = ("record" if legacy else "traveler", target or "")
        if not still_followed:
            plan[pk] = "followup_ended"
        elif key in seen:
            plan[pk] = "superseded"
        seen.add(key)
    return plan


def _snapshot(today) -> dict[str, int]:
    from apps.medical.models import FollowUpAction
    from apps.surveillance.models import HealthAlert

    due = QuarantineRecord.objects.filter(status__in=OPEN_STATUSES, expected_end_on__lte=today)
    reviewed = (
        FollowUpAction.objects.filter(
            followup_case__in=due,
            metadata__kind="closure_blocked",
        )
        .values("followup_case")
        .distinct()
    )
    unresolved = HealthAlert.objects.filter(status__in=UNRESOLVED_ALERT_STATUSES)
    return {
        "suivis ouverts à échéance": due.count(),
        "  voyageurs concernés": due.values("traveler").distinct().count(),
        "  dont déjà en revue sanitaire": reviewed.count(),
        "voyageurs en cours de suivi": QuarantineRecord.objects.filter(in_progress_q(today))
        .values("traveler")
        .distinct()
        .count(),
        "alertes non résolues (toutes)": unresolved.count(),
        "  dont check-in manqué": _checkin_alerts().count(),
    }


class Command(BaseCommand):
    help = (
        "Régularise les suivis échus et les alertes de check-in obsolètes "
        "(simulation par défaut)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Appliquer les changements (sinon simple simulation).",
        )
        parser.add_argument(
            "--confirm",
            default="",
            help=f"Confirmation non interactive : --confirm {CONFIRMATION_WORD}",
        )

    def handle(self, *args, **opts):
        from apps.medical.tasks import _can_close, _get_protocol

        today = timezone.localdate()
        before = _snapshot(today)
        self._print("Bilan avant", before)

        due = list(
            QuarantineRecord.objects.filter(status__in=OPEN_STATUSES, expected_end_on__lte=today)
            .select_related("traveler", "disease")
            .order_by("pk"),
        )
        followup_plan = Counter()
        for case in due:
            can, _why = _can_close(case, _get_protocol(case.disease))
            followup_plan["à clôturer" if can else "en revue sanitaire"] += 1
        alert_plan = _obsolete_alerts(today)
        alert_counts = Counter(RESOLVED_REASONS[r] for r in alert_plan.values())

        self.stdout.write("\nPlan :")
        for label, n in sorted(followup_plan.items()):
            self.stdout.write(f"  suivis {label} : {n}")
        for label, n in sorted(alert_counts.items()):
            self.stdout.write(f"  alertes de check-in à résoudre ({label}) : {n}")
        if not followup_plan and not alert_plan:
            self.stdout.write("  rien à régulariser.")

        if not opts["apply"]:
            self.stdout.write(
                self.style.WARNING(
                    "\nSimulation : aucune modification. Relancer avec --apply pour appliquer.",
                )
            )
            return
        self._confirm(opts["confirm"])

        outcomes = self._apply_followups(due)
        resolved = self._apply_alerts(alert_plan, today)
        self.stdout.write(
            self.style.SUCCESS(
                f"\nAppliqué : {outcomes.get('closed', 0)} suivi(s) clôturé(s), "
                f"{outcomes.get('review', 0)} en revue sanitaire, {resolved} alerte(s) résolue(s).",
            )
        )
        self._print("Bilan après", _snapshot(today))

    def _confirm(self, given: str) -> None:
        if given:
            if given == CONFIRMATION_WORD:
                return
            raise CommandError("Confirmation incorrecte : aucune modification.")
        try:
            answer = input(f"\nTapez {CONFIRMATION_WORD} pour confirmer : ")
        except (EOFError, OSError) as exc:
            raise CommandError(
                f"Confirmation requise : relancer avec --confirm {CONFIRMATION_WORD}.",
            ) from exc
        if answer.strip() != CONFIRMATION_WORD:
            raise CommandError("Abandon : aucune modification.")

    def _apply_followups(self, due) -> Counter:
        from apps.medical.tasks import close_or_review_due_followup

        outcomes = Counter()
        for case in due:
            outcomes[close_or_review_due_followup(case, notify=False)] += 1
        return outcomes

    def _apply_alerts(self, plan: dict[int, str], today) -> int:
        from apps.surveillance.models import HealthAlert

        ids = list(plan)
        resolved = 0
        for start in range(0, len(ids), 1000):
            with transaction.atomic():
                batch = list(
                    HealthAlert.objects.select_for_update().filter(
                        pk__in=ids[start : start + 1000], status__in=UNRESOLVED_ALERT_STATUSES
                    ),
                )
                now = timezone.now()
                for alert in batch:
                    alert.status = "resolved"
                    alert.updated_at = now
                    alert.metadata = {
                        **(alert.metadata or {}),
                        "regularized_on": today.isoformat(),
                        "regularized_reason": RESOLVED_REASONS[plan[alert.pk]],
                    }
                HealthAlert.objects.bulk_update(batch, ["status", "metadata", "updated_at"])
                resolved += len(batch)
        return resolved

    def _print(self, title: str, stats: dict[str, int]) -> None:
        self.stdout.write(f"\n{title} :")
        for label, value in stats.items():
            self.stdout.write(f"  {label} : {value}")
