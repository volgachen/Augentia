// Entry for scripts/check-hydrate.mjs: the real session store, bundled with
// ../src/api/client swapped for the stub below (see check-hydrate.vite.config.mjs).
export { useStore } from "../src/store/sessions";
export { useToastStore } from "../src/store/toasts";
export { stub } from "virtual:check-hydrate-api";
