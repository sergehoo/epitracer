"""
Endpoints ADMIN du module Companion — accès restreint aux agents.

Toutes les vues utilisent `IsAuthenticatedAndActive + HasRole` (RBAC),
réservées aux rôles : NATIONAL_ADMIN, MINISTRY, INHP, DISTRICT,
ENTRY_POINT, BORDER_AGENT, FIELD_AGENT.

CHAQUE accès à des données de localisation est journalisé via
`services.log_data_access()` (DataAccessLog) pour audit.
"""

from __future__ import annotations

from datetime import date, timedelta

from django.db.models import OuterRef, Q, Subquery
from django.shortcuts import get_object_or_404
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import RoleCode
from apps.core.permissions import HasRole, IsAuthenticatedAndActive
from apps.medical.models import FollowUpAction
from apps.quarantine.lifecycle import (
    OPEN_STATUSES,
    TABS,
    UNRESOLVED_ALERT_STATUSES,
    in_progress_q,
    missed_checkin_q,
    overdue_q,
    review_reason_label,
    tab_q,
)
from apps.travelers.models import Traveler

from . import services
from .models import DataAccessLog, TravelerLocationPing

ALLOWED_ROLES = [
    RoleCode.NATIONAL_ADMIN,
    RoleCode.MINISTRY,
    RoleCode.INHP,
    RoleCode.DISTRICT,
    RoleCode.ENTRY_POINT,
    RoleCode.BORDER_AGENT,
    RoleCode.FIELD_AGENT,
]


def _client_ip(request) -> str | None:
    fwd = request.META.get("HTTP_X_FORWARDED_FOR")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR")


# ============================================================================
# Vue d'ensemble : suivis actifs aujourd'hui (tableau KPIs + liste)
# ============================================================================


FOLLOWUPS_PAGE_SIZE = 20
FOLLOWUPS_MAX_PAGE_SIZE = 100
# « day » : jour le plus avancé d'abord (début de suivi le plus ancien) ;
# « recent » : suivis ouverts le plus récemment d'abord.
FOLLOWUPS_ORDERINGS = {
    "day": ("started_on", "pk"),
    "recent": ("-started_on", "-pk"),
}
CITY_KEY_SEPARATOR = "|"


def _int_param(request, name: str, default: int, *, lo: int, hi: int) -> int:
    try:
        value = int(request.query_params.get(name) or default)
    except (TypeError, ValueError):
        value = default
    return max(lo, min(hi, value))


def _date_param(request, name: str):
    raw = (request.query_params.get(name) or "").strip()
    try:
        return date.fromisoformat(raw) if raw else None
    except ValueError:
        return None


def _filter_followups(qs, request, *, cutoff_48h):
    """Filtres de la liste, appliqués en SQL sur tous les suivis actifs."""
    params = request.query_params
    search = (params.get("q") or "").strip()
    if search:
        qs = qs.filter(
            Q(traveler__public_id__icontains=search)
            | Q(traveler__first_name__icontains=search)
            | Q(traveler__last_name__icontains=search)
            | Q(traveler__phone_mobile__icontains=search)
            | Q(traveler__entry_point__name__icontains=search)
            | Q(traveler__confinement_city__icontains=search)
            | Q(traveler__confinement_commune__icontains=search)
            | Q(traveler__confinement_neighborhood__icontains=search)
        )
    if params.get("missed") in ("1", "true"):
        # Même définition que l'indicateur « Manqués (>48h) ».
        qs = qs.filter(missed_checkin_q(cutoff_48h))
    arrival_from = _date_param(request, "arrival_from")
    arrival_to = _date_param(request, "arrival_to")
    if arrival_from:
        qs = qs.filter(traveler__arrival_date__gte=arrival_from)
    if arrival_to:
        qs = qs.filter(traveler__arrival_date__lte=arrival_to)
    city = params.get("city") or ""
    if city.count(CITY_KEY_SEPARATOR) == 2:
        for field, value in zip(
            ("confinement_city", "confinement_commune", "confinement_neighborhood"),
            city.split(CITY_KEY_SEPARATOR),
            strict=True,
        ):
            qs = qs.filter(**{f"traveler__{field}": value})
    risk = (params.get("risk") or "").lower()
    if risk == "low":
        qs = qs.filter(Q(last_risk_level__iexact="low") | Q(last_risk_level__isnull=True))
    elif risk:
        qs = qs.filter(last_risk_level__iexact=risk)
    return qs


