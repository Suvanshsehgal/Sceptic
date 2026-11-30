import React from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  Activity, ArrowRight, Bot, CheckCircle2, ExternalLink, HeartPulse, RotateCcw, ShieldCheck, Store,
} from 'lucide-react';
import { DemoAgentStatus, DemoState, fetchDemoState, postDemoAction } from '../api';
import { useAuth } from '../context/AuthContext';
import { Button, Card, EmptyState, ErrorBanner, InfoNote, StatCard, Tone } from './ui';

const STEPS = [
  { id: 'shop', label: 'Shop', role: 'Deployed website', icon: Store },
  { id: 'watchdog', label: 'Watchdog', role: 'Health, errors, latency', icon: Activity },
  { id: 'gatekeeper', label: 'Gatekeeper', role: 'Is the right release live?', icon: ShieldCheck },
  { id: 'advisor', label: 'Advisor', role: 'CrewAI agent over A2A', icon: Bot },
  { id: 'rollback', label: 'Rollback', role: 'Five safety checks', icon: RotateCcw },
  { id: 'recovery', label: 'Recovery', role: 'Confirmed by Watchdog', icon: HeartPulse },
] as const;

const STATUS: Record<DemoAgentStatus, { word: string; box: string; text: string }> = {
  idle: { word: 'Standing by', box: 'border-line', text: 'text-ink-subtle' },
  running: { word: 'Working', box: 'border-accent bg-accent-soft animate-pulse', text: 'text-accent' },
  waiting: { word: 'Needs approval', box: 'border-warning bg-warning/10', text: 'text-warning' },
  warn: { word: 'Partial', box: 'border-warning/60', text: 'text-warning' },
  ok: { word: 'OK', box: 'border-success/60', text: 'text-success' },
  fail: { word: 'Failing', box: 'border-danger bg-danger/10', text: 'text-danger' },
};

const PHASES: Record<string, { text: string; tone: string }> = {
  IDLE: { text: 'Not running', tone: 'text-ink-muted' },
  MONITORING: { text: 'Monitoring', tone: 'text-success' },
  SUSPECT: { text: 'Something looks wrong', tone: 'text-warning' },
  ADVISING: { text: 'Incident: asking the advisor', tone: 'text-danger' },
  AWAITING_APPROVAL: { text: 'Incident: waiting for your approval', tone: 'text-warning' },
  ROLLING_BACK: { text: 'Rolling back', tone: 'text-accent' },
  VERIFYING: { text: 'Verifying recovery', tone: 'text-accent' },
  RECOVERED: { text: 'Recovered', tone: 'text-success' },
  NEEDS_ATTENTION: { text: 'Needs a person', tone: 'text-danger' },
};

const LEVEL_TEXT: Record<string, string> = {
  ok: 'text-success', info: 'text-ink', warn: 'text-warning', error: 'text-danger',
};

function Chart({ title, values, limit, format }: {
  title: string;
  values: number[];
  limit: number;
  format: (v: number) => string;
}) {
  const max = Math.max(limit * 1.5, ...values);
  const y = (v: number) => 100 - (v / max) * 100;
  const points = values.map((v, i) => `${(i / Math.max(values.length - 1, 1)) * 100},${y(v)}`).join(' ');
  const latest = values.length ? values[values.length - 1] : null;
  return (
    <div className="rounded-lg border border-line bg-surface p-4">
      <div className="flex items-baseline justify-between gap-2">
        <span className="text-[13px] text-ink-muted">{title}</span>
        <span className="text-xs text-ink-subtle">alert above {format(limit)}</span>
      </div>
      <svg viewBox="0 0 100 100" preserveAspectRatio="none" className="mt-2 h-24 w-full" role="img"
        aria-label={`${title}, latest ${latest === null ? 'not available' : format(latest)}`}>
        <line x1="0" x2="100" y1={y(limit)} y2={y(limit)} stroke="var(--color-danger)" strokeDasharray="3 3"
          vectorEffect="non-scaling-stroke" />
        <polyline fill="none" stroke="var(--color-accent)" strokeWidth="2" points={points}
          vectorEffect="non-scaling-stroke" />
      </svg>
    </div>
  );
}

