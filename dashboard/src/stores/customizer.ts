import { defineStore } from 'pinia';
import config from '@/config';

const DARK_THEMES: ReadonlySet<string> = new Set(['PurpleThemeDark']);
const CHAT_SIDEBAR_WIDTH = { default: 280, min: 220, max: 440 } as const;

function getChatSidebarWidth(value: number): number {
  if (!Number.isFinite(value)) return CHAT_SIDEBAR_WIDTH.default;
  return Math.round(
    Math.max(CHAT_SIDEBAR_WIDTH.min, Math.min(CHAT_SIDEBAR_WIDTH.max, value)),
  );
}

function readChatSidebarWidth(): number {
  try {
    const storedWidth = localStorage.getItem('astrbot:chat-sidebar-width');
    if (storedWidth === null) return CHAT_SIDEBAR_WIDTH.default;
    return getChatSidebarWidth(Number(storedWidth));
  } catch {
    return CHAT_SIDEBAR_WIDTH.default;
  }
}

export const useCustomizerStore = defineStore("customizer", {
  state: () => ({
    Sidebar_drawer: config.Sidebar_drawer,
    Customizer_drawer: config.Customizer_drawer,
    mini_sidebar: config.mini_sidebar,
    fontTheme: "Noto Sans SC",
    uiTheme: config.uiTheme,
    inputBg: config.inputBg,
    chatSidebarOpen: false, // chat mode mobile sidebar state
    chatSidebarWidth: readChatSidebarWidth(),
  }),

  getters: {
    isDark: (state) => DARK_THEMES.has(state.uiTheme),
  },
  actions: {
    SET_SIDEBAR_DRAWER() {
      this.Sidebar_drawer = !this.Sidebar_drawer;
    },
    SET_MINI_SIDEBAR(payload: boolean) {
      this.mini_sidebar = payload;
    },
    SET_FONT(payload: string) {
      this.fontTheme = payload;
    },
    SET_UI_THEME(payload: string) {
      this.uiTheme = payload;
      localStorage.setItem("uiTheme", payload);
    },

    TOGGLE_CHAT_SIDEBAR() {
      this.chatSidebarOpen = !this.chatSidebarOpen;
    },
    SET_CHAT_SIDEBAR(payload: boolean) {
      this.chatSidebarOpen = payload;
    },
    SET_CHAT_SIDEBAR_WIDTH(payload: number) {
      const width = getChatSidebarWidth(payload);
      this.chatSidebarWidth = width;
      try {
        localStorage.setItem('astrbot:chat-sidebar-width', String(width));
      } catch {
        // Keep the in-memory preference when browser storage is unavailable.
      }
    },
  }
});