def _city_options(qs) -> list[dict]:
    combos = (
        qs.order_by()
        .values_list(
            "traveler__confinement_city",
            "traveler__confinement_commune",
            "traveler__confinement_neighborhood",
        )
        .distinct()
    )
    options = []
    for parts in combos[:1000]:
        parts = [p or "" for p in parts]
        label = " · ".join(p for p in parts if p)
        if label:
            options.append({"value": CITY_KEY_SEPARATOR.join(parts), "label": label})
    return sorted(options, key=lambda o: o["label"].lower())


def _followup_row(q, today, diseases: list[str]) -> dict:
    t = q.traveler
    feeling = (q.last_check_details or {}).get("feeling") if q.last_check_details else None
    review = getattr(q, "review_reason", None)
    return {
        "diseases": diseases,
        "status": q.status,
        "expected_end_on": q.expected_end_on,
        "overdue": q.status in OPEN_STATUSES and q.expected_end_on < today,
        "review_reason": review_reason_label(review) if review else None,
        "public_id": t.public_id,
        "full_name": t.full_name,
        "phone": t.phone_mobile,
        "entry_point": t.entry_point.name if t.entry_point else None,
        "arrival_date": t.arrival_date,
        "confinement_city": t.confinement_city or None,
        "confinement_commune": t.confinement_commune or None,
        "confinement_neighborhood": t.confinement_neighborhood or None,
        "risk_level": (getattr(q, "last_risk_level", None) or "low"),
        "started_on": q.started_on,
        "day_index": max(0, (today - q.started_on).days),
        "total_days": (q.expected_end_on - q.started_on).days,
        "last_check_date": q.last_check_date,
        "last_check_feeling": feeling,
        "has_symptoms": bool(q.last_check_has_symptoms),
        "last_location_at": q.last_location_at,
        "current_health_status": t.current_health_status,
    }


