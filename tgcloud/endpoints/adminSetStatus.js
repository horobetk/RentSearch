import { isAdminChat, setUserStatus } from "../lib/auth.js";

export default async function (input = {}, ctx = {}) {
  const adminId = String(ctx?.user?.id || input.admin_chat_id || input.chat_id || "");
  if (!isAdminChat(adminId)) {
    return { status: "error", error: "Forbidden: admin only" };
  }
  const targetId = String(input.target_chat_id || "").trim();
  const status = String(input.status || "").trim().toLowerCase();
  const res = await setUserStatus(adminId, targetId, status);
  return { status: "ok", ...res };
}
