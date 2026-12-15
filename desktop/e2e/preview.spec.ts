/**
 * Every page, with a host behind it, photographed.
 *
 * The layout spec next door covers the one state a browser can reach on its own
 * — no native host, everything disabled.  This one covers the states a reader
 * actually spends time in: `host.ts` stands in for the sidecar, so each page
 * renders its rows, chips and counters for real.
 *
 * It asserts the two things a page can get wrong without anyone noticing in a
 * unit test — a console error, and a body that scrolls sideways — and writes a
 * screenshot of each page for a human to look at.
 */

import { expect, test, type Page } from "@playwright/test";
import { LANGUAGE, fixtures } from "./host";
import { installPreviewHost } from "./install-host";

/** The sidebar's own labels, in both languages, because the sweep has to find
 *  the tab by the name the window is currently showing.  `T` picks by the
 *  language the preview host reports, so a run with `CLIPSYNC_E2E_LANG=en`
 *  photographs the same eight pages in English and the three tests that assert
 *  Chinese behaviour below are simply not the ones being run. */
const T = (zh: string, en: string) => (LANGUAGE === "en" ? en : zh);

/** One page of the sweep, and whatever has to happen before it is worth
 *  photographing.
 *
 *  Most pages are their own picture the moment they open.  The AI config page is
 *  not: it opens on its tool catalog, and the two halves worth showing — this
 *  machine's own files, and a peer's — are behind a sub-tab and, for the local
 *  one, behind a button, because that walk reads every configured directory on
 *  disk and is deliberately not done on the way in.  A folder list also opens
 *  collapsed, so the skills a reader came for need a click to unfold. */
type PageEntry = {
  id: string;
  label: string;
  /** A sub-tab of the page, by its own label. */
  sub?: string;
  /** A control on the page, by its own label, pressed after `sub`. */
  action?: string;
  /** Folders to unfold, by name.
   *
   *  Only where the whole point of the shot is what is *inside* a folder — and
   *  only as many as the list's own 340px cap leaves room for, because that cap
   *  holds whatever the window is: unfolding one row more than fits does not
   *  show it, it just puts a half-row at the fold. */
  folders?: string[];
};

const PAGES: PageEntry[] = [
  { id: "overview", label: T("概览", "Overview") },
  { id: "history", label: T("剪贴板历史", "Clipboard History") },
  { id: "devices", label: T("设备", "Devices") },
  { id: "favorites", label: T("收藏库", "Favorites") },
  { id: "transfers", label: T("文件传输", "File Transfer") },
  { id: "chat", label: T("附近聊天", "Nearby Chat") },
  { id: "ai", label: T("AI 配置", "AI config") },
  { id: "settings", label: T("设置", "Settings") },
];

async function open(
  page: Page,
  width: number,
  height = 900,
  overrides: Record<string, unknown> = {},
) {
  const failures: string[] = [];
  page.on("console", (message) => {
    if (message.type() !== "error") return;
    // The page carries no favicon link — it never needs one, because the real
    // window is a native window whose icon comes from `tauri.conf.json`.  A
    // browser asks for `/favicon.ico` anyway and logs the miss as an error, and
    // the message text does not name the URL, so the location does.
    if (message.location().url.includes("favicon.ico")) return;
    failures.push(message.text());
  });
  page.on("pageerror", (error) => failures.push(error.message));
  // Whole commands, because that is the granularity the host speaks: a test that needs "no
  // password set" replaces `get_settings` rather than reaching inside it.
  await page.addInitScript(installPreviewHost, { ...fixtures, ...overrides });
  await page.setViewportSize({ width, height });
  await page.goto("/");
  // The window opens on the overview, and it is only a page with a host behind
  // it: the heading is the fixture having arrived, not merely the app having
  // mounted.
  await expect(page.getByRole("heading", { name: T("概览", "Overview"), exact: true })).toBeVisible();
  await expect(page.getByText(T("概览暂不可用", "Overview unavailable"))).toHaveCount(0);
  return failures;
}

/** Open one settings card by its own label, whichever group holds it.
 *
 * The navigation is two rows now: a group chip, then the group's card chips.
 * Tests that care about a card, not about the navigation, use this the way a
 * reader does — find the group whose row holds the card, then click the card.
 */
async function openSettingsCard(page: Page, label: string) {
  const groups = page.locator(".settings-groups button");
  const count = await groups.count();
  for (let index = 0; index < count; index += 1) {
    await groups.nth(index).click();
    const chips = page.locator(".settings-sections button");
    const chipsCount = await chips.count();
    for (let chipIndex = 0; chipIndex < chipsCount; chipIndex += 1) {
      if ((await chips.nth(chipIndex).innerText()).trim() === label) {
        await chips.nth(chipIndex).click();
        await page.waitForTimeout(80);
        return;
      }
    }
  }
  throw new Error(`no settings card labelled ${label}`);
}

/** Visit every page, checking nothing overflows and writing a screenshot. */
async function sweep(page: Page, prefix: string) {
  const overflowed: string[] = [];
  for (const entry of PAGES) {
    await page.getByRole("button", { name: entry.label, exact: true }).click();
    if (entry.sub) await page.getByRole("button", { name: entry.sub, exact: true }).click();
    if (entry.action) await page.getByRole("button", { name: entry.action, exact: true }).click();
    for (const folder of entry.folders || []) {
      // Every folder of that name, because two tools can each have one — and
      // only the fold chevrons, whose accessible name is this label.  The name
      // beside each chevron carries the same words as a `title`, not as an
      // `aria-label`, so it is named by its own text and is not matched here.
      const chevrons = await page
        .getByRole("button", { name: T(`展开或折叠 ${folder}`, `Expand or collapse ${folder}`), exact: true })
        .all();
      // Loud when there is nothing to click: a folder that was renamed would
      // otherwise leave the screenshot showing a collapsed tree, which is not a
      // failure any assertion here would notice.
      expect(chevrons.length, `no folder named ${folder}`).toBeGreaterThan(0);
      for (const chevron of chevrons) await chevron.click();
    }
    await page.waitForTimeout(150);
    const past = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
    if (past > 0) overflowed.push(`${entry.id} +${past}px`);
    await page.screenshot({
      path: `test-results/${LANGUAGE}/${prefix}-${entry.id}.png`,
      fullPage: true,
    });
  }
  return overflowed;
}

test("every page renders at desktop width", async ({ page }) => {
  const failures = await open(page, 1280);
  expect(await sweep(page, "page")).toEqual([]);
  expect(failures).toEqual([]);
});

test("the narrow window stacks instead of scrolling sideways", async ({ page }) => {
  const failures = await open(page, 390, 844);
  expect(await sweep(page, "narrow")).toEqual([]);
  expect(failures).toEqual([]);
});

test("the quick-paste panel loads older history in pages", async ({ page }) => {
  const failures: string[] = [];
  page.on("console", (message) => {
    if (message.type() === "error" && !message.location().url.includes("favicon.ico")) {
      failures.push(message.text());
    }
  });
  page.on("pageerror", (error) => failures.push(error.message));
  await page.addInitScript(installPreviewHost, { ...fixtures, preview_history_count: 120 });
  await page.setViewportSize({ width: 760, height: 520 });
  await page.goto("/quick-paste.html");
  await expect(page.locator(".quick-paste-row")).toHaveCount(50);
  await expect(page.locator(".quick-paste-row--selected .quick-paste-row__action")).toBeVisible();
  const more = page.getByRole("button", { name: T("加载更多历史记录", "Load more history"), exact: true });
  await expect(more).toBeVisible();
  await more.click();
  await expect(page.locator(".quick-paste-row")).toHaveCount(100);
  await page.locator(".quick-paste-list").evaluate((list) => { list.scrollTop = list.scrollHeight; });
  await expect(page.locator(".quick-paste-row")).toHaveCount(120);
  await expect(more).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)).toBe(0);
  expect(failures).toEqual([]);
});

test("the quick-paste panel hides only adjacent duplicate content", async ({ page }) => {
  await page.addInitScript(installPreviewHost, {
    ...fixtures, preview_history_count: 4, preview_repeat_adjacent: true,
  });
  await page.goto("/quick-paste.html");
  await expect(page.locator(".quick-paste-row")).toHaveCount(3);
  await expect(page.locator(".quick-paste-text").nth(0)).toHaveText(
    "SELECT * FROM orders WHERE created_at > '2026-09-01' AND status = 'paid' ORDER BY created_at DESC",
  );
  await expect(page.locator(".quick-paste-text").nth(2)).toHaveText(
    "SELECT * FROM orders WHERE created_at > '2026-09-01' AND status = 'paid' ORDER BY created_at DESC",
  );
  await page.keyboard.press("Enter");
  await expect.poll(() => page.evaluate(() => {
    const calls = (window as unknown as { __PREVIEW_CALLS__: Array<{ cmd: string; args: { entryId?: string } }> }).__PREVIEW_CALLS__;
    return calls.find((call) => call.cmd === "quick_paste_choose")?.args.entryId;
  })).toBe("h-1");
});

test("the main history hides only adjacent duplicate content", async ({ page }) => {
  await page.addInitScript(installPreviewHost, {
    ...fixtures, preview_history_count: 4, preview_repeat_adjacent: true,
  });
  await page.goto("/");
  await page.getByRole("button", { name: T("剪贴板历史", "Clipboard History"), exact: true }).click();
  await expect(page.locator(".history-row")).toHaveCount(3);
  const repeated = "SELECT * FROM orders WHERE created_at > '2026-09-01' AND status = 'paid' ORDER BY created_at DESC";
  await expect(page.locator(".history-content p").nth(0)).toHaveText(repeated);
  await expect(page.locator(".history-content p").nth(2)).toHaveText(repeated);
  await expect(page.locator(".pagination")).toContainText("1–4 / 4");
  await page.keyboard.press("ArrowDown");
  await page.keyboard.press("Enter");
  await expect.poll(() => page.evaluate(() => {
    const calls = (window as unknown as { __PREVIEW_CALLS__: Array<{ cmd: string; args: { entryId?: string } }> }).__PREVIEW_CALLS__;
    return calls.find((call) => call.cmd === "copy_history")?.args.entryId;
  })).toBe("h-1");
});

test("the quick-paste panel stays readable in a narrow window and explains an empty search", async ({ page }) => {
  const failures: string[] = [];
  page.on("console", (message) => {
    if (message.type() === "error" && !message.location().url.includes("favicon.ico")) {
      failures.push(message.text());
    }
  });
  page.on("pageerror", (error) => failures.push(error.message));
  await page.addInitScript(installPreviewHost, { ...fixtures, preview_history_count: 12 });
  await page.setViewportSize({ width: 480, height: 520 });
  await page.goto("/quick-paste.html");
  await expect(page.locator(".quick-paste-row")).toHaveCount(12);
  await expect(page.locator(".quick-paste-footer")).toBeVisible();
  await expect(page.locator(".quick-paste-filters")).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)).toBe(0);
  const footer = await page.locator(".quick-paste-footer").boundingBox();
  expect(footer).not.toBeNull();
  expect(footer!.y + footer!.height).toBeLessThanOrEqual(520);

  await page.getByRole("searchbox").fill("a query that matches nothing");
  await expect(page.locator(".quick-paste-row")).toHaveCount(0);
  await expect(page.locator(".quick-paste-empty-icon")).toBeVisible();
  await expect(page.locator(".quick-paste-empty-title")).toContainText("a query that matches nothing");
  expect(failures).toEqual([]);
});

/** A conversation with a backlog, which is the only state the chat pane's own
 *  height is exercised in.
 *
 * The page is a two-column grid whose right half is a four-band stack — head,
 * an optional invite band, messages, composer — and every level of that has to
 * hand its height down rather than take it from its content.  The message list
 * is the scroll container, so the moment the height came from the content
 * instead, three things broke together and none of them showed up in a
 * screenshot of an empty conversation: the list grew to its full scroll height
 * and never scrolled, the pane ran off the bottom of the window, and the
 * composer, sitting in the row that had been left over, went below the fold
 * with it.  All three are asserted here, plus the one thing a working scroll
 * container still gets wrong on its own — a conversation has to open on its
 * newest message, not its oldest.
 */
test("a conversation with a backlog keeps its composer in the window", async ({ page }) => {
  const failures = await open(page, 1280);
  await page.getByRole("button", { name: T("附近聊天", "Nearby Chat"), exact: true }).click();
  await expect(page.locator(".chat-composer")).toBeVisible();
  const desk = await page.evaluate(() => {
    const list = document.querySelector(".chat-messages") as HTMLElement;
    return {
      composerBottom: Math.round(document.querySelector(".chat-composer")!.getBoundingClientRect().bottom),
      viewport: window.innerHeight,
      client: list.clientHeight,
      scroll: list.scrollHeight,
      fromBottom: Math.round(list.scrollHeight - list.scrollTop - list.clientHeight),
    };
  });
  expect(desk.composerBottom).toBeLessThanOrEqual(desk.viewport);
  expect(desk.scroll).toBeGreaterThan(desk.client);
  expect(desk.fromBottom).toBeLessThanOrEqual(2);
  await expect(page.locator(".chat-message").last()).toBeInViewport();
  // The way up to the unread line is a pill drawn over the head of the
  // transcript, and taking it removes it.  It used to be a grid child with a row
  // but no column: the conversation grid names rows and no columns, so the pill
  // was auto-placed into an implicit column of its own beside the transcript,
  // and the click that took it away collapsed that column — the transcript and
  // composer widened under the reader as the pill went.  One explicit column is
  // the fix, so the measurement is one column and two widths that do not move.
  const jump = page.locator(".chat-unread-jump");
  await expect(jump).toBeVisible();
  const measurePane = () => page.evaluate(() => {
    const pane = document.querySelector(".chat-conversation") as HTMLElement;
    const list = document.querySelector(".chat-messages") as HTMLElement;
    const composer = document.querySelector(".chat-composer") as HTMLElement;
    // The resolved value is the used track sizes, implicit columns included, so
    // this counts the columns the reader could see before the fix as well.
    const columns = getComputedStyle(pane).gridTemplateColumns
      .trim().split(/\s+/).filter((track) => track && track !== "none").length;
    return {
      columns,
      pane: Math.round(pane.getBoundingClientRect().width),
      list: Math.round(list.getBoundingClientRect().width),
      composer: Math.round(composer.getBoundingClientRect().width),
    };
  });
  const beforeJump = await measurePane();
  expect(beforeJump.columns).toBe(1);
  // The conversation card draws a 1px border on each side; the list fills the
  // card's content box, so the two can differ by exactly that border.
  expect(Math.abs(beforeJump.list - beforeJump.pane)).toBeLessThanOrEqual(2);
  expect(Math.abs(beforeJump.composer - beforeJump.pane)).toBeLessThanOrEqual(2);
  await jump.click();
  await expect(jump).toHaveCount(0);
  const afterJump = await measurePane();
  expect(afterJump.pane).toBe(beforeJump.pane);
  expect(Math.abs(afterJump.list - beforeJump.list)).toBeLessThanOrEqual(1);
  expect(Math.abs(afterJump.composer - beforeJump.composer)).toBeLessThanOrEqual(1);  // The jump itself still lands where it offered to: the unread rule is in view,
  // and it is the transcript that moved to it rather than the page around it.
  await expect(page.locator(".chat-unread-line")).toBeInViewport();
  expect(await page.locator(".chat-messages").evaluate((list) => {
    const content = list.closest(".content") as HTMLElement | null;
    return Math.round(content?.scrollTop ?? 0);
  })).toBe(0);
  // The other half of that: the list follows the conversation only while it is
  // at its end.  The page polls every 1.5s and replaces the array on every tick
  // whether or not anything arrived, so a reader who has scrolled back to the
  // top of the conversation is dragged to the bottom twice a second unless the
  // list knows the difference.
  await page.locator(".chat-messages").evaluate((list) => { list.scrollTop = 0; });
  await page.waitForTimeout(2000);
  expect(await page.locator(".chat-messages").evaluate((list) => Math.round(list.scrollTop))).toBe(0);
  expect(failures).toEqual([]);

  // Stacked, the conversation is the row underneath the session list and is the
  // one that has to take what is left — so the composer has to stay reachable
  // there too.
  await page.setViewportSize({ width: 390, height: 844 });
  const narrow = await page.evaluate(() => ({
    composerBottom: Math.round(document.querySelector(".chat-composer")!.getBoundingClientRect().bottom),
    viewport: window.innerHeight,
    past: document.documentElement.scrollWidth - window.innerWidth,
  }));
  expect(narrow.composerBottom).toBeLessThanOrEqual(narrow.viewport);
  expect(narrow.past).toBe(0);
  await page.screenshot({ path: "test-results/narrow-chat-backlog.png" });
});

