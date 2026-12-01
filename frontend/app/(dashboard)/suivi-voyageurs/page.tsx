'use client';

/**
 * Dashboard admin — Suivi des voyageurs accompagnés.
 *
 * - KPIs du jour
 * - Filtres recherche + check-in manqué
 * - Sélection multiple → envoi de message groupé (SMS / WhatsApp)
 * - Pagination, filtres et tri côté serveur (20 par page) sur TOUS les suivis
 *   actifs — l'API ne renvoyait que les 200 plus récents, tous à « J1 ».
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import Link from 'next/link';
import {
  Activity, AlertTriangle, Bell, ChevronLeft, ChevronRight,
  Eye, MapPin, Search, Send, Users,
} from 'lucide-react';
import { api } from '@/lib/api';
import { formatDateTime } from '@/lib/utils';
import { SendMessageModal, SendMessageTarget } from '@/components/notifications/SendMessageModal';
import { BulkSendMessageModal, BulkTarget } from '@/components/notifications/BulkSendMessageModal';

interface FollowupRow {
  id: number;
  public_id: string;
  full_name: string;
  phone: string;
  entry_point: string | null;
  arrival_date: string | null;
  confinement_city: string | null;
  confinement_commune: string | null;
  confinement_neighborhood: string | null;
  risk_level: 'low' | 'moderate' | 'high' | 'critical' | string | null;
  started_on: string;
  day_index: number;
  total_days: number;
  last_check_date: string | null;
  last_check_feeling: 'ok' | 'symptom' | 'assistance' | null;
  has_symptoms: boolean;
  last_location_at: string | null;
  current_health_status: string;
  /** Maladies suivies pour ce voyageur (une ligne par voyageur). */
  diseases: string[];
  status: string;
  expected_end_on: string;
  /** Date de fin dépassée sans clôture : à régulariser. */
  overdue: boolean;
  /** Motif de la revue sanitaire (clôture automatique bloquée). */
  review_reason: string | null;
}

type FollowupTab = 'en_cours' | 'a_regulariser' | 'prolonges' | 'termines' | 'tous';

const TAB_OPTIONS: { value: FollowupTab; label: string }[] = [
  { value: 'en_cours', label: 'En cours' },
  { value: 'a_regulariser', label: 'À régulariser' },
  { value: 'prolonges', label: 'Prolongés' },
  { value: 'termines', label: 'Terminés' },
  { value: 'tous', label: 'Tous' },
];

const RISK_OPTIONS: { value: string; label: string; tone: string }[] = [
  { value: '',         label: 'Tous niveaux',  tone: 'bg-slate-100 text-slate-700' },
  { value: 'critical', label: 'Critique',      tone: 'bg-rose-100 text-rose-700 ring-rose-300' },
  { value: 'high',     label: 'Élevé',         tone: 'bg-orange-100 text-orange-700 ring-orange-300' },
  { value: 'moderate', label: 'Modéré',        tone: 'bg-amber-100 text-amber-700 ring-amber-300' },
  { value: 'low',      label: 'Normal',        tone: 'bg-emerald-100 text-emerald-700 ring-emerald-300' },
];

interface OverviewPayload {
  kpis: {
    active: number;
    checked_today: number;
    missed_48h: number;
    overdue?: number;
    open_alerts: number;
    with_recent_location: number;
  };
  tab?: FollowupTab;
  /** Voyageurs par onglet (un voyageur multimaladie compte pour un). */
  tab_counts?: Record<FollowupTab, number>;
  rows: FollowupRow[];
  /** Nombre total de suivis correspondant aux filtres (toutes pages). */
  count: number;
  page: number;
  page_size: number;
  city_options: { value: string; label: string }[];
}

type Ordering = 'day' | 'recent';

const ORDERING_OPTIONS: { value: Ordering; label: string }[] = [
  { value: 'day', label: 'Jour le plus avancé' },
  { value: 'recent', label: 'Plus récents' },
];

const FEELING_LABELS: Record<string, string> = {
  ok: 'Tout va bien',
  symptom: 'Symptôme déclaré',
  assistance: 'Demande aide',
};

const PAGE_SIZE = 20;

