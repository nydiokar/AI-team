/** How a watched job can end. Mirrors JobTerminalStatus in src/control/job_completion.py. */
export const TERMINAL_JOB_STATUSES = ["done", "failed", "lost", "cancelled", "timed_out"] as const;

export function isTerminalJob(job: { status: string }): boolean {
  return (TERMINAL_JOB_STATUSES as readonly string[]).includes(job.status);
}

export function jobStatusLabel(status: string): string {
  return status.replace("_", " ");
}