/** The same pane in the one state that shows every band at once.
 *
 * The invite band is optional, and it is the band whose absence moved every row
 * below it up one — the failure the test above catches from the other side.  So
 * this is that pane with the band present: it sits above the messages, the
 * conversation is still empty because the relay holds it until the fingerprint
 * is answered, and the composer is not offered until then either.
 */
test("an invitation shows its band above an empty conversation", async ({ page }) => {
  const failures = await open(page, 1280);
  await page.getByRole("button", { name: T("附近聊天", "Nearby Chat"), exact: true }).click();
  await page.locator(".chat-session", {
    hasText: T("办公室的那台旧笔记本", "The old office laptop (bought mid-2019)"),
  }).click();
  const band = page.locator(".chat-invite");
  await expect(band).toBeVisible();
  await expect(band).toContainText(T("邀请你聊天", "invites you to chat"));
  await expect(band.getByRole("button", { name: T("接受", "Accept") })).toBeVisible();
  await expect(band.getByRole("button", { name: T("拒绝", "Decline") })).toBeVisible();
  await expect(page.locator(".chat-composer")).toHaveCount(0);
  await expect(page.locator(".chat-messages")).toContainText(T("还没有消息", "No messages yet"));
  const where = await page.evaluate(() => {
    const box = (selector: string) => document.querySelector(selector)!.getBoundingClientRect();
    const head = box(".chat-conversation > .chat-heading");
    const invite = box(".chat-invite");
    const list = box(".chat-messages");
    return {
      // Head, band, messages: the order the rows are declared in.
      stacked: head.bottom <= invite.top && invite.bottom <= list.top,
      paneBottom: Math.round(box(".chat-conversation").bottom),
      viewport: window.innerHeight,
      past: document.documentElement.scrollWidth - window.innerWidth,
    };
  });
  expect(where.stacked).toBe(true);
  expect(where.paneBottom).toBeLessThanOrEqual(where.viewport);
  expect(where.past).toBe(0);
  expect(failures).toEqual([]);
  await page.screenshot({ path: "test-results/page-chat-invite.png" });
});

/** The removed devices, which every screenshot above leaves below the fold.
 *
 * This is the one row that carries two *labelled* buttons rather than a strip
 * of icons — the widest thing a device row ever holds — so it is the row a
 * narrow window would break first, and the only place the page draws its
 * destructive control.  Both facts are asserted: the row fits, and that
 * control's hairline is its own colour rather than the row's, which is one
 * CSS specificity away from silently reverting to grey.
 */
/** The retry count, which is the one thing that tells a peer being reconnected
 *  apart from a peer that is gone.
 *
 * Both rows are paired and neither is online; only one of them is being worked
 * on.  The difference the reader sees is 连接中 against 已配对 — not 正在同步,
 * which promises content is moving and would be untrue of a device with no link
 * at all.  The list keeps one word per state for exactly this reason
 * (`lib/device-row.ts::deviceStatus`), and 连接中 is the sidecar's own word for
 * `connection_state === "connecting"`.
 *
 * The *count* is in the chip's title rather than in its text, which is where it
 * moved when the state was collapsed from two chips into one: 本地·在线 and
 * 重连中 2/5 were never things a reader scanned the list for, and the tooltip is
 * where they went.  This test asserted the text until it was rewritten here,
 * which means it had been failing since that change rather than proving
 * anything about it — so the assertion is on the attribute the count actually
 * lives in.
 */
test("a device being retried says how far along it is", async ({ page }) => {
  const failures = await open(page, 1280);
  await page.getByRole("button", { name: T("设备", "Devices"), exact: true }).click();
  const retrying = page.locator(".device-row", { hasText: T("家里的台式机", "Home desktop") }).first();
  const chip = retrying.locator(".channel").first();
  await expect(chip).toHaveAttribute("title", T("重连中 3/10", "Reconnecting 3/10"));
  await expect(chip).toHaveText(T("连接中", "Connecting"));

  const settled = page.locator(".device-row", { hasText: "Mac mini" }).first();
  // The peer that is not being worked on reads as paired, not as syncing, and
  // carries no count at all: the two rows differ in the two ways they should.
  await expect(settled.locator(".channel").first()).toHaveText(T("已配对", "Paired"));
  await expect(settled.locator(".channel").first()).toHaveAttribute(
    "title",
    // Built, not translated as one string: the chip is `${t("本地")}·${state}`,
    // so the English form has no spaces around the separator.
    T("本地·离线", "Local·offline"),
  );
  expect(failures).toEqual([]);
  await page.screenshot({ path: "test-results/page-devices-retrying.png" });
});

/** The unread count in the sidebar, which is the only sign of a waiting
 *  message that reaches a reader who is not already on the chat page. */
test("the sidebar counts unread chat from every page", async ({ page }) => {
  const failures = await open(page, 1280);
  const count = page.locator("nav .nav-count");
  // The fixture's sessions carry 2, 0 and 1 unread.
  await expect(count).toHaveText("3");
  await page.getByRole("button", { name: "剪贴板历史", exact: true }).click();
  await expect(count).toHaveText("3");
  expect(failures).toEqual([]);
});

/** The two lines the transfers page reads out rather than lists: the speed
 *  test's verdict on its own number, and the history card's summary of itself.
 *
 * Both are computed on the transfers page — the speed test grades a measurement
 * on fixed thresholds and the history card counts the rows under its header — and both are colour-graded
 * chips, which is the part a screenshot shows and a unit test does not: the
 * grading has to survive the cascade on a page that has both a neutral chip and
 * a red one.
 */
test("the transfers page grades its speed and counts its history", async ({ page }) => {
  const failures = await open(page, 1280);
  await page.getByRole("button", { name: "文件传输", exact: true }).click();
  const quality = page.locator(".speed-quality");
  await expect(quality).toHaveText("快速");
  await expect(page.locator(".speed-test")).toContainText("42.5 MB/s");
  // 52 MB + 2 KB + 150 MB, the fixture's three rows; two of them completed.
  // 共 3 条, not 已完成 3 个: the count is every finished record, failures
  // included, so "已完成 3 个 · 2 成功 · 1 失败" said two things at once.
  await expect(page.locator(".transfer-history-stats")).toHaveText("共 3 条 · 2 成功 · 1 失败 · 200.0 MB");
  const tones = await page.evaluate(() => ({
    fast: getComputedStyle(document.querySelector(".speed-quality--fast")!).color,
    page: getComputedStyle(document.querySelector(".transfer-history-stats")!).color,
  }));
  // Graded rather than muted: the whole point of the chip is that the word is
  // not the same grey as the sentence it sits in.
  expect(tones.fast).not.toBe(tones.page);
  expect(failures).toEqual([]);
  await page.screenshot({ path: "test-results/page-transfers-summary.png" });
});

/** Every history timestamp reads across rather than down.
 *
 * The overview no longer carries a second copy of the clipboard feed; timestamps
 * belong to the history rows now.  They sit in their own grid track beside clips
 * of different heights, so a missing or misplaced track can still squeeze one
 * into a character-wide column.  Measure every rendered row rather than trusting
 * the markup and stylesheet to agree on that placement.
 */
test("every history timestamp reads across, not down", async ({ page }) => {
  const failures = await open(page, 1280);
  await page.getByRole("button", { name: T("剪贴板历史", "Clipboard History"), exact: true }).click();
  await expect(page.locator(".history-row").first()).toBeVisible();
  const times = await page.evaluate(() =>
    [...document.querySelectorAll(".history-row time")].map((time) => {
      const box = time.getBoundingClientRect();
      return {
        text: (time.textContent || "").trim(),
        width: Math.round(box.width),
        height: Math.round(box.height),
      };
    }),
  );
  expect(times.length).toBeGreaterThan(1);
  for (const time of times) {
    expect(time.height, time.text).toBeLessThan(30);
    expect(time.width, time.text).toBeGreaterThan(20);
  }
  expect(failures).toEqual([]);
});

test("the removed-device row fits a narrow window and keeps its own hairline", async ({ page }) => {
  const failures = await open(page, 390, 844);
  await page.getByRole("button", { name: "设备", exact: true }).click();
  await page.getByRole("heading", { name: "已移除的设备" }).scrollIntoViewIfNeeded();
  const purge = page.getByRole("button", { name: "彻底删除", exact: true });
  await expect(purge).toBeVisible();
  const both = await page.evaluate(() => {
    const buttons = [...document.querySelectorAll(".archived-devices .row-actions button")];
    const border = (element: Element) => getComputedStyle(element).borderTopColor;
    const row = document.querySelector(".archived-devices .row-actions")!.getBoundingClientRect();
    return {
      restore: border(buttons[0]),
      purge: border(buttons[1]),
      right: Math.round(row.right),
      past: document.documentElement.scrollWidth - window.innerWidth,
    };
  });
  expect(both.purge).not.toBe(both.restore);
  // Inside the content column, which ends at the window's own edge.
  expect(both.right).toBeLessThanOrEqual(390);
  expect(both.past).toBe(0);
  expect(failures).toEqual([]);
  await page.screenshot({ path: "test-results/narrow-devices-removed.png" });
});


/** Where the "no stretching at a maximised width" case went, and why it is not here.
 *
 * It read a design token this build does not define:
 *
 *     ceiling: parseFloat(root.getPropertyValue("--content-width"))
 *
 * `--content-width` was added by `fe3cf3d` (the reading-width ceiling) and removed by `ece8a06`,
 * which reverted that rule: a fixed ceiling makes a margin only when the window is wider than it,
 * so it left a large gap on this machine's maximised 1707px window and *no* gap below the ceiling,
 * and was reported as both faults in turn.  `parseFloat("")` is NaN, so `expect(contentW)
 * .toBeGreaterThan(NaN)` could not pass -- this case has measured nothing since the revert, which
 * the revert half-remembered: it deleted the test written to replace this one and left this behind.
 *
 * Measured, for whoever revisits: at 1920 the content column is 1708px and `.content` computes
 * `max-width: none`.  What bounds the pages is per-element, which is the decision `ece8a06` made --
 * the case directly below still checks the settings card's 715px, and the row rules do the rest.
 *
 * Not restored as a card measurement because the case below is exactly that.  Not restored as a
 * column measurement because the column is deliberately uncapped; a test asserting the reverted
 * rule back into existence would be arguing with a decision the user asked for.
 */


test("the clipboard sync limit loads, saves decimals and clamps its lower bound", async ({ page }) => {
  const failures = await open(page, 1280, 900);
  await page.getByRole("button", { name: T("设置", "Settings"), exact: true }).click();
  await openSettingsCard(page, T("同步", "Sync"));
  const input = page.getByRole("spinbutton", {
    name: T("剪贴板同步大小上限", "Clipboard sync size limit"),
    exact: true,
  });
  await expect(input).toHaveValue("10");
  await expect(input).toHaveAttribute("min", "1");
  await expect(input).toHaveAttribute("max", "64");
  const savedLimit = () => page.evaluate(() => {
    const calls = (window as unknown as {
      __PREVIEW_CALLS__: Array<{ cmd: string; args: Record<string, unknown> }>;
    }).__PREVIEW_CALLS__;
    const values = calls.filter((call) => call.cmd === "update_settings").at(-1)?.args.values as
      | Record<string, unknown>
      | undefined;
    return values?.max_clipboard_sync_mb;
  });

  const save = page.locator(".settings-save button[type='submit']");
  await input.fill("24.5");
  await save.click();
  await expect(input).toHaveValue("24.5");
  await expect.poll(savedLimit).toBe(24.5);

  await input.fill("0");
  await save.click();
  await expect(input).toHaveValue("1");
  await expect.poll(savedLimit).toBe(1);

  await openSettingsCard(page, T("常规", "General"));
  await page.getByRole("textbox", { name: T("设备名称", "Device name"), exact: true }).fill("");
  await expect(save).toBeDisabled();
  await expect(page.getByRole("alert").filter({ hasText: T("设备名称不能留空。", "The device name cannot be empty.") })).toBeVisible();
  expect(failures).toEqual([]);
});


/** Hints in the settings card use the card's width, not the name column's.
 *
 * A checkbox row was moved to the card's left edge by keeping its control in
 * grid column 1 — the 168px name track — so its label, its example and its
 * inline hint all wrapped inside that column while the rest of the card was
 * blank.  身份证号's example broke after "如" with hundreds of pixels free to its
 * right, and 自动检查更新's "改完立即生效" broke after "按「". */
test("settings hints are not wrapped into the name column", async ({ page }) => {
  const failures = await open(page, 1024, 600);
  await page.getByRole("button", { name: T("设置", "Settings"), exact: true }).click();

  await openSettingsCard(page, T("剪贴板历史", "Clipboard History"));
  const example = page.locator(".filter-example").first();
  await expect(example).toBeVisible();
  const exampleBox = await example.evaluate((el) => {
    const r = el.getBoundingClientRect();
    const control = el.closest(".setting-control") as HTMLElement;
    return {
      height: Math.round(r.height),
      controlWidth: Math.round(control.getBoundingClientRect().width),
    };
  });
  expect(exampleBox.height, "the example wraps to a second line").toBeLessThan(20);
  expect(exampleBox.controlWidth, "the checkbox control is still in the name column").toBeGreaterThan(500);
  await page.screenshot({ path: `test-results/${LANGUAGE}/settings-hint-wide-1024x600.png` });

  await openSettingsCard(page, T("软件更新", "Software update"));
  const inline = page.locator("#settings-update .setting-inline-note");
  await expect(inline).toBeVisible();
  const inlineBox = await inline.evaluate((el) => {
    const r = el.getBoundingClientRect();
    const label = el.closest(".setting-control")!.querySelector("span") as HTMLElement;
    const labelRect = label.getBoundingClientRect();
    return {
      height: Math.round(r.height),
      sameLine: Math.abs(Math.round(r.top) - Math.round(labelRect.top)) < 8,
    };
  });
  expect(inlineBox.height, "the inline hint wraps to a second line").toBeLessThan(20);
  expect(inlineBox.sameLine, "the inline hint was pushed below its label").toBe(true);
  expect(failures).toEqual([]);
});

/**
 * The card, the navigation surface and the save actions all share a 920px
 * column, with page-coloured space between the page title and that column.  The
 * card used to be a 1060px box holding 530px of form: a row measured 1014px for
 * its 168px label, 22px gap and 340px field, and the save bar was a 111px
 * button alone in a 1060px line, 87% of it empty.
 */
