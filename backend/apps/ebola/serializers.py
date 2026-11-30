from datetime import date

from rest_framework import serializers

from apps.geo.models import EntryPoint
from apps.geo.services import resolve_country
from apps.travelers.serializers import TravelerSerializer
from apps.travelers.transport import entry_point_error

from .models import (
    EbolaDeclaration,
    EbolaExposureAssessment,
    EbolaInvestigation,
    EbolaSymptomReport,
)


class EbolaExposureSerializer(serializers.ModelSerializer):
    positive_answers_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = EbolaExposureAssessment
        fields = [
            "id",
            "visited_ebola_zone",
            "visited_ebola_zone_details",
            "contact_with_case",
            "attended_funeral_or_touched_corpse",
            "visited_ebola_healthcare_facility",
            "raw_exposure_score",
            "positive_answers_count",
        ]
        read_only_fields = ["raw_exposure_score", "positive_answers_count"]


class EbolaSymptomReportSerializer(serializers.ModelSerializer):
    has_red_flag = serializers.BooleanField(read_only=True)
    has_high_fever = serializers.BooleanField(read_only=True)
    positive_symptoms_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = EbolaSymptomReport
        fields = [
            "id",
            "investigation",
            "reported_at",
            "temperature_celsius",
            "fever",
            "intense_fatigue",
            "muscle_joint_pain",
            "severe_headache",
            "sore_throat_or_abdominal",
            "diarrhea_nausea_vomiting",
            "unexplained_bleeding",
            "other_symptoms",
            "notes",
            "reported_by",
            "has_red_flag",
            "has_high_fever",
            "positive_symptoms_count",
        ]
        read_only_fields = ["reported_by"]


class EbolaDeclarationSerializer(serializers.ModelSerializer):
    class Meta:
        model = EbolaDeclaration
        fields = [
            "id",
            "investigation",
            "declared_at",
            "declarant_full_name",
            "signed_place",
            "truthful_declaration",
            "consent_data_processing",
            "consent_health_followup",
            "consent_quarantine_if_needed",
            "signature",
            "signature_hash",
            "extra",
        ]


class EbolaInvestigationSerializer(serializers.ModelSerializer):
    traveler_detail = TravelerSerializer(source="traveler", read_only=True)
    exposure = EbolaExposureSerializer(read_only=True)
    declaration = EbolaDeclarationSerializer(read_only=True)
    last_symptoms = serializers.SerializerMethodField()
    entry_point_name = serializers.CharField(source="entry_point.name", read_only=True)
    investigator_name = serializers.CharField(source="investigator.display_name", read_only=True)

    class Meta:
        model = EbolaInvestigation
        fields = [
            "id",
            "uuid",
            "case_number",
            "traveler",
            "traveler_detail",
            "submission",
            "investigator",
            "investigator_name",
            "entry_point",
            "entry_point_name",
            "status",
            "risk_level",
            "risk_score",
            "surveillance_start",
            "surveillance_end",
            "notes",
            "exposure",
            "declaration",
            "last_symptoms",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "uuid",
            "case_number",
            "risk_level",
            "risk_score",
            "surveillance_start",
            "surveillance_end",
            "created_at",
            "updated_at",
        ]

    def get_last_symptoms(self, obj):
        report = obj.symptom_reports.order_by("-reported_at").first()
        return EbolaSymptomReportSerializer(report).data if report else None


class EbolaInvestigationCreateSerializer(serializers.ModelSerializer):
    """Création d'une enquête depuis l'admin (agents santé)."""

    exposure = EbolaExposureSerializer(required=False)
    symptoms = EbolaSymptomReportSerializer(required=False, write_only=True)
    declaration = EbolaDeclarationSerializer(required=False)

    class Meta:
        model = EbolaInvestigation
        fields = [
            "traveler",
            "entry_point",
            "status",
            "notes",
            "exposure",
            "symptoms",
            "declaration",
        ]

    def create(self, validated):
        exposure = validated.pop("exposure", None)
        symptoms = validated.pop("symptoms", None)
        declaration = validated.pop("declaration", None)
        request = self.context.get("request")
        investigation = EbolaInvestigation.objects.create(
            investigator=request.user if request and request.user.is_authenticated else None,
            **validated,
        )
        if exposure:
            EbolaExposureAssessment.objects.create(investigation=investigation, **exposure)
        if symptoms:
            EbolaSymptomReport.objects.create(investigation=investigation, **symptoms)
        if declaration:
            EbolaDeclaration.objects.create(investigation=investigation, **declaration)
        return investigation


# ============================================================================
# Serializer PUBLIC : auto-enregistrement du voyageur depuis le portail
# ============================================================================
class TravelHistoryItemPublicSerializer(serializers.Serializer):
    role = serializers.ChoiceField(choices=["origin", "transit", "visited"])
    country_code = serializers.CharField(max_length=3)
    city = serializers.CharField(max_length=120, required=False, allow_blank=True, default="")
    residence_address = serializers.CharField(
        max_length=300, required=False, allow_blank=True, default=""
    )
    hotel = serializers.CharField(max_length=200, required=False, allow_blank=True, default="")
    room_number = serializers.CharField(max_length=40, required=False, allow_blank=True, default="")
    arrival_date = serializers.DateField(required=False, allow_null=True)
    departure_date = serializers.DateField(required=False, allow_null=True)
    duration_text = serializers.CharField(
        max_length=120, required=False, allow_blank=True, default=""
    )


