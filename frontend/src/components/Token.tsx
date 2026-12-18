import { createContext, useContext, useState, type FormEvent, type ReactNode } from "react";
import { api, ApiError, getToken, setToken } from "../api";
import { Field } from "./ui";

interface TokenCtx {
  token: string | null;
  /** Resolves true once a valid developer token is set (prompts if needed). */
  ensure: () => Promise<boolean>;
  clear: () => void;
  open: () => void;
}

const Ctx = createContext<TokenCtx | null>(null);
export const useToken = () => useContext(Ctx)!;

export function TokenProvider({ children }: { children: ReactNode }) {
  const [token, setTok] = useState<string | null>(getToken);
  const [pending, setPending] = useState<((ok: boolean) => void) | null>(null);
  const [dialog, setDialog] = useState(false);

  const close = (ok: boolean) => {
    setDialog(false);
    pending?.(ok);
    setPending(null);
  };

  const ctx: TokenCtx = {
    token,
    ensure: () => {
      if (token) return Promise.resolve(true);
      return new Promise((resolve) => {
        setPending(() => resolve);
        setDialog(true);
      });
    },
    clear: () => {
      setToken(null);
      setTok(null);
    },
    open: () => setDialog(true),
  };

  return (
    <Ctx.Provider value={ctx}>
      {children}
      {dialog && (
        <TokenDialog
          onCancel={() => close(false)}
          onSaved={(t) => {
            setToken(t);
            setTok(t);
            close(true);
          }}
        />
      )}
    </Ctx.Provider>
  );
}

function TokenDialog({ onCancel, onSaved }: { onCancel: () => void; onSaved: (t: string) => void }) {
  const [value, setValue] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await api.checkToken(value.trim());
      onSaved(value.trim());
    } catch (err) {
      setError(err instanceof ApiError && err.status === 401 ? "That token is not valid for this server." : String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="modal-backdrop" onMouseDown={onCancel}>
      <form className="modal" onSubmit={submit} onMouseDown={(e) => e.stopPropagation()}>
        <h2>Developer token</h2>
        <p className="muted">
          Approving, rejecting and other developer decisions need the token that <code>handoff serve</code> printed in
          your terminal. It is kept only in this browser tab.
        </p>
        <Field label="Approval token">
          <input
            autoFocus
            className="input mono"
            value={value}
            onChange={(e) => setValue(e.target.value)}
            placeholder="paste token"
            autoComplete="off"
            spellCheck={false}
          />
        </Field>
        {error && <div className="note tone-danger">{error}</div>}
        <div className="row end">
          <button type="button" className="btn btn-ghost" onClick={onCancel}>
            Cancel
          </button>
          <button className="btn btn-primary" disabled={!value.trim() || busy}>
            {busy ? "Checking…" : "Unlock"}
          </button>
        </div>
      </form>
    </div>
  );
}
