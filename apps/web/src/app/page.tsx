import { SubmitForm } from "@/components/SubmitForm";
import { submitFormCopy } from "@/lib/copy";

export default function Home() {
  return (
    <main className="flex min-h-screen flex-col items-center justify-center px-6 py-16">
      <div className="flex w-full max-w-xl flex-col items-center gap-6 text-center">
        <h1 className="text-3xl font-semibold sm:text-4xl">{submitFormCopy.heading}</h1>
        <p className="text-base text-neutral-600 dark:text-neutral-400">
          {submitFormCopy.tagline}
        </p>
        <SubmitForm />
      </div>
    </main>
  );
}
