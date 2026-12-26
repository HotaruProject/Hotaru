import { api } from "sdk";

export default async function (input) {
  const bot = await api.getMe();
  if (bot.id !== input.botId) {
    throw new Error("Serverless project belongs to a different bot");
  }
  return true;
}
