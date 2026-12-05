import {useId, useState} from 'react';
import {ArrowRight, LoaderCircle, Plus} from 'lucide-react';

/** "Tell Scout what you need…" — creates a task. Used in the top bar and in the empty state. */
export default function NewTask({onCreate, busy, variant = 'bar', autoFocus, hint}: {
  onCreate: (text: string) => Promise<boolean>; busy: boolean; variant?: 'bar' | 'hero'; autoFocus?: boolean;
  /** Shown under the hero field, e.g. the "From your profile" chip. */
  hint?: React.ReactNode;
}) {
  const [text, setText] = useState('');
  const id = useId();
  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    const value = text.trim();
    if (!value || busy) return;
    if (await onCreate(value)) setText('');
  };
  return (
    <form className={'ws-newtask ws-newtask--' + variant} onSubmit={submit} aria-label="New task">
      <label htmlFor={id} className="ws-newtask__field">
        <span className="ws-sr">New task</span>
        <Plus size={18} aria-hidden="true" className="ws-newtask__icon"/>
        <input id={id} value={text} onChange={e => setText(e.target.value)} autoFocus={autoFocus} autoComplete="off"
          placeholder="Tell Scout what you need — a party, groceries, a replacement charger…" disabled={busy}/>
      </label>
      {(text.trim() || busy || variant === 'hero') && (
        <button type="submit" className="ws-btn ws-btn--primary ws-newtask__go" disabled={busy || !text.trim()} aria-busy={busy}>
          {busy ? <LoaderCircle size={16} className="ws-spin" aria-hidden="true"/> : <ArrowRight size={16} aria-hidden="true"/>}
          {busy ? 'Planning…' : 'Start'}
        </button>
      )}
      {hint && variant === 'hero' && <div className="ob-newtask-hint">{hint}</div>}
    </form>
  );
}
