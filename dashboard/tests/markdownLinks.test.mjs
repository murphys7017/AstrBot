import assert from "node:assert/strict";
import test from "node:test";

import { resolveMarkdownUrl } from "../src/utils/markdownLinks.mjs";

test("resolves relative GitHub README links and images", () => {
  const repo = "https://github.com/example/plugin";

  assert.equal(
    resolveMarkdownUrl(repo, "docs/guide.md", "link"),
    "https://github.com/example/plugin/blob/HEAD/docs/guide.md",
  );
  assert.equal(
    resolveMarkdownUrl(repo, "./assets/logo.png", "image"),
    "https://raw.githubusercontent.com/example/plugin/HEAD/assets/logo.png",
  );
});

test("resolves document-relative links and rejects unsafe schemes", () => {
  assert.equal(
    resolveMarkdownUrl(
      "https://example.com/docs/README.md",
      "../guide",
      "link",
      "document",
    ),
    "https://example.com/guide",
  );
  assert.equal(
    resolveMarkdownUrl(
      "https://example.com/docs/README.md",
      "images/logo.png",
      "image",
      "document",
    ),
    "https://example.com/docs/images/logo.png",
  );
  assert.equal(resolveMarkdownUrl(null, "javascript:alert(1)", "link"), "");
  assert.equal(
    resolveMarkdownUrl(null, "data:image/png;base64,AA", "image"),
    "",
  );
  assert.equal(
    resolveMarkdownUrl(null, "mailto:team@example.com", "link"),
    "mailto:team@example.com",
  );
});
