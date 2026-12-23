/**
 * The business profile form's data (O-01 and G-01, ADR-0038). Codes are Business Profile v1's; control-api checks
 * them against the contract, so this only shapes the form and catches obvious mistakes early.
 */
import { z } from "zod";

const code = z.string().trim().max(100);
const profileSchema = z.object({
  name: z.string().trim().min(1, "Name is required").max(200).optional(),
  industry: code.optional(),
  business_model: code.optional(),
  customer_type: z.enum(["B2B", "B2C", "both"]).optional(),
  size_band: z.enum(["1-10", "11-50", "51-200", "201-1000", "1000+"]).optional(),
  locations: z.coerce.number().int("Locations must be a whole number").min(0).max(100_000).optional(),
  currency: z.string().regex(/^[A-Z]{3}$/, "Use a 3-letter currency code").optional(),
  timezone: z.string().max(64).optional(),
  fiscal_year_start: z.string().regex(/^(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$/, "Use MM-DD").optional(),
  channels: z.array(code).max(10, "Choose at most ten channels"),
  goals: z.array(code).max(5, "Choose at most five goals"),
});

/** Where the onboarding form may continue to (never an address taken from the form as such). */
export const ONBOARDING_NEXT = new Set(["/onboarding/consent"]);
/** Where accepting the DPA may continue to: the onboarding's next step (O-02, ADR-0145), or the upload centre. */
export const CONSENT_NEXT = new Set(["/onboarding/tools", "/sources/upload"]);

function blankToUndefined(form: FormData): Record<string, string | undefined> {
  const out: Record<string, string | undefined> = {};
  for (const [k, v] of form.entries()) out[k] = typeof v === "string" && v.trim() !== "" ? v : undefined;
  return out;
}

export function profileFromForm(form: FormData): z.SafeParseReturnType<unknown, z.infer<typeof profileSchema>> {
  const list = (key: string) => form.getAll(key).filter((v): v is string => typeof v === "string" && v !== "");
  return profileSchema.safeParse({ ...blankToUndefined(form), channels: list("channels"), goals: list("goals") });
}