function Pipeline({ data }: { data: DemoState }) {
  const active = data.shop.releases.find((r) => r.active);
  const shopStatus: DemoAgentStatus = !active ? 'idle'
    : !active.healthy || (active.fault && (active.fault.error_rate || active.fault.latency_ms)) ? 'fail' : 'ok';
  return (
    <ol className="grid grid-cols-1 gap-2 sm:grid-cols-2 xl:flex xl:items-stretch">
      {STEPS.map((step, index) => {
        const agent = step.id === 'shop'
          ? { status: shopStatus, detail: active ? `Serving ${active.commit_sha}` : 'No release reachable' }
          : data.agents[step.id];
        const style = STATUS[agent.status] ?? STATUS.idle;
        const Icon = step.icon;
        return (
          <React.Fragment key={step.id}>
            <li className={`flex-1 rounded-lg border-2 bg-surface p-3.5 transition-colors ${style.box}`}>
              <div className="flex items-center gap-2">
                <Icon className={`h-4 w-4 shrink-0 ${style.text}`} />
                <span className="text-sm font-semibold text-ink">{step.label}</span>
              </div>
              <div className="mt-1 text-[11px] text-ink-subtle">{step.role}</div>
              <div className={`mt-2 text-[13px] font-medium ${style.text}`}>{style.word}</div>
              {agent.detail && <div className="mt-1 line-clamp-3 break-words text-xs text-ink-muted" title={agent.detail}>{agent.detail}</div>}
            </li>
            {index < STEPS.length - 1 && (
              <li aria-hidden className="hidden items-center xl:flex"><ArrowRight className="h-4 w-4 text-ink-subtle" /></li>
            )}
          </React.Fragment>
        );
      })}
    </ol>
  );
}

