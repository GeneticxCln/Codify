"""Which roles cannot run, and what to point them at.

Fresh installs and installs that never added a key come up with roles that cannot
be called at all: no model chosen, or a provider with no credential. Fixing those
one card at a time in Settings is the tedium this module removes.

The restraint matters as much as the repair: a role that works is **never**
touched. Silently repointing a role someone deliberately chose is worse than the
tedium, and it would be the kind of quiet overwrite that makes an app untrustworthy.
So the rule is narrow, and every decision — including every decision *not* to act —
is returned with its reason.

Pure by design: no DB, no HTTP, no clock. The endpoint applies what this plans, and
the tests exercise the rule directly.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from engine.models import BUILTIN_PROVIDERS, KEYLESS_PROTOCOLS

# A failed discovery proves nothing, so it never makes a role repairable. Treating
# "the provider did not answer" as "your model is gone" would repoint roles over a
# temporary outage — which is exactly the false statement with the shape of the
# true one that the stale-model warning already guards against.


@dataclass
class RepairPlan:
    """What to change, what to leave, and why — for the caller to apply."""

    target: dict[str, Any] | None = None
    target_reason: str = ""
    to_repair: list[tuple[str, str]] = field(default_factory=list)  # (role, reason)
    left_alone: list[tuple[str, str]] = field(default_factory=list)  # (role, reason)
    notes: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.to_repair) and self.target is not None


def _keys_by_provider(key_status: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    # Rows without a provider are skipped rather than keyed under None: every lookup
    # is by provider name, so a None key is a key nobody can reach.
    return {str(row["provider"]): row for row in key_status or [] if row.get("provider")}


def _describe(provider: str, model: str, discovery: dict[str, dict[str, Any]]) -> tuple[str, str]:
    """How well a target is known to work, plus a caveat worth reporting once.

    "We checked and your model is there" is a different assurance from "we could
    not check", and the user deserves to know which one they have. The unverified
    wording deliberately does not claim the target is usable: the provider never
    said so, and a reason string that reads `usable:` would be a claim nobody made.
    """
    found = discovery.get(provider)
    if found and found.get("ok"):
        return f"usable: {provider}/{model} (verified in the catalog)", ""
    if found:
        return (
            f"left as configured: {provider}/{model} (not verified — {found.get('error')})",
            f"{provider} did not answer discovery ({found.get('error')}) — its roles were left "
            "alone rather than repointed on an unknown",
        )
    return f"left as configured: {provider}/{model} (provider not checked)", ""


# The two faults that need no network to establish. `target_problem` has only
# three answers, and the third — the provider no longer lists this model — is
# the one that genuinely requires having asked.
_OFFLINE_PROBLEMS = ("no model is chosen", "needs a credential")


def proven_offline(problem: str | None) -> bool:
    """Is this problem true whether or not the provider was ever asked?"""
    return bool(problem) and any(p in (problem or "") for p in _OFFLINE_PROBLEMS)


def _fallback_verdict(
    config: dict[str, Any],
    problem: str,
    keys: dict[str, dict[str, Any]],
    discovery: dict[str, dict[str, Any]],
    catalog_ids: set[tuple[str, str]],
) -> tuple[str | None, str]:
    """Why the role's fallback saves it, why it does not, or neither.

    Returns `(reason_to_leave_alone, note)`. `reason_to_leave_alone` is None when
    the role really is broken — and then `note` explains the fallback, so the
    repair reason can name both halves of the problem instead of only the primary's.

    A fallback that is merely unverifiable is not a proven fault: the role may well
    run on it. Only a fallback the provider itself no longer serves makes the whole
    role broken, because then neither target can be called.
    """
    provider = config.get("fallback_provider") or ""
    model = (config.get("fallback_model_name") or "").strip()
    if not provider or not model:
        return None, ""
    fb_problem = target_problem(
        provider, model, config.get("fallback_protocol"), keys, discovery, catalog_ids
    )
    found = discovery.get(provider)
    # "Not asked yet" forgives a fallback whose only problem is that its model
    # may have been retired — that is a discovery question, and answering it
    # needs the network. It does not forgive a fallback with no model or no
    # credential, which is already true of the store we hold. Without this, a
    # role whose primary and fallback both need a key reported as "may run on
    # its fallback", and neither the preflight nor the repair screen named the
    # one thing the user could act on.
    if fb_problem is None or (
        (found is None or not found.get("ok")) and not proven_offline(fb_problem)
    ):
        assurance, note = _describe(provider, model, discovery)
        verified = found is not None and bool(found.get("ok"))
        lead = "runs on its fallback" if verified else "may run on its fallback"
        return f"{lead}: {problem} ({assurance})", note
    return None, f"its fallback {provider}/{model} is unusable too ({fb_problem})"


def _add_note(plan: RepairPlan, note: str) -> None:
    """Record a provider-level caveat once.

    Notes are reported per provider, not per role, so eight roles on an unreachable
    provider must not produce the same sentence eight times — a wall of identical
    warnings is how a real one gets skimmed past.
    """
    if note not in plan.notes:
        plan.notes.append(note)


def target_needs_key(provider: str, protocol: str | None, keys: dict[str, dict[str, Any]]) -> bool:
    """Does this provider require a credential?

    The provider's own answer wins when we have one. Falling back to the protocol
    treats anything that is not a local Ollama endpoint as needing a key — for a
    custom slug with no catalog entry that is the honest guess, because the engine
    has no record of a keyless custom provider.
    """
    known = keys.get(provider or "")
    if known is not None:
        return bool(known.get("needs_key"))
    return (protocol or "") not in KEYLESS_PROTOCOLS


def needs_key(config: dict[str, Any], keys: dict[str, dict[str, Any]]) -> bool:
    return target_needs_key(config.get("provider") or "", config.get("protocol"), keys)


def target_problem(
    provider: str | None,
    model: str | None,
    protocol: str | None,
    keys: dict[str, dict[str, Any]],
    discovery: dict[str, dict[str, Any]],
    catalog_ids: set[tuple[str, str]],
    *,
    has_own_key: bool = False,
) -> str | None:
    """Why this (provider, model) target cannot be called, or None if it can.

    Used for both of a role's targets: the primary and the fallback are the same
    question asked twice, and a second copy of these three checks is how the two
    answers end up disagreeing.

    `has_own_key` is the role's own stored credential (`api_key_ref`), which is where a custom provider's
    key lives — the role card's key field writes it, and the factory reads it before the provider-level
    one. It belongs to the *primary* target only: a fallback is a different provider and never inherits it.
    """
    provider = provider or ""
    model = (model or "").strip()
    if not model:
        return "no model is chosen"
    if (
        target_needs_key(provider, protocol, keys)
        and not (keys.get(provider) or {}).get("has_key")
        and not has_own_key
    ):
        return f"{provider} needs a credential and none is stored"
    found = discovery.get(provider)
    if found and found.get("ok") and (provider, model) not in catalog_ids:
        return f'{provider} no longer reports "{model}"'
    return None


def config_problems(
    configs: list[dict[str, Any]],
    keys: dict[str, dict[str, Any]],
    roles: Sequence[str] | None = None,
) -> list[tuple[str, str]]:
    """Roles that cannot be called, judged from the store alone — no discovery.

    This is the preflight half of the same question `plan_role_repair` answers
    with discovery, and it asks `target_problem` for both, because two copies of
    "does this role work" is how the Settings screen and the transcript end up
    disagreeing about the same database.

    Discovery is left out on purpose. This runs at the start of a goal, where
    asking four providers to introduce themselves would cost seconds and could
    itself fail — and a provider that was never asked proves nothing, so the only
    reports here are the two facts the store already holds: no model chosen, and
    a provider that needs a credential that is not stored. A role whose fallback
    target is configured and sound is not named, for the same reason the repair
    plan leaves it alone: warning about a role that will run is noise that
    teaches the reader to ignore the line.

    `roles` closes the one hole the repair screen has. It iterates stored rows,
    so a role with no row is invisible to it — and `get_config` answers such a
    role with a 404, which is the least useful thing the engine can say about
    one of its own eight slots. The schema backfills a row for every role on
    every connection, so this is defence rather than a live path, and it costs
    one comparison.
    """
    stored = {str(c.get("role") or "") for c in configs}
    broken: list[tuple[str, str]] = [
        (role, "no configuration is stored for this role")
        for role in (roles or [])
        if role not in stored
    ]
    for config in configs:
        role = str(config.get("role") or "?")
        problem = target_problem(
            config.get("provider"),
            config.get("model_name"),
            config.get("protocol"),
            keys,
            {},
            set(),
            has_own_key=bool(config.get("has_role_key")),
        )
        if problem is None:
            continue
        verdict, detail = _fallback_verdict(config, problem, keys, {}, set())
        if verdict is not None:
            continue
        broken.append((role, f"{problem}; {detail}" if detail else problem))
    return broken


def provider_is_keyless(provider: str, keys: dict[str, dict[str, Any]]) -> bool:
    known = keys.get(provider)
    if known is not None:
        return not bool(known.get("needs_key"))
    return False


def _usable_candidates(catalog: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Discovered models that can actually answer.

    A provider's own report is the only reason a model is skipped here — the engine
    never guesses from a model's name (a name-based "skip the embeddings" list is a
    hardcoded list in disguise).
    """
    return [m for m in catalog or [] if m.get("supports_chat") is not False]


