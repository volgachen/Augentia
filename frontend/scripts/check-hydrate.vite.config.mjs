// Bundles the real session store for scripts/check-hydrate.mjs, with the API
// client replaced by an in-memory stub so it runs in Node without a backend.
import { fileURLToPath } from "node:url";
import { dirname, join, resolve } from "node:path";

const here = dirname(fileURLToPath(import.meta.url));
const src = resolve(here, "..", "src");

const STUB = "virtual:check-hydrate-api";
const STUB_ID = "\0" + STUB;

export default {
  logLevel: "error",
  plugins: [{
    name: "check-hydrate",
    enforce: "pre",
    resolveId(id, importer) {
      if (id === STUB) return STUB_ID;
      // The store imports "../api/client"; route that one module to the stub.
      if (importer && /[\\/]api[\\/]client$/.test(resolve(dirname(importer), id))
          && resolve(importer).startsWith(src)) {
        return STUB_ID;
      }
      return null;
    },
    load(id) {
      if (id !== STUB_ID) return null;
      return [
        "export const stub = { list: [] };",
        "export const api = { sessions: { list: async () => stub.list } };",
        "export const createSessionSocket = () => { throw new Error('no sockets in this check'); };",
      ].join("\n");
    },
  }],
  build: {
    ssr: join(here, "check-hydrate.entry.ts"),
    emptyOutDir: true,
    minify: false,
    rollupOptions: { output: { entryFileNames: "store.mjs", format: "es" } },
  },
};
