import assert from "node:assert/strict";
import { test } from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { fromMarkdown } from "mdast-util-from-markdown";
import type { Code } from "mdast";
import { Markdown } from "../src/renderer/markdown.js";
import { resolveAgainst } from "../src/renderer/doc-preview.js";
import { suggestionMarkdown } from "../src/renderer/suggestion-markdown.js";
import { MAX_HIGHLIGHT_CHARS, remarkCodeMetadata } from "../src/renderer/code-markdown.js";

const render = (text: string) => renderToStaticMarkup(React.createElement(Markdown, { text, fail() {} }));
const codes = (text: string) => {
  const tree = fromMarkdown(text); remarkCodeMetadata()(tree, { value: text });
  const result: Code[] = [];
  const walk = (node: any) => { if (node.type === "code") result.push(node); node.children?.forEach(walk); };
  walk(tree); return result;
};

test("shared rich Markdown retains GFM, escaped HTML, and existing link restrictions", () => {
  const html = render('# 标题\n\n**粗体** ~~旧文~~\n\n| A | B |\n|---|---|\n|1|2|\n\n- [x] 完成\n\n<script>bad()</script>\n\n[危险](javascript:alert(1))');
  assert.match(html, /<h1>标题<\/h1>/); assert.match(html, /<strong>粗体<\/strong>/);
  assert.match(html, /<del>旧文<\/del>/); assert.match(html, /<table>/); assert.match(html, /type="checkbox"/);
  assert.doesNotMatch(html, /<script|href="javascript:/i);
});

test("Chinese punctuation can meet emphasis delimiters in running text", () => {
  for (const phrase of ["说明……", "补充——", "请看〈安排〉", "参考〔附表〕"]) {
    assert.equal(render(`**${phrase}**接着写`), `<p><strong>${phrase}</strong>接着写</p>`);
    assert.equal(render("`**" + phrase + "**接着写`"), `<p><code>**${phrase}**接着写</code></p>`);
  }
  assert.equal(render("**注意：**这一步"), "<p><strong>注意：</strong>这一步</p>");
  assert.equal(render("请看**“高优先级”**的任务"), "<p>请看<strong>“高优先级”</strong>的任务</p>");
  assert.equal(render("**注意：**这一步。**“高优先级”**的。"),
    "<p><strong>注意：</strong>这一步。<strong>“高优先级”</strong>的。</p>");
  assert.equal(render("`**注意：**这一步` 和 **正常** *text*"),
    "<p><code>**注意：**这一步</code> 和 <strong>正常</strong> <em>text</em></p>");
  assert.equal(render("\\*\\*注意：\\*\\*这一步"), "<p>**注意：**这一步</p>");
  assert.match(render("```text\n**注意：**这一步\n```"), />\*\*注意：\*\*这一步\n<\/code>/);
  assert.match(render("[**注意：**这一步](周报.md)"), /<strong>注意：<\/strong>这一步<\/a>/);
});

test("inline code, percent signs and ASCII punctuation can end bold before a Chinese word", () => {
  for (const phrase of ["注意:", "折扣 5%", "完成!", "完成?", "见下文.", "原因;", "选项(一)", "C++", "路径/"]) {
    const source = "**" + phrase + "**这一步";
    assert.equal(render(source), "<p><strong>" + phrase + "</strong>这一步</p>");
    assert.equal(render("`" + source + "`"), "<p><code>" + source + "</code></p>");
  }
  assert.equal(render("请把**`start_here.py`**改名。"), "<p>请把<strong><code>start_here.py</code></strong>改名。</p>");
  assert.equal(render("使用**运行 `npm test`**验证"), "<p>使用<strong>运行 <code>npm test</code></strong>验证</p>");
  assert.equal(render('**"important"**接下来'), '<p><strong>&quot;important&quot;</strong>接下来</p>');
  assert.match(render("请**[链接](https://example.test)**继续"), /<strong><a [^>]+>链接<\/a><\/strong>继续/);
  assert.equal(render("\\*\\*完成!\\*\\*这一步"), "<p>**完成!**这一步</p>");
});

test("filename underscores and globs remain literal beside intentional bold", () => {
  for (const path of ["agent/__init__.py", "__main__.py", "src/__tests__/a.ts", "*.py 和 *.ts",
    String.raw`C:\repo\__init__.py`, String.raw`C:\repo\__tests__\a.ts`, String.raw`C:\__init__.py`]) {
    assert.equal(render(path + " 和 __重点__"), "<p>" + path + " 和 <strong>重点</strong></p>");
  }
  assert.equal(render("**版本**.md"), "<p><strong>版本</strong>.md</p>");
  assert.equal(render("**note:**here"), "<p>**note:**here</p>");
  assert.equal(render("text*:*foo"), "<p>text*:*foo</p>");
  assert.equal(render("**注意:**这一步\n\ntext*:*foo\n\n**note:**here"),
    "<p><strong>注意:</strong>这一步</p>\n<p>text*:*foo</p>\n<p>**note:**here</p>");
  assert.equal(render("`agent/__init__.py`"), "<p><code>agent/__init__.py</code></p>");
});

test("chat links resolve the actual encoded destinations emitted by Markdown", () => {
  const encoded = render("[编号](周报%231%26附件.md)").match(/<a href="([^"]+)"/)?.[1];
  assert.equal(resolveAgainst(undefined, encoded ?? ""), "周报#1&附件.md");
  const html = render("[周报](周报.md) [空格](<一 周.md>) [绝对](/tmp/周%20报.md) [盘符](C:\\报告\\周报.md)");
  assert.deepEqual([...html.matchAll(/<a href="([^"]*)"/g)].map(m => resolveAgainst(undefined, m[1])),
    ["周报.md", "一 周.md", "/tmp/周 报.md", "C:\\报告\\周报.md"]);
  assert.doesNotMatch(render("[不可用](file:///tmp/周报.md) [不可用](data:text/plain,abc)"), /href="(?:file|data):/);
});

test("suggestion outlines keep sections, items and indented details apart from ordinary Markdown", () => {
  const outline = "一、比较费用\n1）按次计费\n· 估算成本\n  读取 $4/MTok；写入 $5。\n· 核对来源";
  const other = "普通段落\n· 保留原文\n\n1. **现有列表**\n2. 第二项\n\n```text\n" + outline + "\n```";
  assert.equal(suggestionMarkdown(other), other);
  const formatted = "一、已有格式\n· **重要**\n· `示例`";
  assert.equal(suggestionMarkdown(formatted), formatted);
  const html = render(suggestionMarkdown(outline + "\n\n" + other));
  assert.ok(html.includes("<h3>一、比较费用</h3>"));
  assert.ok(html.includes("<h4>1）按次计费</h4>"));
  assert.ok(html.includes("<li>读取 $4/MTok；写入 $5。</li>"));
  assert.ok(html.includes("<li>核对来源</li>"));
  assert.ok(html.includes("<strong>现有列表</strong>"));
});

test("suggestion prices do not swallow adjacent math or change formula rendering elsewhere", () => {
  const formula = "$2^n，n为正整数$";
  const prices = "一、报价\n· 估价\n  命中 $0.036；\n  冷启动 $0.17–0.21（按时长）；\n  另一档 $0.01，另计。\n· 读 $4/MTok；写 $5（1.25×）；命中 $0.20。";
  const html = render(suggestionMarkdown(prices + "公式 " + formula + " 和 $1，2，3$、$2^2$4。"));
  for (const amount of ["$0.036", "$0.17–0.21", "$0.01", "$4/MTok", "$5", "$0.20"]) assert.ok(html.includes(amount));
  for (const source of ["2^n，n为正整数", "1，2，3", "2^2"]) {
    assert.ok(html.includes(`<annotation encoding="application/x-tex">${source}</annotation>`));
  }
  assert.ok(render(formula).includes('class="katex"'));
});

test("indented math in suggestions keeps its original body", () => {
  for (const formula of ["$x+\n  y$", "$$\n  2x+1=3\n  $$", "\\[\n  2x+1=3\n  \\]", "\\begin{aligned}\n  x &= 1\n  \\end{aligned}"]) {
    const source = "一、推导\n· 化简\n  " + formula;
    assert.equal(render(suggestionMarkdown(source)), render(source));
  }
});

test("explicit language code is highlighted while quotes and HTML remain text", () => {
  const html = render('```python\ndef greet(name):\n    return "<script>hello</script>"\n```');
  assert.match(html, /class="hljs language-python"/); assert.match(html, /class="hljs-keyword">def/);
  assert.match(html, /aria-label="复制代码"/); assert.match(html, /&lt;script&gt;hello&lt;\/script&gt;/);
  assert.doesNotMatch(html, /<script>/);
});

test("unknown and unlabelled code stay readable without guessed syntax", () => {
  const unknown = render('```some-future-language\nhello <world>\n```');
  assert.match(unknown, /hello &lt;world&gt;/); assert.doesNotMatch(unknown, /hljs-keyword/);
  const plain = render('```\ndef plain = 1\n```');
  assert.doesNotMatch(plain, /class="hljs/); assert.match(plain, /def plain = 1/);
});

test("large streamed code skips tokenization without losing its text", () => {
  const code = "x".repeat(MAX_HIGHLIGHT_CHARS + 1);
  const html = render('```python\n' + code + '\n```');
  assert.match(html, /no-highlight/); assert.ok(html.includes(code));
  assert.doesNotMatch(html, /class="hljs /);
});

test("literal math and LaTeX code fences remain code rather than formulas", () => {
  for (const lang of ["math", "latex"]) {
    const html = render('```' + lang + '\n$\\frac{a}{b}$\n```');
    assert.match(html, /<pre><code/); assert.doesNotMatch(html, /class="katex/);
    assert.match(html, /frac/);
  }
});

test("complete Mermaid fence detection respects delimiter length and nested Markdown", () => {
  const closed = ['```mermaid\ngraph TD; A-->B\n```', '~~~mermaid\ngraph TD; A-->B\n~~~~', '> ```mermaid\n> graph TD; A-->B\n> ```', '- item\n\n  ```mermaid\n  graph TD; A-->B\n  ```'];
  for (const input of closed) assert.equal(codes(input)[0].data?.hProperties?.["data-fence-complete"], "true", input);
  for (const input of ['```mermaid\ngraph TD; A-->B', '````mermaid\ngraph TD; A-->B\n```', '```mermaid']) {
    assert.equal(codes(input)[0].data?.hProperties?.["data-fence-complete"], "false", input);
  }
});

test("math-aware rendering never changes the original message value", () => {
  const input = '答案 $x^2$\n\n\\[\\frac{a}{b}\\]\n\n```python\nprint("$x$")\n```';
  const before = input;
  const html = render(input);
  assert.equal(input, before); assert.match(html, /class="katex/); assert.match(html, /print/);
});

test("remote Markdown images offer their host and description without loading", () => {
  const text = "![查看示意图](https://images.example.test/private/path.png?ref=fixture)";
  const html = render(text);
  assert.doesNotMatch(html, /<img\b|private\/path|ref=fixture/);
  assert.match(html, /<button\b/);
  assert.match(html, /images\.example\.test/);
  assert.match(html, /查看示意图/);
});

test("disabled Markdown images stay plain text", () => {
  const html = renderToStaticMarkup(React.createElement(Markdown, {
    text: "![说明](https://images.example.test/pixel.png)", disableImages: true, fail() {},
  }));
  assert.match(html, /说明/);
  assert.doesNotMatch(html, /<img\b|<button\b|images\.example\.test/);
});

test("a report from another agent is laid out to read: nothing in it runs, loads or opens a file", () => {
  const text = "**检查** [文件](./readme.md) [绝对](/Users/demo/a.md) [网址](https://example.org)\n\n![示意](./a.png) ![远程](https://example.org/a.png)\n\n```card\n<p>hi</p>\n```\n\n```card\n<p>unfinished";
  const shown = renderToStaticMarkup(React.createElement(Markdown, { text, readOnly: true, fail() {} }));
  assert.match(shown, /<strong>检查<\/strong>/);
  assert.deepEqual([...shown.matchAll(/<a [^>]*href="([^"]*)"/g)].map(m => m[1]), ["https://example.org"]);
  assert.ok(shown.includes("文件") && shown.includes("绝对") && shown.includes("示意") && shown.includes("远程"));
  assert.doesNotMatch(shown, /<iframe|<img|加载图片|查看卡片|可交互卡片/);
  assert.match(shown, /&lt;p&gt;hi&lt;\/p&gt;/, "a card is there as its source");
  assert.match(render(text), /可交互卡片/, "the conversation's own cards still run");
});
