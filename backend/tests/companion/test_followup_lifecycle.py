"""Cycle de vie des suivis : échéance, revue sanitaire, prolongation, multimaladies,
arrêt des alertes de check-in, compteurs et régularisation.

Constat (01/12/2026) : des suivis restaient actifs à « J34 / 22 » (clôture
automatique arrêtée avec le worker, durée de 21 jours codée en dur), un même
voyageur apparaissait deux fois (un dossier par maladie), 40 698 « actifs » et
234 164 alertes ouvertes (une alerte « check-in manqué » recréée chaque jour,
même après la fin du suivi).
"""
from __future__ import annotations

from datetime import date, timedelta

import pytest
from django.core.management import CommandError, call_command
from rest_framework.test import APIClient

from apps.companion import tasks as companion_tasks
from apps.diseases.models import Disease
from apps.medical.models import FollowUpAction, MedicalSymptomReport
from apps.medical.tasks import auto_close_completed_followups
from apps.quarantine.models import QuarantineRecord, QuarantineStatus
from apps.quarantine.tasks import auto_close_completed
from apps.surveillance.models import HealthAlert
from apps.travelers.models import Traveler

pytestmark = pytest.mark.django_db

URL = "/api/v1/admin/companion/followups/"
TODAY = date.today()


@pytest.fixture
def mpox(db) -> Disease:
    return Disease.objects.create(code="MPOX", name="Mpox", surveillance_days=21)


def _traveler(n: int, entry_point) -> Traveler:
    return Traveler.objects.create(
        first_name=f"Voyageur{n}", last_name="TEST", gender="F",
        id_document_number=f"L{n:06d}", phone_mobile=f"+22507090{n:05d}",
        entry_point=entry_point,
    )


def _case(traveler, disease, *, started_ago: int, length: int, status=QuarantineStatus.ACTIVE):
    started = TODAY - timedelta(days=started_ago)
    return QuarantineRecord.objects.create(
        traveler=traveler, disease=disease, started_on=started,
        expected_end_on=started + timedelta(days=length), status=status,
    )


def _critical(case):
    MedicalSymptomReport.objects.create(
        followup_case=case, symptom_code="bleeding", symptom_label="Saignements",
        onset_date=TODAY, is_critical=True,
    )


def _list(superadmin, **params):
    c = APIClient()
    c.force_authenticate(user=superadmin)
    resp = c.get(URL, params)
    assert resp.status_code == 200, resp.data
    return resp.data


def test_due_followup_closes_at_its_own_end_date(entry_point, ebola_disease):
    # Protocole de 10 jours : clôturé à sa date de fin, pas après 21 jours.
    case = _case(_traveler(1, entry_point), ebola_disease, started_ago=11, length=10)
    ongoing = _case(_traveler(2, entry_point), ebola_disease, started_ago=3, length=21)

    stats = auto_close_completed_followups.run()

    case.refresh_from_db()
    ongoing.refresh_from_db()
    assert case.status == QuarantineStatus.COMPLETED and case.actual_end_on == TODAY
    assert ongoing.status == QuarantineStatus.ACTIVE
    assert stats["closed"] == 1


def test_unresolved_followup_goes_to_health_review_once(superadmin, entry_point, ebola_disease):
    case = _case(_traveler(1, entry_point), ebola_disease, started_ago=30, length=21)
    _critical(case)

    auto_close_completed_followups.run()
    auto_close_completed_followups.run()

    case.refresh_from_db()
    assert case.status == QuarantineStatus.ACTIVE  # jamais clôturé d'office
    reviews = FollowUpAction.objects.filter(followup_case=case, metadata__kind="closure_blocked")
    assert reviews.count() == 1
    row = _list(superadmin, tab="a_regulariser")["rows"][0]
    assert row["overdue"] is True and row["review_reason"] == "symptôme critique déclaré"
    # L'ancien alias ne contourne plus la revue sanitaire.
    auto_close_completed()
    case.refresh_from_db()
    assert case.status == QuarantineStatus.ACTIVE


def test_extension_is_preserved(superadmin, entry_point, ebola_disease):
    extended = _case(
        _traveler(1, entry_point), ebola_disease, started_ago=30, length=40,
        status=QuarantineStatus.EXTENDED,
    )
    auto_close_completed_followups.run()
    extended.refresh_from_db()
    assert extended.status == QuarantineStatus.EXTENDED
    data = _list(superadmin, tab="prolonges")
    assert data["count"] == 1 and data["rows"][0]["day_index"] == 30
    assert data["tab_counts"]["en_cours"] == 1


