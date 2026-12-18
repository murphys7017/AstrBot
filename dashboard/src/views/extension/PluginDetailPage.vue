<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import axios from "axios";
import DOMPurify from "dompurify";
import MarkdownIt from "markdown-it";
import defaultPluginIcon from "/favicon.svg";
import { useI18n } from "@/i18n/composables";
import { usePluginI18n } from "@/utils/pluginI18n";
import PluginPlatformChip from "@/components/shared/PluginPlatformChip.vue";
import PluginCapabilityInventory from "@/components/shared/PluginCapabilityInventory.vue";
import { normalizeMarkdownLinks } from "@/utils/markdownLinks.mjs";

const props = defineProps({
  plugin: {
    type: Object,
    required: true,
  },
  marketPlugin: {
    type: Object,
    default: null,
  },
  sourceTab: {
    type: String,
    default: "installed",
  },
  state: {
    type: Object,
    required: true,
  },
});

const { tm, router } = props.state;
const { locale } = useI18n();
const { pluginName, pluginDesc: resolvePluginDesc } = usePluginI18n();

const markdown = new MarkdownIt({
  html: true,
  linkify: true,
  typographer: true,
  breaks: false,
});

markdown.enable(["table", "strikethrough"]);

const MARKDOWN_SANITIZE_OPTIONS = {
  ALLOWED_TAGS: [
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "p",
    "br",
    "hr",
    "ul",
    "ol",
    "li",
    "blockquote",
    "pre",
    "code",
    "a",
    "img",
    "table",
    "thead",
    "tbody",
    "tr",
    "th",
    "td",
    "strong",
    "em",
    "del",
    "s",
    "div",
    "span",
  ],
  ALLOWED_ATTR: ["href", "src", "alt", "title", "target", "rel", "align"],
};

const readmeLoading = ref(false);
const readmeError = ref("");
const readmeEmpty = ref(false);
const renderedReadme = ref("");
const changelogLoading = ref(false);
const changelogError = ref("");
const changelogEmpty = ref(false);
const renderedChangelog = ref("");
const expandedCommandGroups = ref(new Set());
const logoLoadFailed = ref(false);
const detailPageRef = ref(null);
const detailHeaderRef = ref(null);
const isHeaderStuck = ref(false);
const detailTab = ref("overview");
const configOptions = ref([]);
const selectedConfigId = ref("default");
const pluginPages = computed(() =>
  (Array.isArray(props.plugin?.views)
    ? props.plugin.views
    : Array.isArray(props.plugin?.pages)
    ? props.plugin.pages
    : []
  ).filter((page) => typeof page === "string" && page.trim().length > 0),
);

const displayName = computed(() => pluginName(props.plugin));
const detailSourceTab = computed(() =>
  props.sourceTab === "market" ? "market" : "installed",
);
const isMarketDetail = computed(() => detailSourceTab.value === "market");
const detailParentTitle = computed(() =>
  isMarketDetail.value
    ? tm("tabs.market")
    : tm("titles.installedAstrBotPlugins"),
);

const pluginDesc = computed(() => {
  const desc =
    props.plugin.desc ||
    props.plugin.description ||
    props.marketPlugin?.desc ||
    props.marketPlugin?.description ||
    "";
  return String(resolvePluginDesc(props.plugin, desc) || "").trim();
});

const logoSrc = computed(() => {
  const logo = props.plugin?.logo || props.marketPlugin?.logo || "";
  if (logoLoadFailed.value) {
    return defaultPluginIcon;
  }
  return typeof logo === "string" && logo.trim().length
    ? logo
    : defaultPluginIcon;
});

const authorDisplay = computed(() => {
  const plugin = props.plugin || {};
  const marketPlugin = props.marketPlugin || {};
  const author =
    plugin.author ||
    marketPlugin.author ||
    plugin.author_name ||
    marketPlugin.author_name ||
    plugin.owner ||
    marketPlugin.owner;

  if (Array.isArray(author)) {
    return author.join(", ");
  }
  if (author && typeof author === "object") {
    return author.name || "";
  }
  return typeof author === "string" ? author.trim() : "";
});

const safeHttpsHref = (value) => {
  if (typeof value !== "string") return "";
  try {
    const url = new URL(value);
    return url.protocol === "https:" ? url.href : "";
  } catch {
    return "";
  }
};

const contributorsDisplay = computed(() => {
  const contributors =
    props.plugin?.contributors || props.marketPlugin?.contributors;
  if (!Array.isArray(contributors)) return [];
  return contributors.flatMap((contributor) => {
    const name = contributor?.name;
    if (typeof name !== "string" || !name.trim()) return [];
    const email =
      typeof contributor.contact?.email === "string"
        ? contributor.contact.email.trim()
        : "";
    return [
      {
        name: name.trim(),
        email,
        emailHref: /^[^\s@]+@[^\s@]+$/.test(email)
          ? `mailto:${encodeURIComponent(email).replace("%40", "@")}`
          : "",
        homepageHref: safeHttpsHref(contributor.contact?.homepage),
      },
    ];
  });
});