export default function SuiviVoyageursPage() {
  const [data, setData] = useState<OverviewPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [search, setSearch] = useState('');
  const [onlyMissed, setOnlyMissed] = useState(false);
  const [arrivalFrom, setArrivalFrom] = useState('');
  const [arrivalTo, setArrivalTo] = useState('');
  const [cityFilter, setCityFilter] = useState('');
  const [riskFilter, setRiskFilter] = useState('');
  const [msgTarget, setMsgTarget] = useState<SendMessageTarget | null>(null);
  const [bulkOpen, setBulkOpen] = useState(false);
  // Sélection conservée d'une page à l'autre (lignes gardées pour l'envoi groupé).
  const [selected, setSelected] = useState<Map<string, FollowupRow>>(new Map());
  const [page, setPage] = useState(1);
  const [ordering, setOrdering] = useState<Ordering>('day');
  const [tab, setTab] = useState<FollowupTab>('en_cours');
  // Recherche envoyée au serveur après une courte pause de frappe.
  const [debouncedSearch, setDebouncedSearch] = useState('');

  useEffect(() => {
    const t = setTimeout(() => setDebouncedSearch(search.trim()), 300);
    return () => clearTimeout(t);
  }, [search]);

  // Seule la dernière requête met la liste à jour (filtres changés en rafale).
  const lastRequest = useRef(0);

  const load = useCallback(async () => {
    const requestId = ++lastRequest.current;
    setLoading(true);
    setError(null);
    try {
      const params: Record<string, string | number> = { page, page_size: PAGE_SIZE, ordering, tab };
      if (debouncedSearch) params.q = debouncedSearch;
      if (onlyMissed) params.missed = 1;
      if (arrivalFrom) params.arrival_from = arrivalFrom;
      if (arrivalTo) params.arrival_to = arrivalTo;
      if (cityFilter) params.city = cityFilter;
      if (riskFilter) params.risk = riskFilter;
      const { data } = await api.get<OverviewPayload>('/admin/companion/followups/', { params });
      if (requestId === lastRequest.current) setData(data);
    } catch (e: unknown) {
      if (requestId === lastRequest.current) {
        setError(e instanceof Error ? e.message : 'Erreur de chargement');
      }
    } finally {
      if (requestId === lastRequest.current) setLoading(false);
    }
  }, [page, ordering, tab, debouncedSearch, onlyMissed, arrivalFrom, arrivalTo, cityFilter, riskFilter]);

  useEffect(() => { load(); }, [load]);

  // Retour à la page 1 quand les filtres ou le tri changent
  useEffect(() => {
    setPage(1);
  }, [debouncedSearch, onlyMissed, arrivalFrom, arrivalTo, cityFilter, riskFilter, ordering, tab]);

  // Villes / communes / quartiers de tous les suivis actifs (fournis par l'API)
  const cityOptions = data?.city_options ?? [];

  const hasFilters = !!(search || onlyMissed || arrivalFrom || arrivalTo || cityFilter || riskFilter);

  const total = data?.count ?? 0;
  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const safePage = Math.min(page, totalPages);
  const pageRows = data?.rows ?? [];

  const allPageSelected = pageRows.length > 0 && pageRows.every((r) => selected.has(r.public_id));
  const somePageSelected = pageRows.some((r) => selected.has(r.public_id));

  const togglePageSelection = () => {
    const next = new Map(selected);
    if (allPageSelected) {
      pageRows.forEach((r) => next.delete(r.public_id));
    } else {
      pageRows.forEach((r) => next.set(r.public_id, r));
    }
    setSelected(next);
  };

  const toggleRow = (row: FollowupRow) => {
    const next = new Map(selected);
    next.has(row.public_id) ? next.delete(row.public_id) : next.set(row.public_id, row);
    setSelected(next);
  };

  const selectPage = () => {
    const next = new Map(selected);
    pageRows.forEach((r) => next.set(r.public_id, r));
    setSelected(next);
  };

  const clearSelection = () => setSelected(new Map());

  // Construit les cibles pour l'envoi groupé depuis la sélection (toutes pages)
  const bulkTargets = useMemo<BulkTarget[]>(
    () => Array.from(selected.values()).map((r) => ({
      traveler_public_id: r.public_id,
      full_name: r.full_name,
      phone: r.phone,
      first_name: r.full_name?.split(' ')[0],
    })),
    [selected],
  );

  return (
    <div className="space-y-6">
      <header>
        <span className="text-xs uppercase tracking-widest text-ciOrange font-bold">
          Companion
        </span>
        <h1 className="font-display text-2xl md:text-3xl font-black text-ciDark dark:text-emerald-100 mt-1">
          Suivi des voyageurs accompagnés
        </h1>
        <p className="text-sm text-slate-500 dark:text-slate-400 max-w-3xl mt-1">
          Vue d'ensemble des voyageurs actuellement en période d'accompagnement sanitaire
          (21 jours). Les données de localisation sont consultées uniquement après
          consentement du voyageur ; chaque consultation est journalisée.
        </p>
      </header>

      {/* KPIs */}
      <div className="grid grid-cols-2 lg:grid-cols-5 gap-4">
        <Kpi icon={<Users className="h-5 w-5" />} label="Voyageurs en cours de suivi" value={data?.kpis.active ?? '—'} color="emerald" />
        <Kpi icon={<Bell className="h-5 w-5" />} label="Check-ins reçus aujourd'hui" value={data?.kpis.checked_today ?? '—'} color="emerald" />
        <Kpi icon={<AlertTriangle className="h-5 w-5" />} label="Manqués (>48h)" value={data?.kpis.missed_48h ?? '—'} color="amber" />
        <Kpi icon={<Activity className="h-5 w-5" />} label="Alertes ouvertes" value={data?.kpis.open_alerts ?? '—'} color="rose" />
        <Kpi icon={<MapPin className="h-5 w-5" />} label="Avec position (7j)" value={data?.kpis.with_recent_location ?? '—'} color="slate" />
      </div>

      {/* Onglets du cycle de vie (comptés en voyageurs) */}
      <div className="flex flex-wrap gap-2" role="tablist" aria-label="Statut des suivis">
        {TAB_OPTIONS.map((t) => (
          <button
            key={t.value}
            type="button"
            role="tab"
            aria-selected={tab === t.value}
            onClick={() => setTab(t.value)}
            className={`px-3 py-1.5 rounded-xl text-xs font-bold border transition ${
              tab === t.value
                ? 'bg-ciDark text-white border-ciDark'
                : 'border-slate-200 dark:border-slate-700 text-slate-600 dark:text-slate-300 hover:bg-slate-50 dark:hover:bg-slate-800'
            }`}
          >
            {t.label}
            {data?.tab_counts && (
              <span className={`ml-1.5 ${t.value === 'a_regulariser' && data.tab_counts[t.value] > 0 && tab !== t.value ? 'text-amber-600' : 'opacity-70'}`}>
                {data.tab_counts[t.value].toLocaleString('fr-FR')}
              </span>
            )}
          </button>
        ))}
      </div>

      {/* Filtres */}
      <div className="card p-4 space-y-3">
        <div className="flex flex-col sm:flex-row gap-3 items-stretch sm:items-center">
          <div className="relative flex-1">
            <Search className="h-4 w-4 absolute left-3 top-1/2 -translate-y-1/2 text-slate-400" />
            <input
              className="input pl-9"
              placeholder="Rechercher (ID, nom, point d'entrée, ville…)"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
            />
          </div>
          <label className="inline-flex items-center gap-2 text-sm whitespace-nowrap">
            <input
              type="checkbox"
              checked={onlyMissed}
              onChange={(e) => setOnlyMissed(e.target.checked)}
            />
            Sans check-in depuis 48h
          </label>
        </div>

        {/* Ligne 2 — filtres avancés */}
        <div className="flex flex-wrap gap-3 items-center">
          {/* Période d'arrivée */}
          <div className="inline-flex items-center gap-1 rounded-xl border border-slate-200 dark:border-slate-700 px-2 py-1">
            <span className="text-[10px] uppercase tracking-widest text-slate-500 font-bold pl-1">
              Arrivée
            </span>
            <input
              type="date"
              value={arrivalFrom}
              max={arrivalTo || undefined}
              onChange={(e) => setArrivalFrom(e.target.value)}
              className="bg-transparent px-2 py-1 text-xs focus:outline-none"
              title="Date d'arrivée — début"
            />
            <span className="text-slate-400 text-xs">→</span>
            <input
              type="date"
              value={arrivalTo}
              min={arrivalFrom || undefined}
              onChange={(e) => setArrivalTo(e.target.value)}
              className="bg-transparent px-2 py-1 text-xs focus:outline-none"
              title="Date d'arrivée — fin"
            />
          </div>

          {/* Ville / commune de résidence en CI */}
          <select
            className="select max-w-[260px] text-sm"
            value={cityFilter}
            onChange={(e) => setCityFilter(e.target.value)}
          >
            <option value="">Toutes villes / quartiers</option>
            {cityOptions.map((c) => (
              <option key={c.value} value={c.value}>{c.label}</option>
            ))}
          </select>

          {/* Tri */}
          <select
            className="select max-w-[220px] text-sm"
            value={ordering}
            onChange={(e) => setOrdering(e.target.value as Ordering)}
            aria-label="Trier les suivis"
          >
            {ORDERING_OPTIONS.map((o) => (
              <option key={o.value} value={o.value}>{o.label}</option>
            ))}
          </select>

          {/* Niveau de criticité — pills */}
          <div className="inline-flex rounded-xl border border-slate-200 dark:border-slate-700 p-1">
            {RISK_OPTIONS.map((r) => (
              <button
                key={r.value || 'all'}
                type="button"
                onClick={() => setRiskFilter(r.value)}
                className={`px-3 py-1.5 text-xs rounded-lg font-bold transition ${
                  riskFilter === r.value
                    ? 'bg-ciDark text-white'
                    : 'text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800'
                }`}
                title={r.label}
              >
                {r.label}
              </button>
            ))}
          </div>

          {hasFilters && (
            <button
              type="button"
              onClick={() => {
                setSearch('');
                setOnlyMissed(false);
                setArrivalFrom('');
                setArrivalTo('');
                setCityFilter('');
                setRiskFilter('');
              }}
              className="inline-flex items-center gap-1.5 rounded-xl border border-slate-200 dark:border-slate-700 px-3 py-2 text-xs font-bold text-slate-600 hover:bg-slate-50 dark:hover:bg-slate-800"
            >
              Réinitialiser
            </button>
          )}
        </div>
      </div>

      {/* Barre d'actions de sélection */}
      {selected.size > 0 && (
        <div className="card p-3 flex flex-wrap items-center justify-between gap-3 bg-emerald-50 dark:bg-emerald-950/30 border-emerald-200 dark:border-emerald-900">
          <div className="flex items-center gap-3">
            <span className="inline-flex items-center justify-center h-7 w-7 rounded-full bg-emerald-600 text-white text-xs font-bold">
              {selected.size}
            </span>
            <span className="text-sm font-semibold text-emerald-900 dark:text-emerald-200">
              voyageur(s) sélectionné(s)
            </span>
            <button
              type="button"
              onClick={selectPage}
              className="text-xs font-bold text-emerald-700 hover:underline"
            >
              Sélectionner la page ({pageRows.length})
            </button>
            <button
              type="button"
              onClick={clearSelection}
              className="text-xs font-semibold text-slate-600 hover:underline"
            >
              Désélectionner
            </button>
          </div>
          <button
            type="button"
            onClick={() => setBulkOpen(true)}
            className="inline-flex items-center gap-2 px-4 py-2 rounded-xl bg-emerald-600 text-white text-sm font-bold hover:bg-emerald-700"
          >
            <Send className="h-4 w-4" />
            Envoyer un message groupé
          </button>
        </div>
      )}

      {/* Tableau */}
      <div className="card overflow-hidden">
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead className="bg-slate-50 dark:bg-slate-900 text-left">
              <tr>
                <th className="px-3 py-2 w-8">
                  <input
                    type="checkbox"
                    checked={allPageSelected}
                    ref={(el) => { if (el) el.indeterminate = !allPageSelected && somePageSelected; }}
                    onChange={togglePageSelection}
                    aria-label="Tout sélectionner sur cette page"
                  />
                </th>
                <Th>Voyageur</Th>
                <Th>Jour</Th>
                <Th>Dernier check-in</Th>
                <Th>État</Th>
                <Th>Point d'entrée</Th>
                <Th>Dernière position</Th>
                <Th>Actions</Th>
              </tr>
            </thead>
            <tbody>
              {loading && (
                <tr><td colSpan={8} className="p-6 text-center text-slate-400">Chargement…</td></tr>
              )}
              {!loading && error && (
                <tr><td colSpan={8} className="p-6 text-center text-rose-600">{error}</td></tr>
              )}
              {!loading && !error && pageRows.length === 0 && (
                <tr><td colSpan={8} className="p-8 text-center text-slate-400">Aucun voyageur ne correspond aux filtres.</td></tr>
              )}
              {pageRows.map((r) => {
                const isSelected = selected.has(r.public_id);
                return (
                <tr
                  key={r.public_id}
                  className={`border-t border-slate-100 dark:border-slate-800 hover:bg-slate-50 dark:hover:bg-slate-900/50 ${
                    isSelected ? 'bg-emerald-50/60 dark:bg-emerald-950/20' : ''
                  }`}
                >
                  <td className="px-3 py-3">
                    <input
                      type="checkbox"
                      checked={isSelected}
                      onChange={() => toggleRow(r)}
                      aria-label={`Sélectionner ${r.full_name}`}
                    />
                  </td>
                  <Td>
                    <Link
                      href={`/suivi-voyageurs/${r.public_id}`}
                      className="font-semibold hover:text-ciOrange transition"
                    >
                      {r.full_name}
                    </Link>
                    <div className="text-xs text-slate-500">{r.public_id} · {r.phone || '—'}</div>
                    {r.diseases?.length > 0 && (
                      <div className="mt-1 flex flex-wrap gap-1">
                        {r.diseases.map((d) => (
                          <span key={d} className="rounded bg-slate-100 dark:bg-slate-800 px-1.5 py-0.5 text-[10px] font-bold text-slate-600 dark:text-slate-300">
                            {d}
                          </span>
                        ))}
                      </div>
                    )}
                  </Td>
                  <Td>
                    {r.overdue ? (
                      <div className="space-y-1">
                        <span
                          className="inline-block px-2 py-1 rounded-md bg-amber-50 text-amber-800 text-xs font-bold"
                          title={`Fin prévue le ${new Date(r.expected_end_on).toLocaleDateString('fr-FR')}`}
                        >
                          Échu le {new Date(r.expected_end_on).toLocaleDateString('fr-FR')}
                        </span>
                        {r.review_reason && (
                          <div className="text-[11px] font-semibold text-rose-700">
                            Revue sanitaire : {r.review_reason}
                          </div>
                        )}
                      </div>
                    ) : (
                      <span className="px-2 py-1 rounded-md bg-emerald-50 text-emerald-700 text-xs font-bold">
                        J{r.day_index + 1} / {r.total_days + 1}
                      </span>
                    )}
                  </Td>
                  <Td>{r.last_check_date ? new Date(r.last_check_date).toLocaleDateString('fr-FR') : '—'}</Td>
                  <Td>
                    {r.last_check_feeling ? (
                      <span className={
                        r.last_check_feeling === 'assistance'
                          ? 'text-rose-700 font-semibold'
                          : r.last_check_feeling === 'symptom'
                          ? 'text-amber-700 font-semibold'
                          : 'text-emerald-700 font-semibold'
                      }>
                        {FEELING_LABELS[r.last_check_feeling]}
                      </span>
                    ) : (
                      <span className="text-slate-400">—</span>
                    )}
                  </Td>
                  <Td className="text-xs text-slate-600">{r.entry_point ?? '—'}</Td>
                  <Td className="text-xs text-slate-600">
                    {r.last_location_at ? formatDateTime(r.last_location_at) : '—'}
                  </Td>
                  <Td>
                    <div className="flex items-center gap-2 flex-wrap">
                      <Link
                        href={`/suivi-voyageurs/${r.public_id}`}
                        className="inline-flex items-center gap-1 text-xs text-sky-700 hover:underline font-semibold"
                        title="Voir le détail du suivi"
                      >
                        <Eye className="h-3 w-3" /> Détail
                      </Link>
                      <Link
                        href={`/voyageurs/${r.public_id}/itineraire`}
                        className="text-xs text-ciOrange hover:underline font-semibold"
                      >
                        Itinéraire
                      </Link>
                      <button
                        type="button"
                        onClick={() => setMsgTarget({
                          traveler_id: r.id,
                          traveler_public_id: r.public_id,
                          traveler_name: r.full_name,
                          phone: r.phone,
                          first_name: r.full_name?.split(' ')[0],
                        })}
                        title="Envoyer un message"
                        className="inline-flex items-center gap-1 text-xs text-emerald-600 hover:underline font-semibold"
                      >
                        <Send className="h-3 w-3" /> Message
                      </button>
                    </div>
                  </Td>
                </tr>
              );})}
            </tbody>
          </table>
        </div>

        {/* Pagination */}
        {!loading && !error && total > 0 && (
          <div className="flex items-center justify-between border-t border-slate-100 dark:border-slate-800 px-4 py-3 text-sm">
            <div className="text-xs text-slate-500">
              {total} voyageur(s) · page {safePage} / {totalPages}
              {selected.size > 0 && (
                <span className="ml-2 text-emerald-700 dark:text-emerald-400 font-semibold">
                  · {selected.size} sélectionné(s)
                </span>
              )}
            </div>
            <div className="flex items-center gap-1">
              <button
                onClick={() => setPage((p) => Math.max(1, p - 1))}
                disabled={safePage === 1}
                className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg border border-slate-200 dark:border-slate-700 text-xs font-semibold disabled:opacity-40 hover:bg-slate-50 dark:hover:bg-slate-800"
              >
                <ChevronLeft className="h-3.5 w-3.5" /> Préc.
              </button>
              {/* Numéros — limités à 5 visibles autour de la page courante */}
              {Array.from({ length: totalPages }).map((_, i) => {
                const num = i + 1;
                const showAlways = num === 1 || num === totalPages;
                const inWindow = Math.abs(num - safePage) <= 1;
                if (!showAlways && !inWindow) {
                  if (num === safePage - 2 || num === safePage + 2) {
                    return <span key={num} className="px-1 text-slate-400 text-xs">…</span>;
                  }
                  return null;
                }
                return (
                  <button
                    key={num}
                    onClick={() => setPage(num)}
                    className={`min-w-[32px] px-2 py-1 rounded-lg text-xs font-bold ${
                      num === safePage
                        ? 'bg-ciOrange text-white'
                        : 'border border-slate-200 dark:border-slate-700 hover:bg-slate-50 dark:hover:bg-slate-800'
                    }`}
                  >
                    {num}
                  </button>
                );
              })}
              <button
                onClick={() => setPage((p) => Math.min(totalPages, p + 1))}
                disabled={safePage === totalPages}
                className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg border border-slate-200 dark:border-slate-700 text-xs font-semibold disabled:opacity-40 hover:bg-slate-50 dark:hover:bg-slate-800"
              >
                Suiv. <ChevronRight className="h-3.5 w-3.5" />
              </button>
            </div>
          </div>
        )}
      </div>

      {/* Modal envoi message individuel */}
      {msgTarget && (
        <SendMessageModal
          open={!!msgTarget}
          target={msgTarget}
          onClose={() => setMsgTarget(null)}
        />
      )}

      {/* Modal envoi groupé */}
      <BulkSendMessageModal
        open={bulkOpen}
        targets={bulkTargets}
        onClose={() => setBulkOpen(false)}
        onSent={(sent, failed) => {
          if (failed === 0) {
            // Tout est OK → on clear la sélection pour repartir propre
            setSelected(new Map());
          }
        }}
      />
    </div>
  );
}

