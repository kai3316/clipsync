import { createApp } from "vue";
import TransferProgress from "./TransferProgress.vue";
// The progress panel is a window of its own, so it pays for its own stylesheet
// — but the tokens, the dark/sepia themes and the base controls are the shell's,
// imported rather than copied: a panel that was a different green from every
// other green in the application would be a second design.
import "../styles.css";
import "./transfer-progress.css";

createApp(TransferProgress).mount("#app");
