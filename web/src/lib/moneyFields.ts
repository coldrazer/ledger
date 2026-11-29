// Form validators for amounts. Kept apart from money.ts so screens that only show amounts don't load zod.
import { z } from "zod";
import { toCents } from "./money";

export const centsField = z.string().trim()
  .transform((s) => (s === "" ? null : toCents(s)))
  .refine((v) => v === null || (Number.isFinite(v) && v >= 0), { message: "Enter an amount like 12.50" });

export const requiredCents = centsField.refine((v) => v !== null && v > 0, { message: "Enter the amount" });
