import type { VersionDetailResponse } from "@/lib/api/client";
import type { components } from "@/lib/api/schema";
import {
  changeSummaryClauses,
  changeSummaryCopy,
  type ChangeClause,
} from "@/lib/copy";
import { Command } from "@/lib/ui";

type ChangeSummaryValue = components["schemas"]["ChangeSummary"];
type ApiChangeSummary = VersionDetailResponse["change_summary"];

export function ChangeSummary({ summary }: { summary: ApiChangeSummary }) {
  const clauses: ChangeClause[] = changeSummaryClauses(
    summary as ChangeSummaryValue | null,
  );

  return (
    <section
      aria-label={changeSummaryCopy.regionLabel}
      className="flex w-full flex-col gap-4"
    >
      <Command>{changeSummaryCopy.heading}</Command>
      <ol
        aria-label={changeSummaryCopy.listLabel}
        className="flex flex-col gap-3 rounded-md border border-border bg-inset px-5 py-4 text-[13px]"
      >
        {clauses.map((clause, index) => (
          <li
            key={`${index}:${clause.text}`}
            aria-label={clause.text}
            className="flex min-w-0 flex-col gap-2"
          >
            <span className="text-fg">
              <span aria-hidden="true" className="mr-2 text-accent">
                +
              </span>
              {clause.text}
            </span>
            <UrlSample clause={clause} />
          </li>
        ))}
      </ol>
    </section>
  );
}

function UrlSample({ clause }: { clause: ChangeClause }) {
  if (!clause.urls || clause.urls.length === 0) return null;

  const urls = clause.urls.slice(0, 20);
  return (
    <div className="ml-5 flex min-w-0 flex-col gap-1.5 text-[12px] text-faint">
      <ul className="flex min-w-0 flex-col gap-1">
        {urls.map((url, index) => (
          <li key={`${index}:${url}`} className="min-w-0">
            <a
              href={url}
              target="_blank"
              rel="noopener noreferrer"
              className="break-all hover:text-accent"
            >
              {url}
            </a>
          </li>
        ))}
      </ul>
      {clause.entityCount > clause.urls.length ? (
        <span>{changeSummaryCopy.showing(urls.length, clause.entityCount)}</span>
      ) : null}
    </div>
  );
}
