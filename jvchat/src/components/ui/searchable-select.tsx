import {
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
  type ReactNode,
} from "react";
import { ChevronDown } from "lucide-react";
import { cn } from "../../lib/utils";
import { truncate } from "../../utils/truncate";

export interface SearchableSelectOption<T extends string | number = number> {
  value: T;
  /** Full label rendered in the trigger and the option list. */
  label: string;
  /** Extra tokens matched by the search box but never rendered. */
  searchText?: string;
}

interface SearchableSelectProps<T extends string | number> {
  id?: string;
  value: T | null;
  options: SearchableSelectOption<T>[];
  onChange: (value: T) => void;
  placeholder?: string;
  disabled?: boolean;
  isDark: boolean;
  emptyMessage?: string;
  footerHint?: ReactNode;
  className?: string;
  ariaLabel?: string;
}

/**
 * Dependency-free searchable select: a combobox trigger plus an inline
 * popover with a filter input and a keyboard-navigable listbox.
 *
 * Selection is reported through `onChange` only; callers own any scroll
 * preservation or side effects.
 */
export function SearchableSelect<T extends string | number>({
  id,
  value,
  options,
  onChange,
  placeholder = "Select…",
  disabled = false,
  isDark,
  emptyMessage = "No matches",
  footerHint,
  className,
  ariaLabel,
}: SearchableSelectProps<T>) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [activeIndex, setActiveIndex] = useState(0);
  const rootRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const listRef = useRef<HTMLDivElement>(null);
  const generatedId = useId();
  const baseId = id ?? generatedId;
  const listboxId = `${baseId}-listbox`;

  const selectedOption = useMemo(
    () => options.find((o) => o.value === value) ?? null,
    [options, value],
  );

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return options;
    return options.filter((o) =>
      `${o.label}\n${o.searchText ?? ""}`.toLowerCase().includes(q),
    );
  }, [options, query]);

  const closePanel = () => {
    setOpen(false);
    setQuery("");
  };

  const openPanel = () => {
    if (disabled || options.length === 0) return;
    const selectedIdx = options.findIndex((o) => o.value === value);
    setQuery("");
    setActiveIndex(selectedIdx >= 0 ? selectedIdx : 0);
    setOpen(true);
  };

  const selectOption = (option: SearchableSelectOption<T>) => {
    onChange(option.value);
    closePanel();
    triggerRef.current?.focus();
  };

  useEffect(() => {
    if (!open) return;
    inputRef.current?.focus();
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const handler = (e: MouseEvent) => {
      if (rootRef.current?.contains(e.target as Node)) return;
      closePanel();
    };
    document.addEventListener("mousedown", handler);
    return () => document.removeEventListener("mousedown", handler);
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const el = listRef.current?.querySelector<HTMLElement>(
      `[data-option-index="${activeIndex}"]`,
    );
    el?.scrollIntoView?.({ block: "nearest" });
  }, [open, activeIndex, filtered.length]);

  const handleRootKeyDown = (e: ReactKeyboardEvent<HTMLDivElement>) => {
    if (!open || e.key !== "Escape") return;
    e.preventDefault();
    // Keep an embedded dialog from treating this Escape as its own close.
    e.stopPropagation();
    closePanel();
    triggerRef.current?.focus();
  };

  const handleTriggerKeyDown = (e: ReactKeyboardEvent<HTMLButtonElement>) => {
    if (open) return;
    if (e.key === "ArrowDown" || e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      openPanel();
    }
  };

  const handleInputKeyDown = (e: ReactKeyboardEvent<HTMLInputElement>) => {
    if (e.key === "ArrowDown") {
      e.preventDefault();
      if (filtered.length > 0) {
        setActiveIndex((i) => (i + 1) % filtered.length);
      }
      return;
    }
    if (e.key === "ArrowUp") {
      e.preventDefault();
      if (filtered.length > 0) {
        setActiveIndex((i) => (i - 1 + filtered.length) % filtered.length);
      }
      return;
    }
    if (e.key === "Enter") {
      e.preventDefault();
      const option = filtered[activeIndex];
      if (option) selectOption(option);
      return;
    }
    if (e.key === "Tab") {
      closePanel();
    }
  };

  const triggerPalette = isDark
    ? "bg-black border-zinc-700 text-zinc-200 hover:border-zinc-500"
    : "bg-zinc-100 border-zinc-300 text-zinc-900 hover:border-zinc-400";
  const panelPalette = isDark
    ? "bg-zinc-900 border-zinc-600"
    : "bg-white border-zinc-300";
  const inputPalette = isDark
    ? "bg-zinc-800 border-zinc-600 text-zinc-100 placeholder-zinc-500"
    : "bg-white border-zinc-300 text-zinc-900 placeholder-zinc-500";

  return (
    <div
      ref={rootRef}
      className={cn("relative", className)}
      onKeyDown={handleRootKeyDown}
    >
      <button
        ref={triggerRef}
        id={baseId}
        type="button"
        role="combobox"
        aria-expanded={open}
        aria-controls={listboxId}
        aria-haspopup="listbox"
        aria-label={ariaLabel}
        disabled={disabled}
        onClick={() => (open ? closePanel() : openPanel())}
        onKeyDown={handleTriggerKeyDown}
        className={cn(
          "flex w-full items-center justify-between gap-2 rounded border p-2 text-left text-sm transition-colors disabled:cursor-not-allowed disabled:opacity-50",
          triggerPalette,
        )}
      >
        <span
          className="min-w-0 truncate"
          title={selectedOption?.label ?? undefined}
        >
          {selectedOption ? (
            truncate(selectedOption.label, 110)
          ) : (
            <span className={isDark ? "text-zinc-500" : "text-zinc-500"}>
              {placeholder}
            </span>
          )}
        </span>
        <ChevronDown
          className={cn(
            "h-4 w-4 flex-shrink-0 opacity-70 transition-transform",
            open && "rotate-180",
          )}
          aria-hidden
        />
      </button>

      {open && (
        <div
          className={cn(
            "absolute left-0 right-0 z-[100] mt-1 rounded-lg border p-2 shadow-xl",
            panelPalette,
          )}
        >
          <input
            ref={inputRef}
            type="text"
            value={query}
            onChange={(e) => {
              setQuery(e.target.value);
              setActiveIndex(0);
            }}
            onKeyDown={handleInputKeyDown}
            placeholder="Search…"
            aria-label={ariaLabel ? `Search ${ariaLabel}` : "Search options"}
            aria-controls={listboxId}
            aria-activedescendant={
              filtered[activeIndex]
                ? `${baseId}-opt-${filtered[activeIndex].value}`
                : undefined
            }
            autoComplete="off"
            className={cn(
              "mb-2 w-full rounded border p-2 text-sm",
              inputPalette,
            )}
          />
          <div
            ref={listRef}
            id={listboxId}
            role="listbox"
            aria-label={ariaLabel ?? "Options"}
            className="max-h-[min(20rem,50vh)] overflow-y-auto"
          >
            {filtered.length === 0 ? (
              <div
                className={cn(
                  "px-2 py-3 text-sm",
                  isDark ? "text-zinc-400" : "text-zinc-500",
                )}
              >
                {emptyMessage}
              </div>
            ) : (
              filtered.map((option, index) => {
                const isActive = index === activeIndex;
                const isSelected = option.value === value;
                return (
                  <div
                    key={option.value}
                    id={`${baseId}-opt-${option.value}`}
                    role="option"
                    aria-selected={isSelected}
                    data-option-index={index}
                    title={option.label}
                    onMouseDown={(e) => e.preventDefault()}
                    onMouseEnter={() => setActiveIndex(index)}
                    onClick={() => selectOption(option)}
                    className={cn(
                      "cursor-pointer rounded px-2 py-1.5 text-sm",
                      isActive
                        ? isDark
                          ? "bg-zinc-700 text-zinc-100"
                          : "bg-zinc-100 text-zinc-900"
                        : isDark
                          ? "text-zinc-300"
                          : "text-zinc-700",
                      isSelected && "font-medium",
                    )}
                  >
                    {option.label}
                  </div>
                );
              })
            )}
          </div>
          {footerHint && (
            <div
              className={cn(
                "px-2 pt-2 text-xs",
                isDark ? "text-zinc-500" : "text-zinc-500",
              )}
            >
              {footerHint}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
