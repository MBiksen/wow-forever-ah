// Cloudflare Worker：網站入口 ＋ 準時的鬧鐘。
// - 網站：把請求轉給 GitHub Pages 上由 Actions 產生的靜態檔案（Cloudflare 自己去拿，不需要 GitHub 推過來）。
// - 鬧鐘：每小時叫 GitHub Actions 去抓一次拍賣場資料。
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

  async fetch(request, env) {
    if (request.method !== "GET" && request.method !== "HEAD") {
      return new Response("Method not allowed", { status: 405 });
    }
    const url = new URL(request.url);
    const res = await fetch(env.ORIGIN + url.pathname + url.search, {
      method: request.method,
      headers: { "User-Agent": "ah-site-worker" },
    });
    const headers = new Headers();
    for (const h of ["content-type", "etag", "last-modified"]) {
      if (res.headers.get(h)) headers.set(h, res.headers.get(h));
    }
    // 資料檔的網址都帶版本參數，其餘每次都向來源確認，確保看到的是最新資料
    headers.set("cache-control", "no-cache");
    headers.set("x-robots-tag", "noindex");
    return new Response(res.body, { status: res.status, headers });
  },
};
