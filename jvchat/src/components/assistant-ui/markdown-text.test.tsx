import { render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import type { ComponentType, ComponentProps } from "react";

import { MarkdownText } from "./markdown-text";

const state = vi.hoisted(() => ({
  message: { status: { type: "running" } },
  href: "http://localhost/files/partial",
}));

vi.mock("@assistant-ui/react", () => ({
  useAuiState: <T,>(selector: (current: typeof state) => T) => selector(state),
}));

vi.mock("@assistant-ui/react-markdown", () => ({
  unstable_memoizeMarkdownComponents: (components: unknown) => components,
  useIsMarkdownCodeBlock: () => false,
  MarkdownTextPrimitive: ({
    components,
    smooth,
  }: {
    components: { a: ComponentType<ComponentProps<"a">> };
    smooth: boolean;
  }) => (
    <div data-testid="markdown" data-smooth={smooth}>
      <components.a href={state.href}>Download rehearsal.txt</components.a>
    </div>
  ),
}));

it("keeps partial URLs inert and renders the final link without smoothing", () => {
  const { rerender } = render(<MarkdownText key="running" />);
  expect(screen.queryByRole("link")).not.toBeInTheDocument();
  expect(screen.getByText("Download rehearsal.txt")).toBeVisible();
  expect(screen.getByTestId("markdown")).toHaveAttribute("data-smooth", "true");

  state.message.status.type = "complete";
  state.href = "http://localhost/files/rehearsal.txt";
  rerender(<MarkdownText key="complete" />);
  expect(screen.getByRole("link")).toHaveAttribute("href", state.href);
  expect(screen.getByTestId("markdown")).toHaveAttribute("data-smooth", "false");
});
