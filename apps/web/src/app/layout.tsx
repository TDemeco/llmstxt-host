import type { Metadata } from "next";
import { JetBrains_Mono } from "next/font/google";
import "./globals.css";
import { SiteChrome } from "@/components/SiteChrome";

// One typeface for the whole app. The variable feeds --font-mono in globals.css
// so both the base rule and Tailwind's font-mono utility use the loaded webfont
// rather than a name the browser may not have installed.
const jetBrainsMono = JetBrains_Mono({
  subsets: ["latin"],
  weight: ["400", "500", "700"],
  variable: "--font-jbm",
});

export const metadata: Metadata = {
  title: "llms.txt platform",
  description: "Generate a curated llms.txt for any website.",
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="en" className={`${jetBrainsMono.variable} ${jetBrainsMono.className} antialiased`}>
      <body>
        <SiteChrome>{children}</SiteChrome>
      </body>
    </html>
  );
}
