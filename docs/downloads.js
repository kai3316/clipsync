/* Mark the build that fits the reader's machine.
 *
 * The links are stable, versionless names under Cloudflare's /download/
 * prefix; this file only adds the recommendation.  Without JavaScript every
 * link is still a working download.
 *
 * Detection is deliberately conservative.  User-Agent Client Hints name the
 * CPU architecture on Chromium browsers; Safari and Firefox do not expose
 * them.  There is no trustworthy fallback for macOS: Safari reports
 * "Intel Mac OS X" on Apple silicon too, and Firefox reports an Intel user
 * agent on both architectures.  Guessing from the UA is how Intel Macs were
 * being recommended the arm64 build, so an unknown architecture gets no
 * recommendation at all and the reader picks a build themselves.
 */
(() => {
  const zh = (document.documentElement.lang || "").toLowerCase().startsWith("zh");
  const text = zh
    ? {
        detected: (name, arch) => `检测到 ${name}（${arch}），推荐版本已标出。`,
        choose: "选择适合你的版本，全部由 Cloudflare 提供下载。",
        unknown: "未能识别你的处理器架构，请手动选择适合你机器的版本（Apple 芯片 / Intel / x86_64 / ARM64）。",
        badge: "推荐",
      }
    : {
        detected: (name, arch) => `${name} (${arch}) detected — the recommended build is marked.`,
        choose: "Pick the build that fits your machine. All downloads are hosted by Cloudflare.",
        unknown: "Could not detect your CPU architecture — pick the build that matches your machine (Apple silicon / Intel / x86_64 / ARM64).",
        badge: "Recommended",
      };

  const links = Array.from(document.querySelectorAll("[data-download]"));
  const cards = Array.from(document.querySelectorAll("[data-platform]"));
  const note = document.querySelector("[data-download-detect]");
  if (!links.length || !cards.length) return;

  const platform = /Windows/i.test(navigator.userAgent)
    ? "windows"
    : /Macintosh|Mac OS X/i.test(navigator.userAgent)
      ? "macos"
      : /Linux|X11/i.test(navigator.userAgent) && !/Android/i.test(navigator.userAgent)
        ? "linux"
        : "other";

  async function architecture() {
    // Windows ships a single x64 installer; it also runs on Windows on ARM.
    if (platform === "windows") return "x64";
    if (platform === "other") return "";
    try {
      const values = await navigator.userAgentData?.getHighEntropyValues?.(["architecture"]);
      if (values?.architecture === "x86") return "x64";
      if (values?.architecture === "arm") return "arm64";
    } catch {
      /* fall through: the architecture stays unknown */
    }
    return "";
  }

  architecture().then((arch) => {
    const key =
      platform === "windows"
        ? "windows-x64"
        : platform === "macos" && arch
          ? `macos-${arch}`
          : platform === "linux" && arch
            ? `linux-${arch}-appimage`
            : "";

    const link = links.find((item) => item.dataset.download === key);
    if (!link) {
      // No recommendation when the architecture is unknown: an unmarked card
      // and the "pick a build" note are truthful; the wrong build is not.
      if (note) note.textContent = platform === "macos" || platform === "linux" ? text.unknown : text.choose;
      return;
    }

    const card = link.closest("[data-platform]");
    if (!card) return;
    for (const item of links) item.classList.toggle("is-preferred", item === link);
    for (const item of cards) item.classList.toggle("is-preferred", item === card);
    const badge = card.querySelector("[data-download-badge]");
    if (badge) badge.textContent = text.badge;
    if (note) {
      const name = card.querySelector("h3")?.textContent?.trim() || "";
      note.textContent = text.detected(name, arch === "arm64" ? "ARM64" : "x64");
    }
  });
})();
