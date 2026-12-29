export type { CliSurface } from './cli-surface.js'
export type Args = { mode: string; plan: string; question: string; revs?: string; extra_flags: string[] }
export type FollowUp = { tool: string; args: Args; human?: string; unparseable?: false } | { unparseable: true; note: string; args?: never }
export type Outcome = {
  state: ResultState;
  ok: boolean;
  exit?: number | null;
  argv?: string[] | null;
  anchor?: string;
  result?: object | null;
  artifacts?: object;
  next?: FollowUp | null;
  message?: string;
  output?: string;
  stderr?: string;
  run_id?: string | null;
  log?: string | null;
  polls?: number;
  stdout_truncated?: boolean;
  launch_state?: string | null;
  continuations?: number;
  relays?: { attempted: number; delivered: number; rejected: number; unavailable: number };
  instructions?: string;
  instructions_error?: string;
  resume_command?: string;
  resume_why?: string;
  resume_markdown?: string;
  session_model?: string;
  options?: unknown[];
  user_next_step?: object;
  nested_exec?: object;
  reason?: string;
  abort_dispatched?: boolean;
  abort_timed_out?: boolean;
  abort_command?: object;
  warning?: string;
  error?: string;
  run_may_be_live?: boolean;
  status_command?: FollowUp;
  [key: `commit_${string}`]: unknown;
}
export type SessionContext = Pick<import('@opencode/plugin').Plugin.Context, 'session' | 'location'>

export type ResultState = 'done' | 'error' | 'nothing-to-do' | 'needs-human' | 'running' | 'died' | 'partial'
export type ResultPayload = {
  state?: ResultState; mode?: string | null; phase?: string | null;
  exit?: number; next?: string | null; artifacts?: string[];
  [key: string]: unknown;
}
export type ChildResult = {
  code: number | null; spawnError: string | null;
  result: ResultPayload | null; resultRaw: string | null;
  stdout: string; stderr: string; truncated: boolean;
  banner: Record<string, string>; aborted: boolean; timedOut: boolean; argv: string[];
}
