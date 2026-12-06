"use client";

/**
 * The business profile form (O-01 onboarding and G-01 settings, ADR-0038). Every choice is a Business Profile v1 code
 * from `GET /v1/business-profile/options`; control-api validates against the same contract. All fields are optional.
 */
import type { BusinessProfileOptions, Org, ProfileOption } from "@dcs/api-client";
import { Card, CardContent, Field, Input, Notice, Select } from "@dcs/ui";
import Link from "next/link";
import { useActionState, useMemo, useState } from "react";

import type { ActionState } from "@/app/actions";
import { FormMessage, SubmitButton } from "@/components/submit-button";
import { regionLabel } from "@/lib/org";

export const CURRENCIES = ["INR", "GBP", "EUR", "USD", "AED", "SGD", "AUD", "CAD", "NZD", "ZAR", "SAR", "QAR"];
export const TIMEZONES = [
  "Asia/Kolkata",
  "Asia/Dubai",
  "Asia/Singapore",
  "Asia/Riyadh",
  "Europe/London",
  "Europe/Dublin",
  "Europe/Berlin",
  "Europe/Paris",
  "Europe/Amsterdam",
  "America/New_York",
  "America/Toronto",
  "Australia/Sydney",
  "Pacific/Auckland",
  "Africa/Johannesburg",
  "UTC",
];
export const MONTHS = [
  "January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December",
];

export interface StoredProfile {
  industry?: string;
  business_model?: string;
  customer_type?: string;
  size_band?: string;
  locations?: number;
  channels?: string[];
  currency?: string;
  fiscal_year_start?: string;
  timezone?: string;
  goals?: string[];
}

/** Industries grouped under their headings, keeping the contract's order; `query` narrows by label or heading. */
export function groupIndustries(industries: ProfileOption[], query = "", keep?: string): [string, ProfileOption[]][] {
  const q = query.trim().toLowerCase();
  const groups = new Map<string, ProfileOption[]>();
  for (const option of industries) {
    const group = option.group ?? "Other";
    const match = !q || option.label.toLowerCase().includes(q) || group.toLowerCase().includes(q);
    if (!match && option.code !== keep) continue;
    groups.set(group, [...(groups.get(group) ?? []), option]);
  }
  return [...groups.entries()];
}

/** "04-01" → "04"; a stored day other than the 1st is kept as its own choice. */
export function fiscalChoices(stored?: string): { value: string; label: string }[] {
  const choices = MONTHS.map((m, i) => ({ value: `${String(i + 1).padStart(2, "0")}-01`, label: `1 ${m}` }));
  if (stored && !choices.some((c) => c.value === stored)) {
    const [mm, dd] = stored.split("-");
    const month = MONTHS[Number(mm) - 1];
    if (month && dd) choices.push({ value: stored, label: `${Number(dd)} ${month}` });
  }
  return choices;
}

export interface BusinessProfileFormProps {
  org: Org;
  options: BusinessProfileOptions;
  canEdit: boolean;
  action: (state: ActionState | null, form: FormData) => Promise<ActionState>;
  /** Onboarding: where to go after saving, and the skip link. Settings: undefined. */
  next?: string;
}

