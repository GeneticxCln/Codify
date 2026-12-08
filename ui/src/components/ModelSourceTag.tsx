import React from "react";
import { Badge } from "./ui/Badge";
import {
  MODEL_SOURCE_TAGS,
  modelSourceMeta,
  type ModelSourceTag,
} from "../providerLabels";

/** Compact theme-aware pill marking whether a model or provider is Local, CLI, Web, or API. */
export const ModelTagPill: React.FC<{
  tag: ModelSourceTag;
  className?: string;
}> = ({ tag, className = "" }) => {
  const meta = modelSourceMeta(tag);
  return (
    <Badge
      tone={meta.tone}
      icon={false}
      title={meta.title}
      className={"uppercase tracking-wider" + (className ? " " + className : "")}
    >
      {meta.label}
    </Badge>
  );
};

export type TagFilterValue = ModelSourceTag | "all";

/**
 * Compact `All | Local | CLI | Web | API` filter strip for model and provider pickers.
 * Only renders when more than one category is present so single-category lists stay uncluttered.
 */
export const ModelTagFilterBar: React.FC<{
  counts: Readonly<Partial<Record<ModelSourceTag, number>>>;
  total: number;
  active: TagFilterValue;
  onChange: (next: TagFilterValue) => void;
}> = ({ counts, total, active, onChange }) => {
  const present = MODEL_SOURCE_TAGS.filter((t) => (counts[t.id] ?? 0) > 0);
  if (present.length <= 1) return null;

  const chipClass = (isActive: boolean) =>
    "inline-flex items-center gap-1 rounded-full border px-1.5 py-0.5 font-mono text-2xs leading-none transition-colors cursor-pointer shrink-0 " +
    (isActive
      ? "bg-codify-accent/20 text-codify-accent-ink border-codify-accent font-semibold"
      : "bg-codify-bg text-codify-muted border-codify-border hover:text-codify-secondary hover:bg-codify-raised");

  return (
    <div
      role="group"
      aria-label="Filter by source tag"
      className="flex flex-wrap items-center gap-1"
    >
      <button
        type="button"
        aria-pressed={active === "all"}
        onClick={() => onChange("all")}
        className={chipClass(active === "all")}
      >
        <span>All</span>
        <span className="opacity-70">{total}</span>
      </button>
      {present.map((tag) => {
        const count = counts[tag.id] ?? 0;
        const selected = active === tag.id;
        return (
          <button
            key={tag.id}
            type="button"
            aria-pressed={selected}
            title={tag.title}
            onClick={() => onChange(selected ? "all" : tag.id)}
            className={chipClass(selected)}
          >
            <span>{tag.label}</span>
            <span className="opacity-70">{count}</span>
          </button>
        );
      })}
    </div>
  );
};
