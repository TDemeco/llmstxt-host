import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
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
    thin_share: null,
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

  it("clears the confirmation after a short delay", async () => {
    vi.useFakeTimers();
    try {
      const writeText = vi.fn().mockResolvedValue(undefined);
      Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });

      render(<FilePanel site={siteInfo()} fileText={fileText} />);

      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: filePanelCopy.copyButton }));
      });
      expect(screen.getByText(filePanelCopy.copyConfirmation)).toBeInTheDocument();

      act(() => {
        vi.advanceTimersByTime(2000);
      });
      expect(screen.queryByText(filePanelCopy.copyConfirmation)).not.toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("drops a stale confirmation when a later copy fails", async () => {
    const user = userEvent.setup();
    const writeText = vi
      .fn()
      .mockResolvedValueOnce(undefined)
      .mockRejectedValueOnce(new Error("denied"));
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });

    render(<FilePanel site={siteInfo()} fileText={fileText} />);

    const button = screen.getByRole("button", { name: filePanelCopy.copyButton });
    await user.click(button);
    expect(await screen.findByText(filePanelCopy.copyConfirmation)).toBeInTheDocument();

    await user.click(button);
    await waitFor(() =>
      expect(screen.queryByText(filePanelCopy.copyConfirmation)).not.toBeInTheDocument(),
    );
  });

  it("offers a keyboard operable download of the rendered text", () => {
    render(<FilePanel site={siteInfo()} fileText={fileText} />);
    const download = screen.getByRole("link", { name: filePanelCopy.downloadButton });
    expect(download).toHaveAttribute("download", "llms.txt");
    expect(download.getAttribute("href")).toMatch(/^data:text\/plain/);
  });

  it("links to the raw file at its hosted domain shaped address", () => {
    const { container } = render(<FilePanel site={siteInfo()} fileText={fileText} />);
    const rawLink = container.querySelector<HTMLAnchorElement>('a[href="/example.com/llms.txt"]');
    expect(rawLink).not.toBeNull();
    // The visible URL is the link's accessible name now, so the two match and no
    // aria-label overrides the label with a different sentence.
    expect(rawLink).toHaveAccessibleName(filePanelCopy.rawLink("example.com"));
  });

  it("states the file's provenance and links to the removal page", () => {
    render(<FilePanel site={siteInfo()} fileText={fileText} />);
    expect(screen.getByText(filePanelCopy.provenance)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: filePanelCopy.removalLinkLabel })).toHaveAttribute(
      "href",
      "/removal",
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

  it("shows only the enhancement banner when a total model failure also degraded the version", () => {
    render(
      <FilePanel
        site={siteInfo({
          current_version: versionInfo({ degraded_reason: "llm_failed" }),
          enhancement: { state: "none" } as SiteInfo["enhancement"],
        })}
        fileText={fileText}
      />,
    );
    expect(screen.getByText(enhancementCopy.none)).toBeInTheDocument();
    expect(screen.queryByText(degradedCopy.llm_failed)).not.toBeInTheDocument();
  });

  it("shows only the partial enhancement banner when the run also reported llm_failed", () => {
    render(
      <FilePanel
        site={siteInfo({
          current_version: versionInfo({ degraded_reason: "llm_failed" }),
          enhancement: { state: "partial" } as SiteInfo["enhancement"],
        })}
        fileText={fileText}
      />,
    );
    expect(screen.getByText(enhancementCopy.partial)).toBeInTheDocument();
    expect(screen.queryByText(degradedCopy.llm_failed)).not.toBeInTheDocument();
  });

  it("keeps both banners when a non enhancement degrade lands with an enhancement note", () => {
    render(
      <FilePanel
        site={siteInfo({
          current_version: versionInfo({ degraded_reason: "truncated_content" }),
          enhancement: { state: "none" } as SiteInfo["enhancement"],
        })}
        fileText={fileText}
      />,
    );
    expect(screen.getByText(degradedCopy.truncated_content)).toBeInTheDocument();
    expect(screen.getByText(enhancementCopy.none)).toBeInTheDocument();
  });

  it("still banners llm_failed on its own when no enhancement block is present", () => {
    render(
      <FilePanel
        site={siteInfo({
          current_version: versionInfo({ degraded_reason: "llm_failed" }),
          enhancement: null,
        })}
        fileText={fileText}
      />,
    );
    expect(screen.getByText(degradedCopy.llm_failed)).toBeInTheDocument();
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
