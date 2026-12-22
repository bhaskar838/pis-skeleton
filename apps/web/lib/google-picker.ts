/**
 * Google Picker for a Google Drive source (P4-T8b, ADR-0148), in the browser only. `drive.file` reaches only the files
 * a person opens with DCS's app through the Picker, so the Picker is the one way to pick them. The browser asks Google
 * for its own short-lived token (Google Identity Services' token client, the same app and scope: a second consent the
 * first time); the token stays in this function for the Picker and is never sent to DCS. Only the picks leave.
 */
import type { Pick } from "./drives";

export interface GooglePickerConfig {
  client_id: string;
  api_key: string;
  app_id: string;
  scope: string;
}

/** The file types DCS reads (SPEC §5.7), as Google names them: Sheets, spreadsheets, CSV and JSON. */
export const PICKABLE_TYPES = [
  "application/vnd.google-apps.spreadsheet",
  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  "application/vnd.ms-excel",
  "text/csv",
  "application/json",
].join(",");

interface TokenResponse {
  access_token?: string;
  error?: string;
}
interface PickerDoc {
  id: string;
  name: string;
}
interface PickerData {
  action: string;
  docs?: PickerDoc[];
}
interface GoogleApi {
  accounts: {
    oauth2: {
      initTokenClient(c: {
        client_id: string;
        scope: string;
        callback: (r: TokenResponse) => void;
        error_callback?: (e: { type?: string }) => void;
      }): { requestAccessToken(o?: { prompt?: string }): void };
    };
  };
  picker: {
    Action: { PICKED: string; CANCEL: string };
    Feature: { MULTISELECT_ENABLED: string };
    ViewId: { DOCS: string };
    DocsView: new (id: string) => {
      setMimeTypes(t: string): unknown;
      setIncludeFolders(b: boolean): unknown;
    };
    PickerBuilder: new () => PickerBuilder;
  };
}
interface PickerBuilder {
  addView(v: unknown): PickerBuilder;
  enableFeature(f: string): PickerBuilder;
  setOAuthToken(t: string): PickerBuilder;
  setDeveloperKey(k: string): PickerBuilder;
  setAppId(a: string): PickerBuilder;
  setCallback(cb: (d: PickerData) => void): PickerBuilder;
  build(): { setVisible(v: boolean): void };
}
declare global {
  interface Window {
    google?: GoogleApi;
    gapi?: { load(name: string, o: { callback: () => void; onerror?: () => void }): void };
  }
}

const SCRIPTS = { gis: "https://accounts.google.com/gsi/client", gapi: "https://apis.google.com/js/api.js" };

function load(src: string): Promise<void> {
  const found = document.querySelector<HTMLScriptElement>(`script[src="${src}"]`);
  if (found?.dataset.loaded === "true") return Promise.resolve();
  return new Promise((resolve, reject) => {
    const script = found ?? document.createElement("script");
    script.addEventListener("load", () => {
      script.dataset.loaded = "true";
      resolve();
    });
    script.addEventListener("error", () => reject(new Error("Google's picker could not be loaded.")));
    if (!found) {
      script.src = src;
      script.async = true;
      document.head.appendChild(script);
    }
  });
}

/** The person's picks, or none if they closed the Picker. Rejects when Google refuses or cannot be reached. */
export async function pickWithGoogle(cfg: GooglePickerConfig): Promise<Pick[]> {
  await Promise.all([load(SCRIPTS.gis), load(SCRIPTS.gapi)]);
  const google = window.google;
  const gapi = window.gapi;
  if (!google || !gapi) throw new Error("Google's picker could not be loaded.");
  const token = await new Promise<string>((resolve, reject) => {
    google.accounts.oauth2
      .initTokenClient({
        client_id: cfg.client_id,
        scope: cfg.scope,
        callback: (r) =>
          r.access_token ? resolve(r.access_token) : reject(new Error("Google did not allow the picker.")),
        error_callback: () => reject(new Error("The Google sign-in was closed.")),
      })
      .requestAccessToken({ prompt: "" });
  });
  await new Promise<void>((resolve, reject) =>
    gapi.load("picker", {
      callback: resolve,
      onerror: () => reject(new Error("Google's picker could not be loaded.")),
    }),
  );
  return new Promise<Pick[]>((resolve) => {
    const view = new google.picker.DocsView(google.picker.ViewId.DOCS);
    view.setMimeTypes(PICKABLE_TYPES);
    view.setIncludeFolders(true);
    new google.picker.PickerBuilder()
      .addView(view)
      .enableFeature(google.picker.Feature.MULTISELECT_ENABLED)
      .setOAuthToken(token)
      .setDeveloperKey(cfg.api_key)
      .setAppId(cfg.app_id)
      .setCallback((data) => {
        if (data.action === google.picker.Action.PICKED)
          resolve((data.docs ?? []).map((d) => ({ id: d.id, name: d.name })));
        else if (data.action === google.picker.Action.CANCEL) resolve([]);
      })
      .build()
      .setVisible(true);
  });
}
