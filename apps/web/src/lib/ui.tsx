import type { ComponentPropsWithoutRef, ReactNode } from "react";

// Shared terminal looks so every screen stops respelling the same Tailwind. The
// buttons are plain class strings, so a caller drops them on a <button>, an <a>,
// or a Next Link. The rest wrap an element because they carry structure or a
// color variant.

export const btnPrimary =
  "rounded bg-accent px-6 py-3.5 text-[15px] font-bold text-on-accent hover:bg-accent-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent";

export const btnSecondary =
  "rounded border border-border-input px-5 py-3 text-[13px] text-fg hover:border-accent hover:text-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent";

// The seam separated card grid shared by the home feature list, the gallery, and
// the curated sections. The border color shows through the 1px gaps as hairlines
// between auto-fit columns. Each caller appends its own min column width, which
// has to stay a literal class so the build can see and generate it.
export const cardGrid =
  "grid gap-px overflow-hidden rounded-md border border-border bg-border";

function join(...classes: Array<string | undefined>): string {
  return classes.filter(Boolean).join(" ");
}

// The `$ …` or `~/web $` prompt caption that sits above a block.
export function Command({
  children,
  className,
}: {
  children: ReactNode;
  className?: string;
}) {
  return <p className={join("text-[13px] text-faint", className)}>{children}</p>;
}

// An inset, scrollable panel for file bytes and log lines. Callers pass the
// lines as children.
export function CodeBlock({
  children,
  className,
}: {
  children: ReactNode;
  className?: string;
}) {
  return (
    <pre
      className={join(
        "overflow-auto rounded-md border border-border bg-inset p-7 font-mono text-[13.5px] leading-[2] text-file",
        className,
      )}
    >
      {children}
    </pre>
  );
}

// A rounded tag. The current variant fills faint green, muted is a quiet outline.
export function Pill({
  variant = "muted",
  children,
  className,
}: {
  variant?: "current" | "muted";
  children: ReactNode;
  className?: string;
}) {
  const tone =
    variant === "current"
      ? "border-border-input bg-accent/10 text-accent"
      : "border-border-soft text-mute";
  return (
    <span className={join("rounded-full border px-2.5 py-1 text-[11px]", tone, className)}>
      {children}
    </span>
  );
}

// A warn (amber) or error (red) card. Same shape, different palette. Extra props
// pass through so a caller can attach role or aria-live without a wrapper.
export function Notice({
  tone,
  children,
  className,
  ...rest
}: {
  tone: "warn" | "error";
  children: ReactNode;
  className?: string;
} & Omit<ComponentPropsWithoutRef<"div">, "children" | "className">) {
  const palette =
    tone === "warn"
      ? "border-warn-border bg-warn-bg text-warn"
      : "border-error-border bg-error-bg text-error";
  return (
    <div className={join("rounded-md border p-4 text-[13px]", palette, className)} {...rest}>
      {children}
    </div>
  );
}
