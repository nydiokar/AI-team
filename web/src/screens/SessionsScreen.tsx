import { memo, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useSearchParams } from "react-router-dom";
import { Inbox, Loader2, Plus, Search, SlidersHorizontal, X } from "lucide-react";
import { motion } from "framer-motion";
import { CompactTopBar } from "../components/shell/CompactTopBar";
import { Button } from "../components/ui/Button";
import { SessionRow } from "../components/sessions/SessionRow";
import { SessionKeepSheet } from "../components/sessions/SessionKeepSheet";
import { NewSessionSheet } from "../components/sessions/NewSessionSheet";
import { useSessionSearch } from "../hooks/useLiveData";
import { useSessionAffiliations } from "../hooks/useWork";
import type { Session } from "../domain/models";
import type { SessionAffiliation } from "../domain/work";
import type { SessionHit } from "../lib/sessionCache";
import type { RawSessionFacet, SessionSection } from "../transport/rawApi";
import { cn } from "../lib/cn";

/** One entry per server section, in the order the server returns them. */
const SECTIONS: { key: SessionSection; filter: string; heading: string }[] = [
  { key: "active", filter: "Active", heading: "Active" },
  { key: "waiting", filter: "Waiting", heading: "Needs attention" },
  { key: "kept", filter: "Kept", heading: "Kept" },
  { key: "idle", filter: "Idle", heading: "Idle" },
  { key: "closed", filter: "Closed", heading: "Closed" },
];
const SEARCH_DELAY_MS = 250;
const MAX_QUERY_CHARS = 200;

function SkeletonCard() {
  return (
    <div className="card-elev animate-pulse rounded-2xl px-4 py-4">
      <div className="flex items-center gap-2.5">
        <div className="h-4 w-40 rounded-md bg-surface-3" />
        <div className="ml-auto h-5 w-16 rounded-full bg-surface-3" />
      </div>
      <div className="mt-2.5 h-3.5 w-3/4 rounded bg-surface-3" />
      <div className="mt-3 h-3 w-1/2 rounded bg-surface-3" />
    </div>
  );
}

function Heading({ label, count }: { label: string; count: number }) {
  return (
    <div className="flex items-center gap-2 px-4 pb-2.5 pt-5">
      <h2 className="text-[13px] font-semibold tracking-tight text-ink-soft">{label}</h2>
      <span className="rounded-full bg-surface-2 px-1.5 text-[11px] font-medium text-ink-soft">
        {count.toLocaleString()}
      </span>
      <span aria-hidden className="h-px flex-1 bg-hairline/70" />
    </div>
  );
}