export const LiveDemoPage: React.FC = () => {
  const { user } = useAuth();
  const queryClient = useQueryClient();
  const [autoRollback, setAutoRollback] = React.useState(true);
  const state = useQuery({
    queryKey: ['live-demo'], queryFn: fetchDemoState, enabled: !!user, refetchInterval: 1500, retry: false,
  });
  const action = useMutation({
    mutationFn: ({ name, body }: { name: string; body?: unknown }) => postDemoAction(name, body),
    onSettled: () => queryClient.invalidateQueries({ queryKey: ['live-demo'] }),
  });
  const run = (name: string, body?: unknown) => action.mutate({ name, body });

  if (!user) {
    return <EmptyState title="Sign in to open the live demo" description="The demo controls a deployed service, so it needs an account." />;
  }
  if (state.isError) return <ErrorBanner title="The live demo is unavailable" message={(state.error as Error).message} />;
  if (!state.data) return <p className="text-sm text-ink-muted">Loading the demo...</p>;

  const data = state.data;
  const phase = PHASES[data.phase] ?? PHASES.IDLE;
  const latest = data.history[data.history.length - 1];
  const busy = action.isPending;
  const onV2 = data.deployment?.commit_sha === 'shop-v2';
  const percent = (v: number) => `${(v * 100).toFixed(0)}%`;
  const secs = (v: number) => `${v.toFixed(2)}s`;

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-line bg-surface p-4">
        <div>
          <div className="text-[11px] uppercase tracking-[0.14em] text-ink-subtle">Pipeline state</div>
          <div role="status" className={`text-xl font-semibold ${phase.tone}`}>{phase.text}</div>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <a href={data.shop_url} target="_blank" rel="noreferrer" className="inline-flex items-center gap-1.5 text-sm text-accent">
            Open the shop <ExternalLink className="h-3.5 w-3.5" />
          </a>
          {data.running ? (
            <Button variant="danger" disabled={busy} onClick={() => run('stop')}>Stop monitoring</Button>
          ) : (
            <>
              <label className="flex items-center gap-2 text-sm text-ink-muted">
                <input type="checkbox" checked={autoRollback} onChange={(e) => setAutoRollback(e.target.checked)} />
                Roll back automatically
              </label>
              <Button variant="primary" disabled={busy} onClick={() => run('start', { auto_rollback: autoRollback })}>Start demo</Button>
            </>
          )}
        </div>
      </div>

      {action.isError && <ErrorBanner title="That action failed" message={(action.error as Error).message} />}
      {data.shop.error && <ErrorBanner title="Demo shop unreachable" message={data.shop.error} />}

      <Pipeline data={data} />

      {data.phase === 'AWAITING_APPROVAL' && (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-warning bg-warning/10 p-4">
          <span className="text-sm text-ink">The agents want to roll back. Nothing changes until you approve.</span>
          <Button variant="primary" disabled={busy} onClick={() => run('approve')}>Approve rollback</Button>
        </div>
      )}

      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        {data.shop.releases.map((release) => {
          const tone = !release.healthy ? 'text-danger' : release.active ? 'text-success' : 'text-ink-muted';
          const fault = release.fault && (release.fault.error_rate || release.fault.latency_ms)
            ? `Fault: ${release.fault.error_rate}% errors, ${release.fault.latency_ms} ms delay` : 'No injected fault';
          return (
            <div key={release.commit_sha} className={`rounded-lg border-2 bg-surface p-4 ${release.active ? 'border-accent' : 'border-line'}`}>
              <div className="flex items-center justify-between gap-2">
                <span className="font-mono text-sm text-ink">{release.commit_sha}</span>
                <span className={`text-xs font-semibold uppercase ${release.active ? 'text-accent' : 'text-ink-subtle'}`}>
                  {release.active ? 'Receiving traffic' : 'On standby'}
                </span>
              </div>
              <div className={`mt-2 flex items-center gap-1.5 text-sm ${tone}`}>
                <CheckCircle2 className="h-3.5 w-3.5" /> {release.healthy ? 'Running' : 'Not responding'}
              </div>
              <div className="mt-1 text-xs text-ink-muted">{release.healthy ? fault : 'Container stopped or frozen'}</div>
            </div>
          );
        })}
      </div>

      {data.running && (
        <Card title="Disrupt the service" description="Deploy the new release, then break it here or stop its container on the server.">
          <div className="flex flex-wrap gap-2">
            <Button variant="primary" disabled={busy || onV2} onClick={() => run('deploy-v2')}>1. Deploy release 2.0.0</Button>
            <Button variant="danger" disabled={busy} onClick={() => run('fault', { kind: 'errors' })}>Inject errors</Button>
            <Button variant="danger" disabled={busy} onClick={() => run('fault', { kind: 'slow' })}>Slow it down</Button>
            <Button variant="danger" disabled={busy} onClick={() => run('drift')}>Cause drift</Button>
            <Button disabled={busy} onClick={() => run('fault', { kind: 'clear' })}>Clear fault</Button>
          </div>
          {!onV2 && (
            <div className="mt-3">
              <InfoNote>Release 1.0.0 is the first release, so there is nothing to roll back to. Deploy 2.0.0 before breaking it.</InfoNote>
            </div>
          )}
        </Card>
      )}

      <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
        <StatCard label="Health" value={latest?.health ?? 'n/a'} tone={(latest?.health === 'healthy' ? 'success' : latest ? 'danger' : 'neutral') as Tone} />
        <StatCard label="Error rate" value={latest?.error_rate == null ? 'n/a' : percent(latest.error_rate)} tone={(latest?.error_rate ?? 0) > 0.05 ? 'danger' : 'neutral'} />
        <StatCard label="p95 latency" value={latest?.latency_p95 == null ? 'n/a' : secs(latest.latency_p95)} tone={(latest?.latency_p95 ?? 0) > 0.5 ? 'warning' : 'neutral'} />
        <StatCard label="Time to recover" value={data.recovery_seconds == null ? 'n/a' : `${data.recovery_seconds}s`} hint="From detection to healthy" />
      </div>

      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        <Chart title="Error rate" values={data.history.map((h) => h.error_rate ?? 0)} limit={0.05} format={percent} />
        <Chart title="p95 latency" values={data.history.map((h) => h.latency_p95 ?? 0)} limit={0.5} format={secs} />
      </div>

      <Card title="Agent flow log" description="Newest first" padded={false}>
        {data.events.length === 0 ? (
          <p className="p-5 text-sm text-ink-subtle">Start the demo to see each agent's steps.</p>
        ) : (
          <ul className="max-h-96 divide-y divide-line overflow-y-auto">
            {data.events.map((event) => (
              <li key={event.id} className="flex flex-wrap gap-x-4 gap-y-1 px-5 py-2.5 text-[13px]">
                <span className="tabular font-mono text-ink-subtle">{new Date(event.time).toLocaleTimeString()}</span>
                <span className="w-24 font-mono uppercase text-accent">{event.agent}</span>
                <span className={`min-w-0 flex-1 break-words ${LEVEL_TEXT[event.level] ?? 'text-ink'}`}>{event.message}</span>
              </li>
            ))}
          </ul>
        )}
      </Card>
    </div>
  );
};
