"""Liste « Suivi des voyageurs » : pagination, filtres et tri côté serveur.

Constat (30/11/2026) : l'API ne renvoyait que les 200 suivis les plus récents
(sur ~39 000) ; avec plus de 200 inscriptions par jour, la page n'affichait
que des voyageurs à « J1 / 22 » et ses filtres ne portaient que sur ces 200.
"""
from __future__ import annotations

from datetime import date, timedelta

import pytest
from rest_framework.test import APIClient

from apps.quarantine.models import DailyCheck, QuarantineRecord, QuarantineStatus
from apps.travelers.models import Traveler

pytestmark = pytest.mark.django_db

URL = "/api/v1/admin/companion/followups/"
TODAY = date.today()


def _followup(n: int, *, days_ago: int, entry_point, ebola_disease, **traveler_kw):
    defaults = dict(
        first_name=f"Voyageur{n}", last_name="TEST", gender="F",
        id_document_number=f"P{n:06d}", phone_mobile=f"+22507080{n:05d}",
        entry_point=entry_point, confinement_city="Abidjan", confinement_commune="Cocody",
    )
    defaults.update(traveler_kw)
    traveler = Traveler.objects.create(**defaults)
    started = TODAY - timedelta(days=days_ago)
    return QuarantineRecord.objects.create(
        traveler=traveler, disease=ebola_disease, started_on=started,
        expected_end_on=started + timedelta(days=21), status=QuarantineStatus.ACTIVE,
    )


@pytest.fixture
def followups(entry_point, ebola_disease):
    # 25 suivis : jour J1 à J21 (+ quelques doublons de jours).
    return [
        _followup(n, days_ago=n % 21, entry_point=entry_point, ebola_disease=ebola_disease)
        for n in range(25)
    ]


@pytest.fixture
def client(superadmin):
    c = APIClient()
    c.force_authenticate(user=superadmin)
    return c


def _get(client, **params):
    resp = client.get(URL, params)
    assert resp.status_code == 200, resp.data
    return resp.data


def test_whole_active_set_is_paginated_not_only_the_newest(client, followups):
    page1 = _get(client)
    assert page1["count"] == 25 and page1["kpis"]["active"] == 25
    assert len(page1["rows"]) == 20 and page1["page"] == 1
    page2 = _get(client, page=2)
    assert len(page2["rows"]) == 5
    ids = {r["public_id"] for r in page1["rows"]} | {r["public_id"] for r in page2["rows"]}
    assert len(ids) == 25


def test_default_order_shows_the_most_advanced_day_first(client, followups):
    days = [r["day_index"] for r in _get(client)["rows"]]
    assert days[0] == 20 and days == sorted(days, reverse=True)

    recent = [r["day_index"] for r in _get(client, ordering="recent")["rows"]]
    assert recent[0] == 0 and recent == sorted(recent)


def test_beyond_200_followups_older_days_remain_reachable(client, entry_point, ebola_disease):
    for n in range(205):
        _followup(n, days_ago=0, entry_point=entry_point, ebola_disease=ebola_disease)
    old = _followup(999, days_ago=10, entry_point=entry_point, ebola_disease=ebola_disease)

    data = _get(client)
    assert data["count"] == 206
    assert data["rows"][0]["public_id"] == old.traveler.public_id
    assert data["rows"][0]["day_index"] == 10


def test_filters_apply_to_all_followups(client, entry_point, ebola_disease, followups):
    target = _followup(
        500, days_ago=3, entry_point=entry_point, ebola_disease=ebola_disease,
        first_name="Mariam", confinement_city="Bouaké", confinement_commune="",
        arrival_date=TODAY - timedelta(days=3),
    )
    DailyCheck.objects.create(quarantine=followups[0], day_index=0, check_date=TODAY)

    assert [r["public_id"] for r in _get(client, q="mariam")["rows"]] == [
        target.traveler.public_id,
    ]
    by_city = _get(client, city="Bouaké||")
    assert by_city["count"] == 1
    assert {"value": "Bouaké||", "label": "Bouaké"} in by_city["city_options"]
    arrival = TODAY - timedelta(days=3)
    assert _get(client, arrival_from=arrival.isoformat(), arrival_to=arrival.isoformat())[
        "count"
    ] == 1
    # « Sans check-in depuis 48 h » : ni celui qui a fait son check-in, ni les
    # 6 suivis débutés il y a moins de 48 h (rien n'a encore pu être manqué).
    assert _get(client, missed=1)["count"] == 20
    assert _get(client, risk="low")["count"] == 26
    assert _get(client, risk="critical")["count"] == 0


def test_out_of_range_page_and_bad_params_are_tolerated(client, followups):
    data = _get(client, page=999, page_size=500, arrival_from="pas-une-date")
    assert data["page"] == 1 and data["page_size"] == 100
    assert len(data["rows"]) == 25