def _candidate_callable(m: dict[str, Any], keys: dict[str, dict[str, Any]]) -> bool:
    """Whether assigning another broken role to catalog entry `m` yields a callable target.

    Repair writes only `(provider, model_name, protocol)` onto the repaired role;
    it never copies another role's private `api_key_ref` or `base_url`. A
    candidate is therefore assignable only when its provider has a shared/builtin
    endpoint AND either needs no key or has a provider-level credential stored.
    """
    provider = str(m.get("provider") or "")
    if not provider:
        return False
    builtin = BUILTIN_PROVIDERS.get(provider)
    has_shared_url = bool(
        (builtin and builtin.get("base_url"))
        or (isinstance(m.get("base_url"), str) and m["base_url"].strip())
    )
    if not has_shared_url:
        return False
    if target_needs_key(provider, m.get("protocol"), keys):
        return bool((keys.get(provider) or {}).get("has_key"))
    return True


def choose_target(
    configs: list[dict[str, Any]],
    working_roles: set[str],
    catalog: list[dict[str, Any]],
    keys: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any] | None, str]:
    """The model to point broken roles at, with the reason for choosing it.

    Order of preference:

    1. the model the *working* roles already use, most-used first — meeting the
       install where it is beats introducing a second model it never planned for;
    2. the first model on a provider that needs no credential, so the repair cannot
       fail for a reason the user has not fixed yet;
    3. the first discovered model at all.
    """
    candidates = [m for m in _usable_candidates(catalog) if _candidate_callable(m, keys)]
    if not candidates:
        return None, (
            "no model was discovered, so there is nothing to point these roles at: add a provider "
            "key or start a local model server, then load the model list again"
        )

    # How many *working* roles each discovered model is already serving. Counting
    # roles (not catalog entries) is what makes "the model your install already
    # runs" the model it actually runs.
    candidate_keys = {(m["provider"], m["id"]) for m in candidates}
    # A working role counts once, against whichever of its targets is actually in
    # the catalog: a role that runs on its fallback is already running that model,
    # so pointing the others at it introduces nothing new.
    in_use: Counter[tuple[str | None, str]] = Counter()
    for c in configs:
        if c.get("role") not in working_roles:
            continue
        for pair in (
            (c.get("provider"), (c.get("model_name") or "").strip()),
            (c.get("fallback_provider"), (c.get("fallback_model_name") or "").strip()),
        ):
            if pair[0] and pair[1] and pair in candidate_keys:
                in_use[pair] += 1
                break
    if in_use:
        (provider, model), count = in_use.most_common(1)[0]
        working = max(1, len(working_roles))
        return (
            {"provider": provider, "model": model},
            f"the model {count} of {working} working role{'s' if working != 1 else ''} already use",
        )

    keyless = next((m for m in candidates if provider_is_keyless(m["provider"], keys)), None)
    if keyless:
        return (
            {"provider": keyless["provider"], "model": keyless["id"]},
            f"the first model on {keyless['provider']}, which needs no credential",
        )

    first = candidates[0]
    return (
        {"provider": first["provider"], "model": first["id"]},
        f"the first discovered model ({first['provider']})",
    )


