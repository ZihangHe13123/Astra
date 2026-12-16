import { test } from "node:test";
import assert from "node:assert/strict";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { Brain, ChevronRight, Palette, Smartphone } from "lucide-react";
import { SettingsLayout, SettingsLink, type SettingsSection } from "../src/renderer/settings-layout.js";

const sections: SettingsSection[] = [
  { id: "appearance", label: "外观", icon: Palette, content: React.createElement("p", null, "主题在这里") },
  { id: "memory", label: "记忆", icon: Brain, content: React.createElement("p", null, "记忆在这里") },
  { id: "phone", label: "手机", icon: Smartphone, content: React.createElement("p", null, "配对码在这里") },
];
const render = (initial?: string) => renderToStaticMarkup(React.createElement(SettingsLayout, { sections, initial }));
const tabs = (html: string) => [...html.matchAll(/<button[^>]*role="tab"[^>]*>(?:<svg.*?<\/svg>)?([^<]*)<\/button>/gs)]
  .map(match => ({ name: match[1], selected: /aria-selected="true"/.test(match[0]), reachable: /tabindex="0"/.test(match[0]), focused: /data-autofocus/.test(match[0]) }));
const panels = (html: string) => [...html.matchAll(/<section[^>]*role="tabpanel"[^>]*>/g)]
  .map(match => ({ labelledBy: /aria-labelledby="settings-tab-([^"]+)"/.exec(match[0])?.[1], hidden: /\shidden/.test(match[0]) }));

test("settings open on the first category and show only the chosen one", () => {
  const html = render();
  assert.deepEqual(tabs(html), [
    { name: "外观", selected: true, reachable: true, focused: true },
    { name: "记忆", selected: false, reachable: false, focused: false },
    { name: "手机", selected: false, reachable: false, focused: false },
  ]);
  assert.deepEqual(panels(html), [
    { labelledBy: "appearance", hidden: false }, { labelledBy: "memory", hidden: true }, { labelledBy: "phone", hidden: true }]);
  // The others stay in the page, so a pairing code survives a look at another category.
  for (const text of ["主题在这里", "记忆在这里", "配对码在这里"]) assert.ok(html.includes(text), text);
});

test("a caller can open settings on a category, and one it does not have opens the first", () => {
  assert.deepEqual(tabs(render("phone")).map(tab => tab.selected), [false, false, true]);
  assert.deepEqual(panels(render("phone")).map(panel => panel.hidden), [true, true, false]);
  assert.deepEqual(tabs(render("billing")).map(tab => tab.selected), [true, false, false]);
});

test("on a phone the categories read as one row", () => {
  const orientation = (narrow?: boolean) => /role="tablist"[^>]*aria-orientation="([a-z]+)"/.exec(
    renderToStaticMarkup(React.createElement(SettingsLayout, { sections, narrow })))?.[1];
  assert.equal(orientation(), "vertical");
  assert.equal(orientation(true), "horizontal");
});

test("a way into another panel reads as its name, then a line about it", () => {
  const html = renderToStaticMarkup(React.createElement(SettingsLink, {
    label: "模型与账号", hint: "当前模型：deepseek-flash", icon: React.createElement(ChevronRight, { size: 15 }), onClick: () => {} }));
  assert.match(html, /^<button type="button" class="settings-link"><span>模型与账号<small>当前模型：deepseek-flash<\/small><\/span><svg/);
  const bare = renderToStaticMarkup(React.createElement(SettingsLink, { label: "管理会话", icon: null, onClick: () => {} }));
  assert.equal(bare, '<button type="button" class="settings-link"><span>管理会话</span></button>');
});
