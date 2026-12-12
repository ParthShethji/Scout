// Task workspace shell (workstream B): hash routes, data loading, top bar, error banner.
import Negotiation from './Negotiation';
import QuickCart from './QuickCart';
import Timeline from './Timeline';
import {useCallback, useEffect, useRef, useState} from 'react';
import {Construction, X} from 'lucide-react';
import './tokens.css';
import './workspace.css';
import {MOCK, tasksApi} from './api';
import ApproveScreen from './ApproveScreen';
import BusinessSetup from './BusinessSetup';
import Onboarding from './Onboarding';
import {SetupBanner} from './OnboardingChip';
import {OnboardingError, onboardingApi} from './onboardingApi';
import {setupDone, type OnboardingState} from './onboardingTypes';
import {navigate, parseHash, paths, useRoute} from './router';
import {SubHeader, TopBar} from './TopBar';
import type {ApprovalMode, PaymentMode, TaskSummary, TaskView, TimelineView} from './types';
import Workspace, {type WorkspaceActions} from './Workspace';
import {buyerId, friendlyError} from './workspaceUtil';

/** Props every focused task screen receives. C's Negotiation / QuickCart / Timeline screens plug in with these. */
export interface TaskScreenProps {taskId: string; lineId?: string; taskTitle: string | null}

/** Placeholder for workstream C's screens until merge. */
export function ComingSoon({taskId, lineId, taskTitle, screen}: TaskScreenProps & {screen: 'negotiation' | 'cart' | 'timeline'}) {
  const name = {negotiation: 'Negotiation', cart: 'Quick-commerce cart', timeline: 'Timeline'}[screen];
  return (
    <div className="ws-focus">
      <SubHeader taskId={taskId} taskTitle={taskTitle} current={name}/>
      <div className="ws-focus__body">
        <section className="ws-dialog ws-dialog__pad ws-stack ws-soon" aria-labelledby="ws-soon-h">
          <div className="ws-empty__icon" aria-hidden="true"><Construction size={26}/></div>
          <h1 id="ws-soon-h" className="ws-dialog__h1 ws-dialog__h1--sm">{name} is on its way</h1>
          <p className="ws-muted ws-m0">This screen is being built.{lineId ? ` Line: ${lineId}.` : ''}</p>
          <a className="ws-btn ws-btn--primary" href={paths.task(taskId)}>Back to the task</a>
        </section>
      </div>
    </div>
  );
}

function Banner({text, onClose}: {text: string; onClose: () => void}) {
  return (
    <div className="ws-banner" role="alert">
      <span>{text}</span>
      <button className="ws-iconbtn" aria-label="Dismiss" onClick={onClose}><X size={16} aria-hidden="true"/></button>
    </div>
  );
}

