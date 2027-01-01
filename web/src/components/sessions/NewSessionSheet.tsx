/**
 * New session sheet — guided wizard that mirrors the Telegram /session_new flow:
 * pick a backend → (node when mesh workers exist) → pick repo from auto-discovered
 * list → create. Falls back to a free-text path input so power users can type
 * absolute paths. Node selector appears only when live remote workers are online.
 *
 * The SAME wizard now hosts three intents behind one native flow (same UX for all):
 *   • Bare / Worker — create a plain (or Worker-profile) session (POST /api/sessions).
 *   • Manager       — fire the autonomous Manager loop on this repo, with an intent
 *                     + optional done-gate (POST /api/manager). This replaces the
 *                     bespoke, hard-to-find InvokeManagerSheet — a Manager is now
 *                     just a role you pick, exactly like a Worker.
 *   • Fork          — continue a stalled session as a fresh session. This is the
 *                     ORDINARY create flow (same backend→node→repo pick, same mesh
 *                     support), just pre-filled from the source, that records a
 *                     session→session lineage (`continued_from`) and carries the
 *                     marked-message digest onto its first instruction. It is a pure
 *                     SESSION action — it never touches Case membership or role.
 */
import { useState, useRef, useLayoutEffect, useEffect } from "react";
import { useNavigate } from "react-router-dom";
import { X, ChevronRight, FolderOpen } from "lucide-react";
import { Button } from "../ui/Button";
import {
  useCreateSession,
  useInvokeManager,
} from "../../hooks/useSessionActions";
import { useIntentKey } from "../../hooks/useIntentKey";
import { useModels, useProjects, useTargets } from "../../hooks/useLiveData";
import { useForkStore } from "../../stores/forkStore";
import { useManagerBootStore } from "../../stores/managerBootStore";
import { cn } from "../../lib/cn";
import { NEW_SESSION_BACKENDS, retiredBackendReason } from "../../lib/backends";

// [A82 Stage 8a] Retired backends (the OpenCode CLI) are not offered.
const BACKENDS = NEW_SESSION_BACKENDS;

type Step = "backend" | "node" | "repo";
export type SessionRole = "bare" | "worker" | "manager";

/** [Session-fork] Context handed to the sheet when it is opened as a fork. The
 *  digest is the verbatim marked-message transcript; it is stashed client-side and
 *  attached to the new session's first instruction (never pasted as a message). */
export interface ForkContext {
  sourceSessionId: string;
  digest: string;
  backend: string;
  nodeId: string;
  repoPath: string;
  model?: string | null;
}

/** Auto-growing textarea: expands with its content from a comfortable minimum,
 *  then caps (via max-height in `className`) and scrolls — the intent / done-gate
 *  fields never feel cramped and never blow the sheet open. Pure & controlled:
 *  the height is derived from `value`, there is no hidden state. */
