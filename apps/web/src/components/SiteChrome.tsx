import type { ReactNode } from "react";
import Link from "next/link";

import { chromeCopy } from "@/lib/copy";

// The header and footer that frame every route. There is no state here, so it
// stays a server component. Internal links route through Next, and the github
// link opens in a new tab.
export function SiteChrome({ children }: { children: ReactNode }) {
  return (
    <div className="flex min-h-screen flex-col bg-bg text-fg">
      <header className="flex items-center justify-between border-b border-border px-[clamp(20px,5vw,48px)] py-[18px]">
        <Link href="/" className="py-2 text-[15px] font-bold text-accent">
          {chromeCopy.wordmark}
        </Link>
        <nav className="flex flex-wrap justify-end gap-[clamp(14px,3vw,28px)] text-[13px] text-dim">
          {chromeCopy.nav.map((item) =>
            item.external ? (
              <a
                key={item.href}
                href={item.href}
                target="_blank"
                rel="noopener"
                className="py-2 hover:text-accent"
              >
                {item.label}
              </a>
            ) : (
              <Link key={item.href} href={item.href} className="py-2 hover:text-accent">
                {item.label}
              </Link>
            ),
          )}
        </nav>
      </header>
      <main className="flex-1">{children}</main>
      <footer className="flex flex-wrap justify-between gap-x-6 gap-y-1.5 border-t border-border px-[clamp(20px,5vw,48px)] py-[18px] text-[12px] text-faint">
        <span>{chromeCopy.footerLeft}</span>
        <span>{chromeCopy.footerRight}</span>
      </footer>
    </div>
  );
}
