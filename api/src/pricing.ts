/**
 * Refuse an unpriced model before anything is written: the same rule as
 * conductor.pricing.require_price (ADR 0012). A run may call its primary
 * model and every --fallback entry; each must be free, be in the price
 * table, or the request must carry `price`.
 */

import type { Pricing } from "./defaults.js";
import { PROVIDERS, type CreateRunRequest } from "./schemas.js";

export interface Candidate {
  provider: string;
  model: string;
}

/** Primary first, then each fallback spec. Throws on a spec that does not parse. */
export function candidates(spec: CreateRunRequest): Candidate[] {
  const found: Candidate[] = [{ provider: spec.provider, model: spec.model }];
  for (const raw of spec.fallback.split(",")) {
    const part = raw.trim();
    if (!part) {
      continue;
    }
    const colon = part.indexOf(":");
    const head = (colon === -1 ? part : part.slice(0, colon)).trim().toLowerCase();
    if (!(PROVIDERS as readonly string[]).includes(head)) {
      throw new Error(`fallback ${JSON.stringify(part)} is not PROVIDER:MODEL with a known provider`);
    }
    const tail = colon === -1 ? "" : part.slice(colon + 1).trim();
    found.push({ provider: head, model: tail || spec.model });
  }
  return found;
}

export function isPriced(candidate: Candidate, pricing: Pricing): boolean {
  if (pricing.freeProviders.includes(candidate.provider)) {
    return true;
  }
  const model = candidate.model.trim().toLowerCase();
  return (pricing.priced[candidate.provider] ?? []).some(
    (id) => model === id || model.startsWith(`${id}-`),
  );
}

/** A message for a person when the run cannot be priced, or null when it can. */
export function priceProblem(spec: CreateRunRequest, pricing: Pricing): string | null {
  if (spec.price !== null) {
    return null;
  }
  const missing = candidates(spec).filter((candidate) => !isPriced(candidate, pricing));
  if (missing.length === 0) {
    return null;
  }
  const names = missing.map((candidate) => `${candidate.provider}:${candidate.model}`).join(", ");
  return (
    `No price is known for ${names}, so the dollar cap cannot be enforced. ` +
    "Send price: {input_per_million, output_per_million} (USD per million tokens; " +
    '"0" for a free local server).'
  );
}
