import { reactive, shallowRef, onMounted, watch } from "vue";
import axios from "axios";
import { useI18n } from "@/i18n/composables";
import { buildPluginViewItems } from "@/utils/pluginSidebarItems.js";
import type { menu } from "@/layouts/full/vertical-sidebar/sidebarItem";

interface PluginEntry {
  name: string;
  display_name?: string | null;
  author?: string | null;
  version?: string;
  logo?: string | null;
  activated: boolean;
  views?: string[];
  pages?: string[];
  view_icons?: Record<string, string>;
  i18n?: Record<string, Record<string, unknown>> | null;
}

/** 模块级共享状态，由 useExtensionPage.getExtensions() 更新 */
export const pluginSidebarState = reactive<{
  plugins: PluginEntry[];
}>({
  plugins: [],
});

let initialFetched = false;

async function initPluginState() {
  if (initialFetched) return;
  initialFetched = true;
  try {
    const res = await axios.get("/api/plugin/get");
    if (res.data?.status === "ok") {
      pluginSidebarState.plugins = res.data.data ?? [];
    }
  } catch {
    // 静默失败，后续 getExtensions() 会补充
  }
}

export function usePluginSidebarItems() {
  const { locale } = useI18n();
  const pluginItems = shallowRef<menu | null>(null);

  function refreshItems() {
    pluginItems.value = buildPluginViewItems(
      pluginSidebarState.plugins,
      locale.value,
    );
  }

  onMounted(async () => {
    await initPluginState();
    refreshItems();
  });

  watch(
    [() => pluginSidebarState.plugins, locale],
    () => {
      refreshItems();
    },
  );

  return { pluginItems };
}
