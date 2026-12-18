import { useEffect, useState } from "react";
import type { ViewId } from "./types";

const VIEWS: ViewId[] = ["workbench", "tasks", "config", "maintenance"];
const VIEW_ALIASES: Record<string, ViewId> = {
  "": "workbench",
  tasks: "tasks",
  workbench: "workbench",
  config: "config",
  maintenance: "maintenance",
};

export interface RouteState {
  view: ViewId;
  params: URLSearchParams;
}

export function parseHash(hash: string): RouteState {
  const raw = hash.replace(/^#\/?/, "");
  const [pathPart, queryPart = ""] = raw.split("?", 2);
  const view = VIEW_ALIASES[pathPart] ?? (VIEWS.includes(pathPart as ViewId) ? (pathPart as ViewId) : "workbench");
  return { view, params: new URLSearchParams(queryPart) };
}

export function hrefFor(view: ViewId, params?: Record<string, string>): string {
  const base = view === "workbench" ? "#/workbench" : `#/${view}`;
  if (!params) return base;
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value) search.set(key, value);
  }
  const query = search.toString();
  return query ? `${base}?${query}` : base;
}

export function useHashRoute(): RouteState {
  const [route, setRoute] = useState<RouteState>(() => parseHash(window.location.hash));
  useEffect(() => {
    const onChange = () => setRoute(parseHash(window.location.hash));
    window.addEventListener("hashchange", onChange);
    return () => window.removeEventListener("hashchange", onChange);
  }, []);
  return route;
}

export function navigate(view: ViewId, params?: Record<string, string>): void {
  const target = hrefFor(view, params);
  if (window.location.hash === target) {
    window.dispatchEvent(new HashChangeEvent("hashchange"));
  } else {
    window.location.hash = target;
  }
}
