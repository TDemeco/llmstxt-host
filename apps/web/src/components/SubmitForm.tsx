"use client";

import { useId, useState } from "react";

import { useRouter } from "next/navigation";

import { api } from "@/lib/api/client";
import { submitErrorText, submitFormCopy } from "@/lib/copy";
import { normalizeUrl, routeForSubmit } from "@/lib/submit";

export function SubmitForm({ initialUrl = "" }: { initialUrl?: string } = {}) {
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
    <form onSubmit={handleSubmit} className="w-full max-w-xl" noValidate>
      <label htmlFor={`${errorId}-input`} className="sr-only">
        {submitFormCopy.inputLabel}
      </label>
      <div className="flex flex-col gap-3 sm:flex-row">
        <input
          id={`${errorId}-input`}
          type="text"
          inputMode="url"
          autoComplete="url"
          value={url}
          onChange={(event) => setUrl(event.target.value)}
          placeholder={submitFormCopy.placeholder}
          aria-invalid={error ? true : undefined}
          aria-describedby={error ? errorId : undefined}
          className="flex-1 rounded-lg border border-neutral-300 bg-transparent px-4 py-3 text-base outline-none focus:border-neutral-500 focus:ring-2 focus:ring-neutral-400 dark:border-neutral-700 dark:focus:border-neutral-400"
        />
        <button
          type="submit"
          disabled={pending}
          className="rounded-lg bg-neutral-900 px-6 py-3 text-base font-medium text-white transition-colors hover:bg-neutral-700 focus:outline-none focus:ring-2 focus:ring-neutral-400 disabled:cursor-not-allowed disabled:opacity-60 dark:bg-white dark:text-neutral-900 dark:hover:bg-neutral-200"
        >
          {pending ? submitFormCopy.submitting : submitFormCopy.button}
        </button>
      </div>
      {error ? (
        <p id={errorId} role="alert" className="mt-2 text-sm text-red-600 dark:text-red-400">
          {error}
        </p>
      ) : null}
    </form>
  );
}
