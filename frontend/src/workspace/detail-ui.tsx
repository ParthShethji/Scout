// Small helpers shared by the detail screens (negotiation, quick-commerce cart, timeline). Owned by workstream C.
import React, {useCallback, useEffect, useRef, useState} from 'react';
import {AlertCircle, ArrowLeft, RotateCcw} from 'lucide-react';
import {ApiError} from './api';
import './tokens.css';
import './detail.css';

export interface DetailProps { taskId: string; lineId?: string; navigate: (hash: string) => void }

/** Error codes that need specific guidance rather than the server's raw message. */
const GUIDANCE: Record<string, string> = {
  zepto_session_expired: 'Your Zepto sign-in has expired. Reconnect Zepto from onboarding (step 3), then try again.',
  delivery_address_required: 'Zepto needs a delivery address before it can build this cart. Add or select an address in your Zepto account, then try again.',
  approval_required: 'This needs your approval first.',
  approval_expired: 'The approval expired. Ask for a fresh approval to continue.',
  approval_mismatch: 'Something changed since you approved. Review and approve again.',
  approval_consumed: 'That approval was already used.',
  not_found: 'We could not find this. It may have been removed.',
  invalid_state: 'That step is not available right now. Refresh to see the latest state.',
  over_budget: 'This would go over your budget, so nothing was paid. Remove something or raise the budget.',
  over_item_cap: 'This is above your per-item limit, so nothing was paid. Raise the limit in Profile & guardrails if you want it.',
};

export function describeError(e: unknown): {code: string; message: string} {
  if (e instanceof ApiError) return {code: e.code, message: GUIDANCE[e.code] ?? e.message};
  if (e instanceof Error) return {code: 'error', message: e.message || 'Something went wrong'};
  return {code: 'error', message: 'Something went wrong'};
}

/** USDC with trailing zeros trimmed: 10000 units -> "0.01 USDC". */
export function usdcShort(units: number | null | undefined): string {
  if (units == null) return '—';
  return (units / 1e6).toFixed(4).replace(/\.?0+$/, '') + ' USDC';
}

export function clock(iso: string): string {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? '' : d.toLocaleTimeString('en-IN', {hour: 'numeric', minute: '2-digit'});
}

/** Page frame: `.ws` wrapper, breadcrumb back to the task workspace, centred content. */
export function DetailFrame({taskId, taskTitle, current, navigate, wide, children}: {
  taskId: string; taskTitle: string | null; current: string; navigate: (hash: string) => void; wide?: boolean; children: React.ReactNode;
}) {
  const href = '#/tasks/' + encodeURIComponent(taskId);
  return (
    <div className="ws dt">
      <nav className="dt-crumbs" aria-label="Breadcrumb">
        <ol>
          <li>
            <a href={href} onClick={e => { if (e.metaKey || e.ctrlKey || e.shiftKey) return; e.preventDefault(); navigate(href); }}>
              <ArrowLeft size={15} aria-hidden="true" />{taskTitle ?? 'Back to task'}
            </a>
          </li>
          <li aria-hidden="true" className="dt-crumbs-sep">/</li>
          <li><span aria-current="page">{current}</span></li>
        </ol>
      </nav>
      <div className={'dt-page' + (wide ? ' dt-page-wide' : '')}>{children}</div>
    </div>
  );
}

export function ErrorBanner({message, onRetry, onDismiss}: {message: string; onRetry?: () => void; onDismiss?: () => void}) {
  return (
    <div className="dt-error" role="alert">
      <AlertCircle size={18} aria-hidden="true" />
      <span>{message}</span>
      <span className="dt-error-actions">
        {onRetry && <button type="button" className="dt-btn dt-btn-ghost" onClick={onRetry}><RotateCcw size={14} aria-hidden="true" />Try again</button>}
        {onDismiss && <button type="button" className="dt-btn dt-btn-ghost" onClick={onDismiss}>Dismiss</button>}
      </span>
    </div>
  );
}

export function Skeleton({h = 16, w = '100%', r = 8}: {h?: number; w?: number | string; r?: number}) {
  return <span className="dt-skel" style={{height: h, width: w, borderRadius: r}} aria-hidden="true" />;
}

export function LoadingCard({lines = 3, h = 160}: {lines?: number; h?: number}) {
  return (
    <div className="dt-card dt-loading" style={{minHeight: h}}>
      <Skeleton h={18} w="40%" />
      {Array.from({length: lines}, (_, i) => <Skeleton key={i} h={12} w={`${90 - i * 15}%`} />)}
    </div>
  );
}

/** Accessible tab list (roving tabindex, arrow keys). Renders only the buttons; caller renders the panel. */
export function Tabs<T extends string>({label, value, options, onChange, idBase}: {
  label: string; value: T; options: {value: T; label: React.ReactNode}[]; onChange: (v: T) => void; idBase: string;
}) {
  const refs = useRef<(HTMLButtonElement | null)[]>([]);
  const onKey = (e: React.KeyboardEvent, i: number) => {
    let n = -1;
    if (e.key === 'ArrowRight') n = (i + 1) % options.length;
    else if (e.key === 'ArrowLeft') n = (i - 1 + options.length) % options.length;
    else if (e.key === 'Home') n = 0;
    else if (e.key === 'End') n = options.length - 1;
    if (n < 0) return;
    e.preventDefault();
    onChange(options[n].value);
    refs.current[n]?.focus();
  };
  return (
    <div role="tablist" aria-label={label} className="dt-tabs">
      {options.map((o, i) => (
        <button key={o.value} ref={el => { refs.current[i] = el; }} type="button" role="tab"
          id={`${idBase}-tab-${o.value}`} aria-controls={`${idBase}-panel`} aria-selected={o.value === value}
          tabIndex={o.value === value ? 0 : -1} className="dt-tab" onClick={() => onChange(o.value)} onKeyDown={e => onKey(e, i)}>
          {o.label}
        </button>
      ))}
    </div>
  );
}

/** Load-with-state hook: data, error, loading, reload. Keeps old data visible while reloading. */
export function useLoad<T>(fn: () => Promise<T>, deps: unknown[]) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const seq = useRef(0);
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const run = useCallback(fn, deps);
  const reload = useCallback(async (quiet = false) => {
    const n = ++seq.current;
    if (!quiet) setLoading(true);
    try {
      const v = await run();
      if (n === seq.current) { setData(v); setError(null); }
    } catch (e) {
      if (n === seq.current && !quiet) setError(describeError(e).message);
    } finally {
      if (n === seq.current) setLoading(false);
    }
  }, [run]);
  useEffect(() => { void reload(); }, [reload]);
  return {data, setData, error, setError, loading, reload};
}
