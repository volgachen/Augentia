import { createContext, useContext } from "react";

/**
 * Opens the backend-settings dialog. Provided by `AuthGuard`, which owns and
 * renders the single dialog; consumed by `App` (passed to `AuthGuard` as a
 * router element, so it cannot receive the callback as a prop) and by `Login`.
 *
 * Kept in its own file so `AuthGuard.tsx` only exports a component (Fast
 * Refresh requires one component per file for hot reload to work).
 */
export const OpenSettingsContext = createContext<() => void>(() => {});
export const useOpenSettings = () => useContext(OpenSettingsContext);