test("the settings page is one capped column under its title", async ({ page }) => {
  const failures = await open(page, 1920, 1040);
  await page.getByRole("button", { name: T("设置", "Settings"), exact: true }).click();
  await page.waitForTimeout(150);
  const m = await page.evaluate(() => {
    const box = (sel: string) => {
      const n = document.querySelector(sel) as HTMLElement | null;
      if (!n) return null;
      const r = n.getBoundingClientRect();
      return { top: Math.round(r.top), left: Math.round(r.left), right: Math.round(r.right), width: Math.round(r.width) };
    };
    const save = document.querySelector(".settings-save") as HTMLElement | null;
    const row = document.querySelector(".setting") as HTMLElement | null;
    const input = row?.querySelector(".setting-control > input") as HTMLElement | null;
    const content = document.querySelector(".content") as HTMLElement;
    return {
      contentTop: Math.round(content.getBoundingClientRect().top),
      contentWidth: Math.round(content.getBoundingClientRect().width),
      card: box(".settings-section"),
      nav: box(".settings-navcard"),
      save: box(".settings-save"),
      rowWidth: row ? Math.round(row.getBoundingClientRect().width) : 0,
      inputRight: input ? Math.round(input.getBoundingClientRect().right) : 0,
      rowLeft: row ? Math.round(row.getBoundingClientRect().left) : 0,
    };
  });
  // The window is wider than the column, so the column is a choice.
  expect(m.contentWidth).toBeGreaterThan(1400);
  expect(m.card).not.toBeNull();
  expect(m.nav).not.toBeNull();
  expect(m.card!.width).toBeLessThanOrEqual(920);
  // The navigation surface and the card are the same column, one under the other.
  expect(m.nav!.left).toBe(m.card!.left);
  expect(m.nav!.width).toBe(m.card!.width);
  // And the column is not flush against the page title: there is page-coloured
  // space above the navigation surface.
  expect(m.nav!.top - m.contentTop, "no space between the page title and the settings column")
    .toBeGreaterThan(20);
  // A row still uses most of the card.
  const used = m.inputRight - m.rowLeft;
  expect(used / m.rowWidth, `a row uses ${Math.round((used / m.rowWidth) * 100)}% of itself`)
    .toBeGreaterThan(0.55);
  // The save actions are in the navigation surface, not a floating bar over the
  // card's last row.
  expect(m.save).not.toBeNull();
  expect(m.save!.right).toBeLessThanOrEqual(m.nav!.right);
  expect(m.save!.width).toBeGreaterThan(120);
  expect(failures).toEqual([]);
});


/** A history row's selection box sits on its clip's first line, not in the row's middle.
 *
 * `.history-row` is `align-items: center` -- right for the timestamp and the buttons,
 * which are about the row -- and that put the checkbox at the row's centre while the
 * text started at the top.  On a one-line clip the two are 5px apart and it looks fine;
 * on the three-line HTML clip the box was **60px below the text it selects**.
 */
test("a history row's checkbox sits on its clip", async ({ page }) => {
  const failures = await open(page, 1280, 900);
  await page.getByRole("button", { name: T("剪贴板历史", "Clipboard History"), exact: true }).click();
  await expect(page.locator(".history-row").first()).toBeVisible();
  const drift = await page.evaluate(() => {
    const out: number[] = [];
    for (const row of [...document.querySelectorAll(".history-row")]) {
      const text = row.querySelector(".history-content p") as HTMLElement | null;
      const box = row.querySelector('input[type="checkbox"]') as HTMLElement | null;
      if (!text || !box) continue;
      const t = text.getBoundingClientRect();
      const b = box.getBoundingClientRect();
      // How far the box's centre is from the first line's centre.
      const firstLine = t.top + Math.min(22, t.height) / 2;
      out.push(Math.round(Math.abs(b.top + b.height / 2 - firstLine)));
    }
    return out;
  });
  expect(drift.length).toBeGreaterThan(3);
  // Two lines of text tall, the fault; a few pixels is a baseline.
  expect(Math.max(...drift), `a checkbox is ${Math.max(...drift)}px off its line`).toBeLessThan(12);
  expect(failures).toEqual([]);
});


/** The device row's sync switch rides the state chip's line, not the row's bottom.
 *
 * It was the last block in the row's stack, so on a paired device it sat below the note
 * field -- four lines from the device it applies to -- while the chip saying whether that
 * device was being synced sat at the top.  The two are one statement about one device.
 *
 * Asserted as "on the same line as the chip, and against the same right edge as the row's
 * buttons", which is what makes it read as part of that line rather than as another row.
 */
test("the device sync switch sits with the state it belongs to", async ({ page }) => {
  const failures = await open(page, 1280, 900);
  await page.getByRole("button", { name: T("设备", "Devices"), exact: true }).click();
  await expect(page.locator(".device-row").first()).toBeVisible();
  const where = await page.evaluate(() => {
    const row = document.querySelector(".device-row") as HTMLElement;
    const box = (sel: string) => {
      const n = row.querySelector(sel) as HTMLElement | null;
      return n ? n.getBoundingClientRect() : null;
    };
    const chips = box(".device-channels");
    const sync = box(".device-sync-group");
    const actions = box(".row-actions");
    const note = box(".device-identity .note");
    if (!chips || !sync) return null;
    return {
      sameLine: Math.abs(sync.top - chips.top) < 30,
      // Both direction switches form one group against the row's right edge.
      rightAligned: actions ? Math.abs(sync.right - actions.right) < 20 : true,
      belowIdentity: note ? sync.top >= note.bottom - 2 : true,
    };
  });
  expect(where).not.toBeNull();
  expect(where!.sameLine, "the switches are not on the chip's line").toBe(true);
  expect(where!.rightAligned, "the switches are not against the row's right edge").toBe(true);
  expect(where!.belowIdentity, "the switches are not below the device identity").toBe(true);
  expect(failures).toEqual([]);
});


/** A device row's "test connection" report is one bounded chip on its status line.
 *
 * The action moved into 更多操作, and its answer moved from a full-width band into
 * the channel list.  The chip must stay on one line, remain inside that list, and
 * collide with neither the direction switches nor the row's note and actions.
 */
test("the connection-test report is one bounded chip that collides with nothing", async ({ page }) => {
  const problems: string[] = [];
  for (const [w, h] of [[1707, 960], [1280, 900]] as [number, number][]) {
    const failures = await open(page, w, h);
    await page.getByRole("button", { name: T("设备", "Devices"), exact: true }).click();
    const row = page.locator(".device-row").first();
    await expect(row).toBeVisible();
    const before = await row.evaluate((element) => Math.round(element.getBoundingClientRect().height));
    await row.getByRole("button", { name: T("更多操作", "More actions"), exact: true }).click();
    await page.getByRole("menuitem", { name: T("测试连接", "Test connection"), exact: true }).click();
    await expect(row.locator(".channel--probe")).toBeVisible();

    const seen = await row.evaluate((element) => {
      const band = (sel: string) => {
        const n = element.querySelector(sel) as HTMLElement | null;
        if (!n) return null;
        const r = n.getBoundingClientRect();
        return { l: r.left, r: r.right, t: r.top, b: r.bottom, h: r.height };
      };
      const probe = band(".channel--probe");
      const channels = band(".device-channels");
      const collisions: string[] = [];
      if (probe) {
        for (const [name, sel] of [
          ["switches", ".device-sync-group"],
          ["note field", ".device-identity .note"],
          ["actions", ".row-actions"],
        ] as [string, string][]) {
          const other = band(sel);
          if (other && probe.l < other.r && other.l < probe.r && probe.t < other.b && other.t < probe.b) {
            collisions.push(name);
          }
        }
      }
      return {
        height: Math.round(element.getBoundingClientRect().height),
        probeHeight: probe ? Math.round(probe.h) : 0,
        insideChannels: !!probe && !!channels && probe.l >= channels.l && probe.r <= channels.r + 1,
        whiteSpace: getComputedStyle(element.querySelector(".channel--probe")!).whiteSpace,
        text: (element.querySelector(".channel--probe")?.textContent || "").trim(),
        collisions,
      };
    });

    expect(seen.text, `${w}px: the report is not shown`).not.toBe("");
    expect(seen.probeHeight, `${w}px: the report is not one line`).toBeLessThan(30);
    expect(seen.insideChannels, `${w}px: the report leaves its status line`).toBe(true);
    expect(seen.whiteSpace).toBe("nowrap");
    if (seen.collisions.length) problems.push(`${w}px: overlaps ${seen.collisions.join(", ")}`);
    const delta = seen.height - before;
    if (delta > 46) problems.push(`${w}px: the row grew ${delta}px for a one-line report`);
    expect(failures).toEqual([]);
  }
  expect(problems).toEqual([]);
});


/** The favourites sidebar is as tall as its groups, not as tall as the workspace.
 *
 * Measured before: a **640px** bordered column holding **223px** of group names, so **417px**
 * of a box that draws an edge was empty.  Empty space inside a box with a border reads as a
 * thing that failed to load; the same space with no box around it reads as the page being
 * short, which is what it is.
 *
 * Asserted as "the box is close to its content", not as a number, because the number depends
 * on how many groups there are.
 */
test("the favourites groups sit above the list, not beside it", async ({ page }) => {
  const failures = await open(page, 1707, 960);
  await page.getByRole("button", { name: T("收藏库", "Favorites"), exact: true }).click();
  await expect(page.locator(".favorites-groupbar")).toBeVisible();
  await expect(page.locator(".favorites-list")).toBeVisible();

  const seen = await page.evaluate(() => {
    const bar = document.querySelector(".favorites-groupbar") as HTMLElement;
    const topbar = document.querySelector(".favorites-topbar") as HTMLElement;
    const card = document.querySelector(".favorites-workspace") as HTMLElement;
    const list = document.querySelector(".favorites-list") as HTMLElement;
    const rect = (el: HTMLElement) => el.getBoundingClientRect();
    return {
      barBottom: Math.round(rect(bar).bottom),
      topbarBottom: Math.round(rect(topbar).bottom),
      cardTop: Math.round(rect(card).top),
      cardWidth: Math.round(rect(card).width),
      listWidth: Math.round(rect(list).width),
      barHeight: Math.round(rect(bar).height),
      sidebar: document.querySelector(".favorites-groups"),
    };
  });
  expect(seen.sidebar, "the old sidebar is still in the page").toBeNull();
  // The group row is above the card, and the card is only the list.
  expect(seen.barBottom).toBeLessThanOrEqual(seen.cardTop);
  expect(seen.topbarBottom).toBeLessThanOrEqual(seen.cardTop);
  expect(seen.barHeight).toBeLessThan(60);
  expect(seen.listWidth).toBeGreaterThan(seen.cardWidth - 60);
  expect(failures).toEqual([]);
});


/** The favourites card fills its window, and the list inside it fills the card.
 *
 * The page was asked to fill the height rather than ending wherever its content did.
 * The groups used to be a column in the same card; as a row above it they leave the
 * list the card's full width, so the fixed height now belongs to one pane.
 */
test("the favourites card fills its window and the list fills the card", async ({ page }) => {
  const problems: string[] = [];
  for (const [w, h] of [[1920, 1040], [1707, 960], [1280, 900]] as [number, number][]) {
    const failures = await open(page, w, h);
    await page.getByRole("button", { name: T("收藏库", "Favorites"), exact: true }).click();
    await expect(page.locator(".favorites-workspace")).toBeVisible();

    const seen = await page.evaluate(() => {
      const view = document.querySelector(".favorites-view") as HTMLElement;
      const card = document.querySelector(".favorites-workspace") as HTMLElement;
      const list = document.querySelector(".favorites-list") as HTMLElement;
      const vr = view.getBoundingClientRect();
      const cr = card.getBoundingClientRect();
      const lr = list.getBoundingClientRect();
      return {
        cardBottom: Math.round(cr.bottom),
        viewBottom: Math.round(vr.bottom),
        cardWidth: Math.round(cr.width),
        listWidth: Math.round(lr.width),
        listHeight: Math.round(lr.height),
      };
    });

    const slack = seen.viewBottom - seen.cardBottom;
    if (slack > 40) problems.push(`${w}px: the card ends ${slack}px above the column's end`);
    if (seen.listWidth < seen.cardWidth - 60) {
      problems.push(`${w}px: the list is ${seen.cardWidth - seen.listWidth}px narrower than its card`);
    }
    if (seen.listHeight < 160) problems.push(`${w}px: the list is only ${seen.listHeight}px tall`);
    expect(failures).toEqual([]);
  }
  expect(problems).toEqual([]);
});


/** The security card says what the encryption protects -- including when it protects nothing.
 *
 * Asked by the user: "does setting a password really encrypt everything?"  Measured, it does not,
 * and the interesting part is not the gaps but the shape: decryption is automatic, so the key has
 * to come from files on the machine -- and with no password it is derived from the device
 * fingerprint, which is stored in plaintext beside the database.  Anything that can read the
 * database can read the key material.
 *
 * The code said so in the log.  A log line does not reach the person deciding, and the sentence
 * beside the setting describes *traffic* encryption, so "encryption is on" reasonably read as
 * "my files are encrypted".  Both states are asserted: a note that appears in only one of them is
 * a note about the other.
 *
 * `password_set` lives inside `get_settings.settings` rather than on the envelope.
 * The rail now exposes every card in one click: 数据 is only the label over its
 * group, while 安全 is the button that opens the card.
 */
test("the security card says what is and is not encrypted", async ({ page }) => {
  const settingsWith = (passwordSet: boolean) => {
    const envelope = fixtures.get_settings as { settings: Record<string, unknown> };
    return {
      get_settings: { ...envelope, settings: { ...envelope.settings, password_set: passwordSet } },
    };
  };

  const openSecurity = async (passwordSet: boolean) => {
    await open(page, 1280, 900, settingsWith(passwordSet));
    await page.getByRole("button", { name: T("设置", "Settings"), exact: true }).click();
    await openSettingsCard(page, T("安全", "Security"));
    return page.locator("#settings-security");
  };

  const encryptedNote = T(
    "本机文件已加密：剪贴板历史与设备私钥用该密码存放。",
    "The files on this machine are encrypted",
  );
  const warningTitle = T("本机文件未加密", "Files on this machine are not encrypted");
  const warningDetail = T(
    "没有设置加密密码时，密钥由公开的设备指纹派生",
    "Without a password the key is derived from the device fingerprint",
  );

  // No password: the warning and its reason, and not the reassurance.
  let card = await openSecurity(false);
  await expect(card.getByText(warningTitle, { exact: true })).toBeVisible();
  await expect(card.getByText(warningDetail)).toBeVisible();
  await expect(card.getByText(encryptedNote)).toHaveCount(0);

  // A password: the reassurance, and not the warning.
  card = await openSecurity(true);
  await expect(card.getByText(encryptedNote)).toBeVisible();
  await expect(card.getByText(warningTitle, { exact: true })).toHaveCount(0);
  await expect(card.getByText(warningDetail)).toHaveCount(0);
});


/** A dialog's buttons are not flush against the field above them.
 *
 * Reported for the push-text dialog: "这个窗口按钮和文本直接靠的太近了".  The cause was general --
 * `.modal p` carries a 24px bottom margin and `.modal label` carries none, while `.modal-actions`
 * had no top margin -- so every dialog whose actions follow a *field* had a 0px gap, and the two
 * that do are this one and 发送网址.
 *
 * Measured, both before and after: `gap=0` then `gap=20`.  A minimum is asserted rather than the
 * exact figure, because the claim is "not touching" and pinning 20 would fail on the spacing being
 * retuned, which is not the fault being guarded against.
 */
test("a dialog's buttons are not flush against the field above them", async ({ page }) => {
  await open(page, 1280, 900);
  await page.getByRole("button", { name: T("设备", "Devices"), exact: true }).click();
  await page.waitForTimeout(300);

  const gapFor = async (dialogSelector: string) =>
    page.evaluate((selector) => {
      const dialog = document.querySelector(selector);
      const actions = dialog?.querySelector(".modal-actions") ?? null;
      const above = actions?.previousElementSibling ?? null;
      if (!actions || !above) return null;
      return {
        above: above.tagName.toLowerCase(),
        gap: Math.round(
          actions.getBoundingClientRect().top - above.getBoundingClientRect().bottom,
        ),
      };
    }, dialogSelector);

  // 推送文本: the one reported, and the wider of the two.
  await page.getByRole("button", { name: T("推送文本", "Push text") }).click();
  await page.waitForTimeout(250);
  const pushed = await gapFor("dialog[aria-labelledby='push-text-title']");
  expect(pushed, "the push-text dialog did not open, or has no actions row").not.toBeNull();
  expect(pushed!.above).toBe("label");
  expect(pushed!.gap, `the buttons sit ${pushed!.gap}px under the field`).toBeGreaterThanOrEqual(16);
  await page.keyboard.press("Escape");
  await page.waitForTimeout(200);

  // 发送网址, which shares the cause and now lives in the row's action menu.
  const device = page.locator(".device-row").first();
  await device.getByRole("button", { name: T("更多操作", "More actions"), exact: true }).click();
  await page.getByRole("menuitem", { name: T("发送网址", "Send URL"), exact: true }).click();
  await expect(page.locator("dialog[aria-labelledby='send-url-title']")).toBeVisible();
  const sent = await gapFor("dialog[aria-labelledby='send-url-title']");
  expect(sent, "the send-url dialog did not open, or has no actions row").not.toBeNull();
  expect(sent!.above).toBe("label");
  expect(sent!.gap, `the buttons sit ${sent!.gap}px under the field`).toBeGreaterThanOrEqual(16);
});