class ScreeningAnswerSerializer(serializers.Serializer):
    """Réponses « oui » au questionnaire d'une maladie (codes RiskFactor / Symptom)."""

    disease = serializers.CharField(max_length=40)
    exposures = serializers.ListField(
        child=serializers.CharField(max_length=60),
        required=False,
        default=list,
        max_length=50,
    )
    symptoms = serializers.ListField(
        child=serializers.CharField(max_length=60),
        required=False,
        default=list,
        max_length=50,
    )


class PublicTravelerSubmissionSerializer(serializers.Serializer):
    """Soumission publique d'un voyageur depuis le portail web (sans auth).

    Structure stricte alignée sur la fiche INHP officielle :
    voyage / identite / historique / confinement / exposure / symptoms / declaration.
    """

    # --- Section 1 : voyage ---
    voyage = serializers.DictField()
    # --- Section 2 : identite ---
    identite = serializers.DictField()
    # --- Section 3 : historique ---
    historique = serializers.ListField(
        child=TravelHistoryItemPublicSerializer(),
        required=False,
        default=list,
    )
    # --- Section 4 : confinement ---
    confinement = serializers.DictField()
    # --- Section 5 : évaluation risque ---
    exposure = serializers.DictField()
    # --- Section 6 : symptômes ---
    symptoms = serializers.DictField()
    # --- Section 7 : déclaration ---
    declaration = serializers.DictField()
    # --- Questionnaires des autres maladies sous surveillance (protocoles configurés) ---
    screenings = serializers.ListField(
        child=ScreeningAnswerSerializer(),
        required=False,
        default=list,
        max_length=30,
    )
    # Symptômes cochés hors tronc commun (« autres symptômes », codes du référentiel)
    symptom_codes = serializers.ListField(
        child=serializers.CharField(max_length=60),
        required=False,
        default=list,
        max_length=60,
    )

    def validate_voyage(self, voyage: dict) -> dict:
        """Point d'entrée existant, ouvert et compatible avec le moyen de transport ;
        date de départ prévue (optionnelle) au format ISO, jamais avant l'arrivée."""
        self._validate_entry_point(voyage)
        raw = voyage.get("planned_departure_date")
        if not raw:
            return voyage
        try:
            departure = date.fromisoformat(str(raw))
        except ValueError as exc:
            raise serializers.ValidationError(
                {"planned_departure_date": "Date de départ prévue invalide (AAAA-MM-JJ)."}
            ) from exc
        try:
            arrival = date.fromisoformat(str(voyage.get("arrival_date") or ""))
        except ValueError:
            arrival = None
        if arrival and departure < arrival:
            raise serializers.ValidationError(
                {"planned_departure_date": "Le départ prévu précède la date d'arrivée."}
            )
        return voyage

    @staticmethod
    def _validate_entry_point(voyage: dict) -> None:
        """Un point d'entrée inconnu est refusé, jamais ignoré (même résolution que la vue)."""
        code, pk = voyage.get("entry_point_code"), voyage.get("entry_point_id")
        if not code and not pk:
            return
        lookup = {"code": code} if code else {"pk": pk}
        try:
            entry_point = EntryPoint.objects.filter(**lookup).first()
        except (TypeError, ValueError):
            entry_point = None
        if entry_point is None:
            raise serializers.ValidationError(
                {"entry_point_code": f"Point d'entrée inconnu : « {code or pk} »."}
            )
        error = entry_point_error(voyage.get("transport_mode"), entry_point)
        if error:
            raise serializers.ValidationError({"entry_point_code": error})

    def validate_historique(self, items: list) -> list:
        """Pays de provenance obligatoire ; un pays inconnu est refusé, jamais ignoré.

        Auparavant, une étape dont le pays manquait au référentiel était
        abandonnée sans erreur : la fiche partait sans provenance.
        Un code reconnu (ISO-2 ou ISO-3, toute casse) est ramené au code ISO-2 du référentiel.
        """
        unknown = set()
        for item in items:
            country = resolve_country(item.get("country_code"))
            if country is None:
                unknown.add(str(item.get("country_code") or "").upper())
            else:
                item["country_code"] = country.code
        unknown = sorted(unknown)
        if unknown:
            raise serializers.ValidationError(
                f"Pays inconnu dans l'historique des déplacements : {', '.join(unknown)}."
            )
        if not any(item.get("role") == "origin" for item in items):
            raise serializers.ValidationError(
                "Le pays de provenance est obligatoire (étape « Historique des déplacements »)."
            )
        return items

    def validate_identite(self, identite: dict) -> dict:
        """Nationalité et pays de la pièce : un code inconnu est refusé."""
        labels = {
            "nationality_code": "Nationalité",
            "id_document_country_code": "Pays de délivrance du document",
        }
        for field, label in labels.items():
            code = identite.get(field)
            if code and resolve_country(code) is None:
                raise serializers.ValidationError({field: f"{label} : pays inconnu ({code})."})
        return identite
