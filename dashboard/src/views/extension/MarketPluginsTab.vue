<script setup>
import MarketPluginCard from "@/components/extension/MarketPluginCard.vue";
import PluginSortControl from "@/components/extension/PluginSortControl.vue";
import defaultPluginIcon from "/favicon.svg";
import { computed, ref } from "vue";
import { normalizeTextInput } from "@/utils/inputValue";

const props = defineProps({
  state: {
    type: Object,
    required: true,
  },
});

const {
  commonStore,
  t,
  tm,
  router,
  route,
  getSelectedGitHubProxy,
  conflictDialog,
  checkAndPromptConflicts,
  handleConflictConfirm,
  fileInput,
  activeTab,
  validTabs,
  isValidTab,
  getLocationHash,
  extractTabFromHash,
  syncTabFromHash,
  extension_data,
  getInitialShowReserved,
  showReserved,
  snack_message,
  snack_show,
  snack_success,
  configDialog,
  extension_config,
  pluginMarketData,
  loadingDialog,
  showPluginInfoDialog,
  selectedPlugin,
  curr_namespace,
  updatingAll,
  readmeDialog,
  forceUpdateDialog,
  updateAllConfirmDialog,
  changelogDialog,
  getInitialListViewMode,
  isListView,
  pluginSearch,
  loading_,
  currentPage,
  dangerConfirmDialog,
  selectedDangerPlugin,
  selectedMarketInstallPlugin,
  installCompat,
  versionCompatibilityDialog,
  showUninstallDialog,
  uninstallTarget,
  showSourceDialog,
  showSourceManagerDialog,
  sourceName,
  sourceUrl,
  customSources,
  selectedSource,
  showRemoveSourceDialog,
  sourceToRemove,
  editingSource,
  originalSourceUrl,
  extension_url,
  dialog,
  upload_file,
  uploadTab,
  showPluginFullName,
  marketSearch,
  debouncedMarketSearch,
  refreshingMarket,
  sortBy,
  sortOrder,
  randomPluginNames,
  getMarketPluginKey,
  marketCategoryFilter,
  marketCategoryItems,
  normalizeStr,
  toPinyinText,
  toInitials,
  plugin_handler_info_headers,
  pluginHeaders,
  filteredExtensions,
  filteredPlugins,
  filteredMarketPlugins,
  sortedPlugins,
  RANDOM_PLUGINS_COUNT,
  randomPlugins,
  shufflePlugins,
  refreshRandomPlugins,
  displayItemsPerPage,
  totalPages,
  paginatedPlugins,
  updatableExtensions,
  toggleShowReserved,
  toast,
  resetLoadingDialog,
  onLoadingDialogResult,
  failedPluginsDict,
  getExtensions,
  handleReloadAllFailed,
  checkUpdate,
  uninstallExtension,
  handleUninstallConfirm,
  updateExtension,
  showUpdateAllConfirm,
  confirmUpdateAll,
  cancelUpdateAll,
  confirmForceUpdate,
  updateAllExtensions,
  pluginOn,
  pluginOff,
  openExtensionConfig,
  updateConfig,
  showPluginInfo,
  reloadPlugin,
  viewReadme,
  viewChangelog,
  openInstallDialog,
  handleInstallPlugin,
  confirmDangerInstall,
  cancelDangerInstall,
  loadCustomSources,
  saveCustomSources,
  addCustomSource,
  openSourceManagerDialog,
  selectPluginSource,
  sourceSelectItems,
  editCustomSource,
  removeCustomSource,
  confirmRemoveSource,
  saveCustomSource,
  trimExtensionName,
  checkAlreadyInstalled,
  showVersionCompatibilityWarning,
  continueInstallIgnoringVersionWarning,
  cancelInstallOnVersionWarning,
  newExtension,
  normalizePlatformList,
  getPlatformDisplayList,
  resolveSelectedInstallPlugin,
  selectedInstallPlugin,
  checkInstallCompatibility,
  refreshPluginMarket,
  handleLocaleChange,
  searchDebounceTimer,
} = props.state;

const currentSourceName = computed(() => {
  if (!selectedSource.value) {
    return tm("market.defaultSource");
  }
  const matched = customSources.value.find((s) => s.url === selectedSource.value);
  return matched?.name || tm("market.defaultSource");
});

const marketSortItems = computed(() => [
  { title: tm("sort.default"), value: "default" },
  { title: tm("sort.stars"), value: "stars" },
  { title: tm("sort.downloads"), value: "downloads" },
  { title: tm("sort.author"), value: "author" },
  { title: tm("sort.updated"), value: "updated" },
]);