export default function App() {
  const route = useRoute();
  const [buyer, setBuyer] = useState(buyerId);
  // Onboarding profile: null while loading; ``profileMissing`` when this buyer has no profile yet (404).
  const [profile, setProfile] = useState<OnboardingState | null>(null);
  const [profileMissing, setProfileMissing] = useState(false);
  const [profileFailed, setProfileFailed] = useState(false);
  const loadProfile = useCallback(() => {
    setProfileFailed(false);
    onboardingApi.state(buyer).then(s => { setProfile(s); setProfileMissing(false); })
      .catch(e => { if (e instanceof OnboardingError && e.status === 404) setProfileMissing(true); else setProfileFailed(true); });
  }, [buyer]);
  useEffect(() => { loadProfile(); }, [loadProfile]);
  const onProfileCreated = useCallback((s: OnboardingState) => {
    // A brand-new profile gets a server-chosen buyer ID: remember it and keep any ?buyer= in the URL in step.
    try { localStorage.setItem('scout.buyer_id', s.buyer_id); } catch { /* private mode */ }
    const url = new URL(location.href);
    if (url.searchParams.has('buyer')) { url.searchParams.set('buyer', s.buyer_id); history.replaceState(history.state, '', url); }
    setBuyer(s.buyer_id); setProfile(s); setProfileMissing(false);
    navigate(paths.onboarding(s.steps[0].step), {replace: true});
  }, []);
  const [tasks, setTasks] = useState<TaskSummary[] | null>(null);
  const [tasksLoading, setTasksLoading] = useState(true);
  const [tasksFailed, setTasksFailed] = useState(false);
  const [task, setTask] = useState<TaskView | null>(null);
  const [taskLoading, setTaskLoading] = useState(() => 'taskId' in parseHash(location.hash));
  const [taskFailed, setTaskFailed] = useState(false);
  const [retry, setRetry] = useState(0);
  const [timeline, setTimeline] = useState<TimelineView | null | undefined>(undefined);
  const [busy, setBusy] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const [banner, setBanner] = useState<string | null>(null);
  const loadSeq = useRef(0);

  const routeTaskId = 'taskId' in route ? route.taskId : null;
  const activeId = routeTaskId ?? (route.name === 'home' ? tasks?.[0]?.task_id ?? null : null);

  const reloadTasks = useCallback(() => {
    setTasksLoading(true);
    return tasksApi.list(buyer).then(t => { setTasks(t); setTasksFailed(false); })
      .catch(e => { setTasksFailed(true); setBanner(friendlyError(e)); }).finally(() => setTasksLoading(false));
  }, [buyer]);
  useEffect(() => { reloadTasks(); }, [reloadTasks]);

  // "#/" opens the newest task.
  useEffect(() => {
    if (route.name === 'home' && tasks && tasks.length > 0) navigate(paths.task(tasks[0].task_id), {replace: true});
  }, [route.name, tasks]);

  const timelineSeq = useRef(0);
  const loadTimeline = useCallback((id: string) => {
    const seq = ++timelineSeq.current;
    tasksApi.timeline(id).then(t => { if (seq === timelineSeq.current) setTimeline(t); })
      .catch(() => { if (seq === timelineSeq.current) setTimeline(null); });
  }, []);

  const shownId = useRef<string | null>(null);
  const goneId = useRef<string | null>(null);
  useEffect(() => {
    setBanner(null);
    if (!activeId) { setTask(null); setTaskLoading(false); shownId.current = null; return; }
    setTaskFailed(false);
    const seq = ++loadSeq.current;
    if (shownId.current !== activeId) { setTaskLoading(true); setTimeline(undefined); shownId.current = activeId; }
    tasksApi.get(activeId)
      // ?mock=1 always answers with the one fixture task; relabel it so every task in the list opens.
      .then(t => {
        if (!MOCK || t.task_id === activeId) return t;
        const summary = tasks?.find(x => x.task_id === activeId);
        // A finished task in the list opens as finished, so the post-task suggestions card can be seen in mock mode.
        return {...t, task_id: activeId, title: summary?.title ?? t.title, ...(summary?.stage === 'done' ? {stage: 'done' as const, next_actions: []} : {})};
      })
      .then(t => { if (seq === loadSeq.current) setTask(t); })
      .catch(e => {
        if (seq !== loadSeq.current) return;
        // A task that no longer exists (e.g. a fresh demo database): refresh the list and go home, once.
        if ((e as {code?: string}).code === 'not_found' && goneId.current !== activeId) {
          goneId.current = activeId; reloadTasks(); navigate('#/', {replace: true}); return;
        }
        setTask(null); setTaskFailed(true); setBanner(friendlyError(e));
      })
      .finally(() => { if (seq === loadSeq.current) setTaskLoading(false); });
    if (route.name === 'task') loadTimeline(activeId);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- tasks is only read for mock relabelling
  }, [activeId, route.name, loadTimeline, retry]);

  const applyTask = useCallback((t: TaskView) => {
    if (MOCK && shownId.current && t.task_id !== shownId.current) t = {...t, task_id: shownId.current};
    setTask(prev => MOCK && prev && prev.task_id === t.task_id ? {...t, title: prev.title} : t); reloadTasks(); loadTimeline(t.task_id);
  }, [reloadTasks, loadTimeline]);

  const act = useCallback(async (key: string, fn: () => Promise<TaskView>) => {
    setBusy(key); setBanner(null);
    try { applyTask(await fn()); } catch (e) { setBanner(friendlyError(e)); } finally { setBusy(null); }
  }, [applyTask]);

  const onCreate = useCallback(async (text: string) => {
    setCreating(true); setBanner(null);
    try {
      const t = await tasksApi.create(buyer, text);
      setTask(t); reloadTasks(); navigate(paths.task(t.task_id));
      return true;
    } catch (e) { setBanner(friendlyError(e)); return false; } finally { setCreating(false); }
  }, [buyer, reloadTasks]);

  // Autopilot: while the agent works, refresh the task and its timeline every 2 seconds.
  const running = task?.autopilot?.status === 'running' ? task.task_id : null;
  useEffect(() => {
    if (!running || MOCK) return;
    const timer = window.setInterval(() => {
      tasksApi.get(running).then(t => { if (t.task_id === running) setTask(t); if (t.autopilot?.status !== 'running') reloadTasks(); })
        .catch(() => undefined);
      loadTimeline(running);
    }, 2000);
    return () => window.clearInterval(timer);
  }, [running, loadTimeline, reloadTasks]);

  const id = task?.task_id ?? '';
  const actions: WorkspaceActions = {
    source: line => act('source:' + line, () => tasksApi.source(id, line)),
    fillCart: () => act('fill', () => tasksApi.fillCart(id)),
    confirm: line => act('confirm:' + line, () => tasksApi.confirm(id, line)),
    dispute: line => act('dispute:' + line, () => tasksApi.dispute(id, line)),
    setApprovalMode: (m: ApprovalMode) => act('settings', () => tasksApi.settings(id, {approval_mode: m})),
    setPaymentMode: (m: PaymentMode) => act('settings', () => tasksApi.settings(id, {payment_mode: m})),
    requestApproval: () => act('request', () => tasksApi.requestApproval(id)),
    execute: () => act('execute', () => tasksApi.execute(id)),
  };

  const title = task && task.task_id === routeTaskId ? task.title : null;
  let screen: React.ReactNode;
  switch (route.name) {
    case 'approve':
      screen = <ApproveScreen key={route.taskId} taskId={route.taskId} task={task?.task_id === route.taskId ? task : null} loading={taskLoading} onTask={applyTask}/>;
      break;
    // MERGE HOOK (workstream C): replace each ComingSoon below with C's screen, e.g.
    //   case 'negotiation': screen = <Negotiation taskId={route.taskId} lineId={route.lineId} taskTitle={title}/>; break;
    case 'negotiation':
      screen = <Negotiation taskId={route.taskId} lineId={route.lineId} navigate={navigate}/>;
      break;
    case 'cart':
      screen = <QuickCart taskId={route.taskId} navigate={navigate}/>;
      break;
    case 'timeline':
      screen = <Timeline taskId={route.taskId} navigate={navigate}/>;
      break;
    case 'onboarding':
      screen = <Onboarding buyer={buyer} state={profile} missing={profileMissing} failed={profileFailed} step={route.step}
        onState={setProfile} onCreated={onProfileCreated} onRetry={loadProfile}/>;
      break;
    case 'business':
      screen = <BusinessSetup/>;
      break;
    case 'not_found':
      screen = (
        <div className="ws-empty">
          <h1>That page doesn't exist</h1>
          <p>The link may be out of date.</p>
          <a className="ws-btn ws-btn--primary" href={paths.home()}>Go to your tasks</a>
        </div>
      );
      break;
    default:
      screen = (
        <>
          <TopBar buyer={buyer} paymentMode={task?.settings.payment_mode ?? null} onCreate={onCreate} creating={creating}
            setupIncomplete={profileMissing || (!!profile && !setupDone(profile))}/>
          <SetupBanner state={profile} missing={profileMissing}/>
          {tasksFailed && !tasks && !activeId ? (
            <div className="ws-empty">
              <h1>Couldn't load your tasks</h1>
              <p>Scout's server didn't answer. Your tasks are safe; try again in a moment.</p>
              <button className="ws-btn ws-btn--primary" onClick={() => { setBanner(null); reloadTasks(); }} disabled={tasksLoading} aria-busy={tasksLoading}>Try again</button>
            </div>
          ) : <Workspace tasks={tasks} tasksLoading={tasksLoading} activeId={activeId} task={task && task.task_id === activeId ? task : null}
            taskLoading={taskLoading} taskFailed={taskFailed} onRetry={() => { setBanner(null); setRetry(n => n + 1); }} timeline={timeline} busy={busy} creating={creating} actions={actions} onCreate={onCreate}
            buyer={buyer} profile={profile} onProfile={setProfile} onTask={applyTask}/>}
        </>
      );
  }

  return (
    <div className={'ws' + (route.name === 'task' || route.name === 'home' ? '' : ' ws--focus')}>
      {(route.name === 'task' || route.name === 'home') && task &&
        <a href="#ws-main" className="ws-skip" onClick={e => { e.preventDefault(); document.getElementById('ws-main')?.focus(); }}>Skip to task</a>}
      {banner && <div className="ws-banner-wrap"><Banner text={banner} onClose={() => setBanner(null)}/></div>}
      {screen}
      {MOCK && <div className="ws-mockflag" aria-hidden="true">Mock data</div>}
    </div>
  );
}
