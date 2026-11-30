// 通过 Chrome DevTools Protocol 在手机 WebView 里执行 JS
// 用法: node tools/cdp_eval.mjs "<js表达式>"  (需先 adb forward tcp:9222 localabstract:webview_devtools_remote_<pid>)
const expr = process.argv[2];
if (!expr) {
  console.error("用法: node cdp_eval.mjs \"<js>\"");
  process.exit(1);
}
const list = await (await fetch("http://127.0.0.1:9222/json/list")).json();
const page = list.find(t => t.type === "page");
if (!page) {
  console.error("没有可调试页面", list);
  process.exit(1);
}
const ws = new WebSocket(page.webSocketDebuggerUrl);
let id = 0;
const pending = new Map();
const send = (method, params = {}) => new Promise(res => {
  const mid = ++id;
  pending.set(mid, res);
  ws.send(JSON.stringify({ id: mid, method, params }));
});
ws.onmessage = ev => {
  const msg = JSON.parse(ev.data);
  if (msg.id && pending.has(msg.id)) {
    pending.get(msg.id)(msg);
    pending.delete(msg.id);
  }
};
ws.onopen = async () => {
  await send("Runtime.enable");
  const r = await send("Runtime.evaluate", { expression: expr, awaitPromise: true, returnByValue: true });
  const value = r.result?.result?.value;
  console.log(JSON.stringify(r.result?.exceptionDetails ? r.result.exceptionDetails : value, null, 2).slice(0, 4000));
  ws.close();
  process.exit(0);
};
ws.onerror = e => { console.error("ws error", e.message); process.exit(1); };
