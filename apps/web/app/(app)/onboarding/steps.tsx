/** The onboarding steps (O-01 → O-04, ADR-0038; O-02 → O-03, ADR-0145; O-05, ADR-0146), shown above each page. */
const STEPS = [
  { href: "/onboarding/profile", label: "Your business" },
  { href: "/onboarding/consent", label: "Data processing" },
  { href: "/onboarding/tools", label: "Your tools" },
  { href: "/onboarding/plan", label: "Your plan" },
  { href: "/onboarding/status", label: "Progress" },
];

export function OnboardingSteps({ current }: { current: 0 | 1 | 2 | 3 | 4 }) {
  return (
    <ol className="mb-6 flex flex-wrap gap-4 text-sm" aria-label="Setting up">
      {STEPS.map((s, i) => (
        <li key={s.href} className="flex items-center gap-2" aria-current={i === current ? "step" : undefined}>
          <span
            className={
              "flex h-6 w-6 items-center justify-center rounded-full text-xs " +
              (i === current ? "bg-primary text-primary-foreground" : i < current ? "bg-muted text-foreground" : "border text-muted-foreground")
            }
          >
            {i + 1}
          </span>
          <span className={i === current ? "font-medium" : "text-muted-foreground"}>{s.label}</span>
        </li>
      ))}
    </ol>
  );
}