const fundingDisplay = computed(() => {
  const links = props.plugin?.links || props.marketPlugin?.links;
  const funding = links?.funding;
  if (!funding || typeof funding !== "object" || Array.isArray(funding))
    return [];
  const labels = {
    github: "GitHub Sponsors",
    afdian: tm("detail.info.fundingAfdian"),
    open_collective: "Open Collective",
    buy_me_a_coffee: "Buy Me a Coffee",
    patreon: "Patreon",
    ko_fi: "Ko-fi",
  };
  const result = Object.entries(labels).flatMap(([key, label]) => {
    const href = safeHttpsHref(funding[key]);
    return href ? [{ label, href }] : [];
  });
  if (Array.isArray(funding.custom)) {
    for (const value of funding.custom) {
      const href = safeHttpsHref(value);
      if (href) result.push({ label: new URL(href).hostname, href });
    }
  }
  return result;
});

const categoryDisplay = computed(() => {
  const rawCategory =
    props.plugin.category || props.marketPlugin?.category || "";
  const category = String(rawCategory || "").trim();
  if (!category) return "";

  const normalized = category.toLowerCase().replace(/\s+/g, "_");
  const label = tm(`market.categories.${normalized}`);
  return label === `market.categories.${normalized}` ? category : label;
});

const authorWebsite = computed(() => {
  const plugin = props.plugin || {};
  const marketPlugin = props.marketPlugin || {};
  return (
    plugin.social_link ||
    marketPlugin.social_link ||
    plugin.author_url ||
    marketPlugin.author_url ||
    plugin.homepage ||
    marketPlugin.homepage ||
    ""
  );
});

const repoUrl = computed(
  () => props.plugin.repo || props.marketPlugin?.repo || "",
);

const firstPresentValue = (...values) =>
  values.find(
    (value) =>
      value !== undefined &&
      value !== null &&
      value !== "" &&
      (!Array.isArray(value) || value.length > 0),
  );

const versionDisplay = computed(() =>
  String(
    firstPresentValue(props.plugin.version, props.marketPlugin?.version) || "",
  ).trim(),
);

const starsDisplay = computed(() => {
  const value = firstPresentValue(
    props.plugin.stars,
    props.marketPlugin?.stars,
  );
  return value === undefined ? "" : String(value);
});