/** The favorites page's toolbar grew a sync button, and the only place the
 *  regression showed was its row: the search box grew to its 420px cap and the
 *  import icon fell to a line of its own, which is what a reader sees first. */
test("the favorites toolbar keeps its actions on one row", async ({ page }) => {
  // Two online targets, so the picker is still the right answer; the
  // single-online-target shortcut has its own test below.
  const devices = JSON.parse(JSON.stringify(fixtures.list_devices)) as {
    items: Array<{ connection_state: string }>;
  };
  devices.items[1].connection_state = "online";
  const failures = await open(page, 1120, 900, { list_devices: devices });
  await page.getByRole("button", { name: T("收藏库", "Favorites"), exact: true }).click();
  const bar = page.locator(".favorites-toolbar");
  await expect(bar).toBeVisible();
  // One row: every control starts at the same top (the search field is one pixel
  // taller, hence the tolerance rather than exact equality).
  const metrics = await bar.evaluate((el) => {
    const items = [...el.querySelectorAll("button, .search")] as HTMLElement[];
    const tops = items.map((item) => item.getBoundingClientRect().top);
    return {
      spread: Math.round(Math.max(...tops) - Math.min(...tops)),
      height: Math.round(el.getBoundingClientRect().height),
    };
  });
  expect(metrics.spread, "the toolbar controls are not on one row").toBeLessThan(8);
  expect(metrics.height, "the toolbar wrapped").toBeLessThan(60);

  // The picker is a column of rows, not a bulleted list indented by the settings
  // label column (both were visible in the first cut).
  await page.getByRole("button", { name: T("同步到设备", "Sync to device"), exact: true }).click();
  const list = page.locator(".sync-target-list");
  await expect(list).toBeVisible();
  expect(await list.evaluate((el) => getComputedStyle(el).listStyleType)).toBe("none");
  expect(await page.locator(".sync-target-list li button").count()).toBeGreaterThan(0);
  await page.keyboard.press("Escape");
  expect(failures).toEqual([]);
});

test("one online paired device is synced directly without a second picker", async ({ page }) => {
  const failures = await open(page, 1120, 900, {
    sync_favorites: { ok: true, sent: 1, applied: 0, skipped: 0 },
  });
  await page.getByRole("button", { name: T("收藏库", "Favorites"), exact: true }).click();
  await page.getByRole("button", { name: T("同步到设备", "Sync to device"), exact: true }).click();
  // No dialog: the paired device is already trusted.
  await expect(page.locator(".sync-target-list")).toHaveCount(0);
  await expect
    .poll(async () =>
      page.evaluate(() =>
        (window as unknown as { __PREVIEW_CALLS__: Array<{ cmd: string; args: { peerId?: string } }> })
          .__PREVIEW_CALLS__.filter((call) => call.cmd === "sync_favorites")
          .map((call) => call.args.peerId),
      ),
    )
    .toEqual([fixtures.list_devices.items.find((row) => row.connection_state === "online")!.id]);
  expect(failures).toEqual([]);
});

test("a relay-online device is a favorites target even when its LAN link is down", async ({ page }) => {
  const devices = JSON.parse(JSON.stringify(fixtures.list_devices)) as {
    items: Array<{ connection_state: string; relay_online?: boolean; relay?: boolean; relay_paired?: boolean }>;
  };
  const target = devices.items[0];
  target.connection_state = "offline";
  target.relay = true;
  target.relay_paired = true;
  target.relay_online = true;
  devices.items = devices.items.filter((row) => row === target);
  const failures = await open(page, 1120, 900, {
    list_devices: devices,
    sync_favorites: { ok: true, sent: 2, applied: 1, skipped: 0 },
  });
  await page.getByRole("button", { name: T("收藏库", "Favorites"), exact: true }).click();
  await page.getByRole("button", { name: T("同步到设备", "Sync to device"), exact: true }).click();
  await expect
    .poll(async () =>
      page.evaluate(() =>
        (window as unknown as { __PREVIEW_CALLS__: Array<{ cmd: string; args: { peerId?: string } }> })
          .__PREVIEW_CALLS__.filter((call) => call.cmd === "sync_favorites")
          .map((call) => call.args.peerId),
      ),
    )
    .toEqual([target.id]);
  expect(failures).toEqual([]);
});

/** The About body moved from a dialog into a settings card; the first cut used
 *  the indented control-row class for its links, so they started 190px in from
 *  the card's own edge. */
test("the about card aligns its links with the card's edge", async ({ page }) => {
  const failures = await open(page, 1120);
  await page.getByRole("button", { name: T("设置", "Settings"), exact: true }).click();
  await openSettingsCard(page, T("关于", "About"));
  const card = page.locator("#settings-about");
  await expect(card).toBeVisible();
  const measured = await card.evaluate((el) => {
    const heading = el.querySelector("h2") as HTMLElement;
    const actions = el.querySelector(".setting-actions") as HTMLElement;
    return {
      heading: Math.round(heading.getBoundingClientRect().left),
      actions: Math.round(actions.getBoundingClientRect().left),
      overflow: el.scrollWidth - el.clientWidth,
    };
  });
  expect(
    Math.abs(measured.actions - measured.heading),
    "the link row is indented away from the card's edge",
  ).toBeLessThanOrEqual(2);
  expect(measured.overflow).toBe(0);

  // The same card at the narrow window: wrapping is fine, sideways scrolling is not.
  await page.setViewportSize({ width: 460, height: 844 });
  await page.waitForTimeout(250);
  expect(await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)).toBe(0);
  expect(failures).toEqual([]);
});


/** A clip that already reads in full in its row does not need a floating copy
 *  covering the rows below it; only a row that hides part of its text does. */
test("the hover card opens only for a row that hides part of its text", async ({ page }) => {
  const failures = await open(page, 1280);
  await page.getByRole("button", { name: T("剪贴板历史", "Clipboard History"), exact: true }).click();
  await expect(page.locator(".history-row").first()).toBeVisible();

  const shortText = T("嗯，那就先这样，明天再看", "Fine, let's leave it there and look again tomorrow");
  const shortRow = page.locator(".history-row").filter({ hasText: shortText }).first();
  await expect(shortRow).toBeVisible();
  await shortRow.hover();
  await page.waitForTimeout(300);
  await expect(page.locator(".history-preview"), "a fully visible clip opened a card").toHaveCount(0);

  const multiline = T("会议纪要", "Meeting notes");
  const multilineRow = page.locator(".history-row").filter({ hasText: multiline }).first();
  await expect(multilineRow).toBeVisible();
  // Its paragraph is clamped to three lines by the stylesheet, so the card is
  // what shows the rest.
  await multilineRow.hover();
  await page.waitForTimeout(300);
  await expect(page.locator(".history-preview"), "a clipped clip has no card").toHaveCount(1);
  expect(failures).toEqual([]);
});


/** The overlay's own strip: pin it open, shrink it to the compact shape, and
 *  the compact shape has to fit the window the host resizes it to. */
test("the quick-paste panel pins and shrinks to a compact shape that fits", async ({ page }) => {
  await page.addInitScript(installPreviewHost, fixtures);
  await page.setViewportSize({ width: 760, height: 520 });
  await page.goto("/quick-paste.html");
  await expect(page.locator(".quick-paste-bar")).toBeVisible();

  await page.getByRole("button", { name: T("固定面板（点击其他位置不关闭）", "Pin panel (clicking elsewhere will not close it)") }).click();
  // The button's own label flips once it is on, so the assertion follows the
  // unpin label rather than the element it was found by.
  await expect(
    page.getByRole("button", { name: T("取消固定面板", "Unpin panel") }),
  ).toHaveAttribute("aria-pressed", "true");

  await page.getByRole("button", { name: T("小窗模式", "Compact window") }).click();
  // The host resizes the window; the page is photographed at that size.
  await page.setViewportSize({ width: 480, height: 340 });
  await page.waitForTimeout(250);
  await expect(page.locator(".quick-paste")).toHaveClass(/quick-paste--compact/);
  await expect(page.locator(".quick-paste-kinds")).toBeHidden();
  expect(await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)).toBe(0);
  expect(await page.evaluate(() => document.documentElement.scrollHeight - window.innerHeight)).toBe(0);
  const footer = await page.locator(".quick-paste-footer").boundingBox();
  expect(footer, "the compact panel has no footer").not.toBeNull();
  expect(footer!.y + footer!.height).toBeLessThanOrEqual(340);
  await page.screenshot({ path: "test-results/quick-paste-compact.png" });
});

/** The backup card's scheduled-backup rows, and the two password dialogs.
 *  A sealed archive is the one backup a reader can be locked out of, so the
 *  layout has to say so without hiding the password field below the fold. */
test("the backup card lays out scheduled backups and both password dialogs", async ({ page }) => {
  for (const width of [1280, 1024]) {
    const failures = await open(page, width);
    await page.getByRole("button", { name: T("设置", "Settings"), exact: true }).click();
    await openSettingsCard(page, T("数据备份", "Data backup"));
    const card = page.locator("#settings-backup");
    await expect(card.getByRole("checkbox", { name: T("自动备份", "Automatic backups") })).toBeVisible();
    await expect(card.getByRole("spinbutton", { name: T("备份间隔（小时）", "Backup interval (hours)") })).toHaveValue("24");
    await expect(card.getByRole("spinbutton", { name: T("保留份数", "Copies to keep") })).toHaveValue("7");
    // The list is read on demand: one button asks the host and draws the rows.
    await card.getByRole("button", { name: T("刷新备份", "Refresh backups") }).click();
    await expect(card.locator(".backup-list li")).toHaveCount(3);
    await expect(card.locator(".backup-list li").nth(0)).toContainText(T("自动", "Automatic"));
    await expect(card.locator(".backup-list li").nth(1)).toContainText(T("手动", "Manual"));
    await expect(card.locator(".backup-list li").nth(1)).toContainText(T("已加密", "Encrypted"));
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await page.screenshot({ path: `test-results/${LANGUAGE}/backup-card-${width}.png`, fullPage: true });

    await page.getByRole("button", { name: T("创建备份", "Create backup"), exact: true }).first().click();
    const create = page.getByRole("dialog");
    await create.getByRole("checkbox", { name: T("为这个备份设置密码", "Set a password for this backup") }).check();
    await expect(create.getByLabel(T("确认备份密码", "Confirm backup password"))).toBeVisible();
    await page.screenshot({ path: `test-results/${LANGUAGE}/backup-create-${width}.png` });
    await create.getByRole("button", { name: T("取消", "Cancel") }).click();

    await page.getByRole("button", { name: T("恢复备份 backup-2026-09-01.csbak", "Restore backup backup-2026-09-01.csbak") }).click();
    const restore = page.getByRole("dialog");
    await expect(restore.getByLabel(T("备份密码", "Backup password"))).toBeVisible();
    await page.screenshot({ path: `test-results/${LANGUAGE}/backup-restore-${width}.png` });
    await restore.getByRole("button", { name: T("取消", "Cancel") }).click();
    expect(failures).toEqual([]);
  }
});

/** The settings navigation must survive the smallest window: two rows over a
 *  full-width form, no sideways scroll, controls inside their card, checkboxes
 *  at the card's left edge, and the same rows still on screen after the card is
 *  scrolled.  The sidebar above it must fit without scrolling at the same
 *  height, or the window's map loses its top or its footer. */
test("settings navigation and sidebar hold at the minimum window", async ({ page }) => {
  for (const width of [1024, 1280]) {
    const failures = await open(page, width, 600);
    const sidebar = await page.evaluate(() => {
      const el = document.querySelector(".sidebar")!;
      return { scrollHeight: el.scrollHeight, clientHeight: el.clientHeight };
    });
    expect(sidebar.scrollHeight, `the sidebar scrolls at ${width}x600`)
      .toBeLessThanOrEqual(sidebar.clientHeight + 1);

    await page.getByRole("button", { name: T("设置", "Settings"), exact: true }).click();
    await expect(page.getByRole("group", { name: T("设置分组", "Settings groups") })).toBeVisible();
    // Two rows, not three: the search shares the group row's line, at its right.
    const row = await page.evaluate(() => {
      const groups = document.querySelector(".settings-groups")!.getBoundingClientRect();
      const search = document.querySelector(".settings-search")!.getBoundingClientRect();
      const sections = document.querySelector(".settings-sections")!.getBoundingClientRect();
      return {
        groupsTop: Math.round(groups.top),
        searchTop: Math.round(search.top),
        groupsRight: Math.round(groups.right),
        searchLeft: Math.round(search.left),
        sectionsTop: Math.round(sections.top),
      };
    });
    expect(Math.abs(row.searchTop - row.groupsTop), "the search is not on the group row")
      .toBeLessThan(10);
    expect(row.searchLeft, "the search is not to the right of the groups")
      .toBeGreaterThan(row.groupsRight);
    expect(row.sectionsTop).toBeGreaterThan(row.groupsTop);
    expect(await page.evaluate(() => {
      const content = document.querySelector(".content")!;
      return content.scrollWidth - content.clientWidth;
    }), `the settings page scrolls sideways at ${width}`).toBeLessThanOrEqual(0);

    const geometry = await page.evaluate(() => {
      const card = document.querySelector(".settings-section")!;
      const cardBox = card.getBoundingClientRect();
      const overflowing = [...card.querySelectorAll("select, input:not([type=checkbox]), textarea")]
        .filter((field) => {
          const box = field.getBoundingClientRect();
          return box.width > 0 && (box.right > cardBox.right + 1 || box.left < cardBox.left - 1);
        }).length;
      const row = document.querySelector(".setting--check");
      const checkbox = row?.querySelector("input[type=checkbox]");
      return {
        overflowing,
        checkboxOffset: checkbox && row
          ? Math.round(checkbox.getBoundingClientRect().left - cardBox.left)
          : null,
      };
    });
    expect(geometry.overflowing, `a control leaves its card at ${width}`).toBe(0);
    expect(geometry.checkboxOffset, "no checkbox row on the first card").not.toBeNull();
    expect(geometry.checkboxOffset!).toBeLessThan(40);

    const before = await page.evaluate(() =>
      Math.round(document.querySelector(".settings-toolbar")!.getBoundingClientRect().top));
    const contentTop = await page.evaluate(() =>
      Math.round(document.querySelector(".content")!.getBoundingClientRect().top));
    await page.evaluate(() => {
      const content = document.querySelector(".content")!;
      content.scrollTop = content.scrollHeight;
    });
    await page.waitForTimeout(150);
    const after = await page.evaluate(() =>
      Math.round(document.querySelector(".settings-toolbar")!.getBoundingClientRect().top));
    // It starts just inside the content and pins to the content's top edge; the
    // number that matters is that scrolling the card does not move it away.
    expect(after, `the settings toolbar scrolled away at ${width}`).toBe(contentTop);
    expect(after).toBeLessThanOrEqual(before);
    await page.screenshot({ path: `test-results/${LANGUAGE}/settings-nav-${width}x600.png` });
    expect(failures).toEqual([]);
  }
});

/** The favourites toolbar is the way through a long list, so it sits still
 *  under the tabs while the card's list scrolls inside its own frame. */
