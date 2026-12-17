import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { runInNewContext } from "node:vm";

test("T2I initializes Shiki grammars and themes only when used", () => {
  const bundle = new URL(
    "../../astrbot/core/utils/t2i/template/shiki_runtime.iife.js",
    import.meta.url,
  );
  const window = {};
  const loaded = [];
  runInNewContext(readFileSync(bundle, "utf8"), {
    window,
    JSON: {
      stringify: JSON.stringify,
      parse(source) {
        const value = JSON.parse(source);
        if (value.scopeName || value.tokenColors) loaded.push(value.name);
        return value;
      },
    },
  });

  const { highlightAllCodeBlocks, renderCodeToHtml } = window.AstrBotT2IShiki;
  highlightAllCodeBlocks({ querySelectorAll: () => [] }, "github-dark");
  assert.deepEqual(loaded, []);

  const python = renderCodeToHtml("print(42)", "py", "github-light");
  assert.match(python, /shiki github-light.*>print<\/span>/);
  assert.equal(renderCodeToHtml("print(42)", "python", "github-light"), python);
  assert.deepEqual(loaded.sort(), ["github-light", "python"]);

  const markdown = renderCodeToHtml(
    "```js\nconst value = 1\n```",
    "markdown",
    "github-light",
  );
  assert.match(markdown, />const<\/span>/);

  const parentElement = { classList: { contains: () => false } };
  const code = {
    className: "language-html",
    textContent: "<p>Hello</p>",
    parentElement,
  };
  highlightAllCodeBlocks({ querySelectorAll: () => [code] }, "github-dark");
  assert.match(parentElement.outerHTML, /shiki github-dark.*>p<\/span>/);
  assert.equal(
    renderCodeToHtml("<x>", "unknown"),
    renderCodeToHtml("<x>", "text"),
  );
});
