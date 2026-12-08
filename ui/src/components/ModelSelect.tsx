import React, { useEffect, useLayoutEffect, useRef, useState } from "react";
import { Check, ChevronDown, RefreshCw } from "lucide-react";
import type { ModelOption, ProviderModelStatus } from "../types.ts";
import { EMPTY_SIGNALS, ModelSignals, modelBadges, orderProviderModels } from "../modelSignals";
import { MENU_EDGE, MenuPlacement, menuPlacement } from "../modelMenu";
import { modelSourceTag } from "../providerLabels";
import { ModelBadges } from "./ModelBadges";
import { ModelTagPill } from "./ModelSourceTag";

/**
 * Re-exported so the role field and the provider picker open the *same* menu.
 *
 * The arithmetic moved to `../modelMenu` when the provider rows got a picker of
 * their own; two components computing a menu's geometry is how they end up
 * disagreeing about it. `modelMenu.test.ts` imports these from here, so a
 * moved export is a failing test rather than a silently orphaned one.
 */
export { MENU_SIDE, MENU_MIN_SIDE, menuPlacement } from "../modelMenu";
export type { FieldRect, MenuPlacement } from "../modelMenu";

interface ModelSelectProps {
  provider: string;
  value: string;
  onChange: (val: string) => void;
  /** Models the engine discovered for this provider, if any. */
  options?: ModelOption[];
  /** What discovery actually returned for this provider, including failures. */
  discovery?: ProviderModelStatus;
  /** Ask every provider again — the list is cached for a minute at most. */
  onRefresh?: () => void;
  refreshing?: boolean;
  /**
   * Which other roles already run each model, and which one ran last. Same
   * signals as the chat's menu, so an id carries the same badges in both places.
   */
  signals?: ModelSignals;
}

/**
 * Model identifier field.
 *
 * Free text on purpose — a provider can serve a model its own `/models` list
 * does not mention yet (a brand-new release, a private fine-tune, an alias), and
 * a dropdown-only field would make those unreachable.
 *
 * The discovered models are browsable, though: click the field (or the caret)
 * and the provider's whole list opens, scrollable, newest first. This used to be
 * an HTML `<datalist>`, which shows nothing at all until you type a matching
 * prefix — with ids like `hf.co/zaakirio/…-GGUF:Q8_0` nobody guesses the prefix,
 * so every role looked like it had no model list.
 */
