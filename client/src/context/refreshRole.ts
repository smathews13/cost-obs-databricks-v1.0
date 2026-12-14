import { createContext } from "react";

// Role checks live outside the per-user report cache.
export const RefreshRoleContext = createContext<() => void>(() => {});