const showAllMarketCategories = ref(false);
const visibleMarketCategoryItems = computed(() =>
  showAllMarketCategories.value
    ? marketCategoryItems.value
    : marketCategoryItems.value.slice(0, 7),
);

const openMarketPluginDetail = (plugin) => {
  const pluginKey = getMarketPluginKey(plugin);
  if (!pluginKey) return;
  router.push({
    name: "ExtensionDetails",
    params: { pluginId: pluginKey },
    hash: "#market",
  });
};
</script>

<template>
          <v-tab-item v-show="activeTab === 'market'">
            <div class="mb-6 pt-4 pb-4">
              <div
                class="d-flex align-center"
                style="gap: 12px"
              >
                <div class="d-flex align-center" style="gap: 12px; min-width: 0">
                  <h2 class="text-h2 mb-0">{{ tm("tabs.market") }}</h2>

                  <v-tooltip location="top" :text="tm('market.sourceManagement')">
                    <template v-slot:activator="{ props }">
                      <v-btn
                        v-bind="props"
                        variant="tonal"
                        rounded="md"
                        color="primary"
                        class="text-none px-2"
                        @click="openSourceManagerDialog"
                      >
                        <v-icon size="18" class="mr-1">mdi-source-branch</v-icon>
                        <span class="text-truncate" style="max-width: 180px">
                          {{ currentSourceName }}
                        </span>
                      </v-btn>
                    </template>
                  </v-tooltip>

                </div>

                <v-text-field
                  :model-value="marketSearch"
                  @update:model-value="marketSearch = normalizeTextInput($event)"
                  class="ml-auto"
                  density="compact"
                  :label="tm('search.marketPlaceholder')"
                  prepend-inner-icon="mdi-magnify"
                  clearable
                  variant="solo-filled"
                  flat
                  hide-details
                  single-line
                  style="width: 340px; min-width: 220px; max-width: 340px"
                >
                </v-text-field>
              </div>

              <div
                class="d-flex align-center text-caption text-medium-emphasis mt-2"
                style="color: grey; line-height: 1.4"
              >
                <v-icon size="16" class="mr-1">mdi-alert-outline</v-icon>
                <span>{{ tm("market.sourceSafetyWarning") }}</span>
              </div>
            </div>

            <!-- <small style="color: var(--v-theme-secondaryText);">每个插件都是作者无偿提供的的劳动成果。如果您喜欢某个插件，请 Star！</small> -->

            <!-- FAB Button -->
            <v-tooltip :text="tm('market.installPlugin')" location="left">
              <template v-slot:activator="{ props }">
                <button
                  v-bind="props"
                  type="button"
                  class="v-btn v-btn--elevated v-btn--icon v-theme--PurpleThemeDark bg-darkprimary v-btn--density-default v-btn--size-x-large v-btn--variant-elevated fab-button"
                  style="
                    position: fixed;
                    right: 52px;
                    bottom: 52px;
                    z-index: 10000;
                    border-radius: 16px;
                  "
                  @click="openInstallDialog"
                >
                  <span class="v-btn__overlay"></span>
                  <span class="v-btn__underlay"></span>
                  <span class="v-btn__content" data-no-activator="">
                    <i
                      class="mdi-plus mdi v-icon notranslate v-theme--PurpleThemeDark v-icon--size-default"
                      aria-hidden="true"
                      style="font-size: 32px"
                    ></i>
                  </span>
                </button>
              </template>
            </v-tooltip>

            <div class="mt-4">
              <div
                class="d-flex align-center mb-2"
                style="
                  justify-content: space-between;
                  flex-wrap: wrap;
                  gap: 8px;
                "
              >
                <div class="d-flex align-center" style="gap: 6px">
                  <h2>
                    {{ tm("market.allPlugins") }}
                  </h2>
                  <v-btn
                    icon
                    variant="text"
                    @click="refreshPluginMarket"
                    :loading="loading_ || refreshingMarket"
                    :disabled="loading_ || refreshingMarket"
                  >
                    <v-icon>mdi-refresh</v-icon>
                  </v-btn>
                </div>

                <div class="market-controls">
                  <div
                    v-if="marketCategoryItems.length > 0"
                    class="market-category-row"
                  >
                    <div
                      class="market-category-scroll"
                      :class="{ 'is-expanded': showAllMarketCategories }"
                      role="group"
                      :aria-label="tm('market.category')"
                    >
                      <v-btn
                        v-for="item in visibleMarketCategoryItems"
                        :key="item.value"
                        size="small"
                        density="comfortable"
                        :variant="
                          marketCategoryFilter === item.value
                            ? 'tonal'
                            : 'text'
                        "
                        :color="
                          marketCategoryFilter === item.value
                            ? 'primary'
                            : undefined
                        "
                        class="market-category-button"
                        :aria-pressed="marketCategoryFilter === item.value"
                        @click="marketCategoryFilter = item.value"
                      >
                        {{ item.label }}
                        <span class="market-category-count">{{ item.count }}</span>
                      </v-btn>
                    </div>
                    <v-tooltip
                      v-if="marketCategoryItems.length > 7"
                      :text="
                        showAllMarketCategories
                          ? tm('market.showFewerCategories')
                          : tm('market.showMoreCategories')
                      "
                      location="top"
                    >
                      <template #activator="{ props: tooltipProps }">
                        <v-btn
                          v-bind="tooltipProps"
                          icon
                          size="small"
                          variant="text"
                          :aria-label="
                            showAllMarketCategories
                              ? tm('market.showFewerCategories')
                              : tm('market.showMoreCategories')
                          "
                          @click="showAllMarketCategories = !showAllMarketCategories"
                        >
                          <v-icon>
                            {{
                              showAllMarketCategories
                                ? "mdi-chevron-up"
                                : "mdi-chevron-down"
                            }}
                          </v-icon>
                        </v-btn>
                      </template>
                    </v-tooltip>
                  </div>
                  <PluginSortControl
                    v-model="sortBy"
                    :items="marketSortItems"
                    :label="tm('sort.by')"
                    :order="sortOrder"
                    :ascending-label="tm('sort.ascending')"
                    :descending-label="tm('sort.descending')"
                    :show-order="sortBy !== 'default'"
                    @update:order="sortOrder = $event"
                  />
                </div>
              </div>

              <v-row style="min-height: 26rem" dense>
                <v-col
                  v-for="plugin in paginatedPlugins"
                  :key="getMarketPluginKey(plugin)"
                  cols="12"
                  md="6"
                  lg="4"
                  class="pb-2"
                >
                  <MarketPluginCard
                    :plugin="plugin"
                    :default-plugin-icon="defaultPluginIcon"
                    :show-plugin-full-name="showPluginFullName"
                    @install="handleInstallPlugin"
                    @open="openMarketPluginDetail"
                  />
                </v-col>
              </v-row>

              <div
                class="d-flex justify-center mt-4"
                v-if="totalPages > 1"
              >
                <v-pagination
                  v-model="currentPage"
                  :length="totalPages"
                  :total-visible="7"
                  size="small"
                ></v-pagination>
              </div>

              <v-expand-transition>
                <div v-if="randomPlugins.length > 0">
                  <div
                    class="d-flex align-center mb-2 mt-4"
                    style="justify-content: space-between; flex-wrap: wrap; gap: 8px"
                  >
                    <h2>
                      {{ tm("market.randomPlugins") }}
                    </h2>
                    <v-btn
                      color="primary"
                      variant="tonal"
                      prepend-icon="mdi-shuffle-variant"
                      :disabled="pluginMarketData.length === 0"
                      @click="refreshRandomPlugins"
                    >
                      {{ tm("buttons.reshuffle") }}
                    </v-btn>
                  </div>

                  <v-row class="mb-6" dense>
                    <v-col
                      v-for="plugin in randomPlugins"
                      :key="`random-${getMarketPluginKey(plugin)}`"
                      cols="12"
                      md="6"
                      lg="4"
                      class="pb-2"
                    >
                      <MarketPluginCard
                        :plugin="plugin"
                        :default-plugin-icon="defaultPluginIcon"
                        :show-plugin-full-name="showPluginFullName"
                        @install="handleInstallPlugin"
                        @open="openMarketPluginDetail"
                      />
                    </v-col>
                  </v-row>
                </div>
              </v-expand-transition>
            </div>

          
          </v-tab-item>
</template>

<style scoped>
.market-controls {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 8px;
  min-width: 0;
  flex-wrap: wrap;
}

.market-category-row {
  display: flex;
  align-items: center;
  min-width: 0;
  gap: 2px;
}

.market-category-scroll {
  display: flex;
  align-items: center;
  gap: 2px;
  max-width: min(70vw, 760px);
  overflow-x: auto;
  scrollbar-width: thin;
}

.market-category-scroll.is-expanded {
  flex-wrap: wrap;
  overflow-x: visible;
}

.market-category-button {
  flex: 0 0 auto;
  white-space: nowrap;
}

.market-category-count {
  margin-left: 4px;
  opacity: 0.7;
}

@media (max-width: 720px) {
  .market-controls {
    width: 100%;
    justify-content: flex-start;
  }

  .market-category-scroll {
    max-width: calc(100vw - 112px);
  }
}
</style>
