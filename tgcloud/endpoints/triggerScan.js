import { checkUserAccess } from "../lib/auth.js";
import { triggerGitHubScan } from "../handlers/message.js";

export default async function (input = {}, ctx = {}) {
  const chatId = String(ctx?.user?.id || input.chat_id || "");
  const access = await checkUserAccess(chatId, "", { isCallback: false });
  if (!access.allowed) {
    return { status: "error", error: "Access denied (" + access.status + ")" };
  }
  const city = String(input.city || "all");
  const res = await triggerGitHubScan(city);
  return { status: "ok", ...res, city };
}