function GrowTextarea({
  value,
  onChange,
  minRows = 2,
  className,
  placeholder,
}: {
  value: string;
  onChange: (v: string) => void;
  minRows?: number;
  className?: string;
  placeholder?: string;
}) {
  const ref = useRef<HTMLTextAreaElement>(null);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${el.scrollHeight}px`;
  }, [value]);
  return (
    <textarea
      ref={ref}
      value={value}
      onChange={(e) => onChange(e.target.value)}
      rows={minRows}
      placeholder={placeholder}
      className={className}
    />
  );
}

export function NewSessionSheet({
  onClose,
  initialRole,
  fork,
}: {
  onClose: () => void;
  /** Preselect a role (e.g. "manager" when opened from the Work screen). */
  initialRole?: SessionRole;
  /** When present, the sheet forks `fork.sourceSessionId` instead of creating. */
  fork?: ForkContext;
}) {
  const navigate = useNavigate();
  const create = useCreateSession();
  const invoke = useInvokeManager();
  const intent = useIntentKey();
  const setCarry = useForkStore((s) => s.setCarry);
  const setBoot = useManagerBootStore((s) => s.setBoot);

  const isFork = !!fork;
  // A fork is the ordinary create flow, pre-filled from the source — the FULL
  // wizard (backend → node → repo), so it works on the mesh exactly like "+".
  const [step, setStep] = useState<Step>("backend");
  // A fork of a retired-backend session pre-selects its successor backend.
  const [backend, setBackend] = useState<string>(
    retiredBackendReason(fork?.backend) ? "opencode-server" : (fork?.backend ?? "claude"),
  );
  const [nodeId, setNodeId] = useState<string>(fork?.nodeId ?? "__local__");
  const [repoPath, setRepoPath] = useState<string>(fork?.repoPath ?? "");
  const [model, setModel] = useState<string | null>(fork?.model ?? null);
  // Role is ORTHOGONAL to fork. A fork carries prior context (lineage + marked
  // digest); the role (bare / worker / manager) is a separate behavioral+tools axis.
  // Any role can be forked — bare/worker via the create pipeline, manager via
  // /api/manager (which now accepts the same fork seed). Default bare.
  const [role, setRole] = useState<SessionRole>(initialRole ?? "bare");
  const [objective, setObjective] = useState("");
  const [criteria, setCriteria] = useState("");
  const [manualMode, setManualMode] = useState(false);
  const manualRef = useRef<HTMLInputElement>(null);

  const { data: targets, isError: targetsFailed } = useTargets();
  // Every session runs on a connected worker, including one on this server.
  const liveNodes = (targets ?? []).filter(
    (t) => t.id !== "__local__" && t.live,
  );
  const asksForNode = liveNodes.length > 1;
  const onlyNodeId = liveNodes.length === 1 ? liveNodes[0].id : undefined;

  const { data: projects, isLoading: projectsLoading } = useProjects(nodeId);
  const { data: modelOptions, isLoading: modelsLoading } = useModels(backend, nodeId);

  useEffect(() => {
    if (!modelOptions?.length) return;
    if (modelOptions.some((option) => option.name === model)) return;
    setModel(modelOptions.find((option) => option.is_default)?.name ?? modelOptions[0].name);
  }, [model, modelOptions]);

  const isManager = role === "manager";
  const pending = create.isPending || invoke.isPending;
  const anyError = create.isError || invoke.isError;
  const errorMsg = create.error?.message ?? invoke.error?.message;

  // Only a Manager needs an explicit confirm (it also needs an intent), so tapping a
  // repo only SELECTS it there. Bare / Worker / Fork keep the one-tap "pick repo =
  // go" flow — a fork carries its context automatically, so no extra input.
  const needsExplicitSubmit = isManager || manualMode || modelsLoading || modelOptions !== undefined;

  // Progressive disclosure: for a Manager the big repo list is only useful UNTIL a
  // repo is picked. Once one is chosen from the list, collapse it to a one-line chip
  // and give the whole sheet to the Intent — so the picker stops hogging the screen.
  const repoChosen = !!repoPath.trim();
  const managerFormOpen = isManager && repoChosen && !manualMode;
  const repoName = repoPath.split(/[\\/]/).filter(Boolean).pop() ?? repoPath;

  const chooseBackend = (b: string) => {
    setBackend(b);
    // The node step also covers a list that is still loading or empty.
    setStep("node");
  };

  const chooseNode = (nid: string) => {
    setNodeId(nid);
    setStep("repo");
  };

  // One connected worker leaves nothing to choose.
  useLayoutEffect(() => {
    if (step !== "node" || !onlyNodeId) return;
    setNodeId(onlyNodeId);
    setStep("repo");
  }, [step, onlyNodeId]);

  const chooseRepo = (path: string) => {
    setRepoPath(path);
    if (!needsExplicitSubmit) submitWith(path);
  };

  const submitWith = (path: string) => {
    const p = path.trim();
    if (!p || pending) return;

    if (isManager) {
      const obj = objective.trim();
      if (!obj) return;
      // [Manager-fork] A forked Manager carries the SAME seed as a bare/worker fork —
      // lineage + the marked digest — but the context rides in server-side on the
      // Manager's first assignment turn (invoke_manager), NOT deferred to a Composer
      // send. So there is no setCarry here: the seed is delivered at boot.
      const args = {
        objective: obj,
        repoPath: p,
        backend,
        model: model ?? undefined,
        nodeId,
        completionCriteria: criteria.trim() || undefined,
        continuedFrom: isFork ? fork!.sourceSessionId : undefined,
        continueInline: isFork ? fork!.digest : undefined,
      };
      invoke.mutate(
        { ...args, idempotencyKey: intent.keyFor(args) },
        {
          onError: intent.settle,
          onSuccess: (res) => {
            intent.settle();
            // Stash an optimistic boot record so the session timeline shows the
            // assignment (goal + any forked prior context) IMMEDIATELY — the real
            // turn is delivered server-side and only lands in the transcript once
            // the boot turn completes, otherwise the operator is blind meanwhile.
            if (res?.session_id) {
              setBoot(res.session_id, {
                objective: obj,
                hasPriorContext: isFork,
                createdAt: new Date().toISOString(),
              });
            }
            onClose();
            if (res?.case_id) navigate(`/work/${res.case_id}`);
            else if (res?.session_id) navigate(`/sessions/${res.session_id}`);
          },
        },
      );
      return;
    }

    // Bare / Worker / Fork all go through the ordinary create pipeline (mesh-capable).
    // A fork just adds `continuedFrom` (session lineage) and stashes the marked-message
    // digest so the new session's FIRST instruction carries it in.
    const args = {
      backend,
      repoPath: p,
      nodeId,
      model: model ?? undefined,
      roleBoot: role === "worker" ? "worker" : undefined,
      continuedFrom: isFork ? fork!.sourceSessionId : undefined,
    };
    create.mutate(
      { ...args, idempotencyKey: intent.keyFor(args) },
      {
        onError: intent.settle,
        onSuccess: (env) => {
          intent.settle();
          const id = env.session?.session_id;
          if (id && isFork && fork) setCarry(id, { continueInline: fork.digest });
          onClose();
          if (id) navigate(`/sessions/${id}`);
        },
      },
    );
  };

  const submit = () => submitWith(repoPath);
  const submitDisabled =
    !repoPath.trim() || pending || modelsLoading || !model || (isManager && !objective.trim());

  const backendLabel = BACKENDS.find((b) => b.id === backend)?.label ?? backend;
  const headerTitle = isFork
    ? isManager
      ? "Continue as Manager"
      : "Continue in a new session"
    : isManager
      ? "Invoke Manager"
      : "New session";
  const submitLabel = isManager
    ? invoke.isPending ? "Invoking…" : "Invoke Manager"
    : create.isPending ? "Creating…" : "Create session";

  // Intent + Done-gate, shared between the collapsed-picker view and manual-path
  // view so there is exactly one copy of the composer.
  const managerFields = (
    <>
      <label className="mb-1 block text-xs text-ink-muted">Intent</label>
      <GrowTextarea
        value={objective}
        onChange={setObjective}
        minRows={4}
        placeholder="continue the work on this project"
        className="mb-3 block max-h-60 w-full resize-none overflow-y-auto rounded-lg border border-hairline bg-surface-1 px-3 py-2.5 text-[14px] leading-relaxed text-ink placeholder:text-ink-muted focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent/40"
      />
      <label className="mb-1 block text-xs text-ink-muted">
        Done gate <span className="text-ink-muted/70">(optional)</span>
      </label>
      <GrowTextarea
        value={criteria}
        onChange={setCriteria}
        minRows={2}
        placeholder="what 'done' means — demanded at close"
        className="block max-h-40 w-full resize-none overflow-y-auto rounded-lg border border-hairline bg-surface-1 px-3 py-2.5 text-[13px] leading-relaxed text-ink placeholder:text-ink-muted focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent/40"
      />
    </>
  );

  return (
    <div
      className="fixed inset-0 z-50 flex items-end justify-center bg-black/50"
      onClick={onClose}
    >
      <div
        className="card-elev flex max-h-[90dvh] w-full max-w-[480px] flex-col rounded-t-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header — pinned; never scrolls under the on-screen keyboard */}
        <div className="flex shrink-0 items-center justify-between px-5 pb-2 pt-5">
          <div className="flex items-center gap-2">
            {step !== "backend" && (
              <button
                onClick={() => setStep(step === "repo" && asksForNode ? "node" : "backend")}
                className="flex size-7 items-center justify-center rounded-full text-ink-soft hover:bg-surface-2"
                aria-label="Back"
              >
                <ChevronRight className="size-4 rotate-180" />
              </button>
            )}
            <h2 className="text-base font-semibold text-ink">
              {step === "backend" && headerTitle}
              {step === "node" && `${backendLabel} — choose machine`}
              {step === "repo" && (isFork || isManager ? headerTitle : `${backendLabel} — pick repo`)}
            </h2>
          </div>
          <button
            onClick={onClose}
            className="flex size-8 items-center justify-center rounded-full text-ink-soft hover:bg-surface-2"
            aria-label="Close"
          >
            <X className="size-5" />
          </button>
        </div>

        {/* Scrollable body — the focused field auto-scrolls into view here, so the
            keyboard can never crush or hide the inputs / submit button. */}
        <div className="min-h-0 flex-1 overflow-y-auto px-5 pb-8 pt-1">
        {isFork && (
          <p className="mt-1 mb-3 text-xs text-ink-muted">
            A fresh session (fresh cache) that continues this thread — pick backend,
            machine and repo like any new session. Your marked messages ride in on the
            first instruction, and it's linked back to the session you continued.
          </p>
        )}

        {/* Step 1: Backend */}
        {step === "backend" && (
          <>
            <p className="mt-1 mb-3 text-xs text-ink-muted">
              Choose the AI backend for this session.
            </p>
            <div className="flex flex-col gap-2">
              {BACKENDS.map((b) => (
                <button
                  key={b.id}
                  onClick={() => chooseBackend(b.id)}
                  className="flex items-center gap-3 rounded-xl border border-hairline bg-surface-1 px-4 py-3 text-[14px] text-ink hover:bg-surface-2"
                >
                  <span className="text-lg">{b.icon}</span>
                  <span className="font-medium">{b.label}</span>
                  <ChevronRight className="ml-auto size-4 text-ink-muted" />
                </button>
              ))}
            </div>
          </>
        )}

        {/* Step 2: Node (skipped when exactly one worker is connected) */}
        {step === "node" && (
          <>
            <p className="mt-1 mb-3 text-xs text-ink-muted">
              {asksForNode
                ? "Which machine should run this session?"
                : targets
                  ? "No worker is connected, so no session can run. Start the worker and this screen continues by itself. On the server, main.py doctor shows what is wrong."
                  : targetsFailed
                    ? "Couldn't load the workers. Check the connection to the server."
                    : "Looking for connected workers…"}
            </p>
            <div className="flex flex-col gap-2">
              {liveNodes.map((t) => (
                <button
                  key={t.id}
                  onClick={() => chooseNode(t.id)}
                  className="flex items-center gap-3 rounded-xl border border-hairline bg-surface-1 px-4 py-3 text-[14px] text-ink hover:bg-surface-2"
                >
                  <span className="text-lg">🌐</span>
                  <div className="min-w-0 flex-1 text-left">
                    <p className="font-medium">{t.id}</p>
                    {t.tailscaleIp && (
                      <p className="text-[11px] font-mono text-ink-muted">{t.tailscaleIp}</p>
                    )}
                  </div>
                  <ChevronRight className="size-4 text-ink-muted" />
                </button>
              ))}
            </div>
          </>
        )}

        {/* Step 3: Repo */}
        {step === "repo" && (
          <>
            {/* Role — orthogonal to fork. Bare (plain), Worker (worker profile), or
                Manager (drives workers). Shown for BOTH a fresh session and a fork:
                a fork can wake in any role and still carry its prior context (lineage
                + marked digest). Manager forks route through /api/manager, which now
                accepts the same fork seed and delivers it on the first assignment. */}
            <div className="mb-3 mt-1">
              <p className="mb-1.5 text-xs text-ink-muted">
                {isFork ? "Continue as" : "Session role"}
              </p>
              <div className="flex gap-2">
                {([
                  { id: "bare", label: "Bare", hint: "plain session" },
                  { id: "worker", label: "Worker", hint: "worker profile" },
                  { id: "manager", label: "Manager", hint: "drives workers" },
                ] as const).map((r) => (
                  <button
                    key={r.id}
                    onClick={() => setRole(r.id)}
                    className={cn(
                      "flex-1 rounded-xl border px-2.5 py-2 text-left text-[13px] transition",
                      role === r.id
                        ? "border-accent/40 bg-accent-dim/40 text-ink ring-1 ring-accent/30"
                        : "border-hairline bg-surface-1 text-ink hover:bg-surface-2",
                    )}
                  >
                    <span className="font-medium">{r.label}</span>
                    <span className="ml-1 text-[10px] text-ink-muted">{r.hint}</span>
                  </button>
                ))}
              </div>
            </div>

            <div className="mb-3">
              <p className="mb-1.5 text-xs text-ink-muted">Model on {nodeId}</p>
              {modelsLoading && <p className="py-2 text-sm text-ink-muted">Discovering models…</p>}
              {!modelsLoading && (modelOptions ?? []).length === 0 && (
                <p className="py-2 text-sm text-bad">This node has not advertised any models.</p>
              )}
              <div className="flex flex-wrap gap-2">
                {(modelOptions ?? []).map((option) => (
                  <button
                    key={option.name}
                    onClick={() => setModel(option.name)}
                    className={cn(
                      "rounded-xl border px-3 py-2 text-left text-[12px] transition",
                      model === option.name
                        ? "border-accent/40 bg-accent-dim/40 text-ink ring-1 ring-accent/30"
                        : "border-hairline bg-surface-1 text-ink hover:bg-surface-2",
                    )}
                  >
                    <span className="font-mono">{option.name}</span>
                    {option.is_default && <span className="ml-1 text-ink-muted">(default)</span>}
                  </button>
                ))}
              </div>
            </div>

            {/* Manager composer — appears once a repo is picked from the list. The
                repo collapses to a one-line chip so the intent gets the whole sheet. */}
            {managerFormOpen && (
              <div className="mb-3">
                <p className="mb-1 text-xs text-ink-muted">Repo</p>
                <div className="mb-3 flex items-center gap-2.5 rounded-lg border border-hairline bg-surface-1 px-3 py-2">
                  <FolderOpen className="size-4 shrink-0 text-ink-muted" />
                  <div className="min-w-0 flex-1">
                    <p className="truncate text-[13px] font-medium text-ink">{repoName}</p>
                    <p className="truncate font-mono text-[10px] text-ink-muted">{repoPath}</p>
                  </div>
                  <button
                    onClick={() => { setRepoPath(""); setManualMode(false); }}
                    className="shrink-0 rounded-md px-2 py-1 text-xs text-accent hover:bg-surface-2"
                  >
                    Change
                  </button>
                </div>
                {managerFields}
              </div>
            )}

            {/* Repo picker — the big discovery list. Hidden once a Manager has picked
                a repo (it lives in the chip above), so it never hogs the screen. */}
            {!managerFormOpen && (
              <>
                <p className="mt-1 mb-3 text-xs text-ink-muted">
                  {nodeId === "__local__" ? "Repos found in your workspace:" : `Repos on ${nodeId}:`}
                </p>

                {/* Auto-discovered list */}
                {!manualMode && (
                  <>
                    {projectsLoading && (
                      <p className="py-4 text-center text-sm text-ink-muted">Scanning repos…</p>
                    )}
                    {!projectsLoading && (projects ?? []).length === 0 && (
                      <p className="py-2 text-center text-sm text-ink-muted">
                        No repos found.{" "}
                        <button
                          className="text-accent underline"
                          onClick={() => { setManualMode(true); setTimeout(() => manualRef.current?.focus(), 50); }}
                        >
                          Type a path
                        </button>
                      </p>
                    )}
                    <div className="mb-3 max-h-52 overflow-y-auto space-y-1.5">
                      {(projects ?? []).map((p) => (
                        <button
                          key={p.path}
                          onClick={() => chooseRepo(p.path)}
                          disabled={pending}
                          className={cn(
                            "flex w-full items-center gap-3 rounded-xl border px-4 py-2.5 text-left text-[13px] transition disabled:opacity-50",
                            repoPath === p.path
                              ? "border-accent/40 bg-accent-dim/40 text-ink ring-1 ring-accent/30"
                              : "border-hairline bg-surface-1 text-ink hover:bg-surface-2",
                          )}
                        >
                          <FolderOpen className="size-4 shrink-0 text-ink-muted" />
                          <div className="min-w-0">
                            <p className="font-medium truncate">{p.name}</p>
                            <p className="truncate font-mono text-[10px] text-ink-muted">{p.path}</p>
                          </div>
                        </button>
                      ))}
                    </div>

                    {(projects ?? []).length > 0 && (
                      <button
                        className="mb-3 text-xs text-accent hover:underline"
                        onClick={() => { setManualMode(true); setTimeout(() => manualRef.current?.focus(), 50); }}
                      >
                        Or type a path manually
                      </button>
                    )}
                  </>
                )}

                {/* Manual path input */}
                {manualMode && (
                  <>
                    <input
                      ref={manualRef}
                      value={repoPath}
                      onChange={(e) => setRepoPath(e.target.value)}
                      placeholder="C:/Users/you/Projects/your-repo"
                      className="mb-2 w-full rounded-lg border border-hairline bg-surface-1 px-3 py-2.5 font-mono text-[13px] text-ink placeholder:text-ink-muted focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent/40"
                      onKeyDown={(e) => e.key === "Enter" && submit()}
                    />
                    {(projects ?? []).length > 0 && (
                      <button
                        className="mb-3 text-xs text-accent hover:underline"
                        onClick={() => setManualMode(false)}
                      >
                        ← Back to list
                      </button>
                    )}
                    {/* A Manager typing a path still gets the composer, right below the
                        compact input — no big list competing for space. */}
                    {isManager && managerFields}
                  </>
                )}
              </>
            )}

            {anyError && (
              <p className="mb-3 text-[12px] text-bad">
                Couldn't {isFork ? "fork" : isManager ? "invoke" : "create"}: {String(errorMsg ?? "unknown")}.
              </p>
            )}

            {(needsExplicitSubmit) && (
              <Button
                className="w-full"
                disabled={submitDisabled}
                onClick={submit}
              >
                {submitLabel}
              </Button>
            )}
          </>
        )}
        </div>
      </div>
    </div>
  );
}
