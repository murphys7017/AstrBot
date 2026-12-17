import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const context = vm.createContext({
  resolvePluginI18n(i18n, locale, key) {
    return key.split(".").reduce((value, part) => value?.[part], i18n?.[locale]);
  },
});

const source = readFileSync(
  new URL("../src/utils/pluginSidebarItems.js", import.meta.url),
  "utf8",
);
vm.runInContext(
  source
    .replace(/^import .*;$/gm, "")
    .replace(/export function /g, "function "),
  context,
);
const { buildPluginViewItems } = context;

test("flat plugin navigation includes every active view and URL-encodes names", () => {
  const group = buildPluginViewItems(
    [
      {
        name: "plugin alpha",
        display_name: "Alpha",
        activated: true,
        pages: ["home", "settings"],
        view_icons: { home: "/api/view-home.svg" },
      },
      {
        name: "disabled",
        activated: false,
        pages: ["hidden"],
      },
    ],
    "en-US",
  );

  assert.deepEqual(
    Array.from(group.children, ({ title, to }) => [title, to]),
    [
      ["home", "/plugin-view/plugin%20alpha/home"],
      ["settings", "/plugin-view/plugin%20alpha/settings"],
    ],
  );
  assert.equal(group.children[0].iconUrl, "/api/view-home.svg");
  assert.equal(group.children[1].iconUrl, undefined);
});

test("duplicate localized view names remain distinguishable", () => {
  const group = buildPluginViewItems(
    [
      {
        name: "plugin_one",
        display_name: "Alpha",
        activated: true,
        pages: ["settings"],
        i18n: {
          "zh-CN": {
            metadata: { display_name: "甲插件" },
            views: { settings: { title: "设置" } },
          },
        },
      },
      {
        name: "plugin_two",
        display_name: "Beta",
        activated: true,
        pages: ["settings"],
        i18n: {
          "zh-CN": { views: { settings: { title: "设置" } } },
        },
      },
    ],
    "zh-CN",
  );

  assert.deepEqual(
    Array.from(group.children, ({ title }) => title),
    ["设置 (甲插件)", "设置 (Beta)"],
  );
  assert.equal(group.children[0].pluginInfo.displayName, "甲插件");
});

test("missing pages, malformed entries, and inactive plugins yield no group", () => {
  assert.equal(
    buildPluginViewItems(
      [
        { name: "disabled", activated: false, pages: ["hidden"] },
        { name: "malformed", activated: true, pages: [null, ""] },
      ],
      "en-US",
    ),
    null,
  );
  assert.equal(buildPluginViewItems([], "en-US"), null);
});
