import os from "node:os";

export interface RedactOptions {
  pathPlaceholder?: string;
  secretPlaceholder?: string;
  adapterPlaceholder?: string;
  shortSkPlaceholder?: string;
  includeHomeDir?: boolean;
  includeLegacySocket?: boolean;
  includeTmp?: boolean;
  includeExtraSystemPaths?: boolean;
}

export interface RedactTextResult {
  text: string;
  changed: boolean;
}

export interface RedactValueResult<T> {
  value: T;
  changed: boolean;
}

const DEFAULT_SECRET_PLACEHOLDER = "[REDACTED]";
const DEFAULT_PATH_PLACEHOLDER = "[REDACTED_PATH]";

// Common TypeScript/Python primitive type names that must not be falsely
// scrubbed in type annotations like `token: string | number | boolean`.
const TYPE_KEYWORD_GUARD =
  "(?!(?:string|number|boolean|null|undefined|unknown|any|void|never|object|int|str|bool|float|bytes|None)\\b)";

const UNQUOTED_PRIMARY_RE = new RegExp(
  `\\b(x-api-key|api[_-]?key|apikey|password|secret(?:[_-]?key)?|credential|private[_ -]?key)\\b\\s*[:=]\\s*${TYPE_KEYWORD_GUARD}([^\\s,;<>\\"']+)`,
  "gi",
);

const UNQUOTED_TOKEN_RE = new RegExp(
  `\\b(bearer|access[_-]?token|refresh[_-]?token|token)\\b\\s*[:=]\\s*${TYPE_KEYWORD_GUARD}([^\\s,;<>\\"']+)`,
  "gi",
);

