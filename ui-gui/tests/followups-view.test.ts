import assert from "node:assert/strict";
import { test } from "node:test";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";

const item = {id:"f0123456789ab", what:"牙医复诊", kind:"事件", state:"待提", event_at:"2026-12-10 10:00 周四",
  plan_at:"2026-12-10 08:20 周四", plan_how:"到时在个人对话里提", closed_reason:""};
const model = {model:"one::first", model_label:"测试模型", endpoint_host:"one.invalid", destination_id:"a0123456789b",
  destination:"cloud", egress:"needed", reason:"consent_needed", ready:false};
const status = {mode:"on", reasoning:"high", following:true, grant_source:"", model, open:1, attempts_today:0, pushes_today:0};
type Element = React.ReactElement<any>;
function elements(value: React.ReactNode): Element[] {
  return React.Children.toArray(value).filter(React.isValidElement).flatMap(node =>
    [node as Element, ...elements((node as Element).props.children)]);
}

test("the desktop renders, dismisses and configures follow-ups with the displayed destination", async () => {
  const { FollowupsSection } = await import("../src/renderer/jobs-page.js");
  const calls: unknown[][] = [];
  const draw = (overrides = {}) => FollowupsSection({
    view:{status:{...status,...overrides},open:[item],closed:[{...item,what:"旧预约",closed_reason:"取消了"}]},
    models:[{key:"one::first",name:"测试模型",provider:"本机"}],busy:false,act:async (...args: unknown[])=>{calls.push(args);}});
  const tree = draw();
  const html = renderToStaticMarkup(tree);
  for (const label of ["正在跟进的事","牙医复诊","事件","待提","2026-12-10 10:00 周四","取消了","旧预约","跟随记忆整理"]) assert.ok(html.includes(label),label);
  const nodes = elements(tree);
  nodes.find(e => e.type === "button" && e.props.children === "不用跟进了")!.props.onClick();
  nodes.find(e => e.props["aria-label"] === "跟进开关")!.props.onChange({target:{checked:false}});
  nodes.find(e => e.props["aria-label"] === "跟进模型")!.props.onChange({target:{value:"one::first"}});
  nodes.find(e => e.props["aria-label"] === "跟进思考")!.props.onChange({target:{value:"off"}});
  nodes.find(e => e.type === "button" && renderToStaticMarkup(e).includes("允许发送到"))!.props.onClick();
  const own = draw({grant_source:"followups",model:{...model,egress:"allowed",ready:true}});
  elements(own).find(e => e.type === "button" && e.props["aria-label"] === "撤销规划授权")!.props.onClick();
  assert.deepEqual(calls, [["followups-dismiss",item.id],["followups-mode","off"],["followups-model","one::first"],
    ["followups-reasoning","off"],["followups-allow",model.destination_id],["followups-revoke"]]);
  const inherited = draw({grant_source:"consolidation",model:{...model,egress:"allowed",ready:true}});
  assert.match(renderToStaticMarkup(inherited),/沿用记忆整理的授权/);
  assert.doesNotMatch(elements(inherited).filter(e => e.type === "button").map(renderToStaticMarkup).join(),/撤销|允许发送到/);
});

test("the desktop validates every followup IPC action before calling the command adapter", async () => {
  const { followupJobArgs } = await import("../src/main/followup-jobs.js");
  for (const [action,value,command] of [["dismiss",item.id,"dismiss"],["mode","off","off"],["model","default","model"],
    ["reasoning","high","reasoning"],["allow",model.destination_id,"allow"],["revoke",undefined,"revoke"]]) {
    const args=followupJobArgs("followups-"+action,value,undefined);
    assert.deepEqual(args,["followups",command,...(action==="mode" || value===undefined ? [] : [value])]);
  }
  for (const [action,value] of [["dismiss","short"],["allow","f0123456789ab"],["reasoning","max"],["mode","true"],
    ["model","--bad key"],["revoke","extra"],["unknown",""]]) assert.throws(()=>followupJobArgs("followups-"+action,value,undefined));
  assert.throws(()=>followupJobArgs("followups-mode","on","extra"));
});

