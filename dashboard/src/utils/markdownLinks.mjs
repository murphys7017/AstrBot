const GITHUB_REPOSITORY_RE =
  /^https?:\/\/github\.com\/([^/]+)\/([^/]+?)(?:\.git)?\/?$/i;
const ALLOWED_SCHEMES = new Set(["http:", "https:", "mailto:", "tel:"]);

/**
 * Resolve a Markdown URL against its source document or repository.
 *
 * @param {string | null | undefined} baseUrl
 * @param {string | null | undefined} target
 * @param {"link" | "image"} kind
 * @param {"repo" | "document"} baseKind
 * @returns {string} Resolved safe URL, or an empty string when it is unsafe.
 */
export function resolveMarkdownUrl(baseUrl, target, kind, baseKind = "repo") {
  const value = String(target ?? "").trim();
  if (!value) return "";
  if (value.startsWith("#") || value.startsWith("?")) return value;

  const base = String(baseUrl ?? "").trim();
  const repository = GITHUB_REPOSITORY_RE.exec(base);
  let resolved = value;

  if (!/^[a-z][a-z\d+.-]*:/i.test(value) && !value.startsWith("//")) {
    if (repository) {
      const [, owner, repo] = repository;
      const path = value.replace(/^\.?\//, "");
      resolved =
        kind === "image"
          ? `https://raw.githubusercontent.com/${owner}/${repo}/HEAD/${path}`
          : `https://github.com/${owner}/${repo}/blob/HEAD/${path}`;
    } else if (base) {
      try {
        const normalizedBase =
          baseKind === "repo" && !base.endsWith("/") ? `${base}/` : base;
        resolved = new URL(value, normalizedBase).href;
      } catch {
        return "";
      }
    }
  } else if (value.startsWith("//")) {
    resolved = `https:${value}`;
  }

  try {
    const url = new URL(resolved, "https://astrbot.invalid/");
    return ALLOWED_SCHEMES.has(url.protocol) ? resolved : "";
  } catch {
    return "";
  }
}

/**
 * Resolve links and images in an already-rendered Markdown fragment.
 *
 * @param {HTMLElement} root
 * @param {string | null | undefined} baseUrl
 * @param {"repo" | "document"} baseKind
 */
export function normalizeMarkdownLinks(root, baseUrl, baseKind = "repo") {
  for (const link of root.querySelectorAll("a[href]")) {
    const href = resolveMarkdownUrl(
      baseUrl,
      link.getAttribute("href"),
      "link",
      baseKind,
    );
    if (!href) {
      link.removeAttribute("href");
      link.removeAttribute("target");
      link.removeAttribute("rel");
      continue;
    }

    link.setAttribute("href", href);
    if (/^https?:\/\//i.test(href)) {
      link.setAttribute("target", "_blank");
      link.setAttribute("rel", "noopener noreferrer");
    }
  }

  for (const image of root.querySelectorAll("img[src]")) {
    const src = resolveMarkdownUrl(
      baseUrl,
      image.getAttribute("src"),
      "image",
      baseKind,
    );
    if (src) image.setAttribute("src", src);
    else image.removeAttribute("src");
  }
}
