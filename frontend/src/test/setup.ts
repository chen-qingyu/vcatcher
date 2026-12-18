import "@testing-library/jest-dom/vitest";
import { cleanup } from "@testing-library/react";
import { afterEach } from "vitest";

afterEach(() => {
  cleanup();
});

if (typeof window !== "undefined") {
  if (!window.matchMedia) {
    Object.defineProperty(window, "matchMedia", {
      writable: true,
      value: (query: string) => ({
        matches: false,
        media: query,
        onchange: null,
        addListener: () => undefined,
        removeListener: () => undefined,
        addEventListener: () => undefined,
        removeEventListener: () => undefined,
        dispatchEvent: () => false,
      }),
    });
  }
  Object.defineProperty(window, "scrollTo", { writable: true, value: () => undefined });
  if (typeof HTMLElement !== "undefined" && !HTMLElement.prototype.scrollIntoView) {
    Object.defineProperty(HTMLElement.prototype, "scrollIntoView", {
      writable: true,
      value: () => undefined,
    });
  }
  if (typeof HTMLDialogElement !== "undefined") {
    if (typeof HTMLDialogElement.prototype.showModal !== "function") {
      Object.defineProperty(HTMLDialogElement.prototype, "showModal", {
        writable: true,
        value(this: HTMLDialogElement) {
          this.setAttribute("open", "");
        },
      });
    }
    if (typeof HTMLDialogElement.prototype.close !== "function") {
      Object.defineProperty(HTMLDialogElement.prototype, "close", {
        writable: true,
        value(this: HTMLDialogElement) {
          this.removeAttribute("open");
        },
      });
    }
  }
}