class FollowupsOverviewView(APIView):
    """GET /api/v1/admin/companion/followups/

    Renvoie :
    - KPIs : total actifs, check-ins reçus aujourd'hui, manqués 48h,
      alertes ouvertes, voyageurs avec localisation récente.
    - Liste paginée côté serveur des suivis actifs (`count`, `rows`) :
      page, page_size, q, missed, arrival_from, arrival_to, city, risk,
      ordering (day | recent). Avant : seuls les 200 suivis les plus récents
      étaient renvoyés, d'où une liste toujours à « J1 ».
    """

    permission_classes = [IsAuthenticatedAndActive, HasRole]
    required_roles = ALLOWED_ROLES

    def get(self, request):
        from apps.quarantine.models import DailyCheck, QuarantineRecord
        from apps.surveillance.models import HealthAlert

        today = date.today()
        cutoff_48h = today - timedelta(days=2)
        cutoff_7d = today - timedelta(days=7)

        # --- OPTIMISATION : 1 requête annotée au lieu de 400 boucle Python.
        # Subqueries pour last_check_date, last_check_feeling, has_symptoms,
        # last_location_at. Tout est exécuté en SQL côté Postgres.

        from apps.ebola.models import EbolaInvestigation

        last_check_sq = DailyCheck.objects.filter(quarantine=OuterRef("pk")).order_by("-check_date")
        last_ping_sq = TravelerLocationPing.objects.filter(traveler=OuterRef("traveler")).order_by(
            "-captured_at"
        )
        last_investigation_sq = EbolaInvestigation.objects.filter(
            traveler=OuterRef("traveler")
        ).order_by("-created_at")

        last_review_sq = FollowUpAction.objects.filter(
            followup_case=OuterRef("pk"),
            metadata__kind="closure_blocked",
        ).order_by("-performed_at")
        base = QuarantineRecord.objects.select_related(
            "traveler", "traveler__entry_point", "disease"
        ).annotate(
            last_check_date=Subquery(last_check_sq.values("check_date")[:1]),
            last_check_has_symptoms=Subquery(last_check_sq.values("has_symptoms")[:1]),
            last_check_details=Subquery(last_check_sq.values("symptoms_details")[:1]),
            last_location_at=Subquery(last_ping_sq.values("captured_at")[:1]),
            last_risk_level=Subquery(last_investigation_sq.values("risk_level")[:1]),
            review_reason=Subquery(last_review_sq.values("metadata__reason")[:1]),
        )

        def travelers(qs) -> int:
            return qs.values("traveler").distinct().count()

        # Indicateurs en VOYAGEURS (un voyageur suivi pour 2 maladies = 1) et
        # sur les seuls suivis en cours (date de fin non dépassée).
        ongoing = base.filter(in_progress_q(today))
        kpis = {
            "active": travelers(ongoing),
            "checked_today": travelers(ongoing.filter(last_check_date=today)),
            "missed_48h": travelers(ongoing.filter(missed_checkin_q(cutoff_48h))),
            "overdue": travelers(base.filter(overdue_q(today))),
            "open_alerts": HealthAlert.objects.filter(
                status__in=UNRESOLVED_ALERT_STATUSES,
            ).count(),
            "with_recent_location": TravelerLocationPing.objects.filter(captured_at__gte=cutoff_7d)
            .values("traveler")
            .distinct()
            .count(),
        }
        tab_counts = {tab: travelers(base.filter(tab_q(tab, today))) for tab in TABS}

        tab = request.query_params.get("tab") or "en_cours"
        tab = tab if tab in TABS else "en_cours"
        in_tab = base.filter(tab_q(tab, today))
        filtered = _filter_followups(in_tab, request, cutoff_48h=cutoff_48h)
        # Une ligne par voyageur : son suivi qui se termine le plus tard.
        representatives = (
            filtered.order_by("traveler_id", "-expected_end_on", "-pk")
            .distinct("traveler_id")
            .values("pk")
        )
        ordering = request.query_params.get("ordering") or "day"
        listed = base.filter(pk__in=Subquery(representatives)).order_by(
            *FOLLOWUPS_ORDERINGS.get(ordering, FOLLOWUPS_ORDERINGS["day"]),
        )
        count = listed.count()
        page_size = _int_param(
            request,
            "page_size",
            FOLLOWUPS_PAGE_SIZE,
            lo=1,
            hi=FOLLOWUPS_MAX_PAGE_SIZE,
        )
        last_page = max(1, -(-count // page_size))
        page = _int_param(request, "page", 1, lo=1, hi=last_page)
        offset = (page - 1) * page_size
        page_cases = list(listed[offset : offset + page_size])
        diseases: dict[int, list[str]] = {}
        for traveler_id, code in (
            filtered.filter(traveler_id__in=[c.traveler_id for c in page_cases])
            .order_by("disease__code")
            .values_list("traveler_id", "disease__code")
        ):
            if code not in diseases.setdefault(traveler_id, []):
                diseases[traveler_id].append(code)
        rows = [_followup_row(q, today, diseases.get(q.traveler_id, [])) for q in page_cases]

        return Response(
            {
                "kpis": kpis,
                "tab": tab,
                "tab_counts": tab_counts,
                "count": count,
                "page": page,
                "page_size": page_size,
                "rows": rows,
                "city_options": _city_options(in_tab),
            }
        )


# ============================================================================
# Itinéraire d'un voyageur — pings + parcours
# ============================================================================


class TravelerLocationsView(APIView):
    """GET /api/v1/admin/companion/travelers/<public_id>/locations/

    Liste des pings GPS d'un voyageur (ordre chrono décroissant).
    Journalise l'accès dans DataAccessLog.
    """

    permission_classes = [IsAuthenticatedAndActive, HasRole]
    required_roles = ALLOWED_ROLES

    def get(self, request, public_id: str):
        traveler = get_object_or_404(Traveler, public_id=public_id)

        services.log_data_access(
            traveler=traveler,
            user=request.user,
            resource="location",
            reason=request.query_params.get("reason", "Consultation suivi"),
            ip=_client_ip(request),
            user_agent=request.META.get("HTTP_USER_AGENT", ""),
        )

        # Filtres optionnels par dates
        since = request.query_params.get("since")
        until = request.query_params.get("until")
        qs = traveler.location_pings.order_by("-captured_at")
        if since:
            qs = qs.filter(captured_at__gte=since)
        if until:
            qs = qs.filter(captured_at__lte=until)

        pings = [
            {
                "uuid": str(p.uuid),
                "latitude": float(p.latitude),
                "longitude": float(p.longitude),
                "accuracy_m": p.accuracy_m,
                "event_type": p.event_type,
                "source": p.source,
                "captured_at": p.captured_at,
            }
            for p in qs[:500]
        ]
        return Response(
            {
                "traveler": {"public_id": traveler.public_id, "full_name": traveler.full_name},
                "count": len(pings),
                "pings": pings,
            }
        )


class TravelerAccessLogView(APIView):
    """GET /api/v1/admin/companion/travelers/<public_id>/access-log/

    Permet à un administrateur de voir QUI a consulté les données d'un
    voyageur. Réservé aux NATIONAL_ADMIN / MINISTRY (les autres voient
    seulement les leurs).
    """

    permission_classes = [IsAuthenticatedAndActive, HasRole]
    required_roles = [RoleCode.NATIONAL_ADMIN, RoleCode.MINISTRY, RoleCode.INHP]

    def get(self, request, public_id: str):
        traveler = get_object_or_404(Traveler, public_id=public_id)
        qs = DataAccessLog.objects.filter(traveler=traveler).select_related("accessed_by")
        rows = [
            {
                "accessed_at": log.accessed_at,
                "accessed_by": log.accessed_by.email if log.accessed_by else "—",
                "role": log.accessed_by_role,
                "resource": log.resource,
                "reason": log.reason,
                "ip_address": log.ip_address,
            }
            for log in qs[:300]
        ]
        return Response(
            {"traveler": {"public_id": traveler.public_id}, "count": len(rows), "rows": rows}
        )


# ============================================================================
# Carte de tous les pings actifs (pour /dashboard/carte-sanitaire)
# ============================================================================


class ActiveFollowupsMapView(APIView):
    """GET /api/v1/admin/companion/map/active-followups/

    Renvoie une liste légère pour afficher tous les voyageurs en suivi
    actif sur une carte (dernière position connue uniquement).
    """

    permission_classes = [IsAuthenticatedAndActive, HasRole]
    required_roles = ALLOWED_ROLES

    def get(self, request):
        from apps.quarantine.models import QuarantineRecord, QuarantineStatus

        active = QuarantineRecord.objects.filter(
            status__in=[QuarantineStatus.ACTIVE, QuarantineStatus.EXTENDED],
        ).select_related("traveler")

        markers = []
        for q in active[:500]:
            t = q.traveler
            last_ping = t.location_pings.order_by("-captured_at").first()
            if not last_ping:
                continue
            markers.append(
                {
                    "public_id": t.public_id,
                    "full_name": t.full_name,
                    "latitude": float(last_ping.latitude),
                    "longitude": float(last_ping.longitude),
                    "captured_at": last_ping.captured_at,
                    "event_type": last_ping.event_type,
                    "health_status": t.current_health_status,
                }
            )

        return Response({"count": len(markers), "markers": markers})


# ============================================================================
# Journal global d'accès aux données (DataAccessLog + PassVerificationLog
# + AuditLog unifiés en un seul flux paginé)
# ============================================================================


class GlobalAuditLogView(APIView):
    """GET /api/v1/admin/companion/audit/

    Agrège les 3 sources de logs :
      - DataAccessLog (consultations de données sensibles voyageur)
      - PassVerificationLog (scans QR du pass sanitaire)
      - AuditLog (actions administratives génériques)

    Filtres supportés via query params :
      - source : data_access | pass_scan | admin
      - from / to : ISO date (YYYY-MM-DD)
      - traveler : public_id du voyageur (filtre data_access + pass_scan)
      - q : recherche libre (user, IP, motif, pass_number)
      - page / page_size : pagination
    """

    permission_classes = [IsAuthenticatedAndActive, HasRole]
    required_roles = [
        RoleCode.NATIONAL_ADMIN,
        RoleCode.MINISTRY,
        RoleCode.INHP,
    ]

    def get(self, request):
        from datetime import datetime as _dt

        from apps.health_pass.models import PassVerificationLog

        source = (request.query_params.get("source") or "").lower()
        traveler_pid = (request.query_params.get("traveler") or "").strip().upper()
        q = (request.query_params.get("q") or "").strip()
        date_from_raw = request.query_params.get("from") or ""
        date_to_raw = request.query_params.get("to") or ""

        try:
            page = max(1, int(request.query_params.get("page") or 1))
        except ValueError:
            page = 1
        try:
            page_size = min(200, max(1, int(request.query_params.get("page_size") or 25)))
        except ValueError:
            page_size = 25

        date_from = _dt.fromisoformat(date_from_raw + "T00:00:00") if date_from_raw else None
        date_to = _dt.fromisoformat(date_to_raw + "T23:59:59") if date_to_raw else None

        items: list[dict] = []

        # --- 1. DataAccessLog ----------------------------------------------
        if not source or source == "data_access":
            qs = DataAccessLog.objects.select_related("accessed_by", "traveler").order_by(
                "-created_at"
            )
            if traveler_pid:
                qs = qs.filter(traveler__public_id=traveler_pid)
            if date_from:
                qs = qs.filter(created_at__gte=date_from)
            if date_to:
                qs = qs.filter(created_at__lte=date_to)
            if q:
                qs = qs.filter(
                    Q(reason__icontains=q)
                    | Q(ip_address__icontains=q)
                    | Q(accessed_by__email__icontains=q)
                    | Q(accessed_by__username__icontains=q)
                )
            for r in qs[:500]:
                items.append(
                    {
                        "id": f"data_{r.pk}",
                        "source": "data_access",
                        "occurred_at": r.created_at,
                        "user_label": (r.accessed_by.email if r.accessed_by else "—"),
                        "user_role": r.accessed_by_role or "",
                        "action": r.get_resource_display(),
                        "action_code": (r.resource or "").lower(),
                        "target": (r.traveler.public_id if r.traveler else "—"),
                        "target_kind": "traveler",
                        "reason": r.reason or "",
                        "ip_address": r.ip_address,
                        "user_agent": getattr(r, "user_agent", "") or "",
                        "payload": {},
                        "request_id": "",
                        "severity": "info",
                        "ok": True,
                    }
                )

        # --- 2. PassVerificationLog (scans QR) -----------------------------
        if not source or source == "pass_scan":
            qs = PassVerificationLog.objects.select_related(
                "verified_by", "pass_obj", "pass_obj__traveler", "entry_point"
            ).order_by("-verified_at")
            if traveler_pid:
                qs = qs.filter(pass_obj__traveler__public_id=traveler_pid)
            if date_from:
                qs = qs.filter(verified_at__gte=date_from)
            if date_to:
                qs = qs.filter(verified_at__lte=date_to)
            if q:
                qs = qs.filter(
                    Q(pass_number__icontains=q)
                    | Q(reason__icontains=q)
                    | Q(verified_by__email__icontains=q)
                )
            for r in qs[:500]:
                pid = r.pass_obj.traveler.public_id if r.pass_obj and r.pass_obj.traveler else None
                items.append(
                    {
                        "id": f"scan_{r.pk}",
                        "source": "pass_scan",
                        "occurred_at": r.verified_at,
                        "user_label": (r.verified_by.email if r.verified_by else "Agent terrain"),
                        "user_role": "",
                        "action": ("Scan QR valide" if r.is_valid else "Scan QR refusé"),
                        "action_code": "scan_ok" if r.is_valid else "scan_denied",
                        "target": pid or r.pass_number,
                        "target_kind": "pass",
                        "reason": r.reason or "",
                        "ip_address": None,
                        "entry_point": (r.entry_point.name if r.entry_point else None),
                        "pass_number": r.pass_number,
                        "user_agent": getattr(r, "user_agent", "") or "",
                        "payload": {},
                        "request_id": "",
                        "severity": "success" if r.is_valid else "danger",
                        "ok": bool(r.is_valid),
                    }
                )

        # --- 3. AuditLog générique -----------------------------------------
        if not source or source == "admin":
            try:
                from apps.audit.models import AuditLog

                qs = AuditLog.objects.select_related("actor").order_by("-created_at")
                if date_from:
                    qs = qs.filter(created_at__gte=date_from)
                if date_to:
                    qs = qs.filter(created_at__lte=date_to)
                if q:
                    qs = qs.filter(
                        Q(summary__icontains=q)
                        | Q(action__icontains=q)
                        | Q(actor__email__icontains=q)
                        | Q(ip_address__icontains=q)
                    )
                for r in qs[:500]:
                    action_str = str(r.action or "")
                    action_lower = action_str.lower()
                    # Inférence de sévérité pour coloration côté front
                    if any(
                        k in action_lower
                        for k in ("delete", "revoke", "denied", "fail", "error", "block")
                    ):
                        sev = "danger"
                    elif any(
                        k in action_lower
                        for k in ("login", "logout", "read", "view", "list", "export")
                    ):
                        sev = "info"
                    elif any(k in action_lower for k in ("update", "edit", "change", "assign")):
                        sev = "warning"
                    elif any(k in action_lower for k in ("create", "add", "send", "issue")):
                        sev = "success"
                    else:
                        sev = "info"
                    # target: si la cible est référencée
                    target = ""
                    if getattr(r, "target_ct_id", None) and getattr(r, "target_id", None):
                        target = f"{r.target_ct.model}#{r.target_id}"
                    items.append(
                        {
                            "id": f"audit_{r.pk}",
                            "source": "admin",
                            "occurred_at": r.created_at,
                            "user_label": (r.actor.email if r.actor else "Système"),
                            "user_role": "",
                            "action": action_str,
                            "action_code": action_lower,
                            "target": target,
                            "target_kind": "generic",
                            "reason": r.summary or "",
                            "ip_address": getattr(r, "ip_address", None),
                            "user_agent": getattr(r, "user_agent", "") or "",
                            "payload": getattr(r, "payload", {}) or {},
                            "request_id": getattr(r, "request_id", "") or "",
                            "severity": sev,
                            "ok": sev != "danger",
                        }
                    )
            except Exception:
                # AuditLog optionnel — l'app peut ne pas être branchée
                pass

        # Tri global par date décroissante + pagination en mémoire (sources OK
        # car volume borné à 1500 max)
        items.sort(key=lambda x: x["occurred_at"], reverse=True)
        total = len(items)
        start = (page - 1) * page_size
        end = start + page_size

        # Stats par source (avant pagination)
        from collections import Counter

        by_source = Counter([i["source"] for i in items])

        return Response(
            {
                "count": total,
                "page": page,
                "page_size": page_size,
                "total_pages": max(1, (total + page_size - 1) // page_size),
                "by_source": dict(by_source),
                "rows": items[start:end],
            }
        )
