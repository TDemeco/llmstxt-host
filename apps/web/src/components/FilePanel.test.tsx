import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { components } from "@/lib/api/schema";
import {
  degradedCopy,
  enhancementCopy,
  filePanelCopy,
  generatedAtText,
  nextCheckText,
} from "@/lib/copy";

import { FilePanel } from "./FilePanel";

type SiteInfo = components["schemas"]["SiteInfo"];
type VersionInfo = components["schemas"]["VersionInfo"];

function versionInfo(overrides: Partial<VersionInfo> = {}): VersionInfo {
  return {
    number: 1,
    created_at: "2026-07-18T12:00:00Z",
    generator_version: "1.0.0",
    trigger: "submit",
    degraded_reason: null,
    ...overrides,
  };
}

function siteInfo(overrides: Partial<SiteInfo> = {}): SiteInfo {
  return {
    host: "example.com",
    root_url: "https://example.com",
    status: "tracked",
    generation_state: "ready",
    check_interval_s: 86400,
    next_check_at: "2026-07-20T00:00:00Z",
    current_version: versionInfo(),
    last_check: null,
    enhancement: null,
    update: { state: "current" },
    ...overrides,
  };
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const fileText = "# Example\n\n> A short summary.\n\n## Docs\n\n- [Home](https://example.com/)\n";

describe("FilePanel", () => {
  it("renders the header with the domain, the machine generated label, and the generation time", () => {
    render(<FilePanel site={siteInfo()} fileText={fileText} />);

    expect(screen.getByRole("heading", { name: "example.com" })).toBeInTheDocument();
    expect(screen.getByText(filePanelCopy.machineGeneratedLabel)).toBeInTheDocument();
    expect(screen.getByText(generatedAtText("2026-07-18T12:00:00Z"))).toBeInTheDocument();
  });

  it("shows the file in a monospace block that scrolls internally", () => {
    const { container } = render(<FilePanel site={siteInfo()} fileText={fileText} />);
    const block = container.querySelector("pre");
    expect(block).not.toBeNull();
    expect(block).toHaveTextContent("A short summary.");
    expect(block?.className).toMatch(/overflow/);
    expect(block?.className).toMatch(/max-h/);
  });

  it("copies the file text and shows a visible confirmation", async () => {
    const user = userEvent.setup();
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });

    render(<FilePanel site={siteInfo()} fileText={fileText} />);

    await user.click(screen.getByRole("button", { name: filePanelCopy.copyButton }));

    expect(writeText).toHaveBeenCalledWith(fileText);
    expect(await screen.findByText(filePanelCopy.copyConfirmation)).toBeInTheDocument();
  });

  it("offers a keyboard operable download of the rendered text", () => {
    render(<FilePanel site={siteInfo()} fileText={fileText} />);
    const download = screen.getByRole("link", { name: filePanelCopy.downloadButton });
    expect(download).toHaveAttribute("download", "llms.txt");
    expect(download.getAttribute("href")).toMatch(/^data:text\/plain/);
  });

  it("links to the raw file at its stable address", () => {
    render(<FilePanel site={siteInfo()} fileText={fileText} />);
    expect(screen.getByRole("link", { name: filePanelCopy.rawLinkLabel })).toHaveAttribute(
      "href",
      "/api/sites/example.com/llms.txt",
    );
  });

  it("states that the file was format checked and when the next check runs", () => {
    render(<FilePanel site={siteInfo()} fileText={fileText} />);
    expect(screen.getByText(filePanelCopy.formatChecked)).toBeInTheDocument();
    expect(screen.getByText(nextCheckText("2026-07-20T00:00:00Z"))).toBeInTheDocument();
  });

  it("banners the degraded reason when the version came back degraded", () => {
    render(
      <FilePanel
        site={siteInfo({ current_version: versionInfo({ degraded_reason: "partial_crawl" }) })}
        fileText={fileText}
      />,
    );
    expect(screen.getByText(degradedCopy.partial_crawl)).toBeInTheDocument();
  });

  it("banners the enhancement state for partial and none", () => {
    const { rerender } = render(
      <FilePanel site={siteInfo({ enhancement: { state: "partial" } as SiteInfo["enhancement"] })} fileText={fileText} />,
    );
    expect(screen.getByText(enhancementCopy.partial)).toBeInTheDocument();

    rerender(
      <FilePanel site={siteInfo({ enhancement: { state: "none" } as SiteInfo["enhancement"] })} fileText={fileText} />,
    );
    expect(screen.getByText(enhancementCopy.none)).toBeInTheDocument();
  });

  it("shows no enhancement banner for a full or absent enhancement", () => {
    const { rerender } = render(
      <FilePanel site={siteInfo({ enhancement: { state: "full" } as SiteInfo["enhancement"] })} fileText={fileText} />,
    );
    expect(screen.queryByText(enhancementCopy.partial)).not.toBeInTheDocument();
    expect(screen.queryByText(enhancementCopy.none)).not.toBeInTheDocument();

    rerender(<FilePanel site={siteInfo({ enhancement: null })} fileText={fileText} />);
    expect(screen.queryByText(enhancementCopy.partial)).not.toBeInTheDocument();
    expect(screen.queryByText(enhancementCopy.none)).not.toBeInTheDocument();
  });
});
