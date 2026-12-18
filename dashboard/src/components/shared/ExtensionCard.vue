<script setup lang="ts">
import { computed, ref } from "vue";
import { useModuleI18n } from "@/i18n/composables";
import { usePluginI18n } from "@/utils/pluginI18n";
import UninstallConfirmDialog from "./UninstallConfirmDialog.vue";
import PluginPlatformChip from "./PluginPlatformChip.vue";
import PluginCard from "@/components/extension/PluginCard.vue";
import StyledMenu from "./StyledMenu.vue";

const props = defineProps({
  extension: {
    type: Object,
    required: true,
  },
  isPinned: {
    type: Boolean,
    default: false,
  },
});

const emit = defineEmits([
  "configure",
  "update",
  "reload",
  "uninstall",
  "toggle-activation",
  "view-handlers",
  "view-readme",
  "view-changelog",
  "open-view",
  "toggle-pin",
]);

const { tm } = useModuleI18n("features/extension");
const { pluginName, pluginDesc } = usePluginI18n();
const showUninstallDialog = ref(false);

const supportPlatforms = computed(() => {
  const platforms = props.extension?.support_platforms;
  return Array.isArray(platforms)
    ? platforms.filter((item) => typeof item === "string")
    : [];
});

const tags = computed(() => {
  const value = props.extension?.tags;
  return Array.isArray(value)
    ? value.filter((item) => typeof item === "string")
    : [];
});

const pages = computed(() => {
  const value = Array.isArray(props.extension?.views)
    ? props.extension.views
    : props.extension?.pages;
  return Array.isArray(value)
    ? value.filter((item) => typeof item === "string")
    : [];
});

const astrbotVersionRequirement = computed(() => {
  const value = props.extension?.astrbot_version;
  return typeof value === "string" ? value.trim() : "";
});

const updateLabel = computed(() => {
  const version = props.extension?.online_version;
  return version
    ? `${tm("card.actions.updateTo")} ${version}`
    : tm("card.actions.reinstall");
});

const updateExtension = () => {
  emit("update", props.extension);
};

const confirmUninstall = (options: {
  deleteConfig: boolean;
  deleteData: boolean;
}) => {
  emit("uninstall", props.extension, options);
};
</script>

