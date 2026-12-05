// Post-task "Save these preferences?" card. Suggestions come from the finished task's own deals; nothing is
// saved until the person presses Save, and "Not now" is remembered for this task.
import {useEffect, useState} from 'react';
import {Check, LoaderCircle, Sparkles} from 'lucide-react';
import {OnboardingError, onboardingApi} from './onboardingApi';
import type {OnboardingState, SuggestionsView} from './onboardingTypes';
import {paths} from './router';
import './onboarding.css';

export default function SuggestionsCard({buyer, taskId, onState}: {
  buyer: string; taskId: string; onState: (s: OnboardingState) => void;
}) {
  const [view, setView] = useState<SuggestionsView | null>(null);
  const [picked, setPicked] = useState<string[]>([]);
  const [busy, setBusy] = useState<'save' | 'later' | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<'saved' | 'later' | null>(null);

  useEffect(() => {
    let live = true;
    setView(null); setResult(null); setError(null);
    onboardingApi.suggestions(buyer, taskId)
      .then(v => { if (live) { setView(v); setPicked(v.suggestions.map(s => s.id)); } })
      .catch(() => { if (live) setView({task_id: taskId, answered: true, suggestions: []}); }); // optional card: stay quiet
    return () => { live = false; };
  }, [buyer, taskId]);

  if (result === 'saved') {
    return (
      <section className="ws-card ob-suggest ob-suggest--done" aria-live="polite">
        <Check size={18} aria-hidden="true" className="ws-ok"/>
        <p className="ws-small">Saved to your profile. Scout will use it from your next task. <a href={paths.onboarding('summary')}>Review profile</a></p>
      </section>
    );
  }
  if (!view || view.answered || view.suggestions.length === 0 || result === 'later') return null;

  const answer = async (save: boolean) => {
    setBusy(save ? 'save' : 'later'); setError(null);
    try {
      const r = await onboardingApi.answerSuggestions(buyer, taskId, save ? picked : [], save);
      onState(r.state);
      setResult(save ? 'saved' : 'later');
    } catch (e) {
      setError(e instanceof OnboardingError ? e.message : "Can't reach Scout right now. Try again in a moment.");
    } finally { setBusy(null); }
  };
  const toggle = (id: string) => setPicked(p => p.includes(id) ? p.filter(x => x !== id) : [...p, id]);

  return (
    <section className="ws-card ob-suggest" aria-labelledby="ob-suggest-h">
      <div className="ob-suggest__head">
        <span className="ob-suggest__icon" aria-hidden="true"><Sparkles size={18}/></span>
        <div className="ws-stack-2">
          <h2 id="ob-suggest-h">Save these preferences?</h2>
          <span className="ws-small ws-muted">Based on what you chose in this task. Scout won't change anything unless you save.</span>
        </div>
      </div>
      <ul className="ob-suggest__list">
        {view.suggestions.map(s => (
          <li key={s.id}>
            <label className="ob-check">
              <input type="checkbox" checked={picked.includes(s.id)} onChange={() => toggle(s.id)}/>
              <span><strong>{s.title}</strong><small>{s.message}</small></span>
            </label>
          </li>
        ))}
      </ul>
      {error && <p className="ws-note ws-note--refused" role="alert">{error}</p>}
      <div className="ob-suggest__actions">
        <button className="ws-btn" onClick={() => answer(false)} disabled={!!busy} aria-busy={busy === 'later'}>Not now</button>
        <button className="ws-btn ws-btn--primary" onClick={() => answer(true)} disabled={!!busy || picked.length === 0} aria-busy={busy === 'save'}>
          {busy === 'save' && <LoaderCircle size={16} className="ws-spin" aria-hidden="true"/>}
          {picked.length === view.suggestions.length ? 'Save' : `Save ${picked.length} of ${view.suggestions.length}`}
        </button>
      </div>
    </section>
  );
}
