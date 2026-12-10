import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { SearchableSelect } from "./searchable-select";

const options = [
  { value: 0, label: "[1] Change a brush cutter blade", searchText: "alpha" },
  { value: 1, label: "[2] Book a service visit", searchText: "beta" },
  { value: 2, label: "[3] Return policy", searchText: "gamma" },
];

describe("SearchableSelect", () => {
  it("shows the selected label and opens a focused search box", () => {
    render(
      <SearchableSelect
        value={1}
        options={options}
        onChange={() => {}}
        isDark={false}
        ariaLabel="Interactions"
      />,
    );

    expect(screen.getByRole("combobox")).toHaveTextContent(
      "[2] Book a service visit",
    );
    fireEvent.click(screen.getByRole("combobox"));
    expect(screen.getByRole("textbox")).toHaveFocus();
    expect(screen.getAllByRole("option")).toHaveLength(3);
  });

  it("filters options case-insensitively and reports no matches", () => {
    render(
      <SearchableSelect
        value={null}
        options={options}
        onChange={() => {}}
        isDark={false}
        emptyMessage="Nothing here"
      />,
    );

    fireEvent.click(screen.getByRole("combobox"));
    const search = screen.getByRole("textbox");
    fireEvent.change(search, { target: { value: "SERVICE" } });
    expect(screen.getAllByRole("option")).toHaveLength(1);
    expect(screen.getByRole("option")).toHaveTextContent("Book a service visit");

    fireEvent.change(search, { target: { value: "zzz" } });
    expect(screen.queryAllByRole("option")).toHaveLength(0);
    expect(screen.getByText("Nothing here")).toBeInTheDocument();
  });

  it("selects an option with a click and closes the panel", () => {
    const onChange = vi.fn();
    render(
      <SearchableSelect
        value={null}
        options={options}
        onChange={onChange}
        isDark={false}
      />,
    );

    fireEvent.click(screen.getByRole("combobox"));
    fireEvent.click(screen.getByText("[3] Return policy"));
    expect(onChange).toHaveBeenCalledWith(2);
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
  });

  it("moves with the arrow keys and selects with Enter", () => {
    const onChange = vi.fn();
    render(
      <SearchableSelect
        value={null}
        options={options}
        onChange={onChange}
        isDark={false}
      />,
    );

    fireEvent.click(screen.getByRole("combobox"));
    const search = screen.getByRole("textbox");
    fireEvent.keyDown(search, { key: "ArrowDown" });
    fireEvent.keyDown(search, { key: "Enter" });
    expect(onChange).toHaveBeenCalledWith(1);
  });

  it("closes on Escape without leaving the panel mounted", () => {
    render(
      <SearchableSelect
        value={null}
        options={options}
        onChange={() => {}}
        isDark={false}
      />,
    );

    fireEvent.click(screen.getByRole("combobox"));
    fireEvent.keyDown(screen.getByRole("textbox"), { key: "Escape" });
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
    expect(screen.getByRole("combobox")).toHaveFocus();
  });

  it("closes when a mousedown lands outside the component", () => {
    render(
      <SearchableSelect
        value={null}
        options={options}
        onChange={() => {}}
        isDark={false}
      />,
    );

    fireEvent.click(screen.getByRole("combobox"));
    expect(screen.getByRole("listbox")).toBeInTheDocument();
    fireEvent.mouseDown(document.body);
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
  });

  it("supports string values", () => {
    const onChange = vi.fn();
    render(
      <SearchableSelect<string>
        value=""
        options={[
          { value: "", label: "All users" },
          { value: "u1", label: "Ann (u1)", searchText: "ann u1" },
          { value: "u2", label: "Bob (u2)", searchText: "bob u2" },
        ]}
        onChange={onChange}
        isDark={false}
        ariaLabel="Users"
      />,
    );

    expect(screen.getByRole("combobox")).toHaveTextContent("All users");
    fireEvent.click(screen.getByRole("combobox"));
    fireEvent.change(screen.getByRole("textbox"), {
      target: { value: "bob" },
    });
    expect(screen.getAllByRole("option")).toHaveLength(1);
    fireEvent.click(screen.getByText("Bob (u2)"));
    expect(onChange).toHaveBeenCalledWith("u2");
  });
});
