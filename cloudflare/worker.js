// Cloudflare Worker：網站（靜態檔案由 [assets] 直接提供）＋ 準時的鬧鐘。
// 鬧鐘每小時叫 GitHub Actions 去抓一次拍賣場資料，抓完後 Actions 會把新網站重新部署到這個 Worker。
// 需要一個加密變數 GITHUB_TOKEN（只給這個 repo「Actions: Read and write」權限的 fine-grained token）。

async function trigger(env) {
  const url = `https://api.github.com/repos/${env.GITHUB_REPO}/actions/workflows/collect.yml/dispatches`;
  const res = await fetch(url, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${env.GITHUB_TOKEN}`,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "ah-cron-worker",
    },
    body: JSON.stringify({ ref: "main", inputs: { force: "false" } }),
  });
  if (!res.ok) {
    throw new Error(`GitHub 回應 ${res.status}: ${(await res.text()).slice(0, 300)}`);
  }
}

export default {
  async scheduled(event, env, ctx) {
    ctx.waitUntil(trigger(env));
  },
  // 靜態檔案找不到時才會進到這裡；不提供任何公開的觸發網址，避免被別人拿來狂按
  async fetch() {
    return new Response("Not found", { status: 404 });
  },
};
