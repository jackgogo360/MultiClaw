import type { UIMessage } from "ai";

type SetMessagesFn = (messages: UIMessage[]) => void;
type SendTextFn = (text: string) => Promise<void> | void;
type ActiveRun = {
  sessionId: string;
  runId: string;
} | null;

let _setMessages: SetMessagesFn | null = null;
let _sendText: SendTextFn | null = null;
let activeRun: ActiveRun = null;

export const chatStore = {
  register(fn: SetMessagesFn) {
    _setMessages = fn;
  },
  registerSend(fn: SendTextFn) {
    _sendText = fn;
  },
  setMessages(messages: UIMessage[]) {
    _setMessages?.(messages);
  },
  async sendText(text: string) {
    if (_sendText) {
      await _sendText(text);
    }
  },
  setActiveRun(next: ActiveRun) {
    activeRun = next;
  },
  getActiveRun() {
    return activeRun;
  },
  clearActiveRun() {
    activeRun = null;
  },
  resetServerState() {
    activeRun = null;
    _setMessages?.([]);
  },
};
