import { resolvePluginI18n } from "@/utils/pluginI18n";

const GROUP_I18N_KEY = "core.navigation.pluginView";
const GROUP_ICON = "mdi-puzzle-outline";

function pluginDisplayName(plugin, locale) {
  const localizedName = resolvePluginI18n(
    plugin.i18n,
    locale,
    "metadata.display_name",
  );
  return (
    [localizedName, plugin.display_name, plugin.name].find(
      (value) => typeof value === "string" && value.trim(),
    )?.trim() || "Unknown Plugin"
  );
}

function pluginPageTitle(plugin, page, locale) {
  const localizedTitle = [
    resolvePluginI18n(plugin.i18n, locale, `views.${page}.title`),
    resolvePluginI18n(plugin.i18n, locale, `pages.${page}.title`),
  ].find((value) => typeof value === "string" && value.trim());
  return localizedTitle?.trim() || page;
}

function createPageItem(plugin, page, locale) {
  return {
    title: pluginPageTitle(plugin, page, locale),
    icon: "mdi-puzzle",
    iconUrl: plugin.view_icons?.[page],
    to: `/plugin-view/${encodeURIComponent(plugin.name)}/${encodeURIComponent(page)}`,
    isRawTitle: true,
    pluginInfo: {
      id: plugin.name,
      displayName: pluginDisplayName(plugin, locale),
      author: plugin.author,
      version: plugin.version,
    },
  };
}

/**
 * Build a flat plugin sidebar group containing every view from active plugins.
 * @param {Array<object>} plugins
 * @param {string} locale
 * @returns {object | null}
 */
export function buildPluginViewItems(plugins, locale) {
  const activePlugins = plugins.filter((plugin) => {
    const pages = Array.isArray(plugin.pages) ? plugin.pages : plugin.views;
    return plugin.activated && Array.isArray(pages) && pages.length > 0;
  });
  if (!activePlugins.length) return null;

  const rows = activePlugins.flatMap((plugin) => {
    const pages = Array.isArray(plugin.pages) ? plugin.pages : plugin.views;
    return pages
      .filter((page) => typeof page === "string" && page.length > 0)
      .map((page) => ({
        item: createPageItem(plugin, page, locale),
        page,
      }));
  });
  if (!rows.length) return null;

  const titleCounts = new Map();
  for (const { item } of rows) {
    titleCounts.set(item.title, (titleCounts.get(item.title) || 0) + 1);
  }

  const usedTitles = new Set();
  for (const { item, page } of rows) {
    const { displayName, id } = item.pluginInfo;
    const candidates =
      titleCounts.get(item.title) > 1
        ? [
            `${item.title} (${displayName})`,
            `${item.title} (${displayName} / ${page})`,
            `${item.title} (${id} / ${page})`,
          ]
        : [item.title, `${item.title} [${id}]`];
    item.title =
      candidates.find((candidate) => !usedTitles.has(candidate)) ||
      candidates[candidates.length - 1];
    usedTitles.add(item.title);
  }

  return {
    title: GROUP_I18N_KEY,
    icon: GROUP_ICON,
    children: rows.map(({ item }) => item),
  };
}