const updatedAtDisplay = computed(() => {
  if (!isMarketDetail.value) return "";

  const value = firstPresentValue(
    props.plugin?.updated_at,
    props.marketPlugin?.updated_at,
  );
  if (!value) return "";

  const updatedAt = new Date(value);
  if (Number.isNaN(updatedAt.getTime())) return "";

  return new Intl.DateTimeFormat(locale.value, {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(updatedAt);
});

const tagsDisplay = computed(() => {
  const tags = firstPresentValue(props.plugin.tags, props.marketPlugin?.tags);
  if (!Array.isArray(tags)) return [];
  return tags.filter((tag) => typeof tag === "string" && tag.trim().length > 0);
});

const astrbotVersionDisplay = computed(() =>
  String(
    firstPresentValue(
      props.plugin.astrbot_version,
      props.marketPlugin?.astrbot_version,
    ) || "",
  ).trim(),
);

const supportPlatformsDisplay = computed(() => {
  const platforms = firstPresentValue(
    props.plugin.support_platforms,
    props.marketPlugin?.support_platforms,
  );
  if (!Array.isArray(platforms)) return [];
  return platforms.filter((platform) => typeof platform === "string");
});

const infoRows = computed(() => {
  const rows = [
    {
      label: tm("detail.info.version"),
      value: versionDisplay.value,
      optional: true,
    },
    contributorsDisplay.value.length
      ? {
          label: tm("detail.info.contributors"),
          value: contributorsDisplay.value,
          kind: "contributors",
        }
      : { label: tm("detail.info.author"), value: authorDisplay.value },
    {
      label: tm("detail.info.category"),
      value: categoryDisplay.value,
      optional: true,
    },
    {
      label: tm("detail.info.stars"),
      value: starsDisplay.value,
      optional: true,
    },
    {
      label: tm("detail.info.updatedAt"),
      value: updatedAtDisplay.value,
      optional: true,
    },
    {
      label: tm("detail.info.tags"),
      value: tagsDisplay.value,
      kind: "tags",
      optional: true,
    },
    {
      label: tm("detail.info.astrbotVersion"),
      value: astrbotVersionDisplay.value,
      optional: true,
    },
    {
      label: tm("detail.info.supportPlatforms"),
      value: supportPlatformsDisplay.value,
      kind: "platforms",
      optional: true,
    },
    {
      label: tm("detail.info.authorWebsite"),
      value: authorWebsite.value,
      href: authorWebsite.value,
      optional: true,
    },
    {
      label: tm("detail.info.repository"),
      value: repoUrl.value,
      href: repoUrl.value,
      optional: true,
    },
  ];

  const projectLinks = props.plugin?.links || props.marketPlugin?.links || {};
  const linkLabels = {
    homepage: tm("detail.info.pluginHomepage"),
    issues: tm("detail.info.issues"),
    documentation: tm("detail.info.documentation"),
    community: tm("detail.info.community"),
  };
  for (const [key, label] of Object.entries(linkLabels)) {
    const href = safeHttpsHref(projectLinks[key]);
    if (href) rows.push({ label, value: href, href });
  }
  if (fundingDisplay.value.length) {
    rows.push({
      label: tm("detail.info.funding"),
      value: fundingDisplay.value,
      kind: "funding",
    });
  }

  return rows.filter(
    (row) =>
      !row.optional ||
      (Array.isArray(row.value) ? row.value.length > 0 : row.value),
  );
});

const normalizeHandlerList = (source) => {
  if (!source || typeof source !== "object") return [];
  if (Array.isArray(source.handlers)) {
    return source.handlers.filter(
      (handler) => handler && typeof handler === "object",
    );
  }
  if (Array.isArray(source.command_handlers)) {
    return source.command_handlers.filter(
      (handler) => handler && typeof handler === "object",
    );
  }
  if (Array.isArray(source.commands)) {
    return source.commands
      .filter(
        (command) =>
          command &&
          (typeof command === "string" || typeof command === "object"),
      )
      .map((command) =>
        typeof command === "string"
          ? { cmd: command, type: "指令" }
          : { type: command.type || "指令", ...command },
      );
  }
  return [];
};

const handlers = computed(() => {
  const pluginHandlers = normalizeHandlerList(props.plugin);
  if (pluginHandlers.length > 0) return pluginHandlers;
  return normalizeHandlerList(props.marketPlugin);
});

const handlerGroupOrder = [
  "commands",
  "hooks",
  "functionTools",
  "eventListeners",
];

const handlerGroupIcons = {
  commands: "mdi-console-line",
  hooks: "mdi-hook",
  functionTools: "mdi-tools",
  eventListeners: "mdi-broadcast",
};

const getHandlerGroupKey = (handler) => {
  const type = String(handler?.type || "").trim();
  const eventType = String(handler?.event_type || "").trim();
  const eventTypeH = String(handler?.event_type_h || "").trim();

  if (["指令", "指令组", "正则匹配"].includes(type)) {
    return "commands";
  }
  if (eventType === "OnCallingFuncToolEvent" || eventTypeH === "函数工具") {
    return "functionTools";
  }
  if (type === "事件监听器") {
    return "eventListeners";
  }
  return "hooks";
};

const groupedHandlerSections = computed(() => {
  const groups = new Map(handlerGroupOrder.map((key) => [key, []]));

  handlers.value.forEach((handler) => {
    groups.get(getHandlerGroupKey(handler))?.push(handler);
  });

  return handlerGroupOrder
    .map((key) => ({
      key,
      title: tm(`detail.handlerGroups.${key}`),
      icon: handlerGroupIcons[key],
      handlers: groups.get(key) || [],
    }))
    .filter((group) => group.handlers.length > 0);
});

const getHandlerCommand = (handler) =>
  String(handler?.cmd || handler?.handler_name || tm("status.unknown")).trim();

const getHandlerDisplayName = (handler, groupKey) => {
  if (["functionTools", "eventListeners"].includes(groupKey)) {
    return handler?.handler_name || handler?.cmd || tm("status.unknown");
  }
  return handler?.cmd || handler?.handler_name || tm("status.unknown");
};

const getHandlerTiming = (handler) =>
  String(handler?.event_type_h || handler?.event_type || "").trim();

const splitCommandPrefix = (handler) => {
  const command = getHandlerCommand(handler);
  const parts = command.split(/\s+/).filter(Boolean);
  if (parts.length <= 1) {
    return { prefix: command, childCommand: command };
  }
  return {
    prefix: parts[0],
    childCommand: parts.slice(1).join(" "),
  };
};

const isCommandGroupExpanded = (key) => expandedCommandGroups.value.has(key);

const toggleCommandGroup = (key) => {
  const next = new Set(expandedCommandGroups.value);
  if (next.has(key)) {
    next.delete(key);
  } else {
    next.add(key);
  }
  expandedCommandGroups.value = next;
};

const buildCommandHandlerRows = (commandHandlers) => {
  const buckets = new Map();

  commandHandlers.forEach((handler, index) => {
    const { prefix, childCommand } = splitCommandPrefix(handler);
    const key = prefix || getHandlerCommand(handler);
    if (!buckets.has(key)) {
      buckets.set(key, {
        key,
        prefix,
        firstIndex: index,
        handlers: [],
      });
    }
    buckets.get(key).handlers.push({
      handler,
      childCommand,
      originalIndex: index,
    });
  });

  return Array.from(buckets.values())
    .sort((left, right) => left.firstIndex - right.firstIndex)
    .flatMap((bucket) => {
      if (bucket.handlers.length <= 1) {
        const only = bucket.handlers[0];
        return [
          {
            kind: "handler",
            key:
              only.handler.handler_full_name ||
              only.handler.handler_name ||
              only.handler.cmd,
            handler: only.handler,
            displayCommand: getHandlerCommand(only.handler),
          },
        ];
      }

      const groupRow = {
        kind: "group",
        key: bucket.key,
        displayCommand: bucket.prefix,
        children: bucket.handlers,
      };

      if (!isCommandGroupExpanded(bucket.key)) {
        return [groupRow];
      }

      return [
        groupRow,
        ...bucket.handlers.map(({ handler, childCommand }) => ({
          kind: "subCommand",
          key: handler.handler_full_name || handler.handler_name || handler.cmd,
          handler,
          displayCommand: childCommand,
        })),
      ];
    });
};

const openExternal = (url) => {
  if (!url) return;
  window.open(url, "_blank", "noopener,noreferrer");
};

const openPluginView = (pageName) => {
  router.push({
    name: "PluginView",
    params: { pluginName: props.plugin.name, pageName },
  });
};

const goBack = () => {
  router.push({ name: "Extensions", hash: `#${detailSourceTab.value}` });
};

const renderMarkdown = (
  source,
  baseUrl = props.plugin?.repo || props.marketPlugin?.repo,
  baseKind = "repo",
) => {
  const normalizedSource = String(source || "")
    .replace(/[“”]/g, '"')
    .replace(/[‘’]/g, "'");
  const rawHtml = markdown.render(normalizedSource);
  const cleanHtml = DOMPurify.sanitize(rawHtml, MARKDOWN_SANITIZE_OPTIONS);
  const container = document.createElement("div");
  container.innerHTML = cleanHtml;
  normalizeMarkdownLinks(container, baseUrl, baseKind);

  const usedIds = new Set();
  container.querySelectorAll("h1, h2, h3, h4, h5, h6").forEach((heading) => {
    if (heading.id) {
      usedIds.add(heading.id);
      return;
    }

    const base = (heading.textContent || "")
      .trim()
      .toLowerCase()
      .normalize("NFKD")
      .replace(/[\u0300-\u036f]/g, "")
      .replace(/[^\p{Letter}\p{Number}\s-]/gu, "")
      .replace(/\s+/g, "-")
      .replace(/-+/g, "-");
    if (!base) return;

    let slug = base;
    let suffix = 1;
    while (usedIds.has(slug)) {
      slug = `${base}-${suffix}`;
      suffix += 1;
    }
    usedIds.add(slug);
    heading.id = slug;
  });

  container.querySelectorAll("a").forEach((link) => {
    const href = link.getAttribute("href") || "";
    if (href.startsWith("http") || href.startsWith("//")) {
      link.setAttribute("target", "_blank");
      link.setAttribute("rel", "noopener noreferrer");
    }
  });

  return container.innerHTML;
};

const handleDocsClick = (event) => {
  const target = event.target instanceof Element ? event.target : null;
  const anchor = target?.closest('a[href^="#"]');
  if (!anchor) return;

  event.preventDefault();

  const rawHref = anchor.getAttribute("href") || "";
  let targetId = "";
  try {
    targetId = decodeURIComponent(rawHref.slice(1));
  } catch {
    return;
  }
  if (!targetId) return;

  const scrollTarget = event.currentTarget.querySelector(
    `#${CSS.escape(targetId)}`,
  );
  scrollTarget?.scrollIntoView({ behavior: "smooth", block: "start" });
};

const updateHeaderStuckState = () => {
  const headerEl = detailHeaderRef.value;
  if (!headerEl) return;
  const scrollTop =
    detailScrollContainer && detailScrollContainer !== window
      ? detailScrollContainer.scrollTop
      : window.scrollY || 0;
  const containerTop =
    detailScrollContainer && detailScrollContainer !== window
      ? detailScrollContainer.getBoundingClientRect().top
      : 0;
  const containerPaddingTop =
    detailScrollContainer && detailScrollContainer !== window
      ? parseFloat(getComputedStyle(detailScrollContainer).paddingTop) || 0
      : 0;
  const stickyTop = parseFloat(getComputedStyle(headerEl).top) || 0;
  isHeaderStuck.value =
    scrollTop > 0 &&
    headerEl.getBoundingClientRect().top <=
      containerTop + containerPaddingTop + stickyTop + 1;
};

let detailScrollContainer = null;
let readmeRequestId = 0;
let changelogRequestId = 0;

const fetchRemoteDocument = async (url) => {
  const response = await axios.get(url, {
    timeout: 10000,
    responseType: "text",
    transformResponse: [(data) => data],
    validateStatus: (status) =>
      (status >= 200 && status < 300) || status === 404 || status === 410,
  });
  if ([204, 404, 410].includes(response.status)) return "";
  return typeof response.data === "string" ? response.data : "";
};

const fetchReadme = async () => {
  if (!props.plugin?.name) return;
  const requestId = ++readmeRequestId;

  readmeLoading.value = true;
  readmeError.value = "";
  readmeEmpty.value = false;
  renderedReadme.value = "";

  const inlineReadme =
    props.plugin.readme ||
    props.plugin.README ||
    props.plugin.readme_content ||
    props.plugin.docs ||
    props.marketPlugin?.readme ||
    props.marketPlugin?.README ||
    props.marketPlugin?.readme_content ||
    props.marketPlugin?.docs ||
    "";
  if (typeof inlineReadme === "string" && inlineReadme.trim()) {
    renderedReadme.value = renderMarkdown(inlineReadme);
    readmeLoading.value = false;
    return;
  }

  if (isMarketDetail.value) {
    const url = safeHttpsHref(
      props.plugin?.readme_url || props.marketPlugin?.readme_url,
    );
    if (!url) {
      readmeEmpty.value = true;
      readmeLoading.value = false;
      return;
    }

    try {
      const content = await fetchRemoteDocument(url);
      if (requestId !== readmeRequestId) return;
      if (!content.trim()) {
        readmeEmpty.value = true;
        return;
      }
      renderedReadme.value = renderMarkdown(content, url, "document");
    } catch (err) {
      if (requestId === readmeRequestId) {
        readmeError.value = err?.message || String(err);
      }
    } finally {
      if (requestId === readmeRequestId) {
        readmeLoading.value = false;
      }
    }
    return;
  }

  try {
    const res = await axios.get("/api/plugin/readme", {
      params: { name: props.plugin.name },
      timeout: 15000,
    });
    if (requestId !== readmeRequestId) return;

    if (res.data.status !== "ok") {
      readmeError.value = res.data.message || tm("messages.operationFailed");
      return;
    }

    const content = res.data.data?.content || "";
    if (!content) {
      readmeEmpty.value = true;
      return;
    }

    renderedReadme.value = renderMarkdown(content);
  } catch (err) {
    if (requestId === readmeRequestId) {
      readmeError.value = err?.message || String(err);
    }
  } finally {
    if (requestId === readmeRequestId) {
      readmeLoading.value = false;
    }
  }
};

const fetchChangelog = async () => {
  const requestId = ++changelogRequestId;
  changelogLoading.value = true;
  changelogError.value = "";
  changelogEmpty.value = false;
  renderedChangelog.value = "";

  const url = safeHttpsHref(
    props.plugin?.changelog_url || props.marketPlugin?.changelog_url,
  );
  if (!url) {
    changelogEmpty.value = true;
    changelogLoading.value = false;
    return;
  }

  try {
    const content = await fetchRemoteDocument(url);
    if (requestId !== changelogRequestId) return;
    if (!content.trim()) {
      changelogEmpty.value = true;
      return;
    }
    renderedChangelog.value = renderMarkdown(content);
  } catch (err) {
    if (requestId === changelogRequestId) {
      changelogError.value = err?.message || String(err);
    }
  } finally {
    if (requestId === changelogRequestId) {
      changelogLoading.value = false;
    }
  }
};

const marketReadmeUrl = computed(() =>
  safeHttpsHref(props.plugin?.readme_url || props.marketPlugin?.readme_url),
);
const marketChangelogUrl = computed(() =>
  safeHttpsHref(
    props.plugin?.changelog_url || props.marketPlugin?.changelog_url,
  ),
);
const showDocsSection = computed(
  () => !isMarketDetail.value || Boolean(marketReadmeUrl.value),
);
const showChangelogSection = computed(
  () => isMarketDetail.value && Boolean(marketChangelogUrl.value),
);

const fetchConfigOptions = async () => {
  try {
    const response = await axios.get("/api/config/abconfs");
    configOptions.value = response.data?.data?.info_list || [];
    if (
      !configOptions.value.some((item) => item.id === selectedConfigId.value)
    ) {
      selectedConfigId.value = configOptions.value[0]?.id || "default";
    }
  } catch {
    configOptions.value = [{ id: "default", name: "default" }];
  }
};

watch(
  () => [
    props.plugin?.name,
    detailSourceTab.value,
    marketReadmeUrl.value,
    marketChangelogUrl.value,
  ],
  () => {
    logoLoadFailed.value = false;
    detailTab.value = "overview";
    fetchReadme();
    if (showChangelogSection.value) fetchChangelog();
  },
  { immediate: true },
);

onMounted(() => {
  fetchConfigOptions();
  detailScrollContainer =
    detailPageRef.value?.closest(".page-content") || window;
  updateHeaderStuckState();
  detailScrollContainer.addEventListener("scroll", updateHeaderStuckState, {
    passive: true,
  });
});

onBeforeUnmount(() => {
  readmeRequestId += 1;
  changelogRequestId += 1;
  detailScrollContainer?.removeEventListener("scroll", updateHeaderStuckState);
  detailScrollContainer = null;
});
</script>

<template>
  <div ref="detailPageRef" class="plugin-detail-page">
    <div
      ref="detailHeaderRef"
      class="detail-header"
      :class="{ 'detail-header--stuck': isHeaderStuck }"
    >
      <h2 class="detail-title">
        <button class="detail-title__parent" type="button" @click="goBack">
          {{ detailParentTitle }}
        </button>
        <v-icon icon="mdi-chevron-right" size="24" class="mx-1" />
        <span class="detail-title__current">{{ displayName }}</span>
      </h2>
    </div>

    <v-card class="plugin-summary-card rounded-lg" variant="outlined">
      <v-card-text class="plugin-summary-card__body">
        <img
          :src="logoSrc"
          :alt="displayName"
          class="plugin-summary-card__icon"
          @error="logoLoadFailed = true"
        />
        <h1 class="plugin-summary-card__title">{{ displayName }}</h1>
        <p v-if="pluginDesc" class="plugin-summary-card__desc">
          {{ pluginDesc }}
        </p>
      </v-card-text>
    </v-card>

    <v-tabs
      v-model="detailTab"
      class="detail-tabs"
      density="compact"
      color="primary"
    >
      <v-tab value="overview">{{ tm("detail.overviewTab") }}</v-tab>
      <v-tab value="capabilities">{{ tm("detail.capabilitiesTab") }}</v-tab>
      <v-tab v-if="showDocsSection" value="docs">{{
        tm("detail.docsTitle")
      }}</v-tab>
      <v-tab v-if="showChangelogSection" value="changelog">
        {{ tm("detail.changelogTitle") }}
      </v-tab>
    </v-tabs>

    <section
      v-if="pluginPages.length"
      v-show="detailTab === 'overview'"
      class="detail-section"
    >
      <h3 class="detail-section__title">{{ tm("detail.pages") }}</h3>
      <div class="plugin-pages-list">
        <v-btn
          v-for="pageName in pluginPages"
          :key="pageName"
          variant="outlined"
          prepend-icon="mdi-open-in-new"
          @click="openPluginView(pageName)"
        >
          {{ pageName }}
        </v-btn>
      </div>
    </section>

    <section v-show="detailTab === 'capabilities'" class="detail-section">
      <v-card class="rounded-lg" variant="outlined">
        <v-card-text>
          <v-select
            v-model="selectedConfigId"
            :items="configOptions"
            item-title="name"
            item-value="id"
            density="compact"
            variant="outlined"
            hide-details
            class="mb-3 capability-config-select"
            :label="tm('detail.capabilityConfig')"
          />
          <PluginCapabilityInventory
            :plugin-id="props.plugin.name"
            :config-id="selectedConfigId"
          />
        </v-card-text>
      </v-card>
    </section>

    <section
      v-if="groupedHandlerSections.length"
      v-show="detailTab === 'capabilities'"
      class="detail-section"
    >
      <h3 class="detail-section__title">{{ tm("detail.contents") }}</h3>
      <div class="handler-groups">
        <div
          v-for="group in groupedHandlerSections"
          :key="group.key"
          class="handler-group"
        >
          <div class="handler-group__title">
            <v-icon :icon="group.icon" size="20" />
            {{ group.title }}
            <span class="handler-group__count">{{
              group.handlers.length
            }}</span>
          </div>
          <v-card class="rounded-lg handler-card" variant="outlined">
            <v-table
              v-if="group.key === 'commands'"
              class="detail-info-table detail-handler-table"
            >
              <tbody>
                <tr
                  v-for="item in buildCommandHandlerRows(group.handlers)"
                  :key="item.key"
                  :class="{
                    'command-row--group': item.kind === 'group',
                    'command-row--sub': item.kind === 'subCommand',
                  }"
                >
                  <td
                    class="detail-info-table__label detail-handler-table__name"
                  >
                    <div class="command-cell">
                      <v-btn
                        v-if="item.kind === 'group'"
                        icon
                        variant="text"
                        size="x-small"
                        class="command-cell__toggle"
                        @click="toggleCommandGroup(item.key)"
                      >
                        <v-icon size="18">
                          {{
                            isCommandGroupExpanded(item.key)
                              ? "mdi-chevron-down"
                              : "mdi-chevron-right"
                          }}
                        </v-icon>
                      </v-btn>
                      <span
                        v-else-if="item.kind === 'subCommand'"
                        class="command-cell__indent"
                      ></span>
                      <code
                        :class="{
                          'command-code--group': item.kind === 'group',
                          'command-code--sub': item.kind === 'subCommand',
                        }"
                      >
                        {{ item.displayCommand }}
                      </code>
                    </div>
                  </td>
                  <td>
                    <div class="handler-row__desc">
                      <template v-if="item.kind === 'group'">
                        {{
                          tm("detail.subCommandsCount", {
                            count: item.children.length,
                          })
                        }}
                      </template>
                      <template v-else>
                        {{ item.handler.desc || tm("status.unknown") }}
                      </template>
                    </div>
                  </td>
                </tr>
              </tbody>
            </v-table>

            <v-table v-else class="detail-info-table detail-handler-table">
              <tbody>
                <tr
                  v-for="handler in group.handlers"
                  :key="
                    handler.handler_full_name ||
                    handler.handler_name ||
                    handler.cmd
                  "
                >
                  <td
                    class="detail-info-table__label detail-handler-table__name"
                  >
                    <div>
                      {{ getHandlerDisplayName(handler, group.key) }}
                    </div>
                  </td>
                  <td>
                    <div class="handler-row__desc">
                      <span
                        v-if="
                          group.key === 'hooks' && getHandlerTiming(handler)
                        "
                        class="handler-row__timing"
                      >
                        {{ getHandlerTiming(handler) }}
                      </span>
                      <span>{{ handler.desc || tm("status.unknown") }}</span>
                    </div>
                  </td>
                </tr>
              </tbody>
            </v-table>
          </v-card>
        </div>
      </div>
    </section>

    <section v-show="detailTab === 'overview'" class="detail-section">
      <h3 class="detail-section__title">{{ tm("detail.info.title") }}</h3>
      <v-card class="rounded-lg" variant="outlined">
        <v-table class="detail-info-table">
          <tbody>
            <tr v-for="row in infoRows" :key="row.label">
              <td class="detail-info-table__label">{{ row.label }}</td>
              <td>
                <v-btn
                  v-if="row.action"
                  color="primary"
                  variant="text"
                  density="comfortable"
                  prepend-icon="mdi-book-open-page-variant"
                  @click="row.action"
                >
                  {{ row.actionText }}
                </v-btn>
                <ul
                  v-else-if="row.kind === 'contributors'"
                  class="detail-contributors"
                >
                  <li v-for="(contributor, index) in row.value" :key="index">
                    <span>{{ contributor.name }}</span>
                    <a
                      v-if="contributor.emailHref"
                      :href="contributor.emailHref"
                    >
                      {{ contributor.email }}
                    </a>
                    <a
                      v-if="contributor.homepageHref"
                      :href="contributor.homepageHref"
                      rel="noopener noreferrer"
                      target="_blank"
                    >
                      {{ contributor.homepageHref }}
                    </a>
                  </li>
                </ul>
                <div v-else-if="row.kind === 'tags'" class="detail-tags">
                  <v-chip
                    v-for="tag in row.value"
                    :key="tag"
                    :color="tag === 'danger' ? 'error' : 'primary'"
                    label
                    size="small"
                    variant="tonal"
                  >
                    {{ tag === "danger" ? tm("tags.danger") : tag }}
                  </v-chip>
                </div>
                <div v-else-if="row.kind === 'platforms'" class="detail-tags">
                  <PluginPlatformChip :platforms="row.value" />
                </div>
                <div
                  v-else-if="row.kind === 'funding'"
                  class="d-flex flex-wrap ga-3"
                >
                  <a
                    v-for="(link, index) in row.value"
                    :key="index"
                    :href="link.href"
                    rel="noopener noreferrer"
                    target="_blank"
                    class="detail-link"
                  >
                    {{ link.label }}
                    <v-icon
                      icon="mdi-open-in-new"
                      size="16"
                      aria-hidden="true"
                    />
                  </a>
                </div>
                <button
                  v-else-if="row.href"
                  class="detail-link"
                  type="button"
                  @click="openExternal(row.href)"
                >
                  <span>{{ row.value }}</span>
                  <v-icon icon="mdi-open-in-new" size="16" />
                </button>
                <span v-else>{{ row.value || tm("status.unknown") }}</span>
              </td>
            </tr>
          </tbody>
        </v-table>
      </v-card>
    </section>

    <section
      v-if="showDocsSection"
      v-show="detailTab === 'docs'"
      class="detail-section"
    >
      <v-card class="rounded-lg docs-card" variant="outlined">
        <v-card-text>
          <div v-if="readmeLoading" class="docs-state">
            <v-progress-circular indeterminate color="primary" />
          </div>
          <v-alert v-else-if="readmeError" type="error" variant="tonal">
            {{ readmeError }}
            <template #append>
              <v-btn
                size="small"
                variant="text"
                :loading="readmeLoading"
                @click="fetchReadme"
              >
                {{ tm("detail.retryReadme") }}
              </v-btn>
            </template>
          </v-alert>
          <div v-else-if="readmeEmpty" class="text-medium-emphasis">
            {{ tm("detail.docsEmpty") }}
          </div>
          <div
            v-else
            class="docs-markdown"
            v-html="renderedReadme"
            @click="handleDocsClick"
          ></div>
        </v-card-text>
      </v-card>
    </section>

    <section
      v-if="showChangelogSection"
      v-show="detailTab === 'changelog'"
      class="detail-section"
    >
      <v-card class="rounded-lg docs-card" variant="outlined">
        <v-card-text>
          <div v-if="changelogLoading" class="docs-state">
            <v-progress-circular indeterminate color="primary" />
          </div>
          <v-alert v-else-if="changelogError" type="error" variant="tonal">
            {{ changelogError }}
            <template #append>
              <v-btn
                size="small"
                variant="text"
                :loading="changelogLoading"
                @click="fetchChangelog"
              >
                {{ tm("detail.retryReadme") }}
              </v-btn>
            </template>
          </v-alert>
          <div v-else-if="changelogEmpty" class="text-medium-emphasis">
            {{ tm("detail.changelogEmpty") }}
          </div>
          <div
            v-else
            class="docs-markdown"
            v-html="renderedChangelog"
            @click="handleDocsClick"
          ></div>
        </v-card-text>
      </v-card>
    </section>
  </div>