export const ModelSelect: React.FC<ModelSelectProps> = ({
  provider,
  value,
  onChange,
  options = [],
  discovery,
  onRefresh,
  refreshing = false,
  signals = EMPTY_SIGNALS,
}) => {
  const [open, setOpen] = useState(false);
  // Typing narrows the list; opening the menu on purpose shows all of it.
  const [browsing, setBrowsing] = useState(false);
  const [placement, setPlacement] = useState<MenuPlacement | null>(null);
  const wrapRef = useRef<HTMLDivElement>(null);
  const fieldRef = useRef<HTMLDivElement>(null);
  const listRef = useRef<HTMLDivElement>(null);

  const close = () => {
    setOpen(false);
    setBrowsing(false);
    setPlacement(null);
  };

  const measure = () => {
    const field = fieldRef.current;
    if (!field) return;
    setPlacement(menuPlacement(field.getBoundingClientRect(), {
      width: window.innerWidth,
      height: window.innerHeight,
    }));
  };

  useLayoutEffect(() => {
    if (open) measure();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, options.length]);

  // A menu drawn over a scrolling panel has to follow the field it points at.
  useEffect(() => {
    if (!open) return;
    const onMove = () => measure();
    window.addEventListener("resize", onMove);
    window.addEventListener("scroll", onMove, true);
    return () => {
      window.removeEventListener("resize", onMove);
      window.removeEventListener("scroll", onMove, true);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (e: MouseEvent) => {
      const target = e.target as Node;
      if (wrapRef.current?.contains(target) || listRef.current?.contains(target)) return;
      close();
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        // This Escape is spent on the list. The Settings modal listens for it on the window, above this
        // document, and would close too, discarding whatever was unsaved behind the list.
        e.stopPropagation();
        close();
      }
    };
    document.addEventListener("mousedown", onPointerDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);

  const typed = value.trim().toLowerCase();
  const isExact = options.some((m) => m.id.toLowerCase() === typed);
  const query = browsing || isExact ? "" : typed;
  // Ordered by the shared rules: the stored model leads, then chat-capable ids
  // newest-first, then anything the provider marks as non-chat.
  const matches = orderProviderModels(options, {
    selected: { provider, id: value },
    filter: query,
  });

  // Say what actually happened. "No models yet — add its API key" is wrong for a
  // local provider, which needs no key at all, and it sends the user to a
  // setting that cannot fix anything.
  const note = (() => {
    if (options.length > 0) {
      const chosen = options.find((m) => m.id === value);
      const chat = chosen?.supports_chat === false ? " · this one is not a chat model" : "";
      return `${options.length} models discovered for ${provider}${chat}`;
    }
    if (discovery && !discovery.ok) return `No models discovered for ${provider} — ${discovery.error}`;
    if (discovery?.ok) return `${provider} answered, but reports no models.`;
    return `No model list for ${provider} yet — refresh the model picker to ask it again.`;
  })();

  const choose = (id: string) => {
    onChange(id);
    close();
  };

  const menu = placement && (
    <div
      ref={listRef}
      style={{
        position: "fixed",
        left: Math.max(
          MENU_EDGE,
          Math.min(placement.left, window.innerWidth - placement.width - MENU_EDGE),
        ),
        top: placement.above ? undefined : placement.top + 4,
        bottom: placement.above ? window.innerHeight - placement.top + 4 : undefined,
        width: placement.width,
        maxHeight: placement.maxHeight,
      }}
      className="z-[60] bg-codify-surface border border-codify-border rounded-xl shadow-2xl p-1.5 overflow-y-auto"
    >
      {options.length === 0 ? (
        <div className="px-2 py-2 text-xs text-codify-muted leading-relaxed">
          {discovery && !discovery.ok
            ? `Nothing to pick from: ${discovery.error}`
            : "This provider reports no models. Type the id and press Enter if you know it."}
        </div>
      ) : matches.length === 0 ? (
        <div className="px-2 py-2 text-xs text-codify-muted leading-relaxed">
          Nothing matches “{value.trim()}”. Every discovered model is listed — clear the field to
          see them, or press Enter to use this id as written.
        </div>
      ) : (
        <>
          <div className="flex items-center justify-between gap-1.5 px-2 py-1 min-w-0">
            <span className="flex items-center gap-1.5 min-w-0">
              <span className="text-2xs font-semibold uppercase tracking-wider text-codify-muted truncate">
                {matches.length === options.length
                  ? `${options.length} discovered`
                  : `${matches.length} of ${options.length}`}
              </span>
              <ModelTagPill tag={modelSourceTag({ provider, protocol: options[0]?.protocol })} />
            </span>
            {onRefresh && (
              <button
                type="button"
                onClick={onRefresh}
                disabled={refreshing}
                title="Ask this provider what it serves right now"
                className="flex items-center gap-1 text-2xs text-codify-muted hover:text-codify-secondary disabled:opacity-50 cursor-pointer shrink-0"
              >
                <RefreshCw className={refreshing ? "w-2.5 h-2.5 animate-spin" : "w-2.5 h-2.5"} />
                Refresh
              </button>
            )}
          </div>
          {matches.map((m) => {
            const badges = modelBadges(m, signals);
            const hasMeta = Boolean(
              badges.isDefault ||
                badges.roles ||
                badges.lastRun ||
                badges.notChat ||
                badges.context ||
                m.description,
            );
            return (
              <button
                key={`${m.provider}:${m.id}`}
                type="button"
                title={
                  `${m.id}` +
                  (badges.rolesTitle ? `\n${badges.rolesTitle}` : "") +
                  (badges.lastRunTitle ? `\n${badges.lastRunTitle}` : "") +
                  (m.description ? `\n${m.description}` : "")
                }
                onClick={() => choose(m.id)}
                className={
                  "w-full min-w-0 overflow-hidden text-left px-2 py-1 rounded-lg text-xs transition-colors cursor-pointer " +
                  (m.id === value
                    ? "bg-codify-accent/20 text-codify-accent-ink font-medium"
                    : "text-codify-secondary hover:bg-codify-raised")
                }
              >
                <span className="flex items-center gap-1.5 min-w-0">
                  <span className="font-mono truncate flex-1 min-w-0">{m.id}</span>
                  {m.id === value && <Check className="w-3 h-3 text-codify-accent shrink-0" />}
                </span>
                {hasMeta && (
                  <span className="mt-0.5 flex items-center flex-wrap gap-1 min-w-0">
                    <ModelBadges badges={badges} />
                    {!badges.notChat && !badges.roles && m.description && (
                      <span className="text-2xs text-codify-muted truncate min-w-0 max-w-full">
                        {m.description}
                      </span>
                    )}
                  </span>
                )}
              </button>
            );
          })}
        </>
      )}
    </div>
  );

  return (
    <div className="flex flex-col gap-1.5">
      <label className="text-xs font-semibold text-codify-muted uppercase tracking-wider">
        Model Identifier
      </label>
      <div ref={wrapRef} className="relative">
        <div ref={fieldRef} className="flex items-center gap-1.5">
          <input
            type="text"
            placeholder="Start typing, or click the arrow to browse this provider's models"
            value={value}
            onFocus={() => {
              if (options.length > 0) {
                setBrowsing(true);
                setOpen(true);
              }
            }}
            onChange={(e) => {
              setBrowsing(false);
              onChange(e.target.value);
              setOpen(options.length > 0);
            }}
            onKeyDown={(e) => {
              if (e.key === "Enter") {
                e.preventDefault();
                close();
              }
            }}
            className="flex-1 bg-codify-bg border border-codify-border rounded-sm px-3 py-2 text-sm text-codify-secondary focus:outline-hidden focus:border-codify-accent font-mono"
          />
          <button
            type="button"
            aria-label="Browse discovered models"
            disabled={options.length === 0}
            onClick={() => {
              if (open) close();
              else {
                setBrowsing(true);
                setOpen(true);
              }
            }}
            title={
              options.length === 0
                ? "This provider reported no models"
                : `Browse ${options.length} discovered models`
            }
            className="flex items-center gap-1 px-2 py-2 bg-codify-raised border border-codify-border rounded-sm text-codify-secondary hover:bg-codify-border transition-colors disabled:opacity-40 cursor-pointer disabled:cursor-not-allowed"
          >
            <ChevronDown className={open ? "w-3.5 h-3.5 rotate-180" : "w-3.5 h-3.5"} />
          </button>
        </div>
        {menu}
      </div>
      <span
        className={`text-2xs ${discovery && !discovery.ok ? "text-codify-warning" : "text-codify-muted"}`}
      >
        {note}
      </span>
    </div>
  );
};
