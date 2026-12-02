<script setup lang="ts">
import { Globe, Heart, Link } from "@lucide/vue";
import { t } from "../i18n";

/** The three pages the About surface can open in the browser.
 *
 *  A closed set rather than a free string: the host maps each one to a fixed
 *  URL, and it refuses anything else — which is what keeps the payment surface
 *  (the sponsor page) the only thing this window ever hands to a browser. */
export type AboutLinkTarget = "homepage" | "releases" | "sponsor";

/** The About body, in one place because it is drawn in two.
 *
 *  It used to be the body of the About dialog alone, so the only way to learn
 *  the version, the licence or a chord was a native menu entry most readers
 *  never open.  The settings page now has its own 关于 card and the dialog is
 *  still the menu's answer; they share this component so the two cannot drift
 *  into saying different things about the same build.
 *
 *  The version is the shell's (`state.status.version`) rather than read here:
 *  a second read would be a second answer to which build is running.
 */
const props = withDefaults(
  defineProps<{
    /** The build's version, empty until the status read lands. */
    version: string;
    /** The chords this window answers to, already named by the shell. */
    shortcuts: Array<{ keys: string; label: string }>;
    /** What the last link click reported, if anything. */
    message?: string;
    /** Whether a link click is still waiting on the host. */
    busy?: boolean;
  }>(),
  { message: "", busy: false },
);

const emit = defineEmits<{ openLink: [target: AboutLinkTarget] }>();
</script>

<template>
  <div class="about-panel">
    <p class="about-version">ClipSync {{ props.version || "…" }}</p>
    <p class="muted">{{ t("跨平台剪贴板共享，支持 Windows、macOS 和 Linux。") }}</p>
    <p class="muted">{{ t("在设备之间实时共享剪贴板内容与文件。") }}</p>
    <p v-if="props.message" role="status" class="note">{{ props.message }}</p>
    <div class="setting-actions setting-actions--card">
      <button type="button" :disabled="props.busy" @click="emit('openLink', 'homepage')"><Link :size="17" />{{ t("项目主页") }}</button>
      <button type="button" :disabled="props.busy" @click="emit('openLink', 'releases')"><Globe :size="17" />{{ t("最新版本") }}</button>
      <button type="button" :disabled="props.busy" @click="emit('openLink', 'sponsor')"><Heart :size="17" />{{ t("赞助") }}</button>
    </div>
    <details class="shortcut-list">
      <summary>{{ t("快捷键") }}</summary>
      <dl>
        <template v-for="row in props.shortcuts" :key="row.label">
          <dt><kbd>{{ row.keys }}</kbd></dt>
          <dd>{{ row.label }}</dd>
        </template>
      </dl>
    </details>
    <!-- The licence as a line of text: the app ships under it, and there is
         nothing to open for it, so it is not a fourth link. -->
    <p class="note about-license">{{ t("许可证：PolyForm Noncommercial 1.0.0") }}</p>
  </div>
</template>
