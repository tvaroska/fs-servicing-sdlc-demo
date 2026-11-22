import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const UI_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

function resolveLocalPath(candidate) {
  for (const suffix of ["", ".ts", ".tsx", ".js", ".mjs", "/index.ts", "/index.tsx"]) {
    const full = `${candidate}${suffix}`;
    if (fs.existsSync(full) && fs.statSync(full).isFile()) {
      return pathToFileURL(full).href;
    }
  }
  return null;
}

export async function resolve(specifier, context, nextResolve) {
  if (specifier === "next/headers") {
    return { url: "virtual:next-headers", shortCircuit: true };
  }
  if (specifier === "next/server") {
    return { url: "virtual:next-server", shortCircuit: true };
  }
  if (specifier.startsWith("@/")) {
    const resolved = resolveLocalPath(path.join(UI_ROOT, "src", specifier.slice(2)));
    if (resolved) {
      return { url: resolved, shortCircuit: true };
    }
  }
  if (
    (specifier.startsWith("./") || specifier.startsWith("../")) &&
    context.parentURL &&
    context.parentURL.startsWith("file://")
  ) {
    const baseDir = path.dirname(fileURLToPath(context.parentURL));
    const resolved = resolveLocalPath(path.resolve(baseDir, specifier));
    if (resolved) {
      return { url: resolved, shortCircuit: true };
    }
  }
  return nextResolve(specifier, context);
}

export async function load(url, context, nextLoad) {
  if (url === "virtual:next-headers") {
    return {
      format: "module",
      shortCircuit: true,
      source: `
        export async function cookies() {
          const bag = globalThis.__TEST_COOKIES__ || new Map();
          return {
            get(name) {
              const value = bag.get(name);
              return value === undefined ? undefined : { name, value };
            },
          };
        }
      `,
    };
  }
  if (url === "virtual:next-server") {
    return {
      format: "module",
      shortCircuit: true,
      source: `
        function formatCookie(name, value, opts = {}) {
          const parts = [name + "=" + value];
          if (opts.path) parts.push("Path=" + opts.path);
          if (typeof opts.maxAge === "number") parts.push("Max-Age=" + opts.maxAge);
          if (opts.httpOnly) parts.push("HttpOnly");
          if (opts.sameSite) parts.push("SameSite=" + opts.sameSite);
          return parts.join("; ");
        }

        export class NextResponse extends Response {
          constructor(body, init = {}) {
            super(body, init);
            const store = new Map();
            const headers = this.headers;
            this.cookies = {
              set(name, value, opts = {}) {
                store.set(name, { name, value, ...opts });
                headers.append("set-cookie", formatCookie(name, value, opts));
              },
              get(name) {
                return store.get(name);
              },
            };
          }

          static json(data, init = {}) {
            const headers = new Headers(init.headers);
            if (!headers.has("content-type")) {
              headers.set("content-type", "application/json");
            }
            return new NextResponse(JSON.stringify(data), { ...init, headers });
          }
        }
      `,
    };
  }
  return nextLoad(url, context);
}