const JSON_PRIMARY_RE =
  /("?)(x-api-key|api[_-]?key|apikey|password|secret(?:[_-]?key)?|credential|private[_ -]?key)\1\s*:\s*"([^"]+)"/gi;

const JSON_TOKEN_RE =
  /("?)(bearer|access[_-]?token|refresh[_-]?token|token)\1\s*:\s*"([^"]+)"/gi;

const AUTH_HEADER_RE = new RegExp(
  `\\b(authorization|proxy-authorization)\\b\\s*[:=]\\s*(?:(?:bearer|basic|token)\\s+)?${TYPE_KEYWORD_GUARD}([^\\s,;<>\\"']+)`,
  "gi",
);

const JSON_AUTH_HEADER_RE =
  /("?)(authorization|proxy-authorization)\1\s*:\s*"(?:(?:bearer|basic|token)\s+)?([^"]+)"/gi;

const STANDALONE_BEARER_RE =
  /\b(bearer)\s+(?=[A-Za-z0-9._~+/=-]*[0-9._~+/=-])([A-Za-z0-9._~+/=-]{6,})/gi;

const PEM_PRIVATE_KEY_RE =
  /-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----/gi;

const SHORT_SK_RE = /\bsk-[A-Za-z0-9_-]{8,}\b/g;

const BARE_TOKEN_PATTERNS: ReadonlyArray<RegExp> = [
  /\bsk-[A-Za-z0-9_-]{16,}\b/g,
  /\bgh[pousr]_[A-Za-z0-9_]{20,}\b/g,
  /\bgithub[_]pat_[A-Za-z0-9_]{20,}\b/g,
  /\b(?:AKIA|ASIA)[0-9A-Z]{16}\b/g,
  /\bxox[baprs]-[A-Za-z0-9-]{10,}\b/g,
  /\bAIza[0-9A-Za-z_-]{20,}\b/g,
  /\bgl[p]at-[A-Za-z0-9_-]{10,}\b/g,
];

const LOCAL_PATH_RE =
  /(?<![A-Za-z0-9_])(?:\/[U]sers\/[^ \n\r\t"'<>),]+|\/Volumes\/[^ \n\r\t"'<>),]+|\/private\/[^ \n\r\t"'<>),]+|\/[h]ome\/[^ \n\r\t"'<>),]+|\/var\/folders\/[^ \n\r\t"'<>),]+|\b[A-Za-z]:[\\/][^ \n\r\t"'<>),;]+)/g;

const TMP_PATH_RE = /(?<![A-Za-z0-9_])\/tmp\/[^ \n\r\t"'<>),]+/g;
const EXTRA_SYSTEM_PATH_RE = /(?<![A-Za-z0-9_])(?:\/var\/[^ \n\r\t"'<>),]+|\/Library\/[^ \n\r\t"'<>),]+)/g;

const ADAPTER_PATH_RE = /[^\s"'<>),]+\.fmadapter\b/g;
const LEGACY_SOCKET_RE = /\/tmp\/sov(?:ereign|rd)\.sock\b/g;

function applyReplace(
  input: string,
  pattern: RegExp,
  replacer: string | ((...args: string[]) => string),
): RedactTextResult {
  const next =
    typeof replacer === "string"
      ? input.replace(pattern, replacer)
      : input.replace(pattern, replacer);
  return { text: next, changed: next !== input };
}

export function redactSecrets(
  text: string,
  options: Pick<RedactOptions, "secretPlaceholder" | "shortSkPlaceholder"> = {},
): RedactTextResult {
  const placeholder = options.secretPlaceholder ?? DEFAULT_SECRET_PLACEHOLDER;
  let current = text;
  let changed = false;

  const kvSub = (_match: string, key: string) => `${key}=${placeholder}`;
  const jsonSub = (_match: string, _quote: string, key: string) => `${key}=${placeholder}`;

  for (const [pattern, replacer] of [
    [UNQUOTED_PRIMARY_RE, kvSub],
    [UNQUOTED_TOKEN_RE, kvSub],
    [JSON_PRIMARY_RE, jsonSub],
    [JSON_TOKEN_RE, jsonSub],
    [AUTH_HEADER_RE, kvSub],
    [JSON_AUTH_HEADER_RE, jsonSub],
    [PEM_PRIVATE_KEY_RE, placeholder],
  ] as const) {
    const res = applyReplace(current, pattern, replacer);
    current = res.text;
    changed = changed || res.changed;
  }

  const bearerRes = applyReplace(
    current,
    STANDALONE_BEARER_RE,
    (_match: string, label: string) => `${label} ${placeholder}`,
  );
  current = bearerRes.text;
  changed = changed || bearerRes.changed;

  if (options.shortSkPlaceholder !== undefined) {
    const skRes = applyReplace(current, SHORT_SK_RE, options.shortSkPlaceholder);
    current = skRes.text;
    changed = changed || skRes.changed;
  }

  for (const pattern of BARE_TOKEN_PATTERNS) {
    const res = applyReplace(current, pattern, placeholder);
    current = res.text;
    changed = changed || res.changed;
  }

  return { text: current, changed };
}

export function redactPaths(
  text: string,
  options: Pick<
    RedactOptions,
    | "pathPlaceholder"
    | "adapterPlaceholder"
    | "includeHomeDir"
    | "includeLegacySocket"
    | "includeTmp"
    | "includeExtraSystemPaths"
  > = {},
): RedactTextResult {
  const pathPlaceholder = options.pathPlaceholder ?? DEFAULT_PATH_PLACEHOLDER;
  const adapterPlaceholder = options.adapterPlaceholder ?? pathPlaceholder;
  let current = text;
  let changed = false;

  const localRes = applyReplace(current, LOCAL_PATH_RE, pathPlaceholder);
  current = localRes.text;
  changed = changed || localRes.changed;

  if (options.includeExtraSystemPaths) {
    const extraRes = applyReplace(current, EXTRA_SYSTEM_PATH_RE, pathPlaceholder);
    current = extraRes.text;
    changed = changed || extraRes.changed;
  }

  if (options.includeTmp) {
    const tmpRes = applyReplace(current, TMP_PATH_RE, pathPlaceholder);
    current = tmpRes.text;
    changed = changed || tmpRes.changed;
  }

  if (options.includeHomeDir) {
    const home = os.homedir();
    if (home) {
      const escapedHome = home.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      const homeRe = new RegExp(`${escapedHome}[^\\s"'<>),]*`, "g");
      const homeRes = applyReplace(current, homeRe, pathPlaceholder);
      current = homeRes.text;
      changed = changed || homeRes.changed;
    }
  }

  if (options.includeLegacySocket) {
    const sockRes = applyReplace(current, LEGACY_SOCKET_RE, pathPlaceholder);
    current = sockRes.text;
    changed = changed || sockRes.changed;
  }

  const adapterRes = applyReplace(current, ADAPTER_PATH_RE, adapterPlaceholder);
  current = adapterRes.text;
  changed = changed || adapterRes.changed;

  return { text: current, changed };
}

export function redactText(text: string, options: RedactOptions = {}): RedactTextResult {
  const secretRes = redactSecrets(text, options);
  const pathRes = redactPaths(secretRes.text, options);
  return { text: pathRes.text, changed: secretRes.changed || pathRes.changed };
}

export function redactValue<T>(value: T, options: RedactOptions = {}): RedactValueResult<T> {
  if (typeof value === "string") {
    const res = redactText(value, options);
    return { value: res.text as unknown as T, changed: res.changed };
  }
  if (Array.isArray(value)) {
    let changed = false;
    const items = value.map((item) => {
      const res = redactValue(item, options);
      changed = changed || res.changed;
      return res.value;
    });
    return { value: items as unknown as T, changed };
  }
  if (value && typeof value === "object") {
    let changed = false;
    const entries = Object.entries(value as Record<string, unknown>).map(([key, item]) => {
      const res = redactValue(item, options);
      changed = changed || res.changed;
      return [key, res.value] as const;
    });
    return { value: Object.fromEntries(entries) as unknown as T, changed };
  }
  return { value, changed: false };
}
