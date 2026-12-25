/**
 * X-01's titles, one per notification type control-api sends (`control_api/notifications.py`'s `EVENT_TYPES`; keep
 * the two alike). A type without one shows as its name.
 */
export const TITLES: Record<string, string> = {
  "tenant.provisioned": "Your workspace is ready",
  "member.joined": "A new member joined",
  "member.role_changed": "Your role changed",
  "member.removed": "You were removed from an organisation",
  "toolkit.minutes_alert": "Your tools have used 80% of this month's sandbox minutes",
  "toolkit.minutes_spent": "Your tools have used all of this month's sandbox minutes",
  "source.needs_reauth": "A data source needs a new sign-in",
  "source.stale": "A data source has not synced on schedule",
  "source.host_key_changed": "A data source stopped: its SSH server is not the one you confirmed",
  "bridge.offline": "A computer with the DCS Bridge is offline",
  "bridge.revoked": "DCS ended a computer's pairing",
};

export function notificationTitle(type: string): string {
  return TITLES[type] ?? type;
}