test("the favourites toolbar stays under its tabs while the list scrolls", async ({ page }) => {
  const failures = await open(page, 1024, 600);
  await page.getByRole("button", { name: T("收藏库", "Favorites"), exact: true }).click();
  await expect(page.locator(".favorites-toolbar")).toBeVisible();
  const geometry = () => page.evaluate(() => {
    const box = (sel: string) => Math.round(document.querySelector(sel)!.getBoundingClientRect().top);
    const content = document.querySelector(".content") as HTMLElement;
    const list = document.querySelector(".favorites-list") as HTMLElement;
    const toolbar = document.querySelector(".favorites-toolbar") as HTMLElement;
    return {
      toolbarTop: box(".favorites-toolbar"),
      toolbarBottom: Math.round(toolbar.getBoundingClientRect().bottom),
      listTop: box(".favorites-list"),
      cardTop: box(".favorites-workspace"),
      contentScrollable: content.scrollHeight > content.clientHeight + 1,
      listScrollable: list.scrollHeight > list.clientHeight + 1,
    };
  });
  const before = await geometry();
  expect(before.cardTop).toBeGreaterThan(before.toolbarBottom);
  expect(before.listTop).toBeGreaterThanOrEqual(before.cardTop);
  // The page frame does not scroll at all; the list inside the card is the scroller.
  expect(before.contentScrollable).toBe(false);
  expect(before.listScrollable).toBe(true);

  await page.evaluate(() => {
    const list = document.querySelector(".favorites-list") as HTMLElement;
    list.scrollTop = list.scrollHeight;
  });
  await page.waitForTimeout(150);
  const after = await geometry();
  // The bar and the card's frame stay where they were; only the rows moved.
  expect(after.toolbarTop).toBe(before.toolbarTop);
  expect(after.cardTop).toBe(before.cardTop);
  expect(after.contentScrollable).toBe(false);
  expect(failures).toEqual([]);
});

test("a failed transfer says what to do, and a renamed arrival says where it went", async ({ page }) => {
  const transfers = JSON.parse(JSON.stringify(fixtures.list_transfers));
  transfers.history[1].path = "C:\\\\Users\\\\sukai\\\\Downloads\\\\ClipSync\\\\notes (1).md";
  const failures = await open(page, 1280, 760, { list_transfers: transfers });
  await page.getByRole("button", { name: T("文件传输", "File transfers"), exact: true }).click();

  const failed = page.locator(".transfer-list--history .transfer-row")
    .filter({ hasText: T("installer.dmg", "installer.dmg") });
  await expect(failed.locator(".transfer-guidance")).toContainText(
    T("请让对方重新发送", "Ask the sender to send it again"),
  );
  await expect(failed.locator(".transfer-guidance button")).toHaveCount(0);

  const renamed = page.locator(".transfer-list--history .transfer-row")
    .filter({ hasText: T("notes.md", "notes.md") });
  await expect(renamed.locator(".transfer-renamed")).toContainText("notes (1).md");
  await page.screenshot({ path: `test-results/${LANGUAGE}/transfer-failure-guidance.png` });
  expect(failures).toEqual([]);
});

/** The transfers toolbar is fixed; everything below it — both cards included —
 *  scrolls as one region.  The cards used to scroll inside themselves, which
 *  squeezed the active card to 45% of the page. */
test("the transfers toolbar is fixed and everything below it scrolls", async ({ page }) => {
  const failures = await open(page, 1024, 600);
  await page.getByRole("button", { name: T("文件传输", "File transfers"), exact: true }).click();
  const geometry = () => page.evaluate(() => {
    const content = document.querySelector(".content") as HTMLElement;
    const body = document.querySelector(".transfers-body") as HTMLElement;
    const toolbar = document.querySelector(".transfers-view > .toolbar") as HTMLElement;
    const active = document.querySelector(".transfer-list--active") as HTMLElement;
    const history = document.querySelector(".transfer-list--history") as HTMLElement;
    return {
      toolbarTop: Math.round(toolbar.getBoundingClientRect().top),
      toolbarBottom: Math.round(toolbar.getBoundingClientRect().bottom),
      bodyTop: Math.round(body.getBoundingClientRect().top),
      bodyScrollTop: Math.round(body.scrollTop),
      activeTop: Math.round(active.getBoundingClientRect().top),
      historyTop: Math.round(history.getBoundingClientRect().top),
      activeOwnScroll: getComputedStyle(active).overflowY === "auto" && active.scrollHeight > active.clientHeight + 1,
      historyOwnScroll: getComputedStyle(history).overflowY === "auto" && history.scrollHeight > history.clientHeight + 1,
      contentScrollable: content.scrollHeight > content.clientHeight + 1,
      bodyScrollable: body.scrollHeight > body.clientHeight + 1,
    };
  });
  const before = await geometry();
  expect(before.bodyTop).toBeGreaterThanOrEqual(before.toolbarBottom);
  expect(before.activeOwnScroll).toBe(false);
  expect(before.historyOwnScroll).toBe(false);
  expect(before.contentScrollable).toBe(false);
  expect(before.bodyScrollable).toBe(true);

  await page.evaluate(() => {
    const body = document.querySelector(".transfers-body") as HTMLElement;
    body.scrollTop = 180;
  });
  await page.waitForTimeout(150);
  const after = await geometry();
  // The bar stays exactly where it was; the cards below it move together.
  expect(after.toolbarTop).toBe(before.toolbarTop);
  expect(after.toolbarBottom).toBe(before.toolbarBottom);
  expect(after.bodyScrollTop).toBeGreaterThan(0);
  expect(after.activeTop).toBeLessThan(before.activeTop);
  expect(after.historyTop).toBeLessThan(before.historyTop);
  expect(failures).toEqual([]);
});

/** History, devices and AI keep their own bars and scroll the region below. */
test("the history, devices and AI bars stay fixed over their scroll regions", async ({ page }) => {
  const cases: Array<{ label: string; bar: string; scroller: string }> = [
    { label: T("剪贴板历史", "Clipboard History"), bar: ".history-frame > .history-toolbar", scroller: ".history-list" },
    { label: T("设备", "Devices"), bar: ".device-toolbar", scroller: ".device-body" },
    { label: T("AI 配置", "AI config"), bar: ".ai-page > .page-tabs", scroller: ".ai-page > .page-col" },
  ];
  for (const item of cases) {
    const failures = await open(page, 1024, 600);
    await page.getByRole("button", { name: item.label, exact: true }).click();
    await page.waitForTimeout(200);
    const before = await page.evaluate(({ bar, scroller }) => {
      const content = document.querySelector(".content") as HTMLElement;
      const barEl = document.querySelector(bar) as HTMLElement;
      const scrollEl = document.querySelector(scroller) as HTMLElement;
      return {
        barTop: Math.round(barEl.getBoundingClientRect().top),
        contentScrollable: content.scrollHeight > content.clientHeight + 1,
        scrollerScrollable: scrollEl.scrollHeight > scrollEl.clientHeight + 1,
      };
    }, item);
    expect(before.contentScrollable, `${item.label}: the page still scrolls instead`).toBe(false);
    expect(before.scrollerScrollable, `${item.label}: nothing below the bar scrolls`).toBe(true);
    await page.evaluate((scroller) => {
      const scrollEl = document.querySelector(scroller) as HTMLElement;
      scrollEl.scrollTop = 160;
    }, item.scroller);
    await page.waitForTimeout(150);
    const after = await page.evaluate((bar) =>
      Math.round((document.querySelector(bar) as HTMLElement).getBoundingClientRect().top), item.bar);
    expect(after, `${item.label}: the bar scrolled away`).toBe(before.barTop);
    expect(failures).toEqual([]);
  }
});

/** The AI configuration lists start at the card's edge, not 190px into it.
 *
 * `.setting-block` carries the settings page's label-column indent; these cards
 * have no label/control row above their filter or list, so that indent showed
 * up as an empty left half and a filter box pushed to the right. */
test("the AI configuration lists start at the card's edge", async ({ page }) => {
  const failures = await open(page, 1024, 600);
  await page.getByRole("button", { name: T("AI 配置", "AI config"), exact: true }).click();
  await page.getByRole("tab", { name: T("本机配置", "Local config"), exact: true }).click();
  await page.getByRole("button", { name: T("读取本机配置", "Read local config"), exact: true }).click();
  await expect(page.locator(".ai-filter")).toBeVisible();
  const geometry = await page.evaluate(() => {
    const card = document.querySelector(".settings-section")!;
    const cardLeft = card.getBoundingClientRect().left;
    const box = (selector: string) => {
      const el = document.querySelector(selector);
      if (!el) return null;
      const r = el.getBoundingClientRect();
      return { left: Math.round(r.left - cardLeft), width: Math.round(r.width) };
    };
    return { filter: box(".ai-filter"), list: box(".ai-local-list") };
  });
  expect(geometry.filter, "no filter on the local config card").not.toBeNull();
  expect(geometry.filter!.left, "the filter box is indented from the card").toBeLessThan(40);
  expect(geometry.list, "no list on the local config card").not.toBeNull();
  expect(geometry.list!.left, "the list is indented from the card").toBeLessThan(40);
  await page.screenshot({ path: `test-results/${LANGUAGE}/ai-local-1024x600.png` });
  expect(failures).toEqual([]);
});

/** The version note is one sentence; the update action lives in the row menu.
 *
 * The inline button made the one mismatched row taller than every neighbour and
 * put an action at the right edge of a line about text. */
test("the history pager is a slim footer, not a panel", async ({ page }) => {
  const failures = await open(page, 1024, 600);
  await page.getByRole("button", { name: T("剪贴板历史", "Clipboard History"), exact: true }).click();
  const pager = page.locator(".pagination");
  await expect(pager).toBeVisible();
  const box = await pager.evaluate((el) => {
    const r = el.getBoundingClientRect();
    return { height: Math.round(r.height), bottom: Math.round(r.bottom), viewport: window.innerHeight };
  });
  // 18px of air above and below a 36px line made a 72px footer that read as a
  // panel over the end of the list.
  expect(box.height, "the pager is a thick panel").toBeLessThanOrEqual(52);
  expect(box.bottom).toBeLessThanOrEqual(box.viewport);
  expect(failures).toEqual([]);
});

test("an outgoing bubble's row has no square background behind it", async ({ page }) => {
  const failures = await open(page, 1024, 600);
  await page.getByRole("button", { name: T("附近聊天", "Nearby Chat"), exact: true }).click();
  const row = page.locator(".chat-message.outgoing").first();
  await expect(row).toBeVisible();
  const paint = await row.evaluate((el) => {
    const bubble = el.querySelector(".chat-bubble")!;
    return {
      rowBackground: getComputedStyle(el).backgroundColor,
      bubbleBackground: getComputedStyle(bubble).backgroundColor,
      radius: getComputedStyle(bubble).borderTopLeftRadius,
    };
  });
  expect(paint.rowBackground).toBe("rgba(0, 0, 0, 0)");
  expect(paint.bubbleBackground).not.toBe("rgba(0, 0, 0, 0)");
  expect(paint.radius).not.toBe("0px");
  expect(failures).toEqual([]);
});

test("an old build is a badge on the chip line and its action is in the row menu", async ({ page }) => {
  const devices = {
    items: [{
      id: "3a91f0c4-77b2-4d5e-8f01-6b2c9d4e7a30",
      name: "Kais-MacBook",
      note: "",
      paired: true,
      connection_state: "online",
      pairing_status: "paired",
      pairing_code: null,
      sas: null,
      version: "1.3.9",
      update_available: true,
      update_cached: true,
      update_fetchable: false,
    }],
  };
  const failures = await open(page, 1280, 760, {
    list_devices: devices,
    offer_device_update: { sent: true, reason: "accepted" },
  });
  await page.getByRole("button", { name: T("设备", "Devices"), exact: true }).click();
  const row = page.locator(".device-row").filter({ hasText: "Kais-MacBook" });
  // One short badge instead of a sentence under the row; the explanation is in
  // its tooltip, and it rides the same chip line as the device state.
  const badge = row.locator(".channel--version-old");
  await expect(badge).toBeVisible();
  await expect(badge).toHaveText(T("旧版本", "Old version"));
  await expect(badge).toHaveAttribute("title", /Version mismatch|版本不一致/);
  await expect(row.locator(".device-version-note"), "the version sentence is still drawn below").toHaveCount(0);
  expect(await badge.evaluate((el) => Boolean(el.closest(".device-channels"))), "the badge left the chip line").toBe(true);
  const badgeHeight = await badge.evaluate((el) => Math.round(el.getBoundingClientRect().height));
  expect(badgeHeight, "the version badge is taller than a chip").toBeLessThan(30);

  await row.click({ button: "right" });
  await expect(page.locator(".context-menu-item").filter({ hasText: T("发送更新", "Send update") }))
    .toBeVisible();
  await page.locator(".context-menu-item").filter({ hasText: T("发送更新", "Send update") }).click();
  // Only the answer to the offer still needs a line below the row.
  const note = row.locator(".device-update-note");
  await expect(note).toBeVisible();
  await expect(note).toContainText(T("已把更新发送给", "Sending the update to"));
  await expect(badge).toHaveText(T("旧版本", "Old version"));
  const noteHeight = await note.evaluate((el) => Math.round(el.getBoundingClientRect().height));
  expect(noteHeight, "the update answer wraps to more than one line").toBeLessThan(30);
  await page.screenshot({ path: `test-results/${LANGUAGE}/device-version-badge-1280x760.png` });
  expect(failures).toEqual([]);
});

/** A chat bubble owns its actions and uses the pane it was given.
 *
 * The copy button used to be a grid row of its own under the text: every bubble
 * grew one icon taller, the icon sat at the bubble's left edge, and the bubble's
 * maximum width was spent on a line that held one control.  The modern bubble
 * puts the time, the delivery word and the actions on one quiet foot line.
 */
test("chat bubbles keep their actions inside and use the pane's width", async ({ page }) => {
  const failures = await open(page, 1024, 600);
  await page.getByRole("button", { name: T("附近聊天", "Nearby Chat"), exact: true }).click();
  await expect(page.locator(".chat-composer")).toBeVisible();
  await page.waitForTimeout(300);
  const copies = await page.locator(".chat-copy").count();
  expect(copies, "the transcript has no copy action to measure").toBeGreaterThan(0);
  await expect(page.locator(".chat-bubble .chat-copy")).toHaveCount(copies);
  await expect(page.locator(".chat-message > .chat-copy, .chat-message > .chat-resend")).toHaveCount(0);

  const geometry = await page.evaluate(() => {
    const pane = document.querySelector(".chat-conversation")!.getBoundingClientRect();
    const bubbles = [...document.querySelectorAll(".chat-message .chat-bubble")] as HTMLElement[];
    const widest = Math.max(...bubbles.map((bubble) => bubble.getBoundingClientRect().width));
    const composer = document.querySelector(".chat-composer")!.getBoundingClientRect();
    const message = document.querySelector(".chat-message") as HTMLElement;
    const bubble = message.querySelector(".chat-bubble") as HTMLElement;
    const copy = bubble.querySelector(".chat-copy") as HTMLElement | null;
    return {
      widest: Math.round(widest),
      pane: Math.round(pane.width),
      composerBottom: Math.round(composer.bottom),
      viewport: window.innerHeight,
      copyInsideBubble: !copy || copy.getBoundingClientRect().bottom <= bubble.getBoundingClientRect().bottom + 1,
    };
  });
  // A long message runs to the bubble width the pane allows rather than stopping
  // at the old column the copy row left behind.
  expect(geometry.widest / geometry.pane).toBeGreaterThan(0.55);
  expect(geometry.copyInsideBubble).toBe(true);
  expect(geometry.composerBottom).toBeLessThanOrEqual(geometry.viewport);
  await page.locator(".chat-message").first().hover();
  await page.waitForTimeout(150);
  await page.screenshot({ path: `test-results/${LANGUAGE}/chat-modern-1024x600.png` });
  expect(failures).toEqual([]);
});