test("project scope is explicit and only one suggestion id can be passed to a feedback action", async () => {
  const { followupJobArgs } = await import("../src/main/followup-jobs.js");
  const id = "a".repeat(32);
  for (const action of ["open", "later", "weekend", "ignore", "decline", "archive-delete"]) {
    const name = "suggestion-" + action;
    assert.deepEqual(followupJobArgs("followups-" + name, id, undefined), ["followups", name, id]);
    assert.throws(() => followupJobArgs("followups-" + name, id + "x", undefined));
    assert.throws(() => followupJobArgs("followups-" + name, id, "more"));
  }
  // Continue requires a live, writable personal thread. It cannot be invoked by the CLI adapter.
  assert.throws(() => followupJobArgs("followups-suggestion-continue", id, undefined));
  assert.throws(() => followupJobArgs("followups-suggestion-archive-continue", id, undefined));
  assert.deepEqual(followupJobArgs("followups-assistance-projects", "on", undefined), ["followups", "assistance-projects", "on"]);
  assert.throws(() => followupJobArgs("followups-assistance-projects", "all", undefined));
});

test("research rows show the check window, news, flags and the shared switch", async () => {
  const { FollowupsSection } = await import("../src/renderer/jobs-page.js");
  const calls: unknown[][] = [];
  const research = {...item, kind:"后台跟进", what:"耳机价格", state:"待查", plan_how:"下次检查",
    window:{from:"2026-12-07 09:00 周一",to:"2026-12-11 16:00 周五"}, checks:"已查 1/4",
    last_report_at:"2026-12-08 11:00 周二", flags:["你在等它","紧急"]};
  const view = {status:{...status,research:"on",checks_today:2},open:[research],
    closed:[{...research,what:"公布结果",closed_reason:"已查到"}]};
  const tree = FollowupsSection({view,busy:false,act:async (...args: unknown[])=>{calls.push(args);}});
  const html = renderToStaticMarkup(tree);
  for (const label of ["今日检查","2/5","后台跟进","待查",research.window.from,research.window.to,
    research.plan_at,"下次检查","已查 1/4",research.last_report_at,"你在等它","紧急","已查到"]) {
    assert.ok(html.includes(label),label);
  }
  const toggle = elements(tree).find(e => e.props["aria-label"] === "后台跟进开关")!;
  assert.equal(toggle.props.checked,true);
  toggle.props.onChange({target:{checked:false}});
  assert.deepEqual(calls,[["followups-research","off"]]);
});

const assistance = {level:"off", web:true, projects:false, following:false, model:{...model, model:"two::worker",
  model_label:"执行模型", endpoint_host:"two.invalid", destination_id:"b0123456789a"}};

test("each card says what its feature does, and the shared model stays usable while proactive help is off", async () => {
  const { FollowupsSection } = await import("../src/renderer/jobs-page.js");
  const calls: unknown[][] = [];
  const draw = (overrides = {}) => FollowupsSection({view:{status:{...status,...overrides},open:[],closed:[]},busy:false,
    act:async (...args: unknown[])=>{calls.push(args);}});
  const tree = draw({assistance,checks_paused:"unauthorized",research_today:2,research_limit:6});
  const group = (name: string) => renderToStaticMarkup(elements(tree).find(e => e.props.role === "group" && e.props["aria-label"] === name)!);
  assert.match(group("后台跟进"),/替你盯着/);
  assert.match(group("后台跟进"),/后台跟进暂停 · 等待授权/);
  assert.match(group("主动帮助"),/先准备好材料/);
  assert.match(group("主动帮助"),/2\/6/);
  assert.doesNotMatch(group("主动帮助"),/主动帮助暂停/);
  elements(tree).find(e => e.props["aria-label"] === "后台执行模型")!.props.onChange({target:{value:"default"}});
  elements(tree).find(e => e.type === "button" && renderToStaticMarkup(e).includes("two.invalid"))!.props.onClick();
  elements(tree).find(e => e.props["aria-label"] === "主动帮助公开检索")!.props.onChange({target:{checked:false}});
  assert.deepEqual(calls,[["followups-executor","default"],["followups-executor-allow","b0123456789a"],["followups-assistance-web","off"]]);
  // Without a chosen model the checks need no grant, so the notice speaks of proactive help only.
  const following = renderToStaticMarkup(draw({assistance:{...assistance,level:"active",following:true}}));
  assert.match(following,/后台跟进直接用主模型，不需要授权/);
  assert.doesNotMatch(following,/后台跟进暂停/);
  assert.match(following,/主动帮助暂停/);
});

test("the research switch only accepts on or off", async () => {
  const { followupJobArgs } = await import("../src/main/followup-jobs.js");
  for (const value of ["on","off"]) assert.deepEqual(followupJobArgs("followups-research",value,undefined),
    ["followups","research",value]);
  for (const value of [true,"high","",undefined]) assert.throws(()=>followupJobArgs("followups-research",value,undefined));
});
