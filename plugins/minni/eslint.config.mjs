// Flat ESLint config for minni-multi-plugin.
//
// Scope is deliberately conservative: lint `src/**/*.ts` and `tests/**/*.mjs`
// without type-checked rules (no parserServices/project), so the gate stays
// fast and does not mass-fail on a codebase that predates the lint config.
// Noisy rules from the recommended sets are downgraded to "warn" so they
// surface without failing `npm run lint`; only hard errors gate.
import eslint from "@eslint/js";
import tseslint from "typescript-eslint";
import globals from "globals";

export default tseslint.config(
  {
    ignores: [
      "dist/**",
      "tests/.compiled/**",
      "node_modules/**",
      "skills/**",
      "**/*.d.ts",
    ],
  },
  eslint.configs.recommended,
  ...tseslint.configs.recommended,
  {
    files: ["src/**/*.ts"],
    languageOptions: {
      ecmaVersion: 2022,
      sourceType: "module",
      globals: globals.node,
    },
    rules: {
      // The plugin intentionally widens to `any` at typed boundaries that
      // cross into the untyped daemon RPC surface; warn, don't block.
      "@typescript-eslint/no-explicit-any": "warn",
      "@typescript-eslint/no-unused-vars": [
        "warn",
        { argsIgnorePattern: "^_", varsIgnorePattern: "^_" },
      ],
      "@typescript-eslint/no-empty-object-type": "off",
      "@typescript-eslint/no-wrapper-object-types": "off",
      "no-restricted-syntax": [
        "error",
        {
          selector: "CallExpression[callee.name='readFileSync']",
          message:
            "Use readRegularFileTextSync() / readRegularFileSync() from ./safe-fs.js instead of unbounded readFileSync().",
        },
        {
          selector: "CallExpression[callee.property.name='readFileSync']",
          message:
            "Use readRegularFileTextSync() / readRegularFileSync() from ./safe-fs.js instead of unbounded readFileSync().",
        },
      ],
    },
  },
  {
    files: ["tests/**/*.mjs"],
    languageOptions: {
      ecmaVersion: 2022,
      sourceType: "module",
      globals: { ...globals.node },
    },
    rules: {
      "no-unused-vars": "off",
      "no-empty-pattern": "off",
      "@typescript-eslint/no-unused-vars": "off",
    },
  },
  {
    // Build scripts are Node programs and legitimately use console/process.
    // They had no block here at all, so the globals were simply undefined for
    // them; bundle_server.mjs passed only because it happens never to log.
    files: ["scripts/**/*.mjs"],
    languageOptions: {
      ecmaVersion: 2022,
      sourceType: "module",
      globals: { ...globals.node },
    },
  },
  {
    // Global downgrades for pre-existing patterns across the codebase.
    // These keep `npm run lint` green (warnings only) without a sweeping
    // refactor: empty catch blocks, intentional useless-assignment guards,
    // ANSI escape regexes, and caught-error rethrow choices are all
    // deliberate here. Prefer-const stays as a warn so it surfaces.
    rules: {
      "no-empty": "off",
      "no-control-regex": "off",
      "no-useless-assignment": "off",
      "no-useless-escape": "off",
      "prefer-const": "warn",
      "preserve-caught-error": "off",
    },
  },
);
