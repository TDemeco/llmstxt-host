import { Gallery } from "@/components/Gallery";
import { SubmitForm } from "@/components/SubmitForm";
import { submitFormCopy } from "@/lib/copy";

// Render on every request. force-dynamic makes each fetch no-store, so the
// gallery is live on the first paint after a deploy instead of baking an empty
// list at build time when no API is reachable. Each view fans out one API read
// per curated host against the local API, which is fine for this deployment. A
// cache can come back when traffic warrants it.
export const dynamic = "force-dynamic";

export default function Home() {
  return (
    <main className="flex min-h-screen flex-col items-center justify-center gap-16 px-6 py-16">
      <div className="flex w-full max-w-xl flex-col items-center gap-6 text-center">
        <h1 className="text-3xl font-semibold sm:text-4xl">{submitFormCopy.heading}</h1>
        <p className="text-base text-neutral-600 dark:text-neutral-400">
          {submitFormCopy.tagline}
        </p>
        <SubmitForm />
      </div>
      <Gallery />
    </main>
  );
}
