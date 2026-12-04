const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

for (const page of ["monitor.html"]) {
  const html = fs.readFileSync(path.join(__dirname, page), "utf8");
  if (page !== "index.html") assert.doesNotMatch(html, /items\.slice\(0,100\)/, page + " pagination");
  if (page === "monitor.html") assert.doesNotMatch(html, /page=true/, "monitor pagination");
  assert.doesNotMatch(html, /const isMobile = \(\) => window\.matchMedia/, page + " has no whole-page navigation gesture");
  assert.doesNotMatch(html, /else window\.FanxinUI\.visit\("\/chat"\)/, page + " swiping cannot navigate to private chat");
  assert.doesNotMatch(html, /touch\.clientX <= 32 && event\.cancelable/, page + " native browser edge gesture remains available");
  assert.doesNotMatch(html, /#messages\{[^}]*touch-action:pan-y/, "message pane allows horizontal table scrolling");
}
// App-like edges: the shared shell keeps the browser's edge swipe away and reports a left-edge swipe to the host,
// which goes conversation -> Bot home -> drawer; the drawer closes with a swipe to the left.
const shell = fs.readFileSync(path.join(__dirname, "ui", "shell.js"), "utf8");
const host = fs.readFileSync(path.join(__dirname, "ui", "host.js"), "utf8");
assert.match(shell, /notifyHost\('edge-swipe'\)/, "pages report left-edge swipes");
assert.match(shell, /touchstart[\s\S]{0,400}passive:false/, "edge touches are claimed by the app");
assert.match(host, /fanxinFrame==='edge-swipe'/, "host handles edge swipes");
assert.match(host, /dx<-56/, "drawer closes with a left swipe");
assert.match(host, /sidebarClose/, "open sidebar shows the collapse icon");
console.log("App edge gestures present; no page-level swipe navigation; horizontal message scrolling remains enabled");
