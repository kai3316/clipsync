import { bridge } from "../api/bridge";
import type {
  SidecarEvent,
  TransferProgressSettings,
  TransferProgressSnapshot,
} from "../api/types";

export type { TransferProgressSettings, TransferProgressSnapshot };

/**
 * The progress window's own host surface.
 *
 * The three commands live on `api/bridge.ts` beside every other window command
 * (so the IPC contract's command lists stay one list), but this module is the
 * panel's own seam: the component and its tests talk to `transferProgressApi`,
 * not to the main window's bridge object.  The Rust side authorises the
 * commands by window label (`authorize_transfer_progress`) and the
 * `transfer-progress` capability file grants exactly these.
 */

export const transferProgressApi = {
  /** Live transfers plus the host-buffered chat/folder-prep feed. */
  state: (): Promise<TransferProgressSnapshot> => bridge.transferProgressState(),
  /** Language, theme and the retention number the footer note promises. */
  settings: (): Promise<TransferProgressSettings> => bridge.transferProgressSettings(),
  /**
   * Ask the host to hide the panel.  `since` is the wall-clock ms of the last
   * activity the page saw: the host refuses to hide when a newer transfer
   * event has already re-shown the panel, so a hide racing an event cannot
   * leave a hidden window with a live row.  Resolves false in that case and
   * the caller picks the poll back up.
   */
  hide: (since = 0): Promise<{ hidden?: boolean }> => bridge.transferProgressHide(since),
  /** The host forwards its narrow transfer slice on the same `sidecar:event` channel. */
  onEvent: (handler: (event: SidecarEvent) => void) => bridge.onSidecarEvent(handler),
};
