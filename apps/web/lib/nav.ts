/**
 * Customer app navigation (SPEC §9.1). The UI hides what a role cannot do; the API enforces it (SPEC §8.3).
 * Sections whose pages arrive in later phases are shown (for roles that may use them) but disabled.
 */
import type { MessageKey } from "./i18n";

export type IconName = "home" | "sources" | "studio" | "toolkit" | "insights" | "billing" | "settings";

export interface NavItem {
  id: string;
  href: string;
  label: MessageKey;
  permission: string;
  icon?: IconName;
  soon?: boolean;
  children?: NavItem[];
  /** Pages under `href` that belong to a sibling item ("/sources" is not active on "/sources/upload"). */
  exclude?: string[];
}

export const NAV: NavItem[] = [
  { id: "home", href: "/", label: "nav.home", icon: "home", permission: "org:read" },
  {
    id: "sources",
    href: "/sources",
    label: "nav.sources",
    icon: "sources",
    permission: "sources:read",
    children: [
      { id: "sources-all", href: "/sources", label: "nav.sources.all", permission: "sources:read", exclude: ["/sources/upload", "/sources/bridge"] },
      { id: "sources-upload", href: "/sources/upload", label: "nav.sources.upload", permission: "sources:read" },
      { id: "sources-bridge", href: "/sources/bridge", label: "nav.sources.bridge", permission: "sources:read" },
    ],
  },
  {
    id: "studio",
    href: "/studio/datasets",
    label: "nav.studio",
    icon: "studio",
    permission: "studio:read",
    children: [
      { id: "studio-datasets", href: "/studio/datasets", label: "nav.studio.datasets", permission: "studio:read" },
      { id: "studio-documents", href: "/studio/documents", label: "nav.studio.documents", permission: "studio:read" },
      { id: "studio-model", href: "/studio/model", label: "nav.studio.model", permission: "studio:read" },
      { id: "studio-mapping", href: "/studio/mapping", label: "nav.studio.mapping", permission: "mapping:read" },
      { id: "studio-reviews", href: "/studio/reviews", label: "nav.studio.reviews", permission: "studio:read" },
      { id: "studio-readiness", href: "/studio/readiness", label: "nav.studio.readiness", permission: "studio:read" },
    ],
  },
  {
    id: "toolkit",
    href: "/toolkit/recommendation",
    label: "nav.toolkit",
    icon: "toolkit",
    permission: "tools:read",
    children: [
      { id: "toolkit-recommendation", href: "/toolkit/recommendation", label: "nav.toolkit.recommendation", permission: "tools:read" },
      { id: "toolkit-marketplace", href: "/toolkit/marketplace", label: "nav.toolkit.marketplace", permission: "tools:read" },
      { id: "toolkit-mine", href: "/toolkit/mine", label: "nav.toolkit.mine", permission: "tools:read" },
    ],
  },
  { id: "insights", href: "/insights", label: "nav.insights", icon: "insights", permission: "insights:read" },
  { id: "billing", href: "/billing", label: "nav.billing", icon: "billing", permission: "billing:read", soon: true },
  {
    id: "settings",
    href: "/settings/org",
    label: "nav.settings",
    icon: "settings",
    permission: "org:read",
    children: [
      { id: "settings-org", href: "/settings/org", label: "nav.settings.org", permission: "org:read" },
      { id: "settings-team", href: "/settings/team", label: "nav.settings.team", permission: "members:read" },
      { id: "settings-security", href: "/settings/security", label: "nav.settings.security", permission: "security:read" },
      { id: "settings-audit", href: "/settings/audit", label: "nav.settings.audit", permission: "audit:read" },
      {
        id: "settings-notifications",
        href: "/settings/notifications",
        label: "nav.settings.notifications",
        permission: "notifications:read",
      },
    ],
  },
];

/** Items (and children) the role's permission set allows. Parents with no visible children are dropped. */
export function visibleNav(permissions: Iterable<string>, items: NavItem[] = NAV): NavItem[] {
  const perms = new Set(permissions);
  const out: NavItem[] = [];
  for (const item of items) {
    if (!perms.has(item.permission)) continue;
    if (item.children) {
      const children = visibleNav(perms, item.children);
      if (children.length === 0) continue;
      out.push({ ...item, href: children[0]?.href ?? item.href, children });
    } else {
      out.push(item);
    }
  }
  return out;
}

/** The URL section a parent item stands for ("/settings", "/studio"): its children's pages live under it. */
export function sectionOf(item: NavItem): string {
  return `/${item.href.split("/")[1] ?? ""}`;
}

export function isActive(href: string, pathname: string): boolean {
  if (href === "/") return pathname === "/";
  return pathname === href || pathname.startsWith(`${href}/`);
}

/** A child item is active on its pages, except those that belong to a sibling (`exclude`). */
export function itemActive(item: Pick<NavItem, "href" | "exclude">, pathname: string): boolean {
  return isActive(item.href, pathname) && !(item.exclude ?? []).some((path) => isActive(path, pathname));
}

/** Permission required by each built page; used by pages and by tests that keep nav and pages consistent. */
export const PAGE_PERMISSIONS: Record<string, string> = {
  "/": "org:read",
  "/settings/org": "org:read",
  "/settings/team": "members:read",
  "/settings/security": "security:read",
  "/settings/audit": "audit:read",
  "/settings/notifications": "notifications:read",
  "/notifications": "notifications:read",
  "/sources": "sources:read",
  "/sources/upload": "sources:read",
  "/sources/bridge": "sources:read",
  "/studio/datasets": "studio:read",
  "/studio/documents": "studio:read",
  "/studio/model": "studio:read",
  "/studio/mapping": "mapping:read",
  "/studio/reviews": "studio:read",
  "/studio/readiness": "studio:read",
  "/toolkit/recommendation": "tools:read",
  "/toolkit/marketplace": "tools:read",
  "/toolkit/mine": "tools:read",
  "/insights": "insights:read",
};
