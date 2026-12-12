import { FOUNDER_GRAPH_MCP_MODE } from "./mcp-mode.mjs";

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, (character) => "&#" + character.charCodeAt(0) + ";");
}

export function renderMcpConsentPage(details, handle, mode) {
  const clientName = escapeHtml(details.clientName);
  const clientOrigin = details.clientDomain
    ? "公開元: <strong>" + escapeHtml(details.clientDomain) + "</strong>。"
    : "公開元を確認できないアプリです。";
  const requestedScopes = details.scope.length
    ? "許可する範囲: " + details.scope.map(escapeHtml).join(", ") + "。"
    : "";
  const purpose = mode === FOUNDER_GRAPH_MCP_MODE
    ? "<p>本人専用の創業知識グラフで、共有可能な記録の検索・保存・編集と、記録間の意味関係の説明を利用できます。意味検索と検索結果の並べ替えには、検索語と共有可能な検索用文章だけをCloudflareの無料AIへ送信します。非公開の記録は送信しません。</p><p>GitHubの公開プロフィールだけで本人確認し、メールやリポジトリにはアクセスしません。PCを起動し続ける必要はありません。</p>"
    : "<p>" + (requestedScopes || "この接続で使えるのは、固定した架空メモの保存と読取だけです。") + " GitHubの公開プロフィールだけを確認し、メールやリポジトリにはアクセスしません。</p>";
  const scopeDisclosure = mode === FOUNDER_GRAPH_MCP_MODE && requestedScopes
    ? "<p>" + requestedScopes + "</p>"
    : "";
  const localWarning = details.redirectIsLoopback
    ? "<p><strong>この接続は、この端末上のアプリへ認証情報を返します。</strong>接続を始めたアプリの場合だけ続けてください。</p>"
    : "";

  return (
    "<!doctype html><html lang=\"ja\"><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">" +
    "<title>ChatGPT接続の確認</title><main><h1>ChatGPT接続を許可しますか？</h1>" +
    "<p><strong>" + clientName + "</strong>からの接続です。" + clientOrigin + " 認証情報は <strong>" +
    escapeHtml(details.redirectHost) + "</strong> へ返されます。</p>" +
    localWarning + purpose + scopeDisclosure +
    "<form method=\"post\" action=\"/authorize\"><input type=\"hidden\" name=\"handle\" value=\"" +
    escapeHtml(handle) + "\"><button name=\"decision\" value=\"approve\">許可してGitHubで確認</button> " +
    "<button name=\"decision\" value=\"deny\">許可しない</button></form></main></html>"
  );
}