export function BusinessProfileForm({ org, options, canEdit, action, next }: BusinessProfileFormProps) {
  const [state, formAction] = useActionState(action, null);
  const p = (org.business_profile ?? {}) as StoredProfile;
  const [query, setQuery] = useState("");
  const [industry, setIndustry] = useState(p.industry ?? "");
  const [goals, setGoals] = useState<string[]>(p.goals ?? []);
  const industries = useMemo(() => groupIndustries(options.industries, query, industry), [options.industries, query, industry]);
  const onboarding = next !== undefined;

  return (
    <Card>
      <CardContent className="pt-5">
        {!canEdit ? (
          <div className="mb-4">
            <Notice>You can view this profile. Only owners and admins can change it.</Notice>
          </div>
        ) : null}
        <form action={formAction} className="grid gap-5 md:grid-cols-2">
          {next ? <input type="hidden" name="next" value={next} /> : null}
          <fieldset disabled={!canEdit} className="contents">
            {!onboarding ? (
              <>
                <Field label="Organisation name" htmlFor="name">
                  <Input id="name" name="name" defaultValue={org.name} required maxLength={200} />
                </Field>
                <Field label="Data region" htmlFor="region" hint="Chosen at signup; contact DCS to migrate.">
                  <Input id="region" value={regionLabel(org.region)} readOnly disabled />
                </Field>
              </>
            ) : null}

            <div className="flex flex-col gap-1.5 md:col-span-2">
              <label htmlFor="industry" className="text-sm font-medium">
                What does your business do?
              </label>
              <Input
                aria-label="Search industries"
                placeholder="Search, e.g. kirana, clinic, distributor"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
              />
              <Select id="industry" name="industry" value={industry} onChange={(e) => setIndustry(e.target.value)}>
                <option value="">Choose an industry</option>
                {industries.map(([group, items]) => (
                  <optgroup key={group} label={group}>
                    {items.map((o) => (
                      <option key={o.code} value={o.code}>
                        {o.label}
                      </option>
                    ))}
                  </optgroup>
                ))}
              </Select>
              {query && industries.length === 0 ? (
                <p className="text-xs text-muted-foreground">Nothing matches. Choose &ldquo;Something else&rdquo; under Other.</p>
              ) : null}
            </div>

            <Field label="How do you mainly earn?" htmlFor="business_model">
              <Select id="business_model" name="business_model" defaultValue={p.business_model ?? ""}>
                <option value="">Not set</option>
                {options.business_models.map((o) => (
                  <option key={o.code} value={o.code}>
                    {o.label}
                  </option>
                ))}
              </Select>
            </Field>
            <Field label="Who are your customers?" htmlFor="customer_type">
              <Select id="customer_type" name="customer_type" defaultValue={p.customer_type ?? ""}>
                <option value="">Not set</option>
                {options.customer_types.map((o) => (
                  <option key={o.code} value={o.code}>
                    {o.label}
                  </option>
                ))}
              </Select>
            </Field>
            <Field label="How many people work here?" htmlFor="size_band">
              <Select id="size_band" name="size_band" defaultValue={p.size_band ?? ""}>
                <option value="">Not set</option>
                {options.size_bands.map((o) => (
                  <option key={o.code} value={o.code}>
                    {o.label}
                  </option>
                ))}
              </Select>
            </Field>
            <Field label="Locations" htmlFor="locations" hint="Shops, branches, clinics, warehouses or offices.">
              <Input id="locations" name="locations" type="number" min={0} max={100000} defaultValue={p.locations ?? ""} />
            </Field>

            <fieldset className="flex flex-col gap-2 md:col-span-2">
              <legend className="mb-1 text-sm font-medium">Where do you sell?</legend>
              <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
                {options.channels.map((o) => (
                  <label key={o.code} className="flex items-center gap-2 text-sm">
                    <input type="checkbox" name="channels" value={o.code} defaultChecked={p.channels?.includes(o.code)} />
                    {o.label}
                  </label>
                ))}
              </div>
            </fieldset>

            <Field label="Currency of your books" htmlFor="currency">
              <Select id="currency" name="currency" defaultValue={p.currency ?? ""}>
                <option value="">Not set</option>
                {[...new Set([...(p.currency ? [p.currency] : []), ...CURRENCIES])].map((c) => (
                  <option key={c} value={c}>
                    {c}
                  </option>
                ))}
              </Select>
            </Field>
            <Field label="Financial year starts" htmlFor="fiscal_year_start" hint="1 April in India.">
              <Select id="fiscal_year_start" name="fiscal_year_start" defaultValue={p.fiscal_year_start ?? ""}>
                <option value="">Not set</option>
                {fiscalChoices(p.fiscal_year_start).map((c) => (
                  <option key={c.value} value={c.value}>
                    {c.label}
                  </option>
                ))}
              </Select>
            </Field>
            <Field label="Time zone" htmlFor="timezone">
              <Select id="timezone" name="timezone" defaultValue={p.timezone ?? ""}>
                <option value="">Not set</option>
                {[...new Set([...(p.timezone ? [p.timezone] : []), ...TIMEZONES])].map((z) => (
                  <option key={z} value={z}>
                    {z}
                  </option>
                ))}
              </Select>
            </Field>

            <fieldset className="flex flex-col gap-2 md:col-span-2">
              <legend className="mb-1 text-sm font-medium">
                What should we help with first? <span className="font-normal text-muted-foreground">(up to {options.max_goals})</span>
              </legend>
              <div className="grid gap-2 sm:grid-cols-2">
                {options.goals.map((o) => {
                  const checked = goals.includes(o.code);
                  return (
                    <label key={o.code} className="flex items-center gap-2 text-sm">
                      <input
                        type="checkbox"
                        name="goals"
                        value={o.code}
                        checked={checked}
                        disabled={!checked && goals.length >= options.max_goals}
                        onChange={(e) => setGoals((g) => (e.target.checked ? [...g, o.code] : g.filter((x) => x !== o.code)))}
                      />
                      {o.label}
                    </label>
                  );
                })}
              </div>
            </fieldset>

            <div className="flex items-center justify-end gap-3 md:col-span-2">
              <FormMessage state={state} />
              {onboarding ? (
                <Link href={next} className="text-sm text-muted-foreground hover:underline">
                  Skip for now
                </Link>
              ) : null}
              {canEdit ? <SubmitButton>{onboarding ? "Save and continue" : "Save profile"}</SubmitButton> : null}
            </div>
          </fieldset>
        </form>
      </CardContent>
    </Card>
  );
}