function Kpi({ icon, label, value, color }: { icon: React.ReactNode; label: string; value: number | string; color: string }) {
  const colors: Record<string, string> = {
    emerald: 'bg-emerald-50 text-emerald-700 dark:bg-emerald-950/40 dark:text-emerald-300',
    amber: 'bg-amber-50 text-amber-700 dark:bg-amber-950/40 dark:text-amber-300',
    rose: 'bg-rose-50 text-rose-700 dark:bg-rose-950/40 dark:text-rose-300',
    slate: 'bg-slate-50 text-slate-700 dark:bg-slate-900 dark:text-slate-300',
  };
  return (
    <div className="card p-4">
      <div className={`inline-flex items-center justify-center h-10 w-10 rounded-xl mb-2 ${colors[color]}`}>
        {icon}
      </div>
      <div className="text-2xl font-display font-black text-ciDark dark:text-emerald-100">{value}</div>
      <div className="text-xs text-slate-500 mt-1">{label}</div>
    </div>
  );
}

function Th({ children }: { children: React.ReactNode }) {
  return <th className="px-3 py-2 text-xs font-bold uppercase tracking-wide text-slate-500">{children}</th>;
}

function Td({ children, className = '' }: { children: React.ReactNode; className?: string }) {
  return <td className={`px-3 py-3 ${className}`}>{children}</td>;
}
