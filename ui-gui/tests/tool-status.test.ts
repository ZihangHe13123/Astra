import test from 'node:test';
import assert from 'node:assert/strict';
import { toolEmptyOutput, toolExpanded, toolStatus } from '../src/renderer/tool-status.js';
import { hasOngoingWork } from '../src/main/ongoing-work.js';
import { initialSession, projectEvent } from '@astra/ui-core/session-state';

test('failed and successful empty receipts never claim to be waiting', () => {
 const failure={type:'tool_result',error:'Permission denied',output:''};
 assert.equal(toolStatus(failure),'failed');assert.equal(toolEmptyOutput(failure),'');
 assert.equal(toolEmptyOutput({type:'tool_result',output:''}),'已完成，无文本输出。');
 assert.equal(toolEmptyOutput({type:'tool_calls',status:'running'}),'等待结果…');
 assert.doesNotMatch(toolEmptyOutput({type:'tool_calls',status:'interrupted'}),/等待/);
 assert.equal(toolExpanded({...failure,historical:true}),false);assert.equal(toolExpanded(failure),true);
});

test('background delegates count as ongoing work until independently settled', () => {
 let s=projectEvent(initialSession('a'),{type:'gui_ready'});
 s=projectEvent(s,{type:'delegate_status',process_id:'child',status:'queued'});
 assert.equal(hasOngoingWork(s),true);
 s=projectEvent(s,{type:'task_status',task:{status:'completed'}});assert.equal(hasOngoingWork(s),true);
 s=projectEvent(s,{type:'delegate_status',process_id:'child',status:'cancelled'});assert.equal(hasOngoingWork(s),false);
});

test('a response path operation protects the session until a receipt settles it', () => {
 let state=projectEvent(initialSession('a'),{type:'gui_ready'});
 state=projectEvent(state,{type:'response_operation_pending',operation:'response_select',request_id:'select'});
 assert.equal(hasOngoingWork(state),true);
 state=projectEvent(state,{type:'response_operation_result',request_id:'select'});
 assert.equal(hasOngoingWork(state),false);
});

test("an unconfirmed write is not described as successful or still running", () => {
  let s = projectEvent(initialSession("a"), { type: "gui_ready" });
  s = projectEvent(s, { type: "task_started", task: { id: "turn", status: "running" } });
  s = projectEvent(s, { type: "tool_calls", calls: [{ id: "c", name: "write_file" }] });
  s = projectEvent(s, { type: "task_status", task: { id: "turn", status: "completed" } });
  assert.equal(toolStatus(s.tools[0]), "unconfirmed");
  assert.match(toolEmptyOutput(s.tools[0]), /结果待核实/);
  assert.equal(hasOngoingWork(s), false);
});