def plan_role_repair(
    configs: list[dict[str, Any]],
    key_status: list[dict[str, Any]],
    provider_status: list[dict[str, Any]],
    catalog: list[dict[str, Any]],
) -> RepairPlan:
    """Decide which roles cannot run, and what to point them at.

    A role needs repair when it has no model, when its provider needs a credential
    the engine does not have, or when its provider answered and no longer lists the
    model it is set to. It is left alone otherwise — including when its provider
    could not be reached at all, which is an unknown, not a fault.
    """
    keys = _keys_by_provider(key_status)
    # Both are looked up by a real provider/id, so a row missing one is skipped
    # rather than keyed under None (which nothing can ever match).
    discovery = {
        str(row["provider"]): row for row in provider_status or [] if row.get("provider")
    }
    catalog_ids = {
        (str(m["provider"]), str(m["id"]))
        for m in _usable_candidates(catalog)
        if m.get("provider") and m.get("id")
    }

    plan = RepairPlan()
    for config in configs:
        role = config.get("role") or "?"
        provider = config.get("provider") or "?"
        model = (config.get("model_name") or "").strip()

        problem = target_problem(
            provider, model, config.get("protocol"), keys, discovery, catalog_ids,
            has_own_key=bool(config.get("has_role_key")),
        )
        if problem is not None:
            # The primary cannot run. Before calling the role broken, ask its
            # fallback: a role whose fallback works is a role that keeps running,
            # and repointing its primary would overwrite the very choice holding
            # the goal up.
            verdict, detail = _fallback_verdict(
                config, problem, keys, discovery, catalog_ids
            )
            if verdict is not None:
                plan.left_alone.append((role, verdict))
                if detail:
                    _add_note(plan, detail)
                continue
            plan.to_repair.append(
                (role, f"{problem}; {detail}" if detail else problem)
            )
            continue

        # The role works, so it is left exactly as it is — with the assurance it
        # actually has.
        reason, note = _describe(provider, model, discovery)
        plan.left_alone.append((role, reason))
        if note:
            _add_note(plan, note)

    working = {role for role, _ in plan.left_alone}
    plan.target, plan.target_reason = choose_target(configs, working, catalog, keys)
    # Roles that needed repair and a repair nobody could perform are different
    # outcomes, but they need no note here: the caller has `to_repair` and
    # `target_reason`, and repeating the same sentence in both places is how a
    # screen ends up saying one thing twice and reading as none.
    return plan
