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
  for (const label of ["正在跟进","牙医复诊","事件","待提","2026-12-10 10:00 周四","取消了","旧预约","跟随记忆整理"]) assert.ok(html.includes(label),label);
  const nodes = elements(tree);
  nodes.find(e => e.type === "button" && e.props.children === "不用跟进了")!.props.onClick();
  nodes.find(e => e.props["aria-label"] === "跟进开关")!.props.onChange({target:{value:"off"}});
  nodes.find(e => e.props["aria-label"] === "跟进模型")!.props.onChange({target:{value:"one::first"}});
  nodes.find(e => e.props["aria-label"] === "跟进思考")!.props.onChange({target:{value:"off"}});
  nodes.find(e => e.type === "button" && renderToStaticMarkup(e).includes("允许发送到"))!.props.onClick();
  const own = draw({grant_source:"followups",model:{...model,egress:"allowed",ready:true}});
  elements(own).find(e => e.type === "button" && e.props.children === "撤销")!.props.onClick();
  assert.deepEqual(calls, [["followups-dismiss",item.id],["followups-mode","off"],["followups-model","one::first"],
    ["followups-reasoning","off"],["followups-allow",model.destination_id],["followups-revoke"]]);
  const inherited = renderToStaticMarkup(draw({grant_source:"consolidation",model:{...model,egress:"allowed",ready:true}}));
  assert.match(inherited,/沿用记忆整理的授权/);
  assert.doesNotMatch(inherited,/撤销|允许发送到/);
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