/** Memoized: typing in the search field must not render every loaded card again. */
const CardList = memo(function CardList({
  hits,
  affiliations,
  onKeep,
  showStatus,
}: {
  hits: SessionHit[];
  affiliations: Map<string, SessionAffiliation>;
  onKeep: (session: Session) => void;
  showStatus?: boolean;
}) {
  return (
    <div className="desktop-card-list px-4">
      {hits.map(({ session }, i) => (
        <motion.div
          key={session.id}
          className="min-w-0"
          initial={{ opacity: 0, y: 6 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{ duration: 0.22, delay: Math.min(i * 0.03, 0.2) }}
        >
          <SessionRow
            session={session}
            affiliation={affiliations.get(session.id)}
            onKeep={onKeep}
            showStatus={showStatus}
          />
        </motion.div>
      ))}
    </div>
  );
});

function FilterChip({
  label,
  count,
  selected,
  onClick,
}: {
  label: string;
  count?: number;
  selected: boolean;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      aria-pressed={selected}
      className={cn(
        "flex h-10 shrink-0 items-center gap-2 rounded-full border px-3.5 text-[13px] font-medium transition-colors",
        selected
          ? "border-accent/70 bg-accent-dim text-accent"
          : "border-hairline text-ink-soft hover:bg-surface-2 hover:text-ink",
      )}
    >
      {label}
      {count != null && (
        <span
          className={cn(
            "rounded-full px-1.5 text-[11px]",
            selected ? "bg-accent/15 text-accent" : "bg-surface-2 text-ink-soft",
          )}
        >
          {count.toLocaleString()}
        </span>
      )}
    </button>
  );
}

function FacetSelect({
  label,
  value,
  options,
  onChange,
}: {
  label: string;
  value: string;
  options: RawSessionFacet[];
  onChange: (value: string) => void;
}) {
  // A selected value stays listed even if the server no longer reports it.
  const known = !value || options.some((option) => option.name === value);
  return (
    <label className="min-w-0 flex-1 text-[11px] font-medium text-ink-muted">
      {label}
      <select
        value={value}
        onChange={(e) => onChange(e.currentTarget.value)}
        className="mt-1 block h-10 w-full min-w-0 truncate rounded-xl border border-hairline bg-surface-1 px-2.5 text-[13px] text-ink"
      >
        <option value="">All</option>
        {!known && <option value={value}>{value}</option>}
        {options.map((option) => (
          <option key={option.name} value={option.name}>
            {option.name} ({option.count.toLocaleString()})
          </option>
        ))}
      </select>
    </label>
  );
}

function EmptyState({
  icon,
  title,
  hint,
  children,
}: {
  icon: ReactNode;
  title: string;
  hint: string;
  children: ReactNode;
}) {
  return (
    <div className="flex flex-col items-center gap-3 px-4 py-16 text-center">
      <div className="flex size-14 items-center justify-center rounded-2xl bg-surface-1 text-ink-muted ring-1 ring-hairline">
        {icon}
      </div>
      <div>
        <p className="text-[15px] font-medium text-ink-soft">{title}</p>
        <p className="mt-1 text-sm text-ink-muted">{hint}</p>
      </div>
      {children}
    </div>
  );
}

export function SessionsScreen() {
  const [newOpen, setNewOpen] = useState(false);
  const [keeping, setKeeping] = useState<Session | null>(null);
  const searchRef = useRef<HTMLInputElement>(null);

  // The URL owns the query, so Back from a session returns to the same results.
  const [params, setParams] = useSearchParams();
  const q = params.get("q") ?? "";
  const project = params.get("project") ?? "";
  const backend = params.get("backend") ?? "";
  const status = params.getAll("status").join(",");
  const filters = useMemo(
    () => SECTIONS.map((s) => s.key).filter((key) => status.split(",").includes(key)),
    [status],
  );
  const [facetsOpen, setFacetsOpen] = useState(Boolean(project || backend));

  // The router renders a new URL in a transition, so `params` can lag behind a quick
  // second change. Each write therefore starts from the last one that was written.
  const latestParams = useRef(params);
  useEffect(() => {
    latestParams.current = params;
  }, [params]);
  const update = (change: Record<string, string | string[]>) => {
    const next = new URLSearchParams(latestParams.current);
    for (const [key, value] of Object.entries(change)) {
      next.delete(key);
      for (const item of [value].flat()) if (item) next.append(key, item);
    }
    latestParams.current = next;
    setParams(next, { replace: true });
  };
  const toggle = (key: SessionSection) => {
    const selected = latestParams.current.getAll("status");
    update({
      status: selected.includes(key) ? selected.filter((f) => f !== key) : [...selected, key],
    });
  };

  const [text, setText] = useState(q);
  const written = useRef(q);
  useEffect(() => {
    // The URL changed from outside the field (Back, or the Sessions tab).
    if (q !== written.current) {
      written.current = q;
      setText(q);
    }
  }, [q]);
  useEffect(() => {
    const next = text.trim();
    if (next === written.current) return;
    const timer = setTimeout(() => {
      written.current = next;
      update({ q: next });
    }, SEARCH_DELAY_MS);
    return () => clearTimeout(timer);
    // `update` reads only refs, so the copy from this render is never stale.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [text]);

  const search = useSessionSearch({ q, filters, project, backend });
  const pages = search.data?.pages;
  // Counts and facets are newest on the last page that was read.
  const latest = pages?.[pages.length - 1];
  const hits = useMemo(() => {
    // A session can move between two page reads; its first position wins.
    const seen = new Set<string>();
    return (pages ?? [])
      .flatMap((page) => page.hits)
      .filter(({ session }) => !seen.has(session.id) && seen.add(session.id));
  }, [pages]);

  const groups = useMemo(
    () => SECTIONS.map((s) => ({ ...s, hits: hits.filter((hit) => hit.section === s.key) })),
    [hits],
  );

  // Authoritative session→case affiliation labels (empty until the Work
  // substrate records links; never inferred). Absent ⇒ session shows standalone.
  const {
    index: affiliations,
    isKnown: affiliationKnown,
    isLoading: affiliationLoading,
  } = useSessionAffiliations();

  const narrowed = Boolean(q || filters.length || project || backend);
  const searching = text.trim() !== q || search.isPlaceholderData;
  const settledEmpty = Boolean(latest) && !search.error && !searching && hits.length === 0;
  const clearAll = () => {
    written.current = "";
    setText("");
    update({ q: "", status: [], project: "", backend: "" });
  };
  const list = { affiliations, onKeep: setKeeping };

  return (
    <div className="pb-8">
      <CompactTopBar
        title="Sessions"
        right={
          <div className="flex items-center gap-1">
            <button
              type="button"
              onClick={() => {
                searchRef.current?.focus({ preventScroll: true });
                searchRef.current?.scrollIntoView({ block: "center" });
              }}
              aria-label="Go to search"
              className="flex size-11 items-center justify-center rounded-full text-ink-soft hover:bg-surface-2 hover:text-ink"
            >
              <Search className="size-5" />
            </button>
            <button
              type="button"
              onClick={() => setNewOpen(true)}
              className="flex size-11 items-center justify-center rounded-full bg-accent-dim/60 text-accent ring-1 ring-accent/30 hover:bg-accent-dim"
              aria-label="New session"
            >
              <Plus className="size-5" />
            </button>
          </div>
        }
      />

      {newOpen && <NewSessionSheet onClose={() => setNewOpen(false)} />}
      {keeping && <SessionKeepSheet session={keeping} onClose={() => setKeeping(null)} />}

      <search className="block pt-3">
        <div className="mx-4 flex h-12 items-center gap-2 rounded-2xl border border-hairline bg-surface-1 pl-3.5 pr-1 focus-within:border-accent/60">
          {searching ? (
            <Loader2 className="size-5 shrink-0 animate-spin text-ink-muted" />
          ) : (
            <Search className="size-5 shrink-0 text-ink-muted" />
          )}
          <input
            ref={searchRef}
            value={text}
            onChange={(e) => setText(e.currentTarget.value)}
            maxLength={MAX_QUERY_CHARS}
            enterKeyHint="search"
            autoComplete="off"
            aria-label="Search all sessions"
            placeholder="Search title, summary, project, path…"
            // 16px keeps iOS from zooming the page on focus.
            className="h-full min-w-0 flex-1 bg-transparent text-[16px] text-ink outline-none! placeholder:text-[14px] placeholder:text-ink-muted"
          />
          {text && (
            <button
              type="button"
              onClick={() => {
                setText("");
                searchRef.current?.focus();
              }}
              aria-label="Clear search"
              className="flex size-10 shrink-0 items-center justify-center text-ink-muted hover:text-ink"
            >
              <X className="size-4" />
            </button>
          )}
          <span aria-hidden className="h-6 w-px shrink-0 bg-hairline" />
          <button
            type="button"
            onClick={() => setFacetsOpen((v) => !v)}
            aria-label="Project and backend filters"
            aria-expanded={facetsOpen}
            className={cn(
              "relative flex size-10 shrink-0 items-center justify-center rounded-xl hover:text-ink",
              project || backend ? "text-accent" : "text-ink-soft",
            )}
          >
            <SlidersHorizontal className="size-5" />
            {(project || backend) && (
              <span aria-hidden className="absolute right-1.5 top-1.5 size-2 rounded-full bg-accent" />
            )}
          </button>
        </div>

        {facetsOpen && (
          <div className="flex gap-3 px-4 pt-3">
            <FacetSelect
              label="Project"
              value={project}
              options={latest?.projects ?? []}
              onChange={(value) => update({ project: value })}
            />
            <FacetSelect
              label="Backend"
              value={backend}
              options={latest?.backends ?? []}
              onChange={(value) => update({ backend: value })}
            />
          </div>
        )}

        <div
          role="group"
          aria-label="Status filters"
          className="flex gap-2 overflow-x-auto px-4 py-3 [scrollbar-width:none]"
        >
          <FilterChip
            label="All"
            count={latest?.counts.all}
            selected={filters.length === 0}
            onClick={() => update({ status: [] })}
          />
          {SECTIONS.map(({ key, filter }) => (
            <FilterChip
              key={key}
              label={filter}
              count={latest?.counts[key]}
              selected={filters.includes(key)}
              onClick={() => toggle(key)}
            />
          ))}
        </div>
      </search>

      {!affiliationKnown && (
        <p role="status" className="px-4 text-xs text-ink-muted">
          {affiliationLoading ? "Loading case links…" : "Case links are unavailable."}
        </p>
      )}
      {(latest?.indexing ?? 0) > 0 && (
        <p role="status" className="px-4 text-xs text-ink-muted">
          Reading {latest!.indexing.toLocaleString()} older sessions. More results can appear.
        </p>
      )}

      {search.isLoading && (
        <div className="space-y-3 px-4 pt-4">
          <SkeletonCard />
          <SkeletonCard />
          <SkeletonCard />
        </div>
      )}

      {search.error && (
        <div role="alert" className="px-4 py-6 text-center text-sm text-bad">
          <p>
            {hits.length > 0
              ? "Live sessions are unavailable. This list may be out of date."
              : "Live sessions are unavailable. Saved recovery data may still exist."}
          </p>
          <button className="mt-2 underline" onClick={() => void search.refetch()}>
            Retry
          </button>
        </div>
      )}

      <div
        aria-busy={searching}
        className={cn("transition-opacity", search.isPlaceholderData && "opacity-60")}
      >
        {latest?.query
          ? // Ranked results stay in the server's order: best match first.
            hits.length > 0 && (
              <>
                <Heading label="Results" count={latest.total} />
                <CardList hits={hits} {...list} />
              </>
            )
          : groups.map(
              ({ key, heading, hits: group }) =>
                group.length > 0 && (
                  <section key={key} aria-label={heading}>
                    <Heading label={heading} count={latest!.section_counts[key]} />
                    <CardList hits={group} {...list} showStatus={key !== "closed"} />
                  </section>
                ),
            )}

        {search.hasNextPage && (
          <div className="flex justify-center px-4 pt-5">
            <Button
              variant="outline"
              onClick={() => void search.fetchNextPage()}
              disabled={search.isFetchingNextPage || search.isPlaceholderData}
            >
              {search.isFetchingNextPage && <Loader2 className="size-4 animate-spin" />}
              Show more · {(latest!.total - hits.length).toLocaleString()} left
            </Button>
          </div>
        )}
      </div>

      {settledEmpty &&
        (narrowed ? (
          <EmptyState
            icon={<Search className="size-7" />}
            title="No matching sessions"
            hint="Every session was searched. Try fewer words or filters."
          >
            <Button variant="outline" size="sm" onClick={clearAll}>
              Clear search and filters
            </Button>
          </EmptyState>
        ) : (
          <EmptyState
            icon={<Inbox className="size-7" />}
            title="No sessions yet"
            hint="Start a session to run your first task."
          >
            <Button variant="outline" size="sm" onClick={() => setNewOpen(true)}>
              + New session
            </Button>
          </EmptyState>
        ))}
    </div>
  );
}