/** A clipboard row's kind is one of its badges, not a line of its own. */
test("a clip's kind rides on the metadata line", async ({ page }) => {
  const failures = await open(page, 1024, 600);
  await page.getByRole("button", { name: T("剪贴板历史", "Clipboard History"), exact: true }).click();
  const row = page.locator(".history-row").first();
  await expect(row).toBeVisible();
  // No standalone kind line between the preview and the badges; the kind moved
  // into the badges' row with the source app, the route and the paste count.
  await expect(row.locator(".history-content > .note")).toHaveCount(0);
  const kind = await row.locator(".history-meta .badge").first().innerText();
  expect(kind.trim().length).toBeGreaterThan(0);
  const line = await row.locator(".history-meta").evaluate((el) => {
    const preview = (el.closest(".history-content")!.querySelector("p") as HTMLElement).getBoundingClientRect();
    return { metaTop: Math.round(el.getBoundingClientRect().top), previewBottom: Math.round(preview.bottom) };
  });
  expect(line.metaTop).toBeGreaterThanOrEqual(line.previewBottom - 2);
  await page.screenshot({ path: `test-results/${LANGUAGE}/history-kind-badge-1024x600.png` });
  expect(failures).toEqual([]);
});

test("chat is a top bar over one full-width conversation", async ({ page }) => {
  const failures = await open(page, 1024, 600);
  await page.getByRole("button", { name: T("附近聊天", "Nearby Chat"), exact: true }).click();
  await expect(page.locator(".chat-composer")).toBeVisible();
  const box = await page.evaluate(() => {
    const bar = document.querySelector(".chat-sessions")!.getBoundingClientRect();
    const pane = document.querySelector(".chat-conversation")!.getBoundingClientRect();
    const content = document.querySelector(".content")!.getBoundingClientRect();
    return {
      barBottom: Math.round(bar.bottom),
      paneTop: Math.round(pane.top),
      paneWidth: Math.round(pane.width),
      contentWidth: Math.round(content.width),
      composerBottom: Math.round(document.querySelector(".chat-composer")!.getBoundingClientRect().bottom),
      viewport: window.innerHeight,
    };
  });
  // The session bar is above the conversation, not beside it, and the
  // conversation takes the width the old rail used to keep for itself.
  expect(box.barBottom).toBeLessThanOrEqual(box.paneTop);
  expect(box.paneWidth / box.contentWidth).toBeGreaterThan(0.9);
  expect(box.composerBottom).toBeLessThanOrEqual(box.viewport);
  await page.screenshot({ path: `test-results/${LANGUAGE}/chat-topbar-1024x600.png` });
  expect(failures).toEqual([]);
});

test("the companion toolbar switches between its cards", async ({ page }) => {
  const failures = await open(page, 1024, 600);
  await page.getByRole("button", { name: T("跨网手机伴侣", "Phone companion"), exact: true }).first().click();
  const tabs = page.locator(".companion-tabs button");
  await expect(tabs).toHaveCount(2);
  await expect(page.locator(".companion-card--local")).toBeVisible();
  await expect(page.locator(".companion-card--remote")).toBeHidden();
  await tabs.nth(1).click();
  await expect(page.locator(".companion-card--remote")).toBeVisible();
  await expect(page.locator(".companion-card--local")).toBeHidden();
  // The bar is above the card it switches.
  const geometry = await page.evaluate(() => {
    const bar = document.querySelector(".companion-toolbar")!.getBoundingClientRect();
    const panel = document.querySelector(".companion-panel")!.getBoundingClientRect();
    return { barBottom: Math.round(bar.bottom), panelTop: Math.round(panel.top) };
  });
  expect(geometry.barBottom).toBeLessThanOrEqual(geometry.panelTop);
  await page.screenshot({ path: `test-results/${LANGUAGE}/companion-toolbar-1024x600.png` });
  expect(failures).toEqual([]);
});

test("device discovery diagnostics open in a dialog", async ({ page }) => {
  const failures = await open(page, 1024, 600);
  await page.getByRole("button", { name: T("设备", "Devices"), exact: true }).click();
  await page.getByRole("button", { name: T("发现诊断", "Discovery diagnostics"), exact: true }).click();
  await expect(page.locator('[aria-labelledby="discovery-diag-title"]')).toBeVisible();
  // The report is not also a block on the page behind it.
  await expect(page.locator(".discovery-diag")).toHaveCount(0);
  await page.screenshot({ path: `test-results/${LANGUAGE}/discovery-dialog-1024x600.png` });
  await page.locator('[aria-labelledby="discovery-diag-title"]')
    .getByRole("button", { name: T("关闭", "Close"), exact: true }).last().click();
  await expect(page.locator('[aria-labelledby="discovery-diag-title"]')).toBeHidden();
  expect(failures).toEqual([]);
});

test("a favourite reorders from its grip", async ({ page }) => {
  const failures = await open(page, 1024, 600);
  await page.getByRole("button", { name: T("收藏库", "Favorites"), exact: true }).click();
  const grip = page.locator(".drag-handle").first();
  const target = page.locator(".favorite-row").nth(1);
  await expect(grip).toBeVisible();
  const from = (await grip.boundingBox())!;
  const to = (await target.boundingBox())!;
  // Pointer drag, not HTML5 drag: Tauri's native drop target is on, and the
  // webview does not deliver HTML5 drag events while it is.
  await page.mouse.move(from.x + from.width / 2, from.y + from.height / 2);
  await page.mouse.down();
  await page.mouse.move(to.x + to.width / 2, to.y + to.height / 2, { steps: 12 });
  await page.mouse.up();
  await page.waitForTimeout(300);
  const calls = await page.evaluate(() => (window as unknown as {
    __PREVIEW_CALLS__: Array<{ cmd: string; args: { favoriteIds?: string[] } }>;
  }).__PREVIEW_CALLS__.filter((call) => call.cmd === "reorder_favorites"));
  expect(calls).toHaveLength(1);
  expect(calls[0].args.favoriteIds).toBeTruthy();
  expect(failures).toEqual([]);
});

test("an empty chat hides its empty session bar", async ({ page }) => {
  const failures = await open(page, 1024, 600, {
    list_chat_sessions: { sessions: [], muted: [] },
    list_chat_devices: { devices: [] },
    companion_status: { ...(fixtures.companion_status as Record<string, unknown>), running: false },
  });
  await page.getByRole("button", { name: T("附近聊天", "Nearby Chat"), exact: true }).click();
  await expect(page.locator(".chat-welcome")).toBeVisible();
  await expect(page.locator(".chat-welcome")).toContainText(T("暂无聊天会话", "No chats yet"));
  await expect(page.locator(".chat-welcome summary")).toContainText(T("发起新对话", "Start a new chat"));
  // A bar with only its own heading on it is worse than no bar: the empty state
  // carries the one action there is.
  await expect(page.locator(".chat-sessions")).toHaveCount(0);
  await page.screenshot({ path: `test-results/${LANGUAGE}/chat-empty-1024x600.png` });
  expect(failures).toEqual([]);
});

test("the new-chat menu closes when the reader clicks away", async ({ page }) => {
  const failures = await open(page, 1024, 600);
  await page.getByRole("button", { name: T("附近聊天", "Nearby Chat"), exact: true }).click();
  const summary = page.locator(".chat-sessions summary");
  await summary.click();
  await expect(page.locator(".chat-sessions .chat-new-menu")).toBeVisible();
  await page.locator(".chat-messages").click({ position: { x: 20, y: 20 } });
  await expect(page.locator(".chat-sessions .chat-new-menu")).toBeHidden();
  expect(failures).toEqual([]);
});

test("closing a conversation does not reopen it on the next poll", async ({ page }) => {
  const failures = await open(page, 1024, 600);
  await page.getByRole("button", { name: T("附近聊天", "Nearby Chat"), exact: true }).click();
  await expect(page.locator(".chat-conversation")).toBeVisible();
  await page.locator('.chat-peer-head [aria-label="' + T("关闭会话", "Close chat") + '"]').click();
  await expect(page.locator(".chat-conversation")).toHaveCount(0);
  // The page polls every 1.5s; the closed pane used to come back on that tick.
  await page.waitForTimeout(2200);
  await expect(page.locator(".chat-conversation")).toHaveCount(0);
  expect(failures).toEqual([]);
});

/* ── Polish pass (1.4.x follow-up): the layout fixes below each carry the
 * real-window measurement they exist to hold, at 1024×600 unless a case says
 * otherwise.  They are the regression half of the audit's P1 list. */

test("the AI tools save row rides the tab bar and stays on screen", async ({ page }) => {
  const failures = await open(page, 1024, 600);
  await page.getByRole("button", { name: T("AI 配置", "AI config"), exact: true }).click();
  const save = page.locator(".ai-savebar").getByRole("button", { name: T("保存 AI 配置", "Save AI config") });
  await expect(save).toBeVisible();
  // It is not inside the scrolling column any more.
  await expect(page.locator(".ai-page > .page-col").getByRole("button", { name: T("保存 AI 配置", "Save AI config") })).toHaveCount(0);
  await expect(page.locator(".ai-page > .page-tabs .ai-savebar")).toBeVisible();
  await page.screenshot({ path: `test-results/${LANGUAGE}/ai-tools-1024x600.png` });

  const box = await page.evaluate(() => {
    const r = (sel: string) => {
      const el = document.querySelector(sel) as HTMLElement | null;
      if (!el) return null;
      const b = el.getBoundingClientRect();
      return { top: Math.round(b.top), bottom: Math.round(b.bottom), left: Math.round(b.left), right: Math.round(b.right) };
    };
    const col = document.querySelector(".ai-page > .page-col") as HTMLElement;
    return {
      savebar: r(".ai-savebar"),
      footerTop: Math.round((document.querySelector(".bottom-status") as HTMLElement).getBoundingClientRect().top),
      col: { scrollHeight: col.scrollHeight, clientHeight: col.clientHeight, scrollTop: col.scrollTop, bottom: Math.round(col.getBoundingClientRect().bottom) },
    };
  });
  expect(box.savebar, "no save bar").not.toBeNull();
  expect(box.savebar!.top).toBeGreaterThan(100);
  expect(box.savebar!.bottom).toBeLessThan(box.footerTop);
  // The form is longer than the window at 1024×600, which is why the button
  // cannot live at its foot.
  expect(box.col.scrollHeight).toBeGreaterThan(box.col.clientHeight);

  // Ticking a tool says so where the save button is.
  await page.getByRole("checkbox", { name: "Codex", exact: true }).check();
  await expect(page.locator(".ai-savebar")).toContainText(T("有未保存的更改", "Unsaved changes"));
  await expect(save).toBeVisible();
  // Scrolling the form to its end does not take the button with it.
  await page.evaluate(() => { (document.querySelector(".ai-page > .page-col") as HTMLElement).scrollTop = 9999; });
  await page.waitForTimeout(250);
  const after = await page.evaluate(() => {
    const bar = document.querySelector(".ai-savebar")!.getBoundingClientRect();
    const btn = [...document.querySelectorAll(".ai-savebar button")].find((b) => (b.textContent || "").includes("保存 AI 配置"))!.getBoundingClientRect();
    return { barTop: Math.round(bar.top), btnTop: Math.round(btn.top), btnBottom: Math.round(btn.bottom), viewport: window.innerHeight };
  });
  expect(after.barTop).toBe(box.savebar!.top);
  expect(after.btnBottom).toBeLessThan(after.viewport);
  await page.screenshot({ path: `test-results/${LANGUAGE}/ai-save-bar-1024x600.png` });
  expect(failures).toEqual([]);
});

test("the companion toolbar and tabs hold while the relay form scrolls", async ({ page }) => {
  const failures = await open(page, 1024, 600);
  await page.getByRole("button", { name: T("跨网手机伴侣", "Phone companion"), exact: true }).first().click();
  await page.waitForTimeout(300);
  await page.screenshot({ path: `test-results/${LANGUAGE}/companion-local-1024x600.png` });
  const localGeometry = () => page.evaluate(() => {
    const toolbar = document.querySelector(".companion-toolbar")!.getBoundingClientRect();
    const tabs = document.querySelector(".companion-tabs")!.getBoundingClientRect();
    const panel = document.querySelector(".companion-panel") as HTMLElement;
    return {
      toolbarTop: Math.round(toolbar.top),
      toolbarBottom: Math.round(toolbar.bottom),
      tabsTop: Math.round(tabs.top),
      panelScrollTop: Math.round(panel.scrollTop),
      panelScrollable: panel.scrollHeight > panel.clientHeight + 1,
    };
  });
  // The local tab is a little taller than the window too at 1024×600; its
  // 28px of scroll must not carry the toolbar or the tabs away either.
  const localBefore = await localGeometry();
  expect(localBefore.panelScrollable, "the local card does not scroll on its own").toBe(true);
  await page.evaluate(() => { const p = document.querySelector(".companion-panel") as HTMLElement; p.scrollTop = p.scrollHeight; });
  await page.waitForTimeout(250);
  const localAfter = await localGeometry();
  expect(localAfter.panelScrollTop).toBeGreaterThan(0);
  expect(localAfter.toolbarTop).toBe(localBefore.toolbarTop);
  expect(localAfter.tabsTop).toBe(localBefore.tabsTop);
  expect(localAfter.toolbarBottom).toBeLessThan(560);
  await page.evaluate(() => { const p = document.querySelector(".companion-panel") as HTMLElement; p.scrollTop = 0; });
  await page.locator(".companion-tabs button").nth(1).click();
  await expect(page.locator(".companion-card--remote")).toBeVisible();
  const geometry = () => page.evaluate(() => {
    const r = (sel: string) => {
      const el = document.querySelector(sel) as HTMLElement | null;
      if (!el) return null;
      const b = el.getBoundingClientRect();
      return { top: Math.round(b.top), bottom: Math.round(b.bottom) };
    };
    const panel = document.querySelector(".companion-panel") as HTMLElement;
    const content = document.querySelector(".content") as HTMLElement;
    return {
      toolbar: r(".companion-toolbar"),
      tabs: r(".companion-tabs"),
      panel: r(".companion-panel"),
      panelScrollTop: Math.round(panel.scrollTop),
      panelScrollable: panel.scrollHeight > panel.clientHeight + 1,
      contentScrollable: content.scrollHeight > content.clientHeight + 1,
      footerTop: Math.round((document.querySelector(".bottom-status") as HTMLElement).getBoundingClientRect().top),
    };
  });
  const before = await geometry();
  expect(before.contentScrollable, "the whole page still scrolls instead").toBe(false);
  expect(before.panelScrollable, "the relay form does not scroll on its own").toBe(true);
  await page.evaluate(() => { const p = document.querySelector(".companion-panel") as HTMLElement; p.scrollTop = p.scrollHeight; });
  await page.waitForTimeout(250);
  const after = await geometry();
  expect(after.panelScrollTop).toBeGreaterThan(0);
  expect(after.toolbar!.top, "the toolbar scrolled away").toBe(before.toolbar!.top);
  expect(after.tabs!.top, "the tabs scrolled away").toBe(before.tabs!.top);
  // Both the power button's bar and the switch are fully in the window.
  expect(after.toolbar!.top).toBeGreaterThanOrEqual(100);
  expect(after.toolbar!.bottom).toBeLessThanOrEqual(after.footerTop);
  await expect(page.locator(".companion-tabs button").nth(1)).toBeVisible();
  await page.screenshot({ path: `test-results/${LANGUAGE}/companion-remote-scrolled-1024x600.png` });
  expect(failures).toEqual([]);
});