</template>

<style scoped>
.plugin-detail-page {
  margin: 0 auto;
  max-width: 1040px;
  padding: 16px 24px 32px;
  width: 100%;
}

.detail-header {
  align-items: center;
  display: flex;
  gap: 8px;
  isolation: isolate;
  margin-bottom: 28px;
  padding: 10px 0;
  position: sticky;
  top: calc(var(--v-layout-top, 64px));
  z-index: 20;
}

.detail-header--stuck::before {
  background: rgb(var(--v-theme-background));
  box-shadow: 0 1px 0 rgba(var(--v-border-color), var(--v-border-opacity));
  content: "";
  inset: -10px calc(50% - 50vw) 0;
  position: absolute;
  z-index: -1;
}

.detail-title {
  align-items: center;
  display: flex;
  flex-wrap: wrap;
  font-size: 1.5rem;
  font-weight: 700;
  gap: 2px;
  letter-spacing: 0;
  margin: 0;
  min-width: 0;
}

.detail-title__parent {
  background: transparent;
  border: 0;
  color: inherit;
  cursor: pointer;
  font: inherit;
  padding: 0;
}

.detail-title__parent:hover {
  color: rgb(var(--v-theme-primary));
}

.detail-title__current {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.plugin-summary-card {
  background: rgb(var(--v-theme-surface));
  color: rgba(var(--v-theme-on-surface), 0.9);
}

.plugin-summary-card__body {
  align-items: flex-start;
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 24px;
}

.plugin-summary-card__icon {
  border-radius: 16px;
  height: 72px;
  object-fit: cover;
  width: 72px;
}

.plugin-summary-card__title {
  font-size: 1.75rem;
  font-weight: 700;
  letter-spacing: 0;
  line-height: 1.25;
  margin: 0;
}

.plugin-summary-card__desc {
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-size: 0.9rem;
  line-height: 1.6;
  margin: 0;
  max-width: 760px;
}

.detail-section {
  margin-top: 28px;
}

.detail-section__title {
  font-size: 1.25rem;
  font-weight: 700;
  margin: 0 0 12px;
}

.plugin-pages-list {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
}

.handler-row__desc {
  align-items: baseline;
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  line-height: 1.5;
  overflow-wrap: anywhere;
}

.handler-row__timing {
  color: rgba(var(--v-theme-on-surface), 0.54);
  flex-shrink: 0;
  font-size: 0.85rem;
  font-weight: 600;
}

.handler-groups {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.handler-group__title {
  align-items: center;
  display: flex;
  font-size: 0.95rem;
  font-weight: 700;
  gap: 8px;
  margin-bottom: 8px;
}

.handler-group__count {
  color: rgba(var(--v-theme-on-surface), 0.48);
  font-size: 0.85rem;
  font-weight: 600;
}

.handler-card,
.handler-card :deep(.v-table),
.handler-card :deep(tbody),
.handler-card :deep(tr),
.handler-card :deep(td) {
  background: rgb(var(--v-theme-surface));
}

.detail-info-table__label {
  color: rgba(var(--v-theme-on-surface), 0.62);
  font-weight: 600;
  width: 200px;
}

.detail-contributors {
  list-style: none;
  overflow-wrap: anywhere;
  padding: 0;
}

.detail-contributors a {
  color: rgb(var(--v-theme-primary));
  margin-inline-start: 8px;
}

.detail-handler-table :deep(table) {
  table-layout: fixed;
}

.detail-handler-table__name {
  width: 220px;
}

.detail-handler-table__name div {
  color: rgba(var(--v-theme-on-surface), 0.72);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.command-cell {
  align-items: center;
  display: flex;
  min-width: 0;
}

.command-cell__toggle {
  flex-shrink: 0;
  margin-right: 4px;
}

.command-cell__indent {
  flex-shrink: 0;
  margin-left: 28px;
}

.command-cell code {
  background-color: rgba(var(--v-theme-primary), 0.1);
  border-radius: 4px;
  font-size: 0.9em;
  min-width: 0;
  overflow-wrap: anywhere;
  padding: 2px 6px;
  white-space: normal;
}

.command-cell code.command-code--group {
  background-color: rgba(var(--v-theme-info), 0.12);
}

.command-cell code.command-code--sub {
  background-color: rgba(var(--v-theme-secondary), 0.1);
  color: rgb(var(--v-theme-secondary));
}

.detail-link {
  align-items: center;
  color: rgb(var(--v-theme-primary));
  display: inline-flex;
  gap: 6px;
  max-width: 100%;
}

.detail-link span {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.detail-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.docs-card {
  background: rgb(var(--v-theme-surface));
  color: rgba(var(--v-theme-on-surface), 0.9);
}

.docs-state {
  align-items: center;
  display: flex;
  justify-content: center;
  min-height: 160px;
}

.docs-markdown {
  color: rgba(var(--v-theme-on-surface), 0.9);
  font-size: 0.95rem;
  line-height: 1.65;
}

.docs-markdown :deep(h1),
.docs-markdown :deep(h2),
.docs-markdown :deep(h3),
.docs-markdown :deep(h4),
.docs-markdown :deep(h5),
.docs-markdown :deep(h6) {
  color: rgba(var(--v-theme-on-surface), 0.9);
  font-weight: 700;
  line-height: 1.3;
  margin: 1.4em 0 0.6em;
  scroll-margin-top: calc(var(--v-layout-top, 64px) + 24px);
}

.docs-markdown :deep(h1:first-child),
.docs-markdown :deep(h2:first-child),
.docs-markdown :deep(h3:first-child) {
  margin-top: 0;
}

.docs-markdown :deep(p),
.docs-markdown :deep(ul),
.docs-markdown :deep(ol),
.docs-markdown :deep(blockquote),
.docs-markdown :deep(pre),
.docs-markdown :deep(table) {
  margin-bottom: 1em;
}

.docs-markdown :deep(ul),
.docs-markdown :deep(ol) {
  list-style-position: inside;
  padding-left: 0;
}

.docs-markdown :deep(li) {
  margin: 0.25em 0;
}

.docs-markdown :deep(a) {
  color: rgb(var(--v-theme-primary));
  text-decoration: none;
}

.docs-markdown :deep(a:hover) {
  text-decoration: underline;
}

.docs-markdown :deep(pre) {
  background: rgba(var(--v-theme-on-surface), 0.06);
  border-radius: 8px;
  overflow-x: auto;
  padding: 12px;
}

.docs-markdown :deep(code) {
  background: rgba(var(--v-theme-on-surface), 0.06);
  border-radius: 4px;
  font-size: 0.9em;
  padding: 0.15em 0.35em;
}

.docs-markdown :deep(pre code) {
  background: transparent;
  padding: 0;
}

.docs-markdown :deep(blockquote) {
  border-left: 4px solid rgba(var(--v-border-color), var(--v-border-opacity));
  color: rgba(var(--v-theme-on-surface), 0.62);
  padding-left: 12px;
}

.docs-markdown :deep(img) {
  max-width: 100%;
}

.docs-markdown :deep(table) {
  border-collapse: collapse;
  display: block;
  overflow-x: auto;
  width: 100%;
}

.docs-markdown :deep(th),
.docs-markdown :deep(td) {
  border: 1px solid rgba(var(--v-border-color), var(--v-border-opacity));
  padding: 6px 10px;
}

.docs-markdown :deep(th) {
  background: rgba(var(--v-theme-on-surface), 0.06);
}

@media (max-width: 700px) {
  .plugin-detail-page {
    padding-left: 16px;
    padding-right: 16px;
  }

  .detail-info-table__label {
    width: 120px;
  }

  .detail-handler-table__name {
    width: 140px;
  }
}
</style>
