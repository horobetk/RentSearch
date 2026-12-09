import { CONFIG as EXAMPLE_CONFIG } from "./config.example.js";

// tgcloud/lib/config.js is git-ignored; deployers copy config.example.js -> config.js.
// Using static fallback keeps local inspection and tests working cleanly.
export const RUNTIME_CONFIG = {
  ...EXAMPLE_CONFIG,
};
