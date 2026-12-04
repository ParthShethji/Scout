import {paths} from './router';
import type {TaskSummary} from './types';

export default function TaskList({tasks, activeId, loading}: {tasks: TaskSummary[] | null; activeId: string | null; loading: boolean}) {
  return (
    <nav aria-label="Tasks" className="ws-tasks">
      <div className="ws-eyebrow ws-tasks__label">YOUR TASKS</div>
      {loading && !tasks ? (
        <div aria-busy="true" aria-label="Loading tasks" className="ws-tasks__list">
          {[0, 1, 2].map(i => <div key={i} className="ws-task ws-task--skeleton"><span className="ws-skel ws-skel--line"/><span className="ws-skel ws-skel--short"/></div>)}
        </div>
      ) : (
        <ul className="ws-tasks__list">
          {(tasks ?? []).map(t => {
            const active = t.task_id === activeId;
            const pct = Math.round(Math.min(1, Math.max(0, t.progress)) * 100);
            return (
              <li key={t.task_id}>
                <a href={paths.task(t.task_id)} className={'ws-task' + (active ? ' ws-task--active' : '')} aria-current={active ? 'page' : undefined}>
                  <strong>{t.title}</strong>
                  <span className="ws-task__status">{t.status_text}</span>
                  {active && (
                    <span className="ws-progress" role="progressbar" aria-label={`${t.title} progress`} aria-valuemin={0} aria-valuemax={100} aria-valuenow={pct}>
                      <span style={{width: pct + '%'}}/>
                    </span>
                  )}
                </a>
              </li>
            );
          })}
        </ul>
      )}
    </nav>
  );
}