test("the internet pairing header stays put while the peer list scrolls", async ({ page }) => {
  const failures = await open(page, 1024, 600);
  await page.locator(".sidebar").getByRole("button", { name: T("互联网同步", "Internet sync"), exact: true }).click();
  await page.waitForTimeout(400);
  const geometry = () => page.evaluate(() => {
    const inner = document.querySelector(".internet-page-inner") as HTMLElement;
    const head = document.querySelector(".internet-head") as HTMLElement;
    const content = document.querySelector(".content") as HTMLElement;
    return {
      headTop: Math.round(head.getBoundingClientRect().top),
      headBottom: Math.round(head.getBoundingClientRect().bottom),
      innerTop: Math.round(inner.getBoundingClientRect().top),
      innerScrollTop: Math.round(inner.scrollTop),
      innerScrollable: inner.scrollHeight > inner.clientHeight + 1,
      contentScrollable: content.scrollHeight > content.clientHeight + 1,
    };
  });
  const before = await geometry();
  expect(before.contentScrollable, "the whole page still scrolls instead").toBe(false);
  expect(before.innerScrollable, "the peers below do not scroll").toBe(true);
  await page.evaluate(() => { const inner = document.querySelector(".internet-page-inner") as HTMLElement; inner.scrollTop = inner.scrollHeight; });
  await page.waitForTimeout(250);
  const after = await geometry();
  expect(after.innerScrollTop).toBeGreaterThan(0);
  // Sticky against the scroll region, not carried off the top with the card.
  expect(after.headTop, "the pairing header scrolled away").toBeGreaterThanOrEqual(after.innerTop - 2);
  expect(after.headTop, "the header floats below a strip of scrolled content").toBeLessThanOrEqual(after.innerTop + 6);
  expect(after.headBottom).toBeLessThan(560);
  await page.screenshot({ path: `test-results/${LANGUAGE}/internet-scrolled-1024x600.png` });
  expect(failures).toEqual([]);
});

test("the chat session bar shows full names, aligns its new-chat control and counts hidden chats", async ({ page }) => {
  const failures = await open(page, 1024, 600);
  await page.getByRole("button", { name: T("附近聊天", "Nearby Chat"), exact: true }).click();
  await page.waitForTimeout(400);
  const base = await page.evaluate(() => {
    const strip = document.querySelector(".chat-session-strip") as HTMLElement;
    const rows = [...document.querySelectorAll(".chat-session")] as HTMLElement[];
    const summary = document.querySelector(".chat-bar-actions .chat-new-chat summary") as HTMLElement;
    const first = rows[0].getBoundingClientRect();
    // Pills share a row; the second *row* is the second distinct top edge.
    const rowTops = [...new Set(rows.map((row) => Math.round(row.getBoundingClientRect().top)))].sort((a, b) => a - b);
    const button = summary.getBoundingClientRect();
    const names = [...document.querySelectorAll(".chat-session strong")].map((el) => {
      const node = el as HTMLElement;
      return { text: node.textContent?.trim(), client: node.clientWidth, scroll: node.scrollWidth, maxWidth: getComputedStyle(node).maxWidth };
    });
    return {
      strip: { scrollHeight: strip.scrollHeight, clientHeight: strip.clientHeight, top: Math.round(strip.getBoundingClientRect().top), bottom: Math.round(strip.getBoundingClientRect().bottom) },
      rows: rows.map((row) => { const b = row.getBoundingClientRect(); return { top: Math.round(b.top), bottom: Math.round(b.bottom) }; }),
      button: { top: Math.round(button.top), bottom: Math.round(button.bottom), center: Math.round((button.top + button.bottom) / 2) },
      firstCenter: Math.round((first.top + first.bottom) / 2),
      secondRowTop: rowTops[1] ?? null,
      lastRowBottom: Math.round(rows[rows.length - 1].getBoundingClientRect().bottom),
      names,
      toggle: document.querySelectorAll(".chat-session-toggle").length,
      composerResize: getComputedStyle(document.querySelector(".chat-composer textarea")!).resize,
    };
  });
  // Nothing hidden in the default four-session strip: two rows fit inside 84px.
  expect(base.strip.scrollHeight, "the default strip still overflows its 84px window").toBeLessThanOrEqual(base.strip.clientHeight + 1);
  expect(base.toggle, "an overflow control appeared when nothing overflows").toBe(0);
  expect(base.lastRowBottom).toBeLessThanOrEqual(base.strip.bottom + 1);
  // Names up to 320px, and the fixture's long name is not clipped at 190px.
  expect(base.names.every((name) => name.maxWidth === "320px")).toBe(true);
  expect(base.names.every((name) => name.scroll <= name.client + 1), "a session name is still clipped").toBe(true);
  // 发起新对话 sits on the first row's line, not in the gap between two rows.
  expect(Math.abs(base.button.center - base.firstCenter), "the new-chat button straddles two rows").toBeLessThanOrEqual(6);
  expect(base.button.top).toBeGreaterThanOrEqual(base.rows[0].top - 2);
  expect(base.button.bottom).toBeLessThanOrEqual(base.rows[0].bottom + 2);
  expect(base.secondRowTop).not.toBeNull();
  expect(base.button.bottom).toBeLessThanOrEqual(base.secondRowTop! + 1);
  expect(base.composerResize, "the composer still shows its native resize grip").toBe("none");

  // Seven conversations: the strip keeps two rows, says how many it hides, and
  // unfolds them on demand.
  const sessions = (fixtures.list_chat_sessions as { sessions: unknown[] }).sessions;
  const many = [
    ...sessions,
    ...["设计部的 iMac（前台那台）", "家里的 Windows 台式机", "会议室公用电脑", "测试机（Linux）"].map((name, index) => ({
      ...(sessions[0] as Record<string, unknown>), session_id: `cs-extra-${index}`, peer_name: name, unread: 0,
    })),
  ];
  expect(failures).toEqual([]);
  await open(page, 1024, 600, { list_chat_sessions: { ...(fixtures.list_chat_sessions as object), sessions: many } });
  await page.getByRole("button", { name: T("附近聊天", "Nearby Chat"), exact: true }).click();
  await page.waitForTimeout(500);
  const toggle = page.locator(".chat-session-toggle");
  await expect(toggle).toBeVisible();
  await expect(toggle).toHaveAttribute("aria-expanded", "false");
  await expect(toggle).toContainText(/还有 \d+ 个会话/);
  const hiddenCount = Number((await toggle.innerText()).match(/\d+/)?.[0] || 0);
  expect(hiddenCount).toBeGreaterThan(0);
  const collapsed = await page.evaluate(() => {
    const strip = document.querySelector(".chat-session-strip") as HTMLElement;
    const rows = [...document.querySelectorAll(".chat-session")] as HTMLElement[];
    return { stripBottom: Math.round(strip.getBoundingClientRect().bottom), rowsBelow: rows.filter((row) => row.getBoundingClientRect().bottom > strip.getBoundingClientRect().bottom + 1).length };
  });
  expect(collapsed.rowsBelow).toBe(hiddenCount);
  await page.screenshot({ path: `test-results/${LANGUAGE}/chat-session-overflow-1024x600.png` });

  await toggle.click();
  await page.waitForTimeout(300);
  await expect(page.locator(".chat-session-strip--expanded")).toHaveCount(1);
  await expect(toggle).toHaveAttribute("aria-expanded", "true");
  await expect(toggle).toHaveText(T("收起会话", "Collapse chats"));
  const expanded = await page.evaluate(() => {
    const strip = document.querySelector(".chat-session-strip") as HTMLElement;
    const rows = [...document.querySelectorAll(".chat-session")] as HTMLElement[];
    return { stripBottom: Math.round(strip.getBoundingClientRect().bottom), rowsOutside: rows.filter((row) => row.getBoundingClientRect().bottom > strip.getBoundingClientRect().bottom + 1).length };
  });
  expect(expanded.rowsOutside, "the expanded strip still hides rows").toBe(0);
  await page.screenshot({ path: `test-results/${LANGUAGE}/chat-session-expanded-1024x600.png` });
  await toggle.click();
  await page.waitForTimeout(250);
  await expect(page.locator(".chat-session-strip--expanded")).toHaveCount(0);
  await expect(toggle).toContainText(/还有 \d+ 个会话/);
});

test("the favourites pager is a fixed slim footer and the group row stays compact", async ({ page }) => {
  const base = JSON.parse(JSON.stringify(fixtures.list_favorites)) as {
    items: Array<Record<string, unknown>>; groups: string[];
  };
  const groups = ["工作", "私人", "临时", "客户项目资料（2026 年第三季度）", "常用命令与脚本", "服务器与账号", "学习笔记", "其他"];
  const fav = {
    ...base,
    items: Array.from({ length: 35 }, (_, index) => ({ ...base.items[index % base.items.length], id: `fx-${index}`, position: index })),
    groups,
    group_counts: Object.fromEntries(groups.map((group, index) => [group, index === 0 ? 4 : index === 1 ? 1 : 0])),
    total: 35,
    library_total: 35,
  };
  const failures = await open(page, 1024, 600, { list_favorites: fav });
  await page.getByRole("button", { name: T("收藏库", "Favorites"), exact: true }).click();
  await page.waitForTimeout(300);
  // The footer is the page's, outside the scrolling list.
  await expect(page.locator(".favorites-list .pagination")).toHaveCount(0);
  const pager = page.locator(".favorites-view > .page-col > .pagination");
  await expect(pager).toBeVisible();
  await expect(pager).toContainText("1–30 / 35");
  const geometry = await page.evaluate(() => {
    const box = (sel: string) => {
      const el = document.querySelector(sel) as HTMLElement | null;
      if (!el) return null;
      const r = el.getBoundingClientRect();
      return { top: Math.round(r.top), bottom: Math.round(r.bottom), height: Math.round(r.height), left: Math.round(r.left), right: Math.round(r.right) };
    };
    const list = document.querySelector(".favorites-list") as HTMLElement;
    return {
      topbar: box(".favorites-topbar"),
      list: { ...box(".favorites-list"), scrollHeight: list.scrollHeight, clientHeight: list.clientHeight },
      pager: box(".favorites-view > .page-col > .pagination"),
      footerTop: Math.round((document.querySelector(".bottom-status") as HTMLElement).getBoundingClientRect().top),
      groupPills: [...document.querySelectorAll(".favorites-groupbar .group-line")].map((el) => Math.round(el.getBoundingClientRect().height)),
      groupbar: box(".favorites-groupbar"),
      docOverflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
    };
  });
  expect(geometry.pager, "no pager").not.toBeNull();
  expect(geometry.pager!.height, "the pager is a thick panel again").toBeLessThanOrEqual(52);
  expect(geometry.pager!.bottom).toBeLessThanOrEqual(geometry.footerTop);
  expect(geometry.list.bottom, "the list runs under the pager").toBeLessThanOrEqual(geometry.pager!.top + 1);
  // With eight groups the bar is two compact rows; the list keeps real height.
  expect(Math.max(...geometry.groupPills), "a group pill is still 38px tall").toBeLessThanOrEqual(32);
  expect(geometry.groupbar!.height, "the group bar is not bounded to two rows").toBeLessThanOrEqual(78);
  expect(geometry.topbar!.height, "the toolbar eats the list again").toBeLessThanOrEqual(165);
  expect(geometry.list.height, "the list is squeezed below two rows").toBeGreaterThanOrEqual(200);
  expect(geometry.docOverflow).toBe(0);

  // Scrolling the list to its last row does not move the footer.
  await page.evaluate(() => { const list = document.querySelector(".favorites-list") as HTMLElement; list.scrollTop = list.scrollHeight; });
  await page.waitForTimeout(200);
  const pagerAfter = await page.evaluate(() => {
    const r = (document.querySelector(".favorites-view > .page-col > .pagination") as HTMLElement).getBoundingClientRect();
    return { top: Math.round(r.top), bottom: Math.round(r.bottom) };
  });
  expect(pagerAfter).toEqual({ top: geometry.pager!.top, bottom: geometry.pager!.bottom });
  await page.screenshot({ path: `test-results/${LANGUAGE}/favorites-footer-1024x600.png` });
  // The fixed footer is also the way to the second page.
  await pager.getByRole("button", { name: T("收藏下一页", "Favorites next page"), exact: true }).click();
  await expect(pager).toContainText("31–35 / 35");
  await expect(pager.getByRole("button", { name: T("收藏下一页", "Favorites next page"), exact: true })).toBeDisabled();
  await expect(pager.getByRole("button", { name: T("收藏上一页", "Favorites previous page"), exact: true })).toBeEnabled();

  // One page: no footer at all.  Empty: no "0 / 0".
  await open(page, 1024, 600);
  await page.getByRole("button", { name: T("收藏库", "Favorites"), exact: true }).click();
  await page.waitForTimeout(300);
  await page.screenshot({ path: `test-results/${LANGUAGE}/favorites-1024x600.png` });
  await expect(page.locator(".favorites-view .pagination")).toHaveCount(0);
  await expect(page.locator(".favorites-list .favorite-row").first()).toBeVisible();
  expect(failures).toEqual([]);
  await open(page, 1024, 600, {
    list_favorites: { items: [], total: 0, offset: 0, groups: [], group_counts: {}, library_total: 0, session_id: "s-1", seq: 42 },
  });
  await page.getByRole("button", { name: T("收藏库", "Favorites"), exact: true }).click();
  await expect(page.locator(".favorites-list .empty")).toBeVisible();
  await expect(page.locator(".favorites-view .pagination")).toHaveCount(0);
  await expect(page.locator(".favorites-view")).not.toContainText("0 / 0");
});

test("an empty history shows no 0 / 0 pager", async ({ page }) => {
  const failures = await open(page, 1024, 600, { preview_history_count: -1 });
  await page.getByRole("button", { name: T("剪贴板历史", "Clipboard History"), exact: true }).click();
  await page.waitForTimeout(300);
  await expect(page.locator(".history-list .empty")).toBeVisible();
  await expect(page.locator(".history-frame > .pagination")).toHaveCount(0);
  await expect(page.locator(".history-frame")).not.toContainText("0 / 0");
  await page.screenshot({ path: `test-results/${LANGUAGE}/history-empty-1024x600.png` });
  expect(failures).toEqual([]);
});

test("a failed upload offers one retry, full-width guidance and a readable detail block", async ({ page }) => {
  const transfers = JSON.parse(JSON.stringify(fixtures.list_transfers));
  transfers.history.push({
    id: "t-9", filename: "项目资料备份（最终版）.zip", size: 2147483648, direction: "up", status: "failed",
    progress: 31, speed: 0, peer_id: "3a91f0c4-77b2-4d5e-8f01-6b2c9d4e7a30", timestamp: 1789300000,
    path: "C:\\Users\\sukai\\Downloads\\ClipSync\\项目资料备份（最终版）.zip", reason: "对端在传输中断开",
  });
  const failures = await open(page, 1024, 600, { list_transfers: transfers });
  await page.getByRole("button", { name: T("文件传输", "File transfers"), exact: true }).click();
  await page.evaluate(() => { const body = document.querySelector(".transfers-body") as HTMLElement; body.scrollTop = body.scrollHeight; });
  await page.waitForTimeout(300);
  await expect(page.locator(".transfer-history-stats")).toContainText("共 4 条");
  await expect(page.locator(".transfer-history-stats")).toContainText("2 成功");
  await expect(page.locator(".transfer-history-stats")).toContainText("2 失败");

  const failed = page.locator(".transfer-list--history .transfer-row").filter({ hasText: "项目资料备份" });
  const geometry = await failed.evaluate((row) => {
    const r = (el: Element | null) => {
      if (!el) return null;
      const b = el.getBoundingClientRect();
      return { top: Math.round(b.top), bottom: Math.round(b.bottom), left: Math.round(b.left), right: Math.round(b.right), width: Math.round(b.width), height: Math.round(b.height) };
    };
    return {
      row: r(row),
      guidance: r(row.querySelector(".transfer-guidance")),
      buttons: [...row.querySelectorAll("button")].map((b) => ({ text: (b.textContent || "").trim(), label: b.getAttribute("aria-label") })),
    };
  });
  // One retry entry: the labelled one in the guidance.  No second retry icon.
  expect(geometry.buttons.filter((b) => b.text === T("重新连接并重试", "Reconnect and retry"))).toHaveLength(1);
  expect(geometry.buttons.filter((b) => b.label === T("重试传输", "Retry transfer"))).toHaveLength(0);
  expect(geometry.guidance, "no guidance").not.toBeNull();
  expect(geometry.guidance!.width, "the guidance is not full width").toBeGreaterThanOrEqual(geometry.row.width - 60);
  expect(geometry.guidance!.height, "the guidance still wraps an orphan line").toBeLessThanOrEqual(26);
  expect(geometry.row.height, "the failed row grew into a tower").toBeLessThanOrEqual(130);
  await page.screenshot({ path: `test-results/${LANGUAGE}/transfers-failed-guidance-1024x600.png` });

  // 详情 is a full-width block under the row, not a 153px tower at its right edge.
  const down = page.locator(".transfer-list--history .transfer-row").filter({ hasText: "installer.dmg" });
  await down.getByRole("button", { name: T("详情", "Details") }).click();
  await page.waitForTimeout(250);
  const detail = await page.evaluate(() => {
    const row = [...document.querySelectorAll(".transfer-list--history .transfer-row")].find((el) => (el.textContent || "").includes("installer.dmg"))!;
    const box = (el: Element | null) => {
      if (!el) return null;
      const b = el.getBoundingClientRect();
      return { top: Math.round(b.top), left: Math.round(b.left), width: Math.round(b.width), height: Math.round(b.height) };
    };
    const body = document.querySelector(".transfers-body") as HTMLElement;
    return {
      row: box(row),
      detail: box(row.querySelector(".transfer-detail")),
      bodyOverflow: body.scrollWidth - body.clientWidth,
    };
  });
  expect(detail.detail, "no detail block").not.toBeNull();
  expect(detail.detail!.width, "the detail block is squeezed into a column").toBeGreaterThanOrEqual(detail.row!.width - 60);
  expect(detail.detail!.left).toBe(detail.row!.left);
  expect(detail.row!.height).toBeLessThan(320);
  expect(detail.bodyOverflow).toBe(0);
  await page.screenshot({ path: `test-results/${LANGUAGE}/transfers-failed-1024x600.png` });
  expect(failures).toEqual([]);
});

