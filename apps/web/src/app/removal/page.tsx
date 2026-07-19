import { removalCopy } from "@/lib/copy";

export default function RemovalPage() {
  return (
    <main className="flex min-h-screen flex-col items-center px-6 py-16">
      <div className="flex w-full max-w-xl flex-col gap-4">
        <h1 className="text-2xl font-semibold">{removalCopy.heading}</h1>
        <p className="text-neutral-600 dark:text-neutral-400">{removalCopy.whatThisIs}</p>
        <p className="text-neutral-600 dark:text-neutral-400">{removalCopy.howTo}</p>
        <p className="text-neutral-600 dark:text-neutral-400">{removalCopy.reviewed}</p>
        <p className="text-sm text-neutral-500 dark:text-neutral-400">{removalCopy.future}</p>
      </div>
    </main>
  );
}