<template>
  <PluginCard
    v-bind="$attrs"
    class="installed"
    :plugin="extension"
    :name="pluginName(extension)"
    :description="pluginDesc(extension)"
  >
    <template v-if="extension.reserved" #badge>
      <v-chip color="primary" size="x-small" label>
        {{ tm("status.system") }}
      </v-chip>
    </template>

    <template #controls>
      <v-tooltip
        location="top"
        :text="isPinned ? tm('buttons.unpin') : tm('buttons.pin')"
      >
        <template #activator="{ props: pinProps }">
          <v-btn
            v-bind="pinProps"
            :aria-label="isPinned ? tm('buttons.unpin') : tm('buttons.pin')"
            :aria-pressed="isPinned"
            :color="isPinned ? 'primary' : undefined"
            :icon="isPinned ? 'mdi-pin' : 'mdi-pin-outline'"
            variant="text"
            @click.stop="emit('toggle-pin', extension)"
          />
        </template>
      </v-tooltip>
      <v-chip
        v-if="extension.failed"
        color="error"
        size="small"
        prepend-icon="mdi-alert-circle-outline"
        label
      >
        {{ tm("status.loadFailed") }}
      </v-chip>
      <v-switch
        v-else
        :model-value="extension.activated"
        :aria-label="
          extension.activated ? tm('buttons.disable') : tm('buttons.enable')
        "
        color="primary"
        density="compact"
        hide-details
        inset
        @update:model-value="emit('toggle-activation', extension)"
      />
    </template>

    <template v-if="extension.failed" #message>
      <div class="text-error load-error" :title="extension.error">
        {{ extension.error || tm("status.unknown") }}
      </div>
    </template>

    <template #platforms>
      <PluginPlatformChip :platforms="supportPlatforms" />
    </template>

    <template #metadata>
      <v-chip
        v-for="tag in tags"
        :key="tag"
        :color="tag === 'danger' ? 'error' : 'primary'"
        size="small"
        label
      >
        {{ tag === "danger" ? tm("tags.danger") : tag }}
      </v-chip>
      <span v-if="extension.version" class="version" :title="extension.version">
        {{ extension.version }}
      </span>
      <v-chip
        v-if="extension.has_update"
        class="update-chip"
        size="small"
        label
        prepend-icon="mdi-arrow-up-circle-outline"
        :title="updateLabel"
        @click.stop="updateExtension"
      >
        {{ updateLabel }}
      </v-chip>
      <v-chip
        v-if="astrbotVersionRequirement"
        color="secondary"
        variant="outlined"
        size="small"
        label
      >
        AstrBot: {{ astrbotVersionRequirement }}
      </v-chip>
    </template>

    <template #actions>
      <v-btn
        v-if="pages.length"
        icon="mdi-monitor-dashboard"
        variant="text"
        :disabled="!extension.activated"
        :title="tm('buttons.openView')"
        :aria-label="tm('buttons.openView')"
        @click="emit('open-view', extension)"
      />
      <v-btn
        icon="mdi-book-open-page-variant"
        variant="text"
        :title="tm('buttons.viewDocs')"
        :aria-label="tm('buttons.viewDocs')"
        @click="emit('view-readme', extension)"
      />
      <v-btn
        v-if="extension.failed"
        class="primary-action"
        variant="flat"
        prepend-icon="mdi-refresh"
        @click="emit('reload', extension)"
      >
        {{ tm("buttons.reload") }}
      </v-btn>
      <template v-else>
        <v-btn
          icon="mdi-refresh"
          variant="text"
          :title="tm('card.actions.reloadPlugin')"
          :aria-label="tm('card.actions.reloadPlugin')"
          @click="emit('reload', extension)"
        />
        <v-btn
          class="primary-action"
          variant="flat"
          @click="emit('configure', extension)"
        >
          {{ tm("buttons.configure") }}
        </v-btn>
      </template>
      <StyledMenu location="top end" offset="8">
        <template #activator="{ props: menuProps }">
          <v-btn
            v-bind="menuProps"
            icon="mdi-dots-horizontal"
            size="small"
            variant="text"
            :aria-label="tm('buttons.actions')"
            @click.stop
          />
        </template>
        <v-list-item
          v-if="!extension.failed"
          class="styled-menu-item"
          prepend-icon="mdi-information"
          @click.stop="emit('view-handlers', extension)"
        >
          <v-list-item-title>{{ tm("buttons.viewInfo") }}</v-list-item-title>
        </v-list-item>
        <v-list-item
          class="styled-menu-item"
          prepend-icon="mdi-update"
          @click.stop="updateExtension"
        >
          <v-list-item-title>
            {{
              extension.has_update
                ? updateLabel
                : tm("card.actions.reinstall")
            }}
          </v-list-item-title>
        </v-list-item>
        <v-list-item
          class="styled-menu-item"
          prepend-icon="mdi-delete"
          :disabled="extension.failed && extension.reserved"
          @click.stop="showUninstallDialog = true"
        >
          <v-list-item-title class="text-error">
            {{ tm("card.actions.uninstallPlugin") }}
          </v-list-item-title>
        </v-list-item>
      </StyledMenu>
    </template>
  </PluginCard>

  <UninstallConfirmDialog
    v-model="showUninstallDialog"
    @confirm="confirmUninstall"
  />
</template>

<style scoped>
.update-chip {
  color: #965015;
}

.v-theme--PurpleThemeDark .update-chip {
  color: rgb(var(--v-theme-warning));
}

.update-chip :deep(.v-chip__content),
.version,
.load-error {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.version:has(+ .update-chip) {
  flex-shrink: 0;
  max-width: calc(100% - 60px);
}

.load-error {
  font-size: 0.8125rem;
  line-height: 21px;
}

.installed :deep(.v-switch .v-selection-control) {
  min-height: 32px;
}

.installed :deep(.v-switch__track) {
  min-width: 42px;
  height: 22px;
}

.installed :deep(.v-selection-control--dirty .v-switch__track) {
  opacity: 1;
}

.installed :deep(.v-switch__thumb) {
  background: white;
  width: 18px;
  height: 18px;
  transform: none;
}
</style>
