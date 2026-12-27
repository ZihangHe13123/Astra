import { test } from 'node:test';
import assert from 'node:assert/strict';
import { checkedCommand, checkedPreferences, externalURL, inside } from '../src/main/validation.js';

test('renderer cannot inject an Appshot manifest or send arbitrary backend control', () => {
  assert.throws(() => checkedCommand({ type:'message', text:'hello', submission_id:'abc', appshots:[{manifest_path:'/tmp/forged'}] }));
  assert.throws(() => checkedCommand({ type:'exit' }));
  assert.throws(() => checkedCommand({ type:'tool_approval_response', request_id:'x', decision:'forever' }));
  for (const decision of ['once', 'task', 'session', 'always', 'deny']) checkedCommand({ type:'tool_approval_response', request_id:'x', decision });
  assert.throws(() => checkedCommand({ type:'message', text:'hello', submission_id:'' }));
  assert.equal(checkedCommand({ type:'command', cmd:'/permissions' }).cmd, '/permissions');
  assert.equal(checkedCommand({ type:'refresh_models', provider_id:'codex', force:true }).provider_id, 'codex');
});
test('preference corruption is rejected before it can break rendering', () => {
  for (const data of [{projects:null},{drafts:[]},{timeline:'yes'},{pinned:[1]},{__extra:'x'},{detailWidth:Infinity},{detailWidth:100},{detailWidth:'420'}]) assert.throws(()=>checkedPreferences(data));
  assert.deepEqual(checkedPreferences({drafts:{'local:s':'你好'},projects:['/tmp/工作区'],timeline:true}),
    {drafts:{'local:s':'你好'},projects:['/tmp/工作区'],timeline:true});
});
test('external links and artifact directory boundaries are explicit', () => {
  for (const url of ['file:///etc/passwd','javascript:alert(1)','https://user:password@example.org/']) assert.throws(()=>externalURL(url));
  assert.equal(externalURL('https://example.org/a?q=1'), 'https://example.org/a?q=1');
  assert.equal(inside('/project', '/project/a.md'), true);
  assert.equal(inside('/project', '/project/..notes'), true);
  assert.equal(inside('/project', '/project-other/a.md'), false);
  assert.equal(inside('/project', '/etc/passwd'), false);
});

test('model selection accepts only a single model and blank pages clear restored sessions',()=>{
 assert.throws(()=>checkedCommand({type:'select_model',model_key:'one\n/yolo on',request_id:'x'}));
 assert.equal(checkedCommand({type:'select_model',model_key:'codex::model',request_id:'x'}).model_key,'codex::model');
 assert.deepEqual(checkedPreferences({lastSession:null}),{lastSession:null});
});

test('question editing is a bounded boolean control and cannot inject a message',()=>{
  assert.equal(checkedCommand({type:'user_question_editing',request_id:'q',editing:true}).editing,true);
  assert.throws(()=>checkedCommand({type:'user_question_editing',request_id:'q',editing:'yes'}));
  assert.throws(()=>checkedCommand({type:'user_question_editing',request_id:'q',editing:true,text:'injected'}));
});

test('response commands require bounded identities and verified source shape', () => {
  const regenerate = { type: 'response_regenerate', request_id: 'request-1', branch_id: 'base', revision: 1, source_ref: { index: 1, digest: 'a'.repeat(64) } };
  assert.deepEqual(checkedCommand(regenerate), regenerate);
  assert.equal(checkedCommand({ type: 'response_select', request_id: 'request-2', branch_id: 'base', revision: 1, group_id: 'group-1', version_id: 'v2' }).version_id, 'v2');
  for (const patch of [{ request_id: '' }, { branch_id: 'x'.repeat(257) }, { revision: '2' }, { revision: -1 }, { revision: 1.5 }, { revision: 'r\n/retry' }, { text: 'injected' },
    { source_ref: { index: -1, digest: 'a'.repeat(64) } }, { source_ref: { index: 1.5, digest: 'a'.repeat(64) } },
    { source_ref: { index: 1, digest: 'invalid' } }, { source_ref: { index: 1, digest: 'a'.repeat(64), path: '/tmp' } },
  ]) assert.throws(() => checkedCommand({ ...regenerate, ...patch }));
});

test('an attached image must be listed once in the submitted text and cannot change the command type', () => {
  const command = { type: "message", submission_id: "one", text: 'look\n"/tmp/图 1.png"', image_paths: ["/tmp/图 1.png"] };
  assert.deepEqual(checkedCommand(command), command);
  for (const image_paths of [null, "image", ["other.jpg"], ["file.txt"], ["/tmp/图 1.png", "/tmp/图 1.png"]]) {
    assert.throws(() => checkedCommand({ ...command, image_paths }));
  }
  for (const path of ["https://example.com/a.jpg", "//server/share/a.jpg", "  //server/share/a.jpg"]) {
    assert.throws(() => checkedCommand({ ...command, text: '"' + path + '"', image_paths: [path] }));
  }
  assert.throws(() => checkedCommand({ type: "command", cmd: "/help", image_paths: command.image_paths }));
});