def test_multidisease_traveler_is_one_row_and_counted_once(
    superadmin, entry_point, ebola_disease, mpox,
):
    traveler = _traveler(1, entry_point)
    _case(traveler, ebola_disease, started_ago=2, length=21)
    _case(traveler, mpox, started_ago=2, length=21)
    expired = _case(_traveler(2, entry_point), ebola_disease, started_ago=34, length=21)
    _critical(expired)
    auto_close_completed_followups.run()

    data = _list(superadmin)
    assert data["count"] == 1 and data["kpis"]["active"] == 1
    assert data["rows"][0]["diseases"] == ["EBOLA", "MPOX"]
    assert data["kpis"]["overdue"] == 1
    assert data["tab_counts"] == {
        "en_cours": 1, "a_regulariser": 1, "prolonges": 0, "termines": 0, "tous": 2,
    }


def test_no_checkin_alert_after_end_and_never_twice(entry_point, ebola_disease):
    expired = _case(_traveler(1, entry_point), ebola_disease, started_ago=30, length=21)
    ongoing_traveler = _traveler(2, entry_point)
    _case(ongoing_traveler, ebola_disease, started_ago=5, length=21)
    HealthAlert.objects.create(
        code=f"MISS-{ongoing_traveler.public_id}-20261101", title="ancienne", status="OPEN",
        target_id=str(ongoing_traveler.pk),
    )

    companion_tasks.detect_missed_checkins.run()
    companion_tasks.detect_missed_checkins.run()

    assert not HealthAlert.objects.filter(code__contains=expired.traveler.public_id).exists()
    assert HealthAlert.objects.filter(code__contains=ongoing_traveler.public_id).count() == 1


def test_regularization_is_dry_run_by_default_then_idempotent(
    capsys, entry_point, ebola_disease,
):
    eligible = _case(_traveler(1, entry_point), ebola_disease, started_ago=34, length=21)
    unresolved = _case(_traveler(2, entry_point), ebola_disease, started_ago=34, length=21)
    _critical(unresolved)
    ongoing_traveler = _traveler(3, entry_point)
    ongoing = _case(ongoing_traveler, ebola_disease, started_ago=5, length=21)
    ended_alert = HealthAlert.objects.create(
        code=f"MISS-{eligible.traveler.public_id}-20261120", title="x", status="OPEN",
        target_id=str(eligible.traveler.pk),
    )
    old_alert = HealthAlert.objects.create(
        code=f"MISS-{ongoing_traveler.public_id}-20261127", title="x", status="OPEN",
        target_id=str(ongoing_traveler.pk),
    )
    new_alert = HealthAlert.objects.create(
        code=f"MISS-{ongoing_traveler.public_id}-20261128", title="x", status="open",
        target_id=str(ongoing_traveler.pk),
    )
    medical = HealthAlert.objects.create(
        code="critical_symptom", title="médical", status="open",
        target_id=str(unresolved.pk),
    )

    # Le symptôme critique déclenche aussi sa propre alerte médicale (signal).
    alerts_before = list(HealthAlert.objects.order_by("pk").values_list("pk", "status"))

    call_command("regularize_followups")  # simulation
    assert "Simulation" in capsys.readouterr().out
    eligible.refresh_from_db()
    assert eligible.status == QuarantineStatus.ACTIVE
    assert list(HealthAlert.objects.order_by("pk").values_list("pk", "status")) == alerts_before

    with pytest.raises(CommandError):
        call_command("regularize_followups", apply=True, confirm="oui")

    call_command("regularize_followups", apply=True, confirm="APPLIQUER")
    for obj in (eligible, unresolved, ongoing, ended_alert, old_alert, new_alert, medical):
        obj.refresh_from_db()
    assert eligible.status == QuarantineStatus.COMPLETED
    assert unresolved.status == QuarantineStatus.ACTIVE  # revue sanitaire
    assert ongoing.status == QuarantineStatus.ACTIVE
    assert ended_alert.status == "resolved" and old_alert.status == "resolved"
    assert "regularized_reason" in ended_alert.metadata
    assert new_alert.status == "open" and medical.status == "open"
    resolved = set(HealthAlert.objects.filter(status="resolved").values_list("pk", flat=True))
    assert resolved == {ended_alert.pk, old_alert.pk}  # alertes médicales intactes
    assert not FollowUpAction.objects.filter(
        followup_case=eligible, metadata__notified=True,
    ).exists()

    capsys.readouterr()
    call_command("regularize_followups", apply=True, confirm="APPLIQUER")
    out = capsys.readouterr().out
    assert "0 suivi(s) clôturé(s)" in out and "0 alerte(s) résolue(s)" in out
    assert QuarantineRecord.objects.count() == 3
    assert HealthAlert.objects.count() == len(alerts_before)  # rien de supprimé
