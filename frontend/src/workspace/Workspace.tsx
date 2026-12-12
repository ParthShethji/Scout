import AutopilotCard from './Autopilot';
import {ArrowRight, Check, Inbox} from 'lucide-react';
import {MOCK} from './api';
import CheckoutRail, {type RailActions} from './CheckoutRail';
import NewTask from './NewTask';
import {paths} from './router';
import SourceGroups, {type GroupActions} from './SourceGroups';
import TaskList from './TaskList';
import {ProfileChip} from './OnboardingChip';
import {stepData, type OnboardingState} from './onboardingTypes';
import SuggestionsCard from './SuggestionsCard';
import type {TaskSummary, TaskView, TimelineView} from './types';
import {STEPS, mockNow, relativeTime, stageIndex, useNow} from './workspaceUtil';

const started = (iso: string, now: number) => {
  const r = relativeTime(iso, now);
  return /^\d+ (min|h|d)$/.test(r) ? r + ' ago' : r === 'just now' ? r : 'on ' + r;
};

export type WorkspaceActions = GroupActions & RailActions;

function Stepper({task}: {task: TaskView}) {
  const current = stageIndex(task.stage);
  return (
    <ol className="ws-stepper" aria-label="Progress">
      {STEPS.map((s, i) => {
        const done = i < current, active = i === current;
        return (
          <li key={s.stage} className={'ws-step' + (done ? ' ws-step--done' : active ? ' ws-step--active' : '')} aria-current={active ? 'step' : undefined}>
            {done ? <><Check size={14} strokeWidth={3} aria-hidden="true"/>{s.label}<span className="ws-sr"> (done)</span></> : `${i + 1} · ${s.label}`}
          </li>
        );
      })}
    </ol>
  );
}

function Activity({task, timeline, now}: {task: TaskView; timeline: TimelineView | null | undefined; now: number}) {
  const latest = timeline ? [...timeline.events].sort((a, b) => Date.parse(b.at) - Date.parse(a.at)).slice(0, 3) : null;
  return (
    <section className="ws-card ws-activity" aria-labelledby="ws-activity-h">
      <div className="ws-spread ws-baseline">
        <h2 id="ws-activity-h">Latest activity</h2>
        <a className="ws-link" href={paths.timeline(task.task_id)}>Full timeline <ArrowRight size={14} aria-hidden="true"/></a>
      </div>
      {latest === null ? (
        <div aria-busy="true" aria-label="Loading activity" className="ws-stack">
          {[0, 1, 2].map(i => <span key={i} className="ws-skel ws-skel--line"/>)}
        </div>
      ) : latest.length === 0 ? (
        <p className="ws-small ws-muted ws-m0">Nothing yet. Steps Scout takes for this task will show up here.</p>
      ) : (
        <ul className="ws-events">
          {latest.map(e => {
            const link = e.links[0];
            return (
              <li key={e.event_id}>
                <span className={'ws-dot ws-dot--' + e.tone} aria-hidden="true"/>
                <span className="ws-events__title">{e.title}</span>
                <span className="ws-muted ws-events__time"><time dateTime={e.at}>{relativeTime(e.at, now)}</time></span>
                {link
                  ? <a className="ws-tiny ws-events__link" href={link.url} target="_blank" rel="noreferrer">{link.label} ↗<span className="ws-sr"> (opens in a new tab)</span></a>
                  : <span className="ws-events__link" aria-hidden="true"/>}
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}

function TaskSkeleton() {
  return (
    <>
      <main className="ws-main" aria-busy="true" aria-label="Loading task">
        <section className="ws-card ws-head"><span className="ws-skel ws-skel--short"/><span className="ws-skel ws-skel--title"/><span className="ws-skel ws-skel--line"/><span className="ws-skel ws-skel--line"/></section>
        <div className="ws-card ws-skel-card"/><div className="ws-card ws-skel-card"/>
      </main>
      <aside className="ws-rail" aria-hidden="true"><div className="ws-card ws-skel-card"/><div className="ws-card ws-skel-card"/></aside>
    </>
  );
}

export default function Workspace({tasks, tasksLoading, activeId, task, taskLoading, taskFailed, onRetry, timeline, busy, creating, actions, onCreate,
  buyer, profile = null, onProfile, onTask}: {
  tasks: TaskSummary[] | null; tasksLoading: boolean; activeId: string | null;
  task: TaskView | null; taskLoading: boolean; taskFailed: boolean; onRetry: () => void; timeline: TimelineView | null | undefined;
  busy: string | null; creating: boolean; actions: WorkspaceActions; onCreate: (text: string) => Promise<boolean>;
  /** Onboarding: the profile chip, the post-task suggestions card and the rail's default approval mode. */
  buyer?: string; profile?: OnboardingState | null; onProfile?: (s: OnboardingState) => void;
  /** Autopilot approve/reject returns the updated task. */
  onTask: (t: TaskView) => void;
}) {
  const realNow = useNow(30_000);
  const now = MOCK && task ? mockNow(task.created_at) : realNow;
  const empty = tasks !== null && tasks.length === 0 && !activeId;

  if (empty) {
    return (
      <div className="ws-empty">
        <div className="ws-empty__icon" aria-hidden="true"><Inbox size={28}/></div>
        <h1>What can Scout get for you?</h1>
        <p>Describe it in your own words. Scout plans it, finds sellers and carts, and asks you once before any money moves.</p>
        <NewTask onCreate={onCreate} busy={creating} variant="hero" autoFocus hint={<ProfileChip state={profile}/>}/>
      </div>
    );
  }

  return (
    <div className="ws-layout">
      <TaskList tasks={tasks} activeId={activeId} loading={tasksLoading}/>
      {taskFailed && !task ? (
        <main className="ws-main" id="ws-main" tabIndex={-1}>
          <section className="ws-card ws-head">
            <h1 className="ws-dialog__h1--sm">Couldn't open this task</h1>
            <p className="ws-muted">Scout's server didn't answer, or the task no longer exists.</p>
            <div><button className="ws-btn ws-btn--primary" onClick={onRetry}>Try again</button></div>
          </section>
        </main>
      ) : !task || taskLoading ? (activeId || tasksLoading ? <TaskSkeleton/> : null) : (
        <>
          <main className="ws-main" id="ws-main" tabIndex={-1}>
            <section className="ws-card ws-head" aria-labelledby="ws-task-title">
              <div className="ws-eyebrow">TASK · STARTED {started(task.created_at, now).toUpperCase()}</div>
              <h1 id="ws-task-title">{task.title}</h1>
              <p className="ws-head__request">“{task.request_text}”</p>
              {profile && <div className="ob-headchip"><ProfileChip state={profile} compact/></div>}
              <Stepper task={task}/>
            </section>
            {task.stage === 'done' && buyer && onProfile && <SuggestionsCard key={task.task_id} buyer={buyer} taskId={task.task_id} onState={onProfile}/>}
            {task.autopilot ? <AutopilotCard task={task} onTask={onTask}/> : <SourceGroups task={task} busy={busy} actions={actions}/>}
            <Activity task={task} timeline={timeline} now={now}/>
          </main>
          {!task.autopilot && <CheckoutRail task={task} busy={busy} actions={actions} profileMode={stepData(profile, 'guardrails')?.approval_mode ?? null}/>}
        </>
      )}
    </div>
  );
}