test("reconnect and retry waits for the peer link before asking for the retry", async ({ page }) => {
  const transfers = JSON.parse(JSON.stringify(fixtures.list_transfers));
  transfers.history.push({
    id: "t-9", filename: "项目资料备份（最终版）.zip", size: 2147483648, direction: "up", status: "failed",
    progress: 31, speed: 0, peer_id: "3a91f0c4-77b2-4d5e-8f01-6b2c9d4e7a30", timestamp: 1789300000,
    path: "C:\\Users\\sukai\\Downloads\\ClipSync\\项目资料备份（最终版）.zip", reason: "对端在传输中断开",
  });
  const failures = await open(page, 1024, 600, { list_transfers: transfers });
  // The reconnect answers when the dial is accepted, not when the link is up.
  // Make the peer report offline for one poll after connect_device and online
  // on the next, so a retry sent too early would be visible in the call order.
  await page.evaluate(() => {
    const tauri = (window as unknown as { __TAURI_INTERNALS__: { invoke: (cmd: string, args?: Record<string, unknown>) => Promise<unknown> } }).__TAURI_INTERNALS__;
    const real = tauri.invoke;
    let polls = 0;
    let dialled = false;
    tauri.invoke = async (cmd: string, args: Record<string, unknown> = {}) => {
      if (cmd === "connect_device") dialled = true;
      const result = await real(cmd, args);
      if (cmd === "list_devices" && dialled) {
        polls += 1;
        const pageResult = (result || {}) as { items?: Array<Record<string, unknown>> };
        return {
          ...pageResult,
          items: (pageResult.items || []).map((row) => String(row.id) === "3a91f0c4-77b2-4d5e-8f01-6b2c9d4e7a30"
            ? { ...row, connection_state: polls >= 2 ? "online" : "offline" } : row),
        };
      }
      return result;
    };
  });
  await page.getByRole("button", { name: T("文件传输", "File transfers"), exact: true }).click();
  await page.evaluate(() => { const body = document.querySelector(".transfers-body") as HTMLElement; body.scrollTop = body.scrollHeight; });
  await page.waitForTimeout(300);
  const failed = page.locator(".transfer-list--history .transfer-row").filter({ hasText: "项目资料备份" });
  await failed.getByRole("button", { name: T("重新连接并重试", "Reconnect and retry") }).click();
  await expect.poll(() => page.evaluate(() => {
    const calls = (window as unknown as { __PREVIEW_CALLS__: Array<{ cmd: string; args: Record<string, unknown> }> }).__PREVIEW_CALLS__;
    return calls.some((call) => call.cmd === "transfer_action" && call.args.action === "retry");
  }), { timeout: 6000 }).toBe(true);
  const order = await page.evaluate(() => {
    const calls = (window as unknown as { __PREVIEW_CALLS__: Array<{ cmd: string; args: Record<string, unknown> }> }).__PREVIEW_CALLS__;
    const connect = calls.findIndex((call) => call.cmd === "connect_device");
    const retry = calls.findIndex((call) => call.cmd === "transfer_action" && call.args.action === "retry");
    const polls = calls.slice(connect + 1, retry).filter((call) => call.cmd === "list_devices").length;
    return { connect, retry, polls, retryArgs: calls[retry]?.args };
  });
  expect(order.connect).toBeGreaterThanOrEqual(0);
  expect(order.retry).toBeGreaterThan(order.connect);
  expect(order.polls, "the retry was sent before the peer came up").toBeGreaterThanOrEqual(2);
  expect(order.retryArgs).toMatchObject({ action: "retry", transferId: "t-9" });
  expect(failures).toEqual([]);
});

test("the settings hint, folder picker and copy are fixed", async ({ page }) => {
  const failures = await open(page, 1024, 600);
  await page.getByRole("button", { name: T("设置", "Settings"), exact: true }).click();
  await page.waitForTimeout(250);
  await page.screenshot({ path: `test-results/${LANGUAGE}/settings-1024x600.png` });
  await page.evaluate(() => {
    const legend = [...document.querySelectorAll(".settings-section legend")].find((el) => (el.textContent || "").includes("启动与提示")) as HTMLElement | undefined;
    legend?.scrollIntoView({ block: "center" });
  });
  await page.waitForTimeout(250);
  const hintBox = await page.evaluate(() => {
    const row = [...document.querySelectorAll(".setting--check")].find((el) => (el.textContent || "").includes("启用动画")) as HTMLElement;
    const hint = row.querySelector(".setting-inline-note") as HTMLElement;
    const label = hint.parentElement as HTMLElement;
    const rowRect = row.getBoundingClientRect();
    const hintRect = hint.getBoundingClientRect();
    const labelRect = label.getBoundingClientRect();
    return {
      hintFromLeft: Math.round(hintRect.left - rowRect.left),
      hintFromLabel: Math.round(hintRect.left - labelRect.left),
      sameLine: Math.abs(Math.round(hintRect.top) - Math.round(labelRect.top)) < 8,
      hintText: hint.textContent?.trim(),
    };
  });
  // It used to start 335px from the row's left edge — in the middle of the row,
  // detached from the label by the flex-grow on every span child.
  expect(hintBox.hintText).toBe(T("选完立即生效", "Applies as soon as it is picked"));
  expect(hintBox.hintFromLabel, "the hint is no longer beside its label").toBeLessThan(120);
  expect(hintBox.hintFromLeft, "the hint drifted back to the middle of the row").toBeLessThan(160);
  expect(hintBox.sameLine, "the hint fell under its label").toBe(true);

  // The receive-folder picker shares the input's line instead of stretching
  // across the field as a 510px strip.
  await openSettingsCard(page, T("文件", "Files"));
  await page.evaluate(() => {
    const row = [...document.querySelectorAll(".setting")].find((el) => (el.textContent || "").includes("文件接收目录")) as HTMLElement;
    row?.scrollIntoView({ block: "center" });
  });
  await page.waitForTimeout(250);
  const picker = await page.evaluate(() => {
    const row = [...document.querySelectorAll(".setting")].find((el) => (el.textContent || "").includes("文件接收目录")) as HTMLElement;
    const input = row.querySelector("input:not([type=checkbox])") as HTMLElement;
    const button = row.querySelector("button") as HTMLElement;
    const card = row.closest(".settings-section") as HTMLElement;
    const ir = input.getBoundingClientRect();
    const br = button.getBoundingClientRect();
    const cr = card.getBoundingClientRect();
    return {
      input: { left: Math.round(ir.left), right: Math.round(ir.right), top: Math.round(ir.top), width: Math.round(ir.width) },
      button: { left: Math.round(br.left), right: Math.round(br.right), top: Math.round(br.top), width: Math.round(br.width), height: Math.round(br.height) },
      cardRight: Math.round(cr.right),
    };
  });
  expect(picker.button.width, "the folder button is stretched across the field again").toBeLessThanOrEqual(48);
  expect(picker.button.left, "the folder button is below the input, not beside it").toBeGreaterThanOrEqual(picker.input.right + 2);
  expect(Math.abs(picker.button.top - picker.input.top), "the picker is not on the input's line").toBeLessThanOrEqual(4);
  expect(picker.button.right).toBeLessThanOrEqual(picker.cardRight);
  await page.screenshot({ path: `test-results/${LANGUAGE}/settings-files-1024x600.png` });

  // The internal word for the backend is gone from user-facing copy.
  await openSettingsCard(page, T("网络与高级", "Network & advanced"));
  await page.evaluate(() => {
    const row = [...document.querySelectorAll(".setting")].find((el) => (el.textContent || "").includes("数据目录")) as HTMLElement;
    row?.scrollIntoView({ block: "center" });
  });
  await page.waitForTimeout(250);
  const advanced = page.locator("#settings-advanced");
  await expect(advanced).not.toContainText("侧车");
  await expect(advanced).toContainText(T("选好的目录会填进上面；能不能写入要等保存后系统试写一次才知道。", "The folder you pick is put in the field above; whether it is writable is only known after it is saved."));
  expect(failures).toEqual([]);
});

test("a reconnecting device holds its connect button instead of offering a second dial", async ({ page }) => {
  const failures = await open(page, 1024, 600);
  await page.getByRole("button", { name: T("设备", "Devices"), exact: true }).click();
  const retrying = page.locator(".device-row").filter({ hasText: T("家里的台式机", "Home desktop") }).first();
  await expect(retrying.locator(".channel").first()).toHaveText(T("连接中", "Connecting"));
  const pending = retrying.getByRole("button", { name: T("正在连接…", "Connecting…"), exact: true });
  await expect(pending).toBeVisible();
  await expect(pending).toBeDisabled();
  await expect(retrying.getByRole("button", { name: T("连接设备", "Connect device"), exact: true })).toHaveCount(0);
  expect(failures).toEqual([]);
});

test("an old-version badge rides the state row and adds no sentence below", async ({ page }) => {
  const devices = {
    items: [{
      id: "3a91f0c4-77b2-4d5e-8f01-6b2c9d4e7a30", name: "Kais-MacBook", note: T("客厅", "Living room"),
      paired: true, connection_state: "online", pairing_status: "paired", pairing_code: null, sas: null,
      version: "1.3.9", update_available: true, update_cached: false, update_fetchable: false,
    }],
  };
  const failures = await open(page, 1024, 600, { list_devices: devices });
  await page.getByRole("button", { name: T("设备", "Devices"), exact: true }).click();
  const row = page.locator(".device-row").filter({ hasText: "Kais-MacBook" }).first();
  const badge = row.locator(".channel--version-old");
  await expect(badge).toBeVisible();
  await expect(badge).toHaveText(T("旧版本", "Old version"));
  await expect(badge).toHaveAttribute("title", /Version mismatch|版本不一致/);
  const geometry = await row.evaluate((el) => {
    const box = (sel: string) => {
      const node = el.querySelector(sel) as HTMLElement | null;
      if (!node) return null;
      const b = node.getBoundingClientRect();
      return { top: Math.round(b.top), bottom: Math.round(b.bottom), center: Math.round((b.top + b.bottom) / 2) };
    };
    return {
      channels: box(".device-channels"),
      sync: box(".device-sync-group"),
      badge: box(".channel--version-old"),
      note: box(".device-version-note"),
    };
  });
  expect(geometry.channels).not.toBeNull();
  expect(geometry.sync).not.toBeNull();
  expect(geometry.badge).not.toBeNull();
  // The state chip, the badge and the sync switches are one line; the version
  // mismatch no longer adds a sentence under the row.
  expect(Math.abs(geometry.badge!.center - geometry.channels!.center), "the badge left the chip line").toBeLessThanOrEqual(2);
  expect(Math.abs(geometry.sync!.center - geometry.channels!.center), "the sync switches left the state's line").toBeLessThanOrEqual(14);
  expect(geometry.note, "the version sentence is still drawn below the row").toBeNull();
  await page.screenshot({ path: `test-results/${LANGUAGE}/devices-version-badge-1024x600.png` });
  expect(failures).toEqual([]);
});

test("a discovery switch that cannot be written goes back to the runtime's value", async ({ page }) => {
  const failures = await open(page, 1024, 600, { set_discovery_enabled: null, set_discovery_visible: null });
  await page.getByRole("button", { name: T("设置", "Settings"), exact: true }).click();
  await openSettingsCard(page, T("局域网发现", "LAN discovery"));
  const enabled = page.getByRole("checkbox", { name: T("启用局域网发现", "Enable LAN discovery"), exact: true });
  await expect(enabled).toBeChecked();
  // click(), not uncheck(): Playwright's uncheck() insists the box stay
  // unchecked, and this one is meant to spring back.
  await enabled.click();
  await page.waitForTimeout(300);
  // The write answered nothing, so the box returns to the value the runtime
  // still holds instead of staying flipped.
  await expect(enabled).toBeChecked();
  const hidden = page.getByRole("checkbox", { name: T("隐藏本机", "Hide this device"), exact: true });
  await expect(hidden).not.toBeChecked();
  await hidden.click();
  await page.waitForTimeout(300);
  await expect(hidden).not.toBeChecked();
  expect(failures).toEqual([]);
});

test("refreshing the internet card keeps a LAN-only device's delivery state", async ({ page }) => {
  const devices = JSON.parse(JSON.stringify(fixtures.list_devices)) as { items: Array<Record<string, unknown>> };
  devices.items.push({
    id: "lan-only-1", name: "Lan Only", note: "", paired: true, connection_state: "online",
    pairing_status: "paired", pairing_code: null, sas: null,
  });
  const failures = await open(page, 1024, 600, { list_devices: devices });
  await page.getByRole("button", { name: T("设备", "Devices"), exact: true }).click();
  const lanRow = page.locator(".device-row").filter({ hasText: "Lan Only" }).first();
  await expect(lanRow.locator(".channel--pending")).toContainText(T("待补发", "Waiting to resend"));
  const before = await page.evaluate(() => (window as unknown as { __PREVIEW_CALLS__: unknown[] }).__PREVIEW_CALLS__.length);
  await page.locator(".sidebar").getByRole("button", { name: T("互联网同步", "Internet sync"), exact: true }).click();
  await page.waitForTimeout(600);
  const calls = await page.evaluate((from) => {
    const all = (window as unknown as { __PREVIEW_CALLS__: Array<{ cmd: string; args: Record<string, unknown> }> }).__PREVIEW_CALLS__;
    return all.slice(from).filter((call) => call.cmd === "relay_delivery_status").map((call) => String(call.args.peerId ?? ""));
  }, before);
  // The ledger is per peer and the queue is keyed by peer, not by route: a
  // LAN-only device is as real a peer as an internet one, and forgetting it
  // here dropped its 待补发 chip.
  expect(calls, "the internet refresh forgot the LAN-only peer").toContain("lan-only-1");
  await page.getByRole("button", { name: T("设备", "Devices"), exact: true }).click();
  await expect(page.locator(".device-row").filter({ hasText: "Lan Only" }).first().locator(".channel--pending")).toBeVisible();
  expect(failures).toEqual([]);
});
