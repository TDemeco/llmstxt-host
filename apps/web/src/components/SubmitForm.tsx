"use client";

import { useId, useState } from "react";

import { useRouter } from "next/navigation";

import { api } from "@/lib/api/client";
import { submitErrorText, submitFormCopy } from "@/lib/copy";
import { normalizeUrl, routeForSubmit } from "@/lib/submit";
import { btnPrimary } from "@/lib/ui";

export function SubmitForm({ initialUrl = "" }: { initialUrl?: string }) {
  const router = useRouter();
  const errorId = useId();
  const [url, setUrl] = useState(initialUrl);
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);

  async function handleSubmit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending) return;
    setError(null);
    setPending(true);

    try {
      const { data, error: apiError, response } = await api.POST("/api/sites", {
        body: { url: normalizeUrl(url) },
      });

      if (data) {
        // Leave the button disabled through the navigation so a second submit
        // cannot fire while the next page loads.
        router.push(routeForSubmit(response.status, data.action, data.host).href);
        return;
      }

      setError(submitErrorText(apiError?.reason ?? ""));
    } catch {
      // A transport failure (dropped connection, DNS, reset) rejects instead of
      // handing back an error body, so show the generic fallback sentence.
      setError(submitErrorText(""));
    }
    setPending(false);
  }

  return (
    <form onSubmit={handleSubmit} className="w-full" noValidate>
      <label htmlFor={`${errorId}-input`} className="sr-only">
        {submitFormCopy.inputLabel}
      </label>
      <div className="flex items-center rounded-md border border-border-input bg-raised p-1.5 focus-within:border-accent">
        <span aria-hidden="true" className="select-none pl-3.5 pr-2 text-[16px] text-accent">
          $
        </span>
        <span aria-hidden="true" className="select-none whitespace-pre text-[16px] text-dim">
          {submitFormCopy.commandPrefix}
        </span>
        <input
          id={`${errorId}-input`}
          type="text"
          inputMode="url"
          autoComplete="url"
          spellCheck={false}
          value={url}
          onChange={(event) => setUrl(event.target.value)}
          placeholder={submitFormCopy.placeholder}
          aria-invalid={error ? true : undefined}
          aria-describedby={error ? errorId : undefined}
          className="min-w-0 flex-1 bg-transparent px-1 py-3 text-[16px] text-hi outline-none placeholder:text-dim"
        />
        <button
          type="submit"
          disabled={pending}
          className={`${btnPrimary} shrink-0 disabled:cursor-not-allowed disabled:opacity-60`}
        >
          {pending ? submitFormCopy.submitting : submitFormCopy.button}
        </button>
      </div>
      {error ? (
        <p id={errorId} role="alert" className="mt-2 text-[13px] text-error">
          {error}
        </p>
      ) : null}
    </form>
  );
}
