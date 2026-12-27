/** Desktop acceptance: real Python backend, isolated data, loopback-only model. */
import { verifyPermissions } from './permissions-smoke.mjs';
import { launchElectron } from './electron-launch.mjs';
import { expect } from '@playwright/test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { execFileSync, spawn } from 'node:child_process';
import { mkdtempSync, mkdirSync, realpathSync, renameSync, writeFileSync, readFileSync, existsSync, statSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = resolve(fileURLToPath(new URL('../..', import.meta.url)));
const fixtureRoot = mkdtempSync(join(tmpdir(), 'astra-desktop-smoke-'));
const folder = join(fixtureRoot, 'state'); mkdirSync(folder);
const workspace = join(fixtureRoot, '工作区 with spaces'); mkdirSync(workspace);
const moveTarget = join(realpathSync.native(fixtureRoot), 'new project');
mkdirSync(moveTarget);
writeFileSync(join(moveTarget,'AGENTS.md'), 'PROJECT_MOVE_TARGET_INSTRUCTION_937');
const nativeReceipt = join(fixtureRoot, 'native-receipt.txt');
const target = join(workspace, 'receipt.txt');
const laterTarget = join(workspace, 'later-turn.txt');
const report = join(workspace, 'report.md');
const guardTarget = join(workspace, '.agents', 'rules', 'review.md');
const guardContent = 'a'.repeat(1600) + '\u202e' + 'b';
const output = join(root, 'output/playwright/gui'); mkdirSync(output, { recursive: true });
const requests = [];
const savedReasoning = '先确认请求，再整理结果。';
const delegateGoals = ['DELEGATE_GUI_ALPHA', 'DELEGATE_GUI_BETA', 'DELEGATE_GUI_FAILURE'];
const delegateReports = ['Alpha verified the local receipt.', 'Beta independently verified the local receipt.'];
// Hold only loopback model responses. Real delegate scheduling, file tools,
// Python status events and Electron rendering remain unchanged.
const delegateGates = new Map(delegateGoals.map(goal => {
  let release; const wait = new Promise(resolve => { release = resolve; });
  return [goal, { wait, release, reached: false }];
}));
const readersDispatched = new Set();
const until = async (predicate, message, timeout = 20000) => {
  const deadline = Date.now() + timeout;
  while (!predicate()) {
    if (Date.now() >= deadline) throw new Error(message);
    await new Promise(resolve => setTimeout(resolve, 50));
  }
};
let finishBackgroundMove;
const backgroundMove = new Promise(resolve => { finishBackgroundMove = resolve; });
const server = createServer(async (req, res) => {
  if (req.method === 'GET') { res.setHeader('Content-Type', 'application/json'); res.end(JSON.stringify({ data: [{ id: 'gui-test' }] })); return; }
  if (!req.url.endsWith('/chat/completions')) { res.writeHead(404); res.end(); return; }
  let body = ''; for await (const part of req) body += part;
  const payload = JSON.parse(body); requests.push(payload);
  const lastUser = payload.messages.findLastIndex(m => m.role === 'user');
  const text = String(payload.messages[lastUser]?.content || '');
  const answered = payload.messages.slice(lastUser + 1).some(m => m.role === 'tool');
  if (answered && text.includes("MOVE_PROJECT_back")) await backgroundMove;
  // Match the worker's initial task envelope, never a substring of inherited
  // context. Each child has fork_turns=none and cannot fan out recursively.
  const delegateGoal = payload.messages.flatMap(message => {
    if (message.role !== 'user' || typeof message.content !== 'string') return [];
    const match = /^## Task\n(DELEGATE_GUI_ALPHA|DELEGATE_GUI_BETA|DELEGATE_GUI_FAILURE)\n\n## Context\n/.exec(message.content);
    return match ? [match[1]] : [];
  })[0];
  const delegateRead = delegateGoal && payload.messages.some(message => message.role === 'tool');
  const delegateParent = !delegateGoal && text.includes('DELEGATE_GUI_TEST');
  if (delegateGoal && !delegateRead) readersDispatched.add(delegateGoal);
  if (delegateRead) {
    const gate = delegateGates.get(delegateGoal); gate.reached = true;
    await gate.wait;
    if (delegateGoal === 'DELEGATE_GUI_FAILURE') {
      res.writeHead(400, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ error: { message: 'DELEGATE_GUI_EXPECTED_FAILURE', type: 'invalid_request_error', code: 'fixture_failure' } }));
      return;
    }
  }
  // A document is written in two tool steps; the Files panel must follow it. The document tools are
  // loaded first and run through call_tool, as the backend sends them by default.
  const docStep = !delegateGoal && text.includes('写文档') ? payload.messages.slice(lastUser + 1).filter(m => m.role === 'tool').length : -1;
  const planSteps = ['检查输入', '修改逻辑', '运行测试'];
  const planStep = ['建立测试计划', '更新测试计划', '完成测试计划', '清空测试计划'].findIndex(label => text.includes(label));
  const call = !answered && planStep >= 0 ? ['plan_update', planStep === 3 ? { goal: '', steps: [] } : {
    goal: '验证计划展示', steps: planSteps.map((text, index) => ({
      text, status: index < planStep + 1 ? 'completed' : index === planStep + 1 ? 'in_progress' : 'pending',
    })),
  }] : docStep === 0 ? ['tool_search', { family: 'documents' }]
    : docStep === 1 ? ['call_tool', { name: 'doc_create', arguments: { path: report, title: '评测报告', lead: '规则在侧对时准确率下降。',
      sections: [{ heading: '结果', intent: '各朝向的准确率' }, { heading: '方法', intent: '对比的模型' }] } }]
    : docStep === 2 ? ['call_tool', { name: 'doc_edit', arguments: { path: report, action: 'write', section_id: '结果',
      content: '| 朝向 | 规则 F1 |\n| --- | --- |\n| 正对 | 0.95 |\n| 侧对 | 0.71 |\n\n**侧对**时下降明显。' } }]
    : delegateGoal && !delegateRead ? ['read_file', { path: delegateGoal === delegateGoals[0] ? 'receipt.txt' : target }]
    : !answered && delegateParent ? ['delegate_task', { tasks: delegateGoals.map(goal => ({
      goal, ...(goal === delegateGoals[0] ? {mode: 'worker', isolation: 'worktree'} : {mode: 'explorer'}),
      fork_turns: 'none', tools: ['read_file'],
    })) }]
    : !answered && text.includes('核对单次宿主执行') ? ['execute_shell', {
      command: 'printf approved >> ../native-receipt.txt', reason: '写入测试收据', unsandboxed: true,
    }]
    : !answered && text.includes('核对项目规则') ? ['write_file', { path: guardTarget, content: guardContent }]
    : !answered && text.includes('重启恢复测试') ? ['read_file', { path: target }]
    : !answered && text.includes('第二个测试文件') ? ['write_file', { path: laterTarget, content: 'LATER_TURN_ONLY\n' }]
    : !answered && text.includes('测试文件') ? ['write_file', { path: target, content: 'apple\norange\ngrape\n' }]
    : !answered && text.includes('MOVE_PROJECT_') ? ['ask_user_question', {questions:[{
      id:'destination', question:'换到目标项目吗？', multi_select:false, options:[
        {label:'leave', move_to:text.includes('MOVE_PROJECT_back') ? realpathSync.native(workspace) : moveTarget}, {label:'stay'},
      ],
    }]}]
    : !answered && text.includes('追问') ? ['ask_user_question', { questions: [{ id: 'choice', question: '使用哪种格式？', multi_select: false,
      options: [{ label: 'Markdown', description: '便于阅读' }, { label: 'JSON', description: '便于处理' }] }] }] : undefined;
  // Delegate turns use ordinary completions; the main conversation streams.
  // Respect the actual transport instead of giving the SDK SSE as a JSON body.
  if (delegateGoal && payload.stream !== true) {
    const message = call ? { role: 'assistant', content: null, tool_calls: [{ id: 'call-' + requests.length,
      type: 'function', function: { name: call[0], arguments: JSON.stringify(call[1]) } }] }
      : { role: 'assistant', content: delegateReports[delegateGoals.indexOf(delegateGoal)] };
    res.setHeader('Content-Type', 'application/json');
    res.end(JSON.stringify({ id: 'smoke-' + requests.length, object: 'chat.completion', created: Math.floor(Date.now()/1000),
      model: 'gui-test', choices: [{ index: 0, message, finish_reason: call ? 'tool_calls' : 'stop' }],
      usage: { prompt_tokens: 10, completion_tokens: 5, total_tokens: 15 } }));
    return;
  }
  res.setHeader('Content-Type', 'text/event-stream');
  const chunk = (delta, finish_reason = null) => res.write('data: ' + JSON.stringify({ id: 'smoke-' + requests.length,
    object: 'chat.completion.chunk', created: Math.floor(Date.now()/1000), model: 'gui-test',
    choices: [{ index: 0, delta, finish_reason }] }) + '\n\n');
  if (call) {
    chunk({ role: 'assistant', tool_calls: [{ index: 0, id: 'call-' + requests.length, type: 'function', function: { name: call[0], arguments: JSON.stringify(call[1]) } }] });
    chunk({}, 'tool_calls');
  } else {
    chunk({ role: 'assistant', reasoning_content: savedReasoning });
    if (delegateGoal) chunk({ content: delegateReports[delegateGoals.indexOf(delegateGoal)] });
    else if (delegateParent) chunk({ content: 'DELEGATE_GUI_PARENT_DONE' });
    else if (text.includes('慢速A')) { chunk({ content: '会话 A 正在运行。' }); await new Promise(r=>setTimeout(r, 2500)); chunk({ content: '\n\n会话 A 已完成。' }); }
    else if (text.includes('REASONING_VISIBLE_PROBE')) chunk({ content: 'VISIBLE_REASONING_PROBE_DONE' });
    else if (text.includes('REASONING_HIDDEN_PROBE')) chunk({ content: 'HIDDEN_REASONING_PROBE_DONE' });
    // The conversation restored after a relaunch reads a file first, then greets as the others do.
    else chunk({ content: answered && !text.includes('重启恢复测试') ? '操作完成，结果已核验。' : '你好，Astra 桌面连接成功。\n\n| 项目 | 状态 |\n| --- | --- |\n| 后端 | 已连接 |\n\n```python\nprint("hello")\n```' });
    chunk({}, 'stop');
  }
  res.end('data: [DONE]\n\n');
});
await new Promise(r => server.listen(0, '127.0.0.1', r));
const port = server.address().port;
const phoneProbe = createServer();
await new Promise(resolve => phoneProbe.listen(0, "127.0.0.1", resolve));
const phonePort = phoneProbe.address().port;
await new Promise(resolve => phoneProbe.close(resolve));
writeFileSync(join(folder, '.env'), '');
writeFileSync(join(folder, 'settings.json'), JSON.stringify({ selected_model: 'gui-test' }));
writeFileSync(join(folder, 'models.yaml'), `version: 1\nproviders:\n  test:\n    label: Local fixture\n    provider: openai-compatible\n    base_url: http://127.0.0.1:${port}/v1\n    api_key_env: ''\n    context_limit: 131072\n    capabilities: [tools, streaming, reasoning]\nmodels:\n  gui-test:\n    provider: openai-compatible\n    base_url: http://127.0.0.1:${port}/v1\n    api_key_env: ''\n    context_limit: 131072\n    capabilities: [tools, streaming, reasoning]\n`);
// A preset without credentials must lead to configuration, not an attempted switch.
const modelsPath=join(folder,'models.yaml');
writeFileSync(modelsPath,readFileSync(modelsPath,'utf8')+`  gui-review:\n    provider: openai-compatible\n    base_url: http://127.0.0.1:${port}/v1\n    api_key_env: ''\n    context_limit: 131072\n`);
writeFileSync(modelsPath,readFileSync(modelsPath,'utf8')+`  missing-model:\n    provider: openai-compatible\n    base_url: https://api.deepseek.com\n    api_key_env: GUI_MISSING_API_KEY\n    context_limit: 131072\n`);
const cleanEnv = Object.fromEntries(Object.entries(process.env).filter(([key]) => !/API_KEY|TOKEN|SECRET|^AGENT_|^ASTRA_|^LLM_|^SANDBOX_|^ELECTRON_/.test(key)));
const env = { ...cleanEnv, ASTRA_GUI_DISABLE_APPSHOT:'1', ASTRA_DELEGATE_CONCURRENCY:'2', ASTRA_DELEGATE_OWNER_CONCURRENCY:'2', ASTRA_LOCAL_MODE_FILE:join(root,'tests/fixtures/local_mode.py'), AGENT_PROJECT_ROOT:root, AGENT_PYTHON:process.env.AGENT_PYTHON || join(root,'.venv',process.platform==='win32'?'Scripts/python.exe':'bin/python'),
 ASTRA_ENV_FILE:join(folder,'.env'), ASTRA_HOME:folder, AGENT_SETTINGS_PATH:join(folder,'settings.json'), AGENT_SESSION_DIR:join(folder,'sessions'),
 AGENT_TASK_DB:join(folder,'tasks.db'), ASTRA_APPROVAL_DB:join(folder,'approvals.db'), ASTRA_EVENT_DB:join(folder,'events.db'),
 AGENT_MEMORY_PATH:join(folder,'memory.db'), AGENT_LEARNING_PATH:join(folder,'learning.db'), AGENT_SKILLS_PATH:join(folder,'skills'),
 AGENT_MODELS_FILE:join(folder,'models.yaml'), AGENT_USER_MODELS_FILE:join(folder,'missing-models.yaml'), AGENT_LOG_DIR:join(folder,'logs'),
 AGENT_MCP_CONFIG:join(folder,'missing-mcp.json'), AGENT_TOOL_POLICY:'locked', SANDBOX_DOCKER:'false', SANDBOX_WORKDIR:workspace, ASTRA_WORKSPACE:workspace, LEARNING_REVIEW_AUTO:'0',
 // The Native probe and fixture gateway must agree on a fixed, unused management port.
 ASTRA_TRUSTED_PROJECTS:moveTarget, ASTRA_PHONE_PORT:String(phonePort) };
let app;
const checks = [];
const passed = name => { checks.push(name); console.log('PASS', name); };
const snapshotName = (snapshot, id) => snapshot.sessions.find(s=>s.id===id).session;
async function bounded(promise,label,timeout) {
 let timer;
 try { return await Promise.race([promise,new Promise((_,reject)=>{timer=setTimeout(()=>reject(new Error(`${label} timed out after ${timeout} ms`)),timeout);})]); }
 finally { clearTimeout(timer); }
}
async function verifyProjectMove(page) {
 const current=()=>page.evaluate(async()=>{ const b=await window.astra.bootstrap();return b.sessions.find(s=>s.id===b.active); });
 const ready=async()=>expect.poll(async()=>{ const s=await current();return s?.status==='ready'&&!s.busy&&!s.questions.length; },{timeout:30000}).toBe(true);
 const input=page.getByRole('textbox',{name:'消息'});
 const submit=async text=>{await input.fill(text);await page.getByRole('button',{name:'发送',exact:true}).click();};
 const ask=async suffix=>{
   await submit('MOVE_PROJECT_'+suffix);
   const form=page.locator('form.interactive-card').filter({hasText:'换到目标项目吗？'});
   await expect(form).toBeVisible({timeout:20000});
   await expect(form).toContainText(suffix === "back" ? realpathSync.native(workspace) : moveTarget);
   assert.equal(await form.locator('input:checked').count(),0);
   return form;
 };
 const choose=async(form,move)=>{
   await form.locator('label').filter({hasText:move?'移动到':'留在当前项目'}).click();
   await form.getByRole('button',{name:'发送答复',exact:true}).click();
   await expect(form).toHaveCount(0);
 };
 await page.locator('button.new-chat').click();
 const waiting=await ask('steer');
 const beforeSteering=await current();
 const question=beforeSteering.questions[0];
 await page.evaluate(id=>{
   window.__moveEvents=[];
   window.astra.onEvents(events=>{
     for(const entry of events) if(entry.runtime===id && entry.event) {
       const {type,name,state,request_id}=entry.event;
       window.__moveEvents.push({type,name,state,request_id});
     }
   });
 },beforeSteering.id);
 await submit('项目不变，按补充信息继续。');
 await expect(waiting).toHaveCount(0,{timeout:10000});
 await ready();
 const expired=await page.evaluate(()=>window.__moveEvents.filter(e=>e.type==='user_question_resolved'));
 assert.deepEqual(expired.map(e=>[e.request_id,e.state]),[[question.request_id,'expired']]);
 assert.equal((await current()).id,beforeSteering.id);
 assert.equal((await current()).workspace,beforeSteering.workspace);
 const late=await page.evaluate(async ({id,q})=>window.astra.send(id,{type:'user_question_response',
   request_id:q.request_id,move_id:q.move_id,answers:[{id:q.questions[0].id,selected:['leave']}]})
   .then(()=>false,()=>true),{id:beforeSteering.id,q:question});
 assert.ok(late);
 passed('accepted steering retires a blocking move card without a click and rejects a late answer');

 await page.locator('button.new-chat').click();
 await submit('PROJECT_ORIGINAL_HISTORY_937');
 await page.getByText('你好，Astra 桌面连接成功。',{exact:true}).waitFor();
 await ready();
 const old=await current(), source=realpathSync.native(old.workspace);
 const file=join(env.AGENT_SESSION_DIR,old.session+'.json');
 const header=()=>JSON.parse(readFileSync(join(env.AGENT_SESSION_DIR,old.session+'.header.json'),'utf8'));
 const n=requests.length;
 const first=await ask('decline');
 await expect(first).toContainText(source);
 await page.evaluate(id=>{
   window.__listedDuringMove=false;
   window.astra.onEvents(events=>{
     if(events.some(e=>e.runtime===id && e.event?.type==='tool_result' && e.event.name==='session'))
       window.__listedDuringMove=true;
   });
 },old.id);
 // An acknowledgement for the same submission must not invalidate this live card.
 await page.evaluate(async id=>{
   const s=(await window.astra.bootstrap()).sessions.find(s=>s.id===id);
   await window.astra.send(id,{type:'message',text:'MOVE_PROJECT_decline',submission_id:s.questions[0].submission_id});
 },old.id);
 await submit('/session --all');
 await page.waitForFunction(()=>window.__listedDuringMove);
 await expect(first).toBeVisible();
 await choose(first,false);await ready();
 assert.equal((await current()).id,old.id);assert.equal(header().workspace,source);
 assert.equal(requests.length,n+2);
 passed('staying in the project keeps the original conversation and workspace');
 // Hold the actual writer lease as soon as the original child exits. No second backend or lock deletion.
 const second=await ask('lease');
 const holder=spawn(env.AGENT_PYTHON,['-u','-c',[
   'from agent.ui.session_ownership import claim_session, SessionLeaseUnavailable',
   'import sys,time',
   'print("waiting")',
   'while True:',
   ' try: lease=claim_session(sys.argv[1]);break',
   ' except SessionLeaseUnavailable: time.sleep(.002)',
   'print("held");sys.stdin.readline()',
 ].join('\n'),file],{cwd:root,env:{...env,PYTHONPATH:root},stdio:['pipe','pipe','inherit']});
 let lease='';holder.stdout.on('data',d=>{lease+=d;});
 const exited=new Promise(resolve=>holder.once('close',resolve));
 const recover=page.getByRole('button',{name:'按保存记录重新打开'});
 try {
   await until(()=>lease.includes('waiting'),'lease fixture');
   await input.fill('未发送的移动草稿');
   await choose(second,true);
   await expect(recover).toBeVisible({timeout:35000});
   assert.ok(lease.includes('held'));assert.equal(header().workspace,source);
   await expect(page.getByText('已移到 new project，发消息继续',{exact:true})).toHaveCount(0);
 } finally {
   holder.stdin.end();
   await bounded(exited,'release fixture lease',5000).catch(e=>{holder.kill();throw e;});
 }
 const recoveryCard=page.locator('.interactive-card').filter({has:recover});
 await expect(recoveryCard.locator('.move-directory')).toHaveText(source);
 // Windows cannot rename a folder that another open conversation works in.
 await page.evaluate(id=>window.astra.close(id),beforeSteering.id);
 const savedSource=join(realpathSync.native(fixtureRoot),'saved-source');
 assert.equal(source,realpathSync.native(workspace));
 renameSync(source,savedSource);
 try {
   mkdirSync(source);
   assert.notEqual(statSync(savedSource).ino,statSync(source).ino);
   await recover.click();
   await expect(recoveryCard).toContainText('目录已被替换');
   assert.equal((await current()).status,'disconnected');
   assert.equal(header().workspace,source);
   await expect(input).toHaveValue('未发送的移动草稿');
   assert.equal(requests.length,n+4);
 } finally {
   if(existsSync(source)) renameSync(source,join(realpathSync.native(fixtureRoot),'replaced-source'));
   renameSync(savedSource,source);
 }
 passed('recovery names the saved folder and refuses a same-path replacement while preserving the draft');
 await recover.click();await ready();
 assert.equal((await current()).session,old.session);
 await expect(input).toHaveValue('未发送的移动草稿');
 assert.equal(requests.length,n+4);
 passed('lease conflict stops a move and recovery reopens recorded history without resending');
 const third=await ask('accept');
 await input.fill('移动后仍在的草稿');
 await choose(third,true);
 await expect(page.getByText('已移到 new project，发消息继续',{exact:true})).toBeVisible({timeout:35000});
 await ready();
 const after=await current();
 assert.equal(after.session,old.session);assert.notEqual(after.id,old.id);
 assert.equal(after.branchId,old.branchId);assert.equal(after.workspace,moveTarget);
 assert.equal(header().workspace,moveTarget);assert.ok(existsSync(source));
 await expect(input).toHaveValue('移动后仍在的草稿');
 assert.ok(after.messages.some(m=>m.role==='user' && m.content==='PROJECT_ORIGINAL_HISTORY_937'));
 // The first row may be outside the virtualized transcript after the three tool turns.
 await expect.poll(async()=>{
   await page.locator('.messages-scroll').evaluate(el=>{ el.scrollTop=0; });
   return page.locator('.message.user').filter({hasText:'PROJECT_ORIGINAL_HISTORY_937'}).isVisible();
 },{timeout:10000}).toBe(true);
 assert.equal(after.tools.filter(t=>t.name==='ask_user_question' && t.historical).length,3);
 assert.equal(requests.length,n+6);
 const prior=requests.at(-1).messages;
 assert.ok(!JSON.stringify(prior).includes('PROJECT_MOVE_TARGET_INSTRUCTION_937'));
 await submit('CHECK_TARGET_INSTRUCTION_937');
 await expect.poll(()=>requests.length).toBe(n+7); await ready();
 const next=requests.at(-1).messages;
 assert.equal(requests.length,n+7);
 assert.ok(JSON.stringify(next).includes('PROJECT_MOVE_TARGET_INSTRUCTION_937'));
 const results=messages=>messages.filter(m=>m.role==='tool').map(m=>[m.tool_call_id,m.content]);
 assert.deepEqual(results(next),results(prior));
 for (const [id] of results(next)) assert.equal(next.filter(m=>m.tool_calls?.some(c=>c.id===id)).length,1);
 passed('same saved session, branch, tool results and draft move once; only the next message uses target guidance');
 await page.evaluate(id=>{
   window.__moveRestart=false;
   window.astra.onEvents(events=>{
     if (events.some(e=>e.runtime===id&&e.event?.type==='backend_hello')) window.__moveRestart=true;
   });
 },after.id);
 await submit('/restart');
 await page.waitForFunction(()=>window.__moveRestart);
 await ready();
 assert.equal((await current()).workspace,moveTarget);
 assert.equal(requests.length,n+7);
 passed('controlled restart cannot replay the one-use move startup guard');
 const fourth=await ask('back');
 await choose(fourth,true);
 await page.locator('button.personal-entry').click();
 await expect.poll(async()=>(await current())?.personal).toBe(true);
 finishBackgroundMove();
 await expect.poll(async()=>page.evaluate(async name=>
   (await window.astra.bootstrap()).sessions.filter(s=>s.session===name).map(s=>[s.status,s.workspace]),old.session),
   {timeout:35000}).toEqual([['ready',source]]);
 assert.equal((await current()).personal,true);
 assert.equal(header().workspace,source);
 assert.equal(requests.length,n+9);
 passed('moving the original session back while viewing another conversation keeps focus there');
}

function terminateFixture(app) {
 const child=app.process();
 if(child.exitCode!==null||child.signalCode!==null)return;
 const pid=child.pid;assert.ok(Number.isSafeInteger(pid)&&pid>0,'only terminate this fixture Electron PID');
 if(process.platform==='win32')execFileSync('taskkill.exe',['/PID',String(pid),'/T','/F'],{timeout:5000,windowsHide:true});
 else {
   const rows=execFileSync('ps',['-axo','pid=,ppid='],{encoding:'utf8',timeout:3000}).trim().split('\n').map(line=>line.trim().split(/\s+/).map(Number));
   const owned=new Set([pid]);
   for(let changed=true;changed;){changed=false;for(const [id,parent] of rows)if(owned.has(parent)&&!owned.has(id)){owned.add(id);changed=true;}}
   for(const id of [...owned].reverse())try{process.kill(id,'SIGKILL');}catch(error){if(error.code!=='ESRCH')throw error;}
 }
}
try {
 app = await launchElectron({ args:[join(root,'ui-gui')], env, timeout:30000 });
 const page = await app.firstWindow();
 const errors = []; page.on('pageerror', e=>errors.push(e.message));
 const idle = async () => {
   const deadline = Date.now() + 30000;
   while (Date.now() < deadline) {
     const sessions = await page.evaluate(async () => (await window.astra.bootstrap()).sessions);
     if (sessions.length && sessions.every(s => !s.busy && !s.approvals.length && !s.questions.length
       && (!s.info.task_status?.task || ['completed', 'failed', 'cancelled'].includes(s.info.task_status.task.status)))) return;
     await new Promise(r => setTimeout(r, 100));
   }
   throw new Error('Backend tasks did not settle');
 };
 const submit = async text => { await page.getByRole('textbox',{name:'消息'}).fill(text); await page.getByRole('button',{name:'发送',exact:true}).click(); };
 // While the list follows the newest message, a row whose measurement is still on its way pins it back to
 // the bottom once, and a single scroll made in that moment is undone. The scroll is repeated until it holds.
 const scrollToTop = () => page.waitForFunction(()=>new Promise(done=>{
   const scroll=document.querySelector('.messages-scroll'); scroll.scrollTop=0;
   requestAnimationFrame(()=>requestAnimationFrame(()=>done(scroll.scrollTop===0)));
 }));
 await page.getByRole('textbox',{name:'消息'}).waitFor();
 await page.evaluate(()=>{window.__events=[];window.astra.onEvents(e=>window.__events.push(...e.map(x=>({type:x.event?.type,message:x.event?.message}))));});
 await page.screenshot({path:join(output,'welcome.png')}); passed('window and sandboxed preload');
 // The desktop's backend children. The background host starts the personal thread's at launch, before any
 // conversation, so the ones running now are its; a later transport-loss test kills only the window's own.
 const hostPid=await app.evaluate(()=>process.pid);
 const childBackends=async()=>process.platform==='win32'
   ? [JSON.parse(execFileSync('powershell.exe',['-NoProfile','-Command',`ConvertTo-Json -Compress -InputObject @(Get-CimInstance Win32_Process | Where-Object { $_.ParentProcessId -eq ${hostPid} -and $_.CommandLine -match '-m agent.cli.backend' } | ForEach-Object { $_.ProcessId })`],{encoding:'utf8'})||'[]')].flat()
   : execFileSync('ps',['-axo','pid=,ppid=,command='],{encoding:'utf8'}).split('\n').flatMap(line=>{
       const match=line.trim().match(/^(\d+)\s+(\d+)\s+(.+)$/);
       return match&&Number(match[2])===hostPid&&match[3].includes('-m agent.cli.backend')?[Number(match[1])]:[];
     });
 await page.waitForFunction(async()=>(await window.astra.bootstrap()).sessions.some(s=>s.personal));
 const personalBackends=await childBackends();
 assert.equal(personalBackends.length,1,'the background host runs the personal thread from launch');
 // Command help operates on the local draft; completion never sends a command.
 const composerInput=page.getByRole('textbox',{name:'消息'});
 const suggestions=page.getByRole('listbox',{name:'指令建议'});
 const compactHeight=await page.locator('.composer').evaluate(el=>el.getBoundingClientRect().height);
 assert.ok(compactHeight<105,`empty composer should be compact, got ${compactHeight}`);
 await composerInput.fill('/'); await suggestions.getByRole('option').first().waitFor();
 const initialSuggestion=await composerInput.getAttribute('aria-activedescendant');
 await composerInput.press('ArrowDown'); assert.notEqual(await composerInput.getAttribute('aria-activedescendant'),initialSuggestion);
 await composerInput.press('ArrowUp'); assert.equal(await composerInput.getAttribute('aria-activedescendant'),initialSuggestion);
 await page.screenshot({path:join(output,'command-help.png')});
 await composerInput.fill('/模型'); await suggestions.getByRole('option').filter({hasText:'/model'}).click();
 assert.equal(await composerInput.inputValue(),'/model'); assert.equal(await suggestions.count(),0);
 assert.equal(await composerInput.evaluate(el=>el===document.activeElement),true);
 await composerInput.fill('/bar'); await composerInput.press('Enter');
 assert.equal(await composerInput.inputValue(),'/bar ');
 await suggestions.getByRole('option').filter({hasText:'/bar leave'}).click();
 assert.equal(await composerInput.inputValue(),'/bar leave');
 await composerInput.fill('/sandbox nat');
 await suggestions.getByRole('option').filter({hasText:'WSL2'}).click();
 assert.equal(await composerInput.inputValue(),'/sandbox native');
 await composerInput.fill('/sandbox str');
 await suggestions.getByRole('option').filter({hasText:'CLI'}).waitFor();
 await composerInput.press('Tab'); assert.equal(await composerInput.inputValue(),'/sandbox strict');
 await composerInput.fill('/memory wiki st');
 await suggestions.getByRole('option').filter({hasText:'Wiki 状态'}).click();
 assert.equal(await composerInput.inputValue(),'/memory wiki status');
 await composerInput.fill('/memory wiki sh');
 await composerInput.press('Tab'); assert.equal(await composerInput.inputValue(),'/memory wiki show ');
 await expect(suggestions.getByRole('status')).toContainText('页面编号');
 await composerInput.press('p'); await composerInput.press('1');
 assert.equal(await composerInput.inputValue(),'/memory wiki show p1');
 await composerInput.fill('/memory wiki rev');
 await composerInput.press('Tab'); assert.equal(await composerInput.inputValue(),'/memory wiki revoke');
 await composerInput.fill('/memory wiki revoke m');
 await composerInput.press('Tab'); assert.equal(await composerInput.inputValue(),'/memory wiki revoke merge');
 // Approval help lists the tiers, then opens the review settings one step at a time from the keyboard.
 await composerInput.fill('/approval ');
 await page.screenshot({path:join(output,'approval-help.png'),animations:'disabled'});
 for(let i=0;i<4;i++) await composerInput.press('ArrowDown');
 await composerInput.press('Enter'); assert.equal(await composerInput.inputValue(),'/approval review ');
 await suggestions.getByRole('option').filter({hasText:'发送内容与同意'}).waitFor();
 await page.screenshot({path:join(output,'approval-review-help.png'),animations:'disabled'});
 await composerInput.press('Tab'); assert.equal(await composerInput.inputValue(),'/approval review status ');
 await suggestions.getByRole('option').filter({hasText:'正式审查：附派活背景'}).click();
 assert.equal(await composerInput.inputValue(),'/approval review status auto handoff');
 // The window's own sessions: the personal thread is the background host's, always there and never a draft.
 const ownSessions=async()=>(await page.evaluate(()=>window.astra.bootstrap())).sessions.filter(s=>!s.personal);
 assert.equal((await ownSessions()).length,0);
 assert.equal(requests.length,0);
 await composerInput.fill('/bar output ');
 assert.equal(await suggestions.getByRole('option').count(),3);
 await composerInput.press('Tab'); assert.equal(await composerInput.inputValue(),'/bar output atomic');
 assert.equal(await suggestions.count(),0);
 await composerInput.fill('/bar'); await composerInput.press('Escape');
 assert.equal(await composerInput.inputValue(),'/bar'); assert.equal(await suggestions.count(),0);
 await composerInput.fill('/min');
 await composerInput.evaluate(el=>el.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',code:'Enter',isComposing:true,bubbles:true,cancelable:true})));
 assert.equal(await composerInput.inputValue(),'/min');
 await composerInput.press('Shift+Enter'); assert.equal(await suggestions.count(),0);
 await composerInput.fill(Array.from({length:20},(_,i)=>`草稿第 ${i} 行`).join('\n'));
 assert.ok(await composerInput.evaluate(el=>el.scrollHeight>el.clientHeight&&el.clientHeight<=220));
 await composerInput.fill(''); assert.ok(await page.locator('.composer').evaluate(el=>el.getBoundingClientRect().height)<105);
 passed('compact composer grows and shrinks; slash matching, keyboard, pointer and IME never dispatch during completion');
 for(let i=0;i<8;i++) await page.getByRole('button',{name:'新对话',exact:false}).click();
 assert.equal((await ownSessions()).length,0);
 await page.getByRole('textbox',{name:'消息'}).fill('空白页草稿');
 await page.getByRole('button',{name:'新对话',exact:false}).click();
 assert.equal(await page.getByRole('textbox',{name:'消息'}).inputValue(),'空白页草稿');
 passed('repeated New conversation keeps one local blank page and preserves draft');
 await page.locator('.model-button').click();
 await page.getByRole('dialog',{name:'选择模型',exact:true}).waitFor();
 await page.locator('.models button').filter({hasText:'missing-model'}).waitFor();
 // The picker reads top to bottom: the search across the dialog, the list under it, the footer last.
 assert.deepEqual(await page.evaluate(()=>{const box=s=>document.querySelector('[role=dialog] '+s).getBoundingClientRect(),dialog=box('.model-picker'),search=box('.model-search'),list=box('.model-picker .models'),foot=box('.model-picker-footer');
  return {wide:search.width>dialog.width*0.8,listBelow:list.top>=search.bottom,footLast:foot.top>=list.bottom};}),{wide:true,listBelow:true,footLast:true});
 await page.locator('.models button').filter({hasText:'missing-model'}).click();
 await page.getByRole('dialog',{name:'模型与账号'}).waitFor();
 for(let i=0;i<2;i++) await page.locator('.models button').filter({hasText:'missing-model'}).click();
 assert.equal(await page.getByLabel('提供商 / 计费路线').inputValue(),'deepseek');
 await page.getByText(/尚未连接。请在右侧登录/).waitFor();
 assert.equal(await page.locator('.message.error').count(),0);
 const blank=await ownSessions();
 assert.equal(blank.length,1); assert.equal(blank[0].isDraft,true);
 assert.equal(blank[0].tools.length,0); assert.equal(requests.length,0);
 const failure=await page.evaluate(async()=>{
   const b=await window.astra.bootstrap(); const s=b.sessions.find(s=>!s.personal);
   try {await window.astra.send(s.id,{type:'select_model',model_key:s.info.model_info.models.find(m=>m.name==='missing-model').key,request_id:'missing-test'});return '';}
   catch(e){return String(e);}
 });
 assert.match(failure,/Missing API key/);
 await page.waitForFunction(async()=> (await window.astra.bootstrap()).sessions.find(s=>!s.personal).info.gui_model_result?.code==='provider_not_configured');
 assert.equal(await page.locator('.message.error').count(),0);
 await page.screenshot({path:join(output,'model-connection-guidance.png')});
 await page.getByRole('button',{name:'关闭',exact:true}).click();
 for(let i=0;i<8;i++) await page.getByRole('button',{name:'新对话',exact:false}).click();
 const ids=await page.evaluate(async()=>Promise.all(Array.from({length:5},()=>window.astra.create({}))).then(rs=>rs.map(r=>r.id)));
 assert.equal(new Set(ids).size,1); assert.equal((await ownSessions()).length,1);
 // The personal thread runs beside them, at the top of the sidebar, and cannot be closed.
 await page.getByRole('button',{name:'Lyra',exact:true}).waitFor();
 const personal=(await page.evaluate(()=>window.astra.bootstrap())).sessions.find(s=>s.personal);
 assert.ok(personal&&!personal.isDraft&&personal.session==='personal');
 assert.match(await page.evaluate(id=>window.astra.close(id).then(()=>'',e=>String(e)),personal.id),/不能关闭/);
 passed('the personal thread is always open beside the window\'s sessions and cannot be closed');
 assert.equal(await page.locator('.open-session').count(),0);
 assert.equal(await page.locator('.topbar .title').innerText(),'新对话');
 passed('missing credentials guide setup; failed selection stays local; concurrent setup reuses one draft backend');
 // Bind the reused host draft in the renderer before simulating disconnect.
 await page.locator('.model-button').click();
 await page.getByRole('dialog',{name:'选择模型',exact:true}).waitFor();
 await page.getByRole('button',{name:'关闭',exact:true}).click();
 // Fail before admission: an unpersisted draft must stay visible.
 // Explicit close now releases a runtime. Kill only this fixture's Python child
 // to simulate transport loss while preserving its renderer/runtime identity.
 const backendPids=(await childBackends()).filter(pid=>!personalBackends.includes(pid));
 assert.equal(backendPids.length,1,'only the isolated draft backend should be running beside the personal thread');
 process.kill(backendPids[0],'SIGKILL');
 await page.waitForFunction(async()=> (await window.astra.bootstrap()).sessions.filter(s=>!s.personal).every(s=>s.status==='disconnected'));
 await submit('发送失败仍保留的草稿');
 await page.getByRole('alert').filter({hasText:/Backend|后端/}).waitFor();
 assert.equal(await page.getByRole('textbox',{name:'消息'}).inputValue(),'发送失败仍保留的草稿');
 await page.getByRole('button',{name:'关闭提示',exact:true}).click();
 await page.getByRole('button',{name:'新对话',exact:false}).click();
 passed('pre-admission failure preserves visible blank-page draft');
 await submit('你好');
 await page.getByText('你好，Astra 桌面连接成功。',{exact:true}).waitFor({timeout:30000}); await idle();
 const first = (await page.evaluate(()=>window.astra.bootstrap())).active;
 assert.equal(requests.length, 1); passed('first message creates backend and executes once');
 const requestCountBeforeTimeline=requests.length;
 await page.getByRole('button',{name:'执行详情',exact:true}).click();
 await page.getByRole('tab',{name:'上下文',exact:true}).click();
 await page.locator('.request-metrics').first().waitFor();
 const timelineResult=await page.evaluate(async()=>{
   const b=await window.astra.bootstrap(),s=b.sessions.find(s=>s.id===b.active);
   return window.astra.query('request_timeline',{name:s.session,mode:s.mode});
 });
 assert.ok(timelineResult.records.length>0);assert.ok(timelineResult.records[0].request_id);
 assert.ok(timelineResult.records[0].total_ms>=0);assert.equal(requests.length,requestCountBeforeTimeline);
 await page.screenshot({path:join(output,'request-timeline.png')});
 await page.getByRole('button',{name:'关闭详情',exact:true}).click();
 passed('request timeline reads actual request metrics without an additional model call');
 await page.locator('.model-button').click(); await page.getByRole('dialog',{name:'选择模型',exact:true}).waitFor();
 await page.getByRole('button',{name:'模型与账号',exact:false}).click();
 await page.getByRole('dialog',{name:'模型与账号'}).waitFor();
 await page.getByLabel('提供商 / 计费路线').selectOption('codex');
 await page.getByRole('button',{name:'登录 ChatGPT',exact:true}).waitFor();
 await page.screenshot({path:join(output,'models.png')});
 await page.getByRole('button',{name:'关闭',exact:true}).click(); passed('ChatGPT login entry and model catalogue');
 const beforeReviewConsent = requests.length;
 await submit('/approval review model test::gui-test');
 await page.getByText(/已保存审查模型/).last().waitFor();
 await submit('/approval shadow on');
 const reviewNotice = page.locator('.message').filter({hasText:'/approval review allow shadow'}).last();
 await reviewNotice.waitFor();
 const disclosure = await reviewNotice.innerText();
 assert.ok(disclosure.includes(`http://127.0.0.1:${port}/v1`) && disclosure.includes('test::gui-test') && disclosure.includes('none'));
 const allowReview = disclosure.match(/\/approval review allow shadow [0-9a-f]{24}/)?.[0];
 assert.ok(allowReview);
 await submit(allowReview);
 await page.getByText(/已记录 shadow/).last().waitFor();
 await submit('/approval review returns tiered');
 await page.getByText(/工具返回范围已设为 tiered/).last().waitFor();
 await submit('/approval review status shadow');
 const tieredNotice = page.locator('.message').filter({hasText:'工具返回为 tiered'}).last();
 await tieredNotice.waitFor();
 const tieredText = await tieredNotice.innerText();
 assert.ok(tieredText.includes('待确认') && tieredText.includes('16') && tieredText.includes('640'));
 const tieredAllow = tieredText.match(/\/approval review allow shadow [0-9a-f]{24}/)?.[0];
 assert.ok(tieredAllow && tieredAllow !== allowReview);
 await submit(tieredAllow);
 await page.getByText(/已记录 shadow/).nth(1).waitFor();
 await submit('/approval review revoke shadow');
 await page.getByText(/已撤回 shadow/).last().waitFor();
 await submit('/approval review returns none');
 await page.getByText(/工具返回范围已设为 none/).last().waitFor();
 await submit('/approval review rules set [{"id":"desktop-rule","kind":"tool","pattern":"desktop_fixture"}]');
 await page.getByText(/desktop-rule.*manual\/auto\/yolo.*生效/).last().waitFor();
 await submit('/approval review policy set {"environment":"Desktop review fixture"}');
 await page.getByText(/已保存审查偏好/).last().waitFor();
 await submit('/approval review policy shadow on');
 const policyNotice = page.locator('.message').filter({hasText:'本次策略'}).last();
 await policyNotice.waitFor();
 const policyText = await policyNotice.innerText();
 assert.ok(policyText.includes('Desktop review fixture') && policyText.includes('待确认'));
 await submit(policyText.match(/\/approval review allow shadow [0-9a-f]{24}/)[0]);
 await submit('/approval review policy shadow off');
 await submit('/approval review rules set []');
 await page.getByText(/全局硬拒绝规则为空/).last().waitFor();
 await verifyPermissions(page, app, folder, `http://127.0.0.1:${port}/v1/chat/completions`, output);
 passed('desktop permission drafts, concurrent edits, scoped consent and narrow layout');
 await submit('/approval shadow off');
 await page.getByText(/Approval shadow review: off/).last().waitFor();
 assert.equal(requests.length, beforeReviewConsent);
 passed('review consent shows its destination, data and purpose before local confirmation and revocation');
 await submit('请写入测试文件');
 await page.getByRole('button',{name:'允许一次',exact:true}).waitFor({timeout:15000});
 assert.equal(existsSync(target), false);
 await page.getByRole('button',{name:'允许一次',exact:true}).click(); await idle();
 assert.equal(readFileSync(target,'utf8'), 'apple\norange\ngrape\n'); passed('approval gates actual file write');
 await page.getByRole('button',{name:'执行详情',exact:true}).click(); await page.getByRole('tab',{name:'改动',exact:true}).click();
 await page.locator('.file-row').first().waitFor(); await page.locator('.file-row').first().click();
 await page.locator('.diff').waitFor(); await page.screenshot({path:join(output,'conversation-diff.png')});
 await page.getByRole('button',{name:'关闭详情',exact:true}).click(); passed('real change ledger and snapshots');
 // A conversation card identifies its original turn even after a later turn writes another file.
 const originalChange = await page.evaluate(async()=>{const boot=await window.astra.bootstrap();return window.astra.query('changes',{turn:1},boot.active);});
 await submit('请写入第二个测试文件');
 await page.getByRole('button',{name:'允许一次',exact:true}).waitFor({timeout:15000});
 await page.getByRole('button',{name:'允许一次',exact:true}).click(); await idle();
 assert.equal(readFileSync(laterTarget,'utf8'),'LATER_TURN_ONLY\n');
 const olderCard=page.locator('.turn-changes').filter({hasText:'receipt.txt'}).first();
 await olderCard.getByRole('button',{name:'查看改动',exact:true}).click();
 await expect(page.getByRole('combobox',{name:'选择改动回合'}).locator('option:checked')).toHaveText(new RegExp(`回合 ${originalChange.record.turn_seq} ·`));
 await expect(page.locator('.details-panel .file-row')).toHaveCount(1);
 await expect(page.locator('.details-panel .file-row')).toContainText('receipt.txt');
 await page.locator('.details-panel .file-row').click();
 await expect(page.locator('.diff')).toContainText('orange');
 await expect(page.locator('.diff')).not.toContainText('LATER_TURN_ONLY');
 await page.getByRole('button',{name:'关闭详情',exact:true}).click();
 passed('earlier change card and file snapshot retain exact turn identity after a newer write');
 await submit('核对项目规则');
 const guardCard = page.locator('.approval').filter({hasText:'确认受保护文件操作'});
 await expect(guardCard.getByRole('note')).toContainText('U+202E，偏移 1600，共 1 处');
 await expect(guardCard.locator('[data-approval-choice]')).toHaveCount(2);
 assert.equal(existsSync(guardTarget), false);
 await guardCard.getByRole('button',{name:'允许一次',exact:true}).click(); await idle();
 assert.equal(readFileSync(guardTarget,'utf8'), guardContent);
 passed('protected file approval shows the late Unicode finding and publishes the reviewed bytes');
 if(process.platform==='darwin'){
   const selected=()=>JSON.parse(readFileSync(join(folder,'settings.json'),'utf8')).sandbox_mode;
   await page.getByTitle('工具审批设置').click();
   const nativePanel=page.getByRole('dialog',{name:'权限与对话模式'});
   await nativePanel.locator('summary').filter({hasText:'执行沙箱'}).click();
   await nativePanel.getByLabel('执行环境').selectOption('native');
   await nativePanel.getByRole('button',{name:'应用到当前会话并保存启动偏好'}).click();
   await nativePanel.getByText(/NativeSandbox.*macOS Seatbelt/).waitFor();
   await nativePanel.getByRole('button',{name:'关闭',exact:true}).click();
   await expect.poll(selected,{timeout:15000}).toBe('native');
   await submit('核对单次宿主执行');
   const hostCard=page.locator('.approval').filter({hasText:'允许这一次宿主执行'});
   const note=hostCard.getByRole('note');
   for(const fact of ['Native → 本次宿主执行','联网','写入测试收据','SHA-256']) await expect(note).toContainText(fact);
   await expect(hostCard.locator('[data-approval-choice]')).toHaveCount(2);
   assert.equal(existsSync(nativeReceipt),false);
   await hostCard.getByRole('button',{name:'允许一次',exact:true}).click(); await idle();
   assert.equal(readFileSync(nativeReceipt,'utf8'),'approved');
   await submit('/sandbox off');
   await expect.poll(selected,{timeout:15000}).toBe('local');
   passed('Native approval discloses host files and network before one real macOS dispatch');
 }
 await submit('请追问格式'); await page.getByRole('radio',{name:'Markdown 便于阅读'}).check();
 await page.getByRole('button',{name:'发送答复',exact:true}).click(); await idle(); passed('structured question and same-turn continuation');
 const plan = page.getByRole('region', {name:'工作计划'});
 await expect(plan).toHaveCount(0);
 const toggle = plan.getByRole('button');
 const changePlan = async (message, before) => {
   await submit(message);
   const allow = page.locator('.approval').filter({hasText:'更新计划'}).getByRole('button',{name:'允许一次',exact:true});
   await allow.waitFor({timeout:15000});
   if (before) await expect(toggle).toContainText(before);
   else await expect(plan).toHaveCount(0);
   await allow.click();
 };
 await changePlan('建立测试计划', '');
 await expect(toggle).toContainText('已完成 1/3');
 await expect(toggle).toContainText('修改逻辑');
 await idle();
 await page.locator('.composer-wrap').screenshot({path:join(output, 'working-plan-collapsed.png')});
 await toggle.click();
 await expect(plan.getByRole('listitem')).toHaveText(['已完成检查输入', '进行中修改逻辑', '等待中运行测试']);
 const planBounds = await app.evaluate(({BrowserWindow}) => {
   const window = BrowserWindow.getAllWindows()[0], bounds = window.getBounds();
   window.setContentSize(920, 680); return bounds;
 });
 await expect.poll(() => plan.evaluate(el => el.scrollWidth <= el.clientWidth &&
   el.getBoundingClientRect().bottom <= document.querySelector('.composer').getBoundingClientRect().top)).toBe(true);
 await page.locator('.composer-wrap').screenshot({path:join(output, 'working-plan.png')});
 await app.evaluate(({BrowserWindow}, bounds) => BrowserWindow.getAllWindows()[0].setBounds(bounds), planBounds);
 await changePlan('更新测试计划', '1/3');
 await expect(toggle).toContainText('已完成 2/3');
 await expect(toggle).toContainText('运行测试');
 await expect(toggle).toHaveAttribute('aria-expanded','true');
 await idle();
 await changePlan('完成测试计划', '2/3');
 await expect(toggle).toContainText('已完成 3/3');
 await expect(toggle).toHaveAttribute('aria-expanded','false');
 await idle();
 await changePlan('清空测试计划', '3/3');
 await expect(plan).toHaveCount(0);
 await idle();
 passed('live session plan expands, follows updates, collapses when complete and disappears when cleared');
 // Three real children read the approved file and then pause at the HTTP
 // fixture. Their progress and terminal events must retain distinct identity.
 await page.evaluate(()=>{
   window.__delegateEvents=[];
   window.astra.onEvents(events=>{for(const entry of events) if(entry.event?.type==='delegate_status') window.__delegateEvents.push(entry.event);});
 });
 const git = (cwd, ...args) => execFileSync('git', ['-c', 'user.name=Fixture', '-c', 'user.email=smoke@example.invalid', ...args],
   {cwd, encoding:'utf8', windowsHide:true}).trim();
 git(workspace, 'init', '-q', '-b', 'main');
 git(workspace, 'add', 'receipt.txt');
 git(workspace, 'commit', '-qm', 'receipt fixture');
 await submit('DELEGATE_GUI_TEST');
 // Pin this fixture to two active children, independently of production defaults:
 // the third must stay queued until one report releases its execution slot.
 // The loopback route also retains the local model's one-request limit, so
 // never require two blocked HTTP reports to arrive at the same time.
 await until(()=>[...delegateGates.values()].some(gate=>gate.reached),'A delegate did not reach its report gate');
 const delegateSummary=page.getByTestId('delegate-summary');
 let summaryWaitError;
 try {
   await delegateSummary.filter({hasText:'3 项进行中'}).waitFor(); assert.match(await delegateSummary.innerText(),/3 项进行中/);
   // The isolated worker is counted while its checkout is created; its goal appears once its run is recorded.
   for(const goal of delegateGoals) await delegateSummary.filter({hasText:goal}).waitFor();
 } catch (error) {
   summaryWaitError=error;
 }
 await delegateSummary.click();
 // The summary opens the subagent page, and the cards are there, not among the tool receipts.
 await page.getByRole('tab',{name:/子代理/,selected:true}).waitFor();
 if(summaryWaitError) {
   const cards=await page.locator('section[aria-label="子代理"] article').allInnerTexts();
   throw new Error(`Delegate summary wait failed. Subagent cards:\n${cards.join('\n\n') || '(no cards)'}`, {cause:summaryWaitError});
 }
 const delegateCards=page.locator('section[aria-label="子代理"] article[data-delegate-id]');
 await page.waitForFunction(()=>document.querySelectorAll('section[aria-label="子代理"] article[data-status="running"]').length===2
   &&document.querySelectorAll('section[aria-label="子代理"] article[data-status="queued"]').length===1);
 const delegateIds=(await delegateCards.evaluateAll(cards=>cards.map(card=>card.dataset.delegateId))).sort();
 assert.equal(new Set(delegateIds).size,3);
 const checkoutCard = delegateCards.filter({has:page.locator('.delegate-goal',{hasText:delegateGoals[0]})});
 const checkoutPath = await checkoutCard.locator('.delegate-worktree code').first().innerText();
 // Git can expand a Windows 8.3 temp path. Both paths must identify the same directory.
 const checkoutParent = statSync(resolve(checkoutPath, '..'), { bigint: true });
 const delegateRoot = statSync(join(workspace, '.astra', 'delegate-worktrees'), { bigint: true });
 assert.deepEqual([checkoutParent.dev, checkoutParent.ino], [delegateRoot.dev, delegateRoot.ino]);
 git(checkoutPath, 'commit', '--allow-empty', '-qm', 'isolated result');
 const checkoutHead = git(checkoutPath, 'rev-parse', 'HEAD');
 const firstFinishedGoal=delegateGoals.find(goal=>delegateGates.get(goal).reached);
 assert.ok(firstFinishedGoal,'one reader has reached its report gate');
 await page.waitForFunction(goal=>window.__delegateEvents.some(event=>event.goal===goal&&event.current_tool==='read_file'),firstFinishedGoal);
 const delegateBounds=await app.evaluate(({BrowserWindow})=>{
   // Layout assertions measure the web contents, not native window borders.
   const window=BrowserWindow.getAllWindows()[0];const bounds=window.getBounds();window.setContentSize(1320,820);return bounds;
 });
 await page.waitForFunction(()=>innerWidth>1250);
 await page.screenshot({path:join(output,'delegates-running-wide.png')});
 await app.evaluate(({BrowserWindow})=>BrowserWindow.getAllWindows()[0].setContentSize(1000,820));
 await page.waitForFunction(()=>innerWidth<=1100);
 await page.screenshot({path:join(output,'delegates-running-narrow.png')});
 await app.evaluate(({BrowserWindow},bounds)=>BrowserWindow.getAllWindows()[0].setBounds(bounds),delegateBounds);
 passed('three independent delegate cards show two running and one queued at wide and narrow window widths');
 // The old renderer loses its subscription on reload. Collect every read
 // already requested by the model first, without waiting for a queued
 // sibling that needs the held report's request slot.
 await page.waitForFunction(goals => goals.every(goal => window.__delegateEvents.some(
   event => event.goal === goal && event.current_tool === 'read_file')), [...readersDispatched]);
 const priorDelegateToolGoals=await page.evaluate(()=>window.__delegateEvents.filter(event=>event.current_tool==='read_file').map(event=>event.goal));
 const beforeDelegateReload=requests.length;
 await page.reload(); await page.getByRole('textbox',{name:'消息'}).waitFor();
 await page.getByTestId('delegate-summary').click();
 await page.waitForFunction(()=>document.querySelectorAll('section[aria-label="子代理"] article[data-status="running"]').length===2
   &&document.querySelectorAll('section[aria-label="子代理"] article[data-status="queued"]').length===1);
 assert.deepEqual((await delegateCards.evaluateAll(cards=>cards.map(card=>card.dataset.delegateId))).sort(),delegateIds);
 assert.equal(requests.length,beforeDelegateReload);
 passed('renderer reload preserves three live delegate identities without replaying model calls');
 await page.evaluate(()=>{
   window.__delegateEvents=[];
   window.astra.onEvents(events=>{for(const entry of events) if(entry.event?.type==='delegate_status') window.__delegateEvents.push(entry.event);});
 });
 const firstFinishedCard=delegateCards.filter({has:page.locator('.delegate-goal',{hasText:firstFinishedGoal})});
 delegateGates.get(firstFinishedGoal).release();
 const firstFinishedStatus=firstFinishedGoal===delegateGoals[2]?'failed':'completed';
 await page.waitForFunction(({id,status})=>document.querySelector(`article[data-delegate-id="${id}"]`)?.dataset.status===status,
   {id:await firstFinishedCard.getAttribute('data-delegate-id'),status:firstFinishedStatus});
 if(firstFinishedStatus==='completed') {
   await firstFinishedCard.locator('summary').filter({hasText:'查看结果'}).click();
   await firstFinishedCard.getByText(delegateReports[delegateGoals.indexOf(firstFinishedGoal)],{exact:true}).waitFor();
 } else await expect(firstFinishedCard).toContainText('DELEGATE_GUI_EXPECTED_FAILURE');
 assert.match(await page.getByTestId('delegate-summary').innerText(),/2 项进行中/);
 assert.equal(await delegateCards.locator('.delegate-activity').count(),2);
 // A report holds the loopback model's single request slot. Release whichever reader
 // reaches it next; waiting for a named sibling can deadlock behind a different gated report.
 const remainingReports=new Set(delegateGoals.filter(goal=>goal!==firstFinishedGoal));
 while(remainingReports.size) {
   await until(()=>[...remainingReports].some(goal=>delegateGates.get(goal).reached),'Remaining reader did not reach its report gate');
   for(const goal of [...remainingReports]) if(delegateGates.get(goal).reached) {
     delegateGates.get(goal).release(); remainingReports.delete(goal);
   }
 }
 await page.waitForFunction(({goals,prior})=>goals.every(goal=>prior.includes(goal)
   ||window.__delegateEvents.some(event=>event.goal===goal&&event.current_tool==='read_file')),
   {goals:delegateGoals,prior:priorDelegateToolGoals});
 const observedDelegateToolGoals=new Set([...priorDelegateToolGoals,...await page.evaluate(()=>window.__delegateEvents.filter(event=>event.current_tool==='read_file').map(event=>event.goal))]);
 for(const goal of delegateGoals) assert.ok(observedDelegateToolGoals.has(goal),`${goal} must publish its real current_tool`);
 const childRequests=requests.filter(request=>request.messages.some(message=>message.role==='user'&&typeof message.content==='string'&&/^## Task\nDELEGATE_GUI_(ALPHA|BETA|FAILURE)\n/.test(message.content)));
 assert.equal(childRequests.length,6,'each of three workers makes one tool request and one report request');
 for(const goal of delegateGoals) {
   const request=childRequests.findLast(request=>request.messages.some(message=>message.role==='user'&&String(message.content).startsWith(`## Task\n${goal}\n`)));
   assert.ok(request.messages.some(message=>message.role==='tool'&&String(message.content).includes('apple')),'each child must actually read the local fixture');
 }
 // A narrow native window shows either details or chat. Return through the
 // visible control before asserting the parent's rendered reply, then reopen
 // the cards to verify their terminal states at either window width.
 await page.getByRole('button',{name:'关闭详情',exact:true}).click();
 await page.getByText('DELEGATE_GUI_PARENT_DONE',{exact:true}).waitFor({timeout:30000}); await idle();
 // Finished subagents leave the conversation. Their page keeps the reports.
 await expect(page.getByTestId('delegate-summary')).toHaveCount(0);
 await page.getByRole('button',{name:'执行详情',exact:true}).click();
 await page.getByRole('tab',{name:/子代理/}).click();
 await page.waitForFunction(()=>{
   const cards=[...document.querySelectorAll('section[aria-label="子代理"] article[data-delegate-id]')];
   return cards.length===3&&cards.filter(card=>card.dataset.status==='completed').length===2&&cards.filter(card=>card.dataset.status==='failed').length===1;
 });
 for(let i=0;i<2;i++) {
   const card=delegateCards.filter({has:page.locator('.delegate-goal',{hasText:delegateGoals[i]})});
   if(await card.locator('.delegate-result').getAttribute('open')===null) await card.locator('summary').filter({hasText:'查看结果'}).click();
   await card.getByText(delegateReports[i],{exact:true}).waitFor();
 }
 const failedCard=delegateCards.filter({has:page.locator('.delegate-goal',{hasText:delegateGoals[2]})});
 await expect(checkoutCard).toContainText('已保留工作树');
 const savedRef = await checkoutCard.locator('.delegate-worktree code').last().innerText();
 assert.equal(git(workspace, 'rev-parse', savedRef), checkoutHead);
 assert.match(await failedCard.innerText(),/DELEGATE_GUI_EXPECTED_FAILURE/);
 assert.doesNotMatch(await failedCard.innerText(),/等待结果|等待执行名额|正在处理任务/);
 assert.equal(await failedCard.locator('.delegate-activity').count(),0);
 await expect(page.getByTestId('delegate-summary')).toHaveCount(0);
 const delegateSession=await page.evaluate(async id=>{
   const snapshot=await window.astra.bootstrap();const session=snapshot.sessions.find(s=>s.id===id);
   return {name:session.session,mode:session.mode,title:snapshot.preferences.titles[`${session.mode}:${session.session}`]||session.session};
 },first);
 await page.screenshot({path:join(output,'delegates-terminal.png')});
 await page.getByRole('button',{name:'关闭详情',exact:true}).click();
 assert.equal(readFileSync(target,'utf8'),'apple\norange\ngrape\n');
 passed('delegate completion updates independently, final reports are expandable, and failed children stop waiting');
 await submit('慢速A'); await page.getByText('会话 A 正在运行。',{exact:true}).waitFor();
 await page.getByRole('button',{name:'新对话',exact:false}).click();
 await page.waitForFunction(id => document.querySelector('.topbar .title')?.textContent !== id,
   snapshotName(await page.evaluate(()=>window.astra.bootstrap()), first));
 await submit('会话B');
 await page.getByText('你好，Astra 桌面连接成功。',{exact:true}).waitFor();
 assert.equal(await page.getByText('会话 A 已完成。',{exact:true}).count(), 0); await idle();
 const snapshot=await page.evaluate(()=>window.astra.bootstrap());
 assert.equal(snapshot.sessions.find(s=>s.id===first).messages.filter(m=>m.role==='assistant').at(-1).content.includes('会话 A 已完成。'),true);
 passed('two live backends preserve routing and background completion');
 await page.reload(); await page.getByRole('textbox',{name:'消息'}).waitFor();
 await page.getByText('你好，Astra 桌面连接成功。',{exact:true}).waitFor();
 assert.equal(await page.getByText('你好，Astra 桌面连接成功。',{exact:true}).count(),1); passed('renderer reload restores one copy of history');
 // The window denies every web permission, so navigator.clipboard cannot write: copying goes through the main process.
 const reply=page.locator('.message.assistant').filter({hasText:'你好，Astra 桌面连接成功。'});
 const greeting=(await page.evaluate(()=>window.astra.bootstrap())).sessions.flatMap(s=>s.messages).find(m=>m.role==='assistant'&&m.content.startsWith('你好，Astra 桌面连接成功。')).content;
 const clipboardText=()=>app.evaluate(({clipboard})=>clipboard.readText());
 await app.evaluate(({clipboard})=>clipboard.writeText('剪贴板里原有的内容'));
 await reply.getByRole('button',{name:'复制消息'}).click();
 await reply.getByRole('button',{name:'已复制'}).waitFor({timeout:5000});
 assert.equal(await clipboardText(),greeting); assert.ok(greeting.includes('```python'),'the whole message is copied as written, markdown included');
 await reply.getByRole('button',{name:'复制代码'}).click();
 await reply.getByRole('button',{name:'已复制'}).first().waitFor({timeout:5000});
 assert.equal((await clipboardText()).trim(),'print("hello")');
 assert.equal(await page.locator('.toast').count(),0); passed('the message and code copy buttons write the clipboard through the main process');
 await page.getByRole('textbox',{name:'消息'}).fill('未发送草稿');
 await app.evaluate(({dialog}, path) => { dialog.showOpenDialog=async()=>({canceled:false,filePaths:[path]}); }, target);
 await page.getByRole('button',{name:'添加附件',exact:true}).click();
 await page.getByRole('button',{name:'移除附件',exact:true}).waitFor();
 await page.waitForFunction(async()=> {
   const b=await window.astra.bootstrap(); const s=b.sessions.find(x=>x.id===b.active); const k=`${s.mode}:${s.session}`;
   return b.preferences.drafts[k]==='未发送草稿' && b.preferences.attachments[k]?.length===1;
 });
 await page.reload(); await page.getByRole('textbox',{name:'消息'}).waitFor();
 assert.equal(await page.getByRole('textbox',{name:'消息'}).inputValue(),'未发送草稿');
 await page.getByRole('button',{name:'移除附件',exact:true}).click();
 passed('draft text and attachment list survive renderer reload');
 const beforeModeHelp=requests.length;
 // The badge names the mode as the rest of the window does: 酒吧, 极简, and an installed local mode by its own label.
 await submit('/bar new'); await page.waitForFunction(()=>document.querySelector('.mode-badge')?.textContent==='酒吧');
 await composerInput.fill('/');
 assert.match(await suggestions.getByRole('option').first().innerText(),/\/bar leave/);
 await composerInput.fill('/minimal'); await page.getByText('先执行 /bar leave 返回通用模式',{exact:true}).waitFor();
 await composerInput.fill('/bar ');
 await app.evaluate(({BrowserWindow})=>BrowserWindow.getAllWindows()[0].setContentSize(1000,700));
 await page.waitForFunction(()=>innerWidth===1000);
 const suggestionBounds=await page.locator('.command-suggestions').boundingBox();
 assert.ok(suggestionBounds.y>=58&&suggestionBounds.x>=0&&suggestionBounds.x+suggestionBounds.width<=1000);
 await page.screenshot({path:join(output,'command-help-bar-1000.png')});
 await page.evaluate(()=>document.documentElement.dataset.theme='dark');
 await page.screenshot({path:join(output,'command-help-dark.png')});
 await page.evaluate(()=>document.documentElement.dataset.theme='system');
 await app.evaluate(({BrowserWindow})=>BrowserWindow.getAllWindows()[0].setSize(1320,768));
 await composerInput.fill('/bar sessions'); await composerInput.press('Enter');
 await page.getByRole('dialog',{name:'管理会话'}).waitFor();
 assert.equal(await page.getByLabel('筛选对话模式',{exact:true}).inputValue(),'bar');
 assert.equal((await page.evaluate(()=>window.astra.query('sessions'))).some(entry=>entry.name==='sessions'),false);
 await page.getByRole('button',{name:'关闭',exact:true}).click();
 await composerInput.fill('/bar leave'); await composerInput.press('Enter');
 await page.waitForFunction(()=>document.querySelector('.mode-badge')?.textContent==='');
 await submit('/minimal new'); await page.waitForFunction(()=>document.querySelector('.mode-badge')?.textContent==='极简');
 await composerInput.fill('保留的极简草稿');
 await page.getByRole('button',{name:'按需审批',exact:true}).click();
 await page.getByRole('button',{name:'查看极简模式指令',exact:false}).click();
 assert.equal(await page.getByRole('combobox',{name:'搜索命令与功能'}).inputValue(),'/minimal');
 await page.getByRole('button',{name:'关闭',exact:true}).click();
 assert.equal(await composerInput.inputValue(),'保留的极简草稿');
 await submit('/minimal sessions'); await page.getByRole('dialog',{name:'管理会话'}).waitFor();
 assert.equal(await page.getByLabel('筛选对话模式',{exact:true}).inputValue(),'minimal');
 await page.getByRole('button',{name:'关闭',exact:true}).click();
 await submit('/minimal leave'); await page.waitForFunction(()=>document.querySelector('.mode-badge')?.textContent==='');
 assert.equal(requests.length,beforeModeHelp);
 passed('mode-aware help preserves drafts, explains isolation and opens Bar/Minimal history without model calls or bogus sessions');
 // Local commands never become a model prompt; special modes remain isolated.
 const countBeforeCommands = requests.length;
 await submit('/fixture new');
 await page.waitForFunction(()=>document.querySelector('.mode-badge')?.textContent==='Fixture');
 await submit('本地模式会话'); await page.getByText('你好，Astra 桌面连接成功。',{exact:true}).waitFor(); await idle();
 await submit('/fixture leave');
 await page.waitForFunction(()=>document.querySelector('.mode-badge')?.textContent==='');
 assert.equal(requests.length,countBeforeCommands+1); passed('installation-local mode enter/leave uses commands and isolated history');
 await submit('慢速A'); await page.getByText('会话 A 正在运行。',{exact:true}).waitFor();
 await page.getByRole('button',{name:'停止',exact:true}).click(); await idle();
 const stopped=await page.evaluate(()=>window.astra.bootstrap());
 assert.equal(stopped.sessions.find(s=>s.id===stopped.active).busy,false); passed('cancel completes without deleting partial output');
 // Load a long active conversation through the real session path, then make
 // one loopback reply so its live reasoning row can leave and reenter the DOM.
 const activeHistoryName='desktop-active-window';
 writeFileSync(join(folder,'sessions',activeHistoryName+'.json'),JSON.stringify({messages:Array.from({length:240},(_,i)=>
   ({role:i%2?'assistant':'user',content:`活动历史 ${i}\n${'窗口锚点 '.repeat(35)}`,timestamp:1700100000+i}))}));
 await page.getByRole('button',{name:'刷新会话',exact:true}).click();
 await page.getByRole('button',{name:activeHistoryName,exact:true}).click();
 await page.getByRole('button',{name:'继续此会话',exact:false}).click();
 await page.waitForFunction(async name=>{
   const b=await window.astra.bootstrap();const s=b.sessions.find(s=>s.id===b.active);
   return s?.session===name&&s.status==='ready'&&s.messages.length===240;
 },activeHistoryName);
 await submit('虚拟列表状态测试'); await page.getByText('你好，Astra 桌面连接成功。',{exact:true}).waitFor(); await idle();
 const liveReasoning=page.locator('.reasoning').last();
 await liveReasoning.locator('summary').click();
 const reasoningId=await liveReasoning.evaluate(el=>el.closest('[data-message-id]').dataset.messageId);
 await page.waitForFunction(id=>[...document.querySelectorAll('[data-message-id]')].find(el=>el.dataset.messageId===id)?.querySelector('details')?.open,reasoningId);
 await scrollToTop();
 await page.waitForFunction(id=>![...document.querySelectorAll('[data-message-id]')].some(el=>el.dataset.messageId===id),reasoningId);
 await page.locator('.messages-scroll').evaluate(el=>{el.scrollTop=el.scrollHeight;});
 await page.waitForFunction(id=>[...document.querySelectorAll('[data-message-id]')].find(el=>el.dataset.messageId===id)?.querySelector('details')?.open,reasoningId);
 passed('reasoning expansion survives leaving and reentering the virtual message window');
 const priorBounds=await app.evaluate(({BrowserWindow})=>{
   const window=BrowserWindow.getAllWindows()[0];const bounds=window.getBounds();window.setContentSize(1000,800);return bounds;
 });
 await page.waitForFunction(()=>innerWidth<=1100);
 await page.locator('.messages-scroll').evaluate(el=>{el.scrollTop=(el.scrollHeight-el.clientHeight)*.45;});
 await page.waitForFunction(()=>{
   const el=document.querySelector('.messages-scroll');return el.scrollTop>el.clientHeight&&el.scrollHeight-el.scrollTop>el.clientHeight*2;
 });
 const middleAnchor=await page.evaluate(async()=>{
   // Wait for measured virtualization to settle after jumping into unmeasured
   // rows; the assertion below isolates the hide/show transition itself.
   let last = '', stable = 0;
   for (let frame = 0; frame < 120 && stable < 4; frame++) {
     await new Promise(resolve => requestAnimationFrame(resolve));
     const el = document.querySelector('.messages-scroll');
     const sample = `${el.scrollTop}:${el.scrollHeight}:${document.querySelector('.message')?.dataset.messageId}`;
     stable = sample === last ? stable + 1 : 0; last = sample;
   }
   const scroll=document.querySelector('.messages-scroll');const rect=scroll.getBoundingClientRect();
   const row=[...document.querySelectorAll('.message[data-message-id]')].find(el=>el.getBoundingClientRect().bottom>rect.top&&el.getBoundingClientRect().top<rect.bottom);
   return {id:row.dataset.messageId,top:row.getBoundingClientRect().top-rect.top};
 });
 await page.getByRole('button',{name:'执行详情',exact:true}).click();
 await page.locator('.conversation').waitFor({state:'hidden'});
 await page.getByRole('button',{name:'关闭详情',exact:true}).click();
 await page.waitForFunction(anchor=>{
   const scroll=document.querySelector('.messages-scroll');
   const row=[...document.querySelectorAll('.message[data-message-id]')].find(el=>el.dataset.messageId===anchor.id);
   return scroll.clientHeight>0&&row&&Math.abs(row.getBoundingClientRect().top-scroll.getBoundingClientRect().top-anchor.top)<8;
 },middleAnchor);
 await app.evaluate(({BrowserWindow},bounds)=>BrowserWindow.getAllWindows()[0].setBounds(bounds),priorBounds);
 passed('opening and closing details at 1000px preserves the active conversation reading anchor');
 // A scheduled reminder owns a live backend even while no model is running.
 // Exercise actual backend state, host close/delete guards and the window's
 // Return choice, then cancel immediately so the fixture never fires.
 const reminderRuntime=await page.evaluate(async()=>{
   const b=await window.astra.bootstrap();
   await window.astra.send(b.active,{type:'command',cmd:'/wakeup after 600 Desktop lifecycle fixture; do not run during this test.'});
   return b.active;
 });
 await page.waitForFunction(async id=>(await window.astra.bootstrap()).sessions.find(s=>s.id===id)?.info.wakeup_status?.plan?.state==='scheduled',reminderRuntime);
 const reminderRequests=requests.length;
 try {
   const guarded=await page.evaluate(async id=>{
     const original=(await window.astra.bootstrap()).sessions.find(s=>s.id===id);
     let closeError='',deleteError='';
     try {await window.astra.close(id);} catch(error) {closeError=String(error);}
     try {await window.astra.sessionAction('delete',{name:original.session,mode:original.mode});} catch(error) {deleteError=String(error);}
     const after=(await window.astra.bootstrap()).sessions.find(s=>s.id===id);
     return {closeError,deleteError,status:after?.status,plan:after?.info.wakeup_status?.plan?.state};
   },reminderRuntime);
   assert.match(guarded.closeError,/仍有任务或提醒/); assert.match(guarded.deleteError,/仍有任务或提醒/);
   assert.equal(guarded.status,'ready'); assert.equal(guarded.plan,'scheduled');
   const closePrompt=await app.evaluate(async({BrowserWindow,dialog})=>{
     const original=dialog.showMessageBox;const calls=[];const window=BrowserWindow.getAllWindows()[0];
     dialog.showMessageBox=async(...args)=>{calls.push(args.at(-1));return {response:2,checkboxChecked:false};};
     try {
       window.close();await new Promise(resolve=>setImmediate(resolve));
       return {calls,closed:window.isDestroyed(),visible:!window.isDestroyed()&&window.isVisible()};
     } finally {dialog.showMessageBox=original;}
   });
   assert.equal(closePrompt.calls.length,1); assert.match(closePrompt.calls[0].message,/仍有任务或会话提醒/);
   assert.equal(closePrompt.calls[0].buttons[2],'返回'); assert.equal(closePrompt.closed,false); assert.equal(closePrompt.visible,true);
   const appQuitPrompt=await app.evaluate(async({app,BrowserWindow,dialog})=>{
     const original=dialog.showMessageBox;const calls=[];const window=BrowserWindow.getAllWindows()[0];
     dialog.showMessageBox=async(...args)=>{calls.push(args.at(-1));return {response:1,checkboxChecked:false};};
     try {
       app.quit();await new Promise(resolve=>setImmediate(resolve));
       return {calls,closed:window.isDestroyed()};
     } finally {dialog.showMessageBox=original;}
   });
   assert.equal(appQuitPrompt.calls.length,1);assert.match(appQuitPrompt.calls[0].message,/仍有任务或会话提醒/);
   assert.deepEqual(appQuitPrompt.calls[0].buttons,['停止并退出','返回']);assert.equal(appQuitPrompt.closed,false);
   const retained=await page.evaluate(async id=>(await window.astra.bootstrap()).sessions.find(s=>s.id===id),reminderRuntime);
   assert.equal(retained.status,'ready'); assert.equal(retained.info.wakeup_status.plan.state,'scheduled');
 } finally {
   await page.evaluate(id=>window.astra.send(id,{type:'command',cmd:'/wakeup cancel'}),reminderRuntime);
   await page.waitForFunction(async id=>{
     const s=(await window.astra.bootstrap()).sessions.find(s=>s.id===id);
     return s&&!['scheduled','running','active'].includes(s.info.wakeup_status?.plan?.state);
   },reminderRuntime);
 }
 assert.equal(requests.length,reminderRequests);
 passed('real scheduled wakeup blocks close, delete and app quit; Return preserves the backend and cancellation releases the plan');
 // Large history is browsed without creating a backend or invoking a model.
 const historyName='desktop-long-history';
 writeFileSync(join(folder,'sessions',historyName+'.json'),JSON.stringify({messages:Array.from({length:10000},(_,i)=>
   ({role:i%2?'assistant':'user',content:`历史消息 ${i}\n${'x'.repeat(2048)}`,timestamp:1700000000+i}))}));
 await page.getByRole('button',{name:'刷新会话',exact:true}).click();
 await page.getByRole('button',{name:historyName,exact:true}).waitFor();
 const measurements=[]; const beforeHistory=requests.length;
 for(let i=0;i<5;i++) {
   const prior = await page.locator('.messages-scroll').getAttribute('data-history-request');
   const start=performance.now(); await page.getByRole('button',{name:historyName,exact:true}).click();
   await page.waitForFunction(previous => document.querySelector('.messages-scroll')?.getAttribute('data-history-request') !== previous, prior);
   await page.getByText('只读浏览历史，不会启动模型。',{exact:true}).waitFor();
   await page.locator('.message-body').last().filter({hasText:'历史消息 9999'}).waitFor();
   measurements.push(Math.round(performance.now()-start));
 }
 assert.equal(requests.length,beforeHistory);
 assert.ok(await page.locator('.message').count()<=100);
 passed('10,000-message history is read-only and mounts at most 100 messages');
 await page.screenshot({path:join(output,'long-history.png')});
 // Prepending a page keeps the current reading position and makes the added
 // messages reachable by scrolling, without increasing the mounted window.
 await scrollToTop();
 await page.getByRole('button',{name:'加载更早历史',exact:true}).waitFor();
 await page.waitForFunction(()=>{
   const scroll=document.querySelector('.messages-scroll');
   const first=document.querySelector('.message[data-message-id]');
   return scroll&&first&&scroll.scrollTop===0&&first.getBoundingClientRect().top<scroll.getBoundingClientRect().bottom;
 });
 const historyAnchor=await page.evaluate(()=>{
   const scroll=document.querySelector('.messages-scroll'); const first=document.querySelector('.message[data-message-id]');
   return {id:first.dataset.messageId,top:first.getBoundingClientRect().top-scroll.getBoundingClientRect().top,
     loaded:Number(document.querySelector('.message-window').dataset.totalMessages),text:first.textContent};
 });
 await page.getByRole('button',{name:'加载更早历史',exact:true}).click();
 await page.waitForFunction(anchor=>{
   const scroll=document.querySelector('.messages-scroll');
   const row=[...document.querySelectorAll('.message[data-message-id]')].find(el=>el.dataset.messageId===anchor.id);
   return Number(document.querySelector('.message-window')?.dataset.totalMessages)>anchor.loaded&&row&&
     Math.abs(row.getBoundingClientRect().top-scroll.getBoundingClientRect().top-anchor.top)<8;
 },historyAnchor);
 await scrollToTop();
 await page.waitForFunction(old=>{
   const first=document.querySelector('.message[data-message-id]');
   return first&&Number(first.dataset.messageId.split(':').at(-1))<Number(old.split(':').at(-1));
 },historyAnchor.id);
 assert.equal(requests.length,beforeHistory); assert.ok(await page.locator('.message').count()<=100);
 passed('older history becomes reachable and pagination preserves the visible message anchor');
 // An external rewrite invalidates the old pagination cursor. The GUI must
 // replace the loaded generation instead of prepending new rows to old text.
 writeFileSync(join(folder,'sessions',historyName+'.json'),JSON.stringify({messages:Array.from({length:3},(_,i)=>
   ({role:i%2?'assistant':'user',content:`重写后的历史 ${i}`,timestamp:1700200000+i}))}));
 await scrollToTop();
 await page.getByRole('button',{name:'加载更早历史',exact:true}).click();
 await page.getByRole('alert').filter({hasText:'历史已在其他窗口更新，已载入最新记录。'}).waitFor();
 await page.getByText('重写后的历史 2',{exact:true}).waitFor();
 assert.equal(await page.locator('.message-window').getAttribute('data-total-messages'),'3');
 assert.equal(await page.locator('.message-body').filter({hasText:/历史消息 \d+/}).count(),0);
 assert.equal(await page.getByRole('button',{name:'加载更早历史',exact:true}).count(),0);
 assert.equal(requests.length,beforeHistory);
 passed('history rewritten outside the GUI replaces the loaded generation without mixing old pages');
 // Native controls must target the visible historical session, not a hidden live one.
 const menuName='desktop-menu-history';
 const menuPath=join(folder,'sessions',menuName+'.json');
 writeFileSync(menuPath,JSON.stringify({messages:[{role:'user',content:'菜单测试历史',timestamp:1700000000},{role:'assistant',content:'历史答复',timestamp:1700000001}]}));
 await page.getByRole('button',{name:'刷新会话',exact:true}).click();
 await page.getByRole('button',{name:menuName,exact:true}).click();
 await page.getByText('只读浏览历史，不会启动模型。',{exact:true}).waitFor();
 assert.equal((await page.evaluate(()=>window.astra.bootstrap())).active,'');
 const oldPermissions=await page.evaluate(async()=> (await window.astra.bootstrap()).sessions.map(s=>[s.id,!!s.info.yolo_status?.yolo]));
 const palette = async filter => {
   await page.getByRole('button',{name:'命令与功能',exact:false}).click();
   const search=page.getByRole('combobox',{name:'搜索命令与功能'});
   await search.waitFor(); assert.equal(await search.evaluate(el=>el===document.activeElement),true);
   const first=await search.getAttribute('aria-activedescendant');
   await search.press('ArrowDown'); assert.notEqual(await search.getAttribute('aria-activedescendant'),first);
   await search.press('ArrowUp'); assert.equal(await search.getAttribute('aria-activedescendant'),first);
   await search.fill(filter); await search.press('Enter');
 };
 await palette('/permissions');
 const permissionDialog=page.getByRole('dialog',{name:'权限与对话模式'});
 await permissionDialog.waitFor();
 const connectPermissions = permissionDialog.getByRole('button',{name:'连接此会话以管理权限'});
 if (await connectPermissions.isVisible()) await connectPermissions.click();
 const autoApproval = permissionDialog.getByRole('button',{name:'自动审批（试用）',exact:false});
 await expect(autoApproval).toBeEnabled({timeout:10000});
 await permissionDialog.evaluate(dialog=>{dialog.scrollTop=0;});
 await autoApproval.click();
 await page.waitForFunction(async name=>{const b=await window.astra.bootstrap();const s=b.sessions.find(s=>s.id===b.active);return s?.session===name && s.info.yolo_status?.tier==='auto';},menuName);
 await permissionDialog.getByText('还没允许把内容发送给审查模型，请先预览接收方和数据范围。').waitFor();
 await permissionDialog.getByRole('button',{name:'按需审批',exact:false}).click();
 await page.waitForFunction(async name=>{const b=await window.astra.bootstrap();const s=b.sessions.find(s=>s.id===b.active);return s?.session===name && s.info.yolo_status?.tier==='manual';},menuName);
 await page.getByRole('button',{name:'按需审批',exact:true}).click();
 await permissionDialog.getByRole('button',{name:'完全访问',exact:false}).click();
 await page.waitForFunction(async name=>{const b=await window.astra.bootstrap();const s=b.sessions.find(s=>s.id===b.active);return s?.session===name && s.info.yolo_status?.yolo===true;},menuName);
 const afterPermissions=await page.evaluate(()=>window.astra.bootstrap());
 for(const [id,value] of oldPermissions) assert.equal(!!afterPermissions.sessions.find(s=>s.id===id).info.yolo_status?.yolo,value);
 assert.equal(requests.length,beforeHistory);
 passed('palette opens permissions and acts on visible history without changing hidden sessions');
 // In a low window the ways into a conversation stay, and everything between them and the account row scrolls.
 const sideWindow=await app.evaluate(({BrowserWindow})=>{
   const window=BrowserWindow.getAllWindows()[0],bounds=window.getBounds(); window.setContentSize(920,600); return bounds;
 });
 const sideList=page.locator('.sidebar-scroll'), sideFixed=['.new-chat','.personal-entry','.account'].map(name=>page.locator(name));
 await expect.poll(()=>sideList.evaluate(el=>el.scrollHeight-el.clientHeight)).toBeGreaterThan(60);
 const sidePlaces=async()=>Promise.all(sideFixed.map(item=>item.boundingBox()));
 const memoryEntry=sideList.getByRole('button',{name:'记忆',exact:true}), beforeScroll=await sidePlaces();
 await expect(memoryEntry).toBeInViewport();
 await sideList.hover(); await page.mouse.wheel(0,10000);
 await expect.poll(()=>sideList.evaluate(el=>Math.ceil(el.scrollTop+el.clientHeight)>=el.scrollHeight)).toBe(true);
 await expect(sideList).toHaveAttribute('data-scrolled','');
 await expect(sideList.getByRole('button',{name:'命令与功能',exact:false})).not.toBeInViewport();
 assert.deepEqual(await sidePlaces(),beforeScroll);
 await page.mouse.wheel(0,-10000);
 await expect(sideList).not.toHaveAttribute('data-scrolled');
 await expect(memoryEntry).toBeInViewport();
 await app.evaluate(({BrowserWindow},bounds)=>BrowserWindow.getAllWindows()[0].setBounds(bounds),sideWindow);
 passed('new and personal conversation stay in place while the rest of the sidebar scrolls');
 await palette('/persona'); await page.getByRole('dialog',{name:'人格设置'}).waitFor();
 await page.getByRole('button',{name:'关闭',exact:true}).click();
 await palette('/session'); await page.getByRole('dialog',{name:'管理会话'}).waitFor();
 await page.getByRole('button',{name:'关闭',exact:true}).click();
 passed('command palette transfers to native persona and session panels');
 // The background memory review belongs to the installation: the panel shows the saved mode and saves a choice.
 await page.locator('.account').click();
 const settingsDialog=page.getByRole('dialog',{name:'设置',exact:true}); await settingsDialog.waitFor();
 const reviewChoice=name=>settingsDialog.getByRole('button',{name,exact:false});
 // Settings open on appearance; each other category is one click away, and only the chosen one is shown.
 await expect(settingsDialog.getByRole('tab',{name:'外观',exact:true})).toHaveAttribute('aria-selected','true');
 await expect(reviewChoice('自动同意')).toHaveCount(0);
 await settingsDialog.getByRole('tab',{name:'外观',exact:true}).press('ArrowDown');
 await expect(settingsDialog.getByRole('tab',{name:'模型与权限'})).toBeFocused();
 await expect(reviewChoice('模型与账号')).toBeVisible();
 await expect(reviewChoice('权限与对话模式')).toBeVisible();
 await settingsDialog.getByRole('tab',{name:'记忆',exact:true}).click();
 await page.waitForFunction(()=>[...document.querySelectorAll('.choice-grid.three button')].some(b=>b.getAttribute('aria-pressed')==='true'&&b.textContent.startsWith('需审核')));
 await reviewChoice('自动同意').click();
 await page.waitForFunction(async()=>{const b=await window.astra.bootstrap();const s=b.sessions.find(s=>s.id===b.active);return s?.info.memory_consolidation_status?.mode==='auto';});
 // The main process holds the new status before the window has drawn it.
 await expect(reviewChoice('自动同意')).toHaveAttribute('aria-pressed','true');
 assert.equal(JSON.parse(readFileSync(join(folder,'settings.json'),'utf8')).memory_consolidation,'auto');
 await page.getByRole('button',{name:'关闭',exact:true}).click();
 // The command for the review opens settings on that category, with the saved choice.
 await submit('/memory consolidation');
 await expect(settingsDialog.getByRole('tab',{name:'记忆',exact:true})).toHaveAttribute('aria-selected','true');
 await expect(reviewChoice('自动同意')).toHaveAttribute('aria-pressed','true');
 await page.getByRole('button',{name:'关闭',exact:true}).click();
 passed('settings switch the background memory review and save the choice');
 // A paired phone runs this interface remotely (specs/phone-companion.md): it pairs, loads the desktop's own renderer
 // through the gateway, and operates the Mac's backend from a phone-sized window.
 await page.locator('.account').click();
 const phoneDialog=page.getByRole('dialog',{name:'设置',exact:true}); await phoneDialog.waitFor();
 // The account button opens on appearance again, whatever the last command opened.
 await expect(phoneDialog.getByRole('tab',{name:'外观',exact:true})).toHaveAttribute('aria-selected','true');
 await phoneDialog.getByRole('tab',{name:'手机',exact:true}).click();
 await phoneDialog.getByLabel('允许配对的手机连接').check();
 await phoneDialog.getByRole('button',{name:'添加手机',exact:true}).click();
 const pairingCode=(await phoneDialog.locator('.phone-code').innerText()).replace(/\s/g,'');
 await phoneDialog.getByRole('tab',{name:'外观',exact:true}).click();
 await expect(phoneDialog.locator('.phone-code')).toBeHidden();
 await phoneDialog.getByRole('tab',{name:'手机',exact:true}).click();
 assert.equal((await phoneDialog.locator('.phone-code').innerText()).replace(/\s/g,''),pairingCode);
 const phoneStatus=await page.evaluate(()=>window.astra.phone('status'));
 assert.equal(phoneStatus.running,true); assert.ok(phoneStatus.port>0);
 const phoneBase=`http://127.0.0.1:${phoneStatus.port}`;
 assert.equal((await fetch(phoneBase+'/api/invoke',{method:'POST',body:'{"method":"bootstrap"}'})).status,401);
 const phoneWindowOpened=app.waitForEvent('window');
 const phoneWindowId=await app.evaluate(({BrowserWindow},url)=>{const w=new BrowserWindow({width:390,height:844,title:'phone',webPreferences:{contextIsolation:true,sandbox:true}});void w.loadURL(url);return w.id;},phoneBase+'/');
 const phonePage=await phoneWindowOpened;
 await phonePage.getByLabel('配对码').fill(pairingCode);
 await phonePage.getByRole('button',{name:'配对',exact:true}).click();
 await phoneDialog.getByText('iPhone',{exact:true}).waitFor();
 // The desktop interface runs on the phone, narrow: the session list starts closed.
 await phonePage.getByRole('button',{name:'显示侧栏'}).waitFor({timeout:20000});
 assert.equal(await phonePage.evaluate(()=>window.astra.remote),true);
 // It opens on the personal thread, as a chat, and its + sends photos and files to the Mac.
 await phonePage.locator('main.chat-view').waitFor();
 assert.equal(await phonePage.getByRole('button',{name:'添加附件'}).count(),1);
 // An app, not a web page: it does not zoom, fields are 16px so iOS does not zoom into them, and the list follows a swipe.
 assert.match(await phonePage.locator('meta[name=viewport]').getAttribute('content'),/user-scalable=no/);
 assert.equal(await phonePage.evaluate(()=>getComputedStyle(document.querySelector('.composer textarea')).fontSize),'16px');
 // iOS leaves :hover on a tapped button; the send button looks the same through it.
 const sendLook=()=>phonePage.locator('.composer-bottom .send').evaluate(el=>getComputedStyle(el).backgroundColor);
 const restingSend=await sendLook(); await phonePage.locator('.composer-bottom .send').hover({force:true}); await phonePage.waitForTimeout(400);
 assert.equal(await sendLook(),restingSend);
 const swipe=(from,to)=>phonePage.evaluate(([a,b])=>{const at=x=>new Touch({identifier:1,target:document.body,clientX:x,clientY:300});
  document.dispatchEvent(new TouchEvent('touchstart',{touches:[at(a)],changedTouches:[at(a)]}));
  document.dispatchEvent(new TouchEvent('touchend',{touches:[],changedTouches:[at(b)]}));},[from,to]);
 await swipe(6,220); await phonePage.getByRole('button',{name:'隐藏侧栏'}).waitFor();
 await phonePage.locator('.account').click();
 const narrowSettings=phonePage.getByRole('dialog',{name:'设置',exact:true});
 await expect(narrowSettings.getByRole('tablist')).toHaveAttribute('aria-orientation','horizontal');
 await narrowSettings.getByRole('tab',{name:'外观'}).press('ArrowLeft');
 await expect(narrowSettings.getByRole('tab',{name:'高级'})).toBeInViewport();
 await expect(narrowSettings.getByRole('tabpanel',{name:'高级'})).toBeVisible();
 await narrowSettings.getByRole('button',{name:'关闭',exact:true}).click();
 await swipe(260,30); await phonePage.getByRole('button',{name:'隐藏侧栏'}).waitFor({state:'hidden'});
 const phonePrivate=await phonePage.evaluate(async()=>{
   const b=await window.astra.bootstrap();
   const msg=cmd=>window.astra.send(b.active,cmd).then(()=>false,()=>true);
   return [typeof window.astra.permissions, !JSON.stringify(b).includes('operator-only preference'),
     !JSON.stringify(b).includes('/approval review allow shadow'),
     await msg({type:'desktop_permissions',request:{action:'overview'}}),
     await msg({type:'command',cmd:'/approval review status shadow'})];
 });
 assert.deepEqual(phonePrivate,['undefined',true,true,true,true]);
 // Full access (YOLO) is switched from the phone and takes effect in the Mac's backend.
 await phonePage.getByRole('button',{name:'按需审批',exact:true}).click();
 const phonePermissions=phonePage.getByRole('dialog',{name:'权限与对话模式'}); await phonePermissions.waitFor();
 await phonePermissions.getByRole('button',{name:'完全访问',exact:false}).click();
 await page.waitForFunction(async()=>(await window.astra.bootstrap()).sessions.some(s=>s.info.yolo_status?.yolo===true));
 // Choosing closes the dialog; the composer's switch, now reading 完全访问, opens it again.
 await phonePage.locator('.composer-bottom .permission:not(.voice)').filter({hasText:'完全访问'}).click();
 await phonePermissions.waitFor();
 await phonePermissions.getByRole('button',{name:'按需审批',exact:false}).click();
 await page.waitForFunction(async()=>!(await window.astra.bootstrap()).sessions.some(s=>s.info.yolo_status?.yolo===true));
 await phonePage.screenshot({path:join(output,'phone-remote.png')});
 assert.match(readFileSync(join(folder,'gui','phone-audit.jsonl'),'utf8'),/"cmd":"\/approval (?:manual|yolo)"/);
 // Removing the phone on the Mac ends its access; switching phones off stops the gateway.
 await phoneDialog.getByRole('button',{name:'移除',exact:true}).click();
 await phoneDialog.getByText('iPhone',{exact:true}).waitFor({state:'detached'});
 await app.evaluate(({BrowserWindow},id)=>BrowserWindow.fromId(id)?.destroy(),phoneWindowId);
 await phoneDialog.getByLabel('允许配对的手机连接').uncheck();
 await page.waitForFunction(async()=>!(await window.astra.phone('status')).running);
 await assert.rejects(fetch(phoneBase+'/'));
 await page.getByRole('button',{name:'关闭',exact:true}).click();
 passed('a paired phone runs the desktop interface remotely, switches YOLO in the Mac backend, and is cut off when removed');
 // Rename is a display label, preserving backend identity and on-disk history.
 // The phone can select another session. Bring the rename target into view on the desktop.
 await page.locator('.session-row').getByTitle(menuName, {exact:true}).first().click();
 await page.waitForFunction(name => document.querySelector('.topbar .title')?.textContent === name, menuName);
 const menu=async title=>{await page.getByRole('button',{name:`会话操作：${title}`,exact:true}).first().click();await page.getByRole('menu',{name:'会话操作'}).waitFor();};
 await menu(menuName); await page.getByRole('menuitem',{name:'重命名',exact:true}).click();
 await page.getByLabel('会话名称',{exact:true}).fill('改名后的会话');
 await page.getByRole('button',{name:'保存名称',exact:true}).click();
 await page.waitForFunction(()=>document.querySelector('.topbar .title')?.textContent==='改名后的会话');
 assert.ok(existsSync(menuPath));
 await menu('改名后的会话'); await page.getByRole('menuitem',{name:'置顶',exact:true}).click();
 await page.waitForFunction(async name=>(await window.astra.bootstrap()).preferences.pinned.includes('work:'+name),menuName);
 const exported=join(folder,'exported-conversation.md');
 await app.evaluate(({dialog,shell},filePath)=>{dialog.showSaveDialog=async()=>({canceled:false,filePath});shell.showItemInFolder=()=>{};},exported);
 await menu('改名后的会话'); await page.getByRole('menuitem',{name:'导出 Markdown',exact:true}).click();
 await page.getByRole('alert').filter({hasText:'已导出'}).waitFor();
 assert.match(readFileSync(exported,'utf8'),/菜单测试历史/); assert.match(readFileSync(exported,'utf8'),/历史答复/);
 await menu('改名后的会话'); await page.screenshot({path:join(output,'session-menu.png')});
 await page.getByRole('menuitem',{name:'删除会话',exact:true}).click();
 await page.getByRole('button',{name:'取消',exact:true}).click(); assert.ok(existsSync(menuPath));
 // A pre-upgrade task only named its conversation, and another mode has the same name.
 const namesake=join(folder,'sessions','minimal',menuName+'.json');
 mkdirSync(join(folder,'sessions','minimal'),{recursive:true});
 writeFileSync(namesake,JSON.stringify({messages:[{role:'user',content:'独立极简历史'}]}));
 execFileSync(env.AGENT_PYTHON,['-c',[
  'from agent.runtime.task_store import TaskStore',
  'import sys',
  'db=TaskStore()',
  'task=db.start_run("older-menu", "retained", session_id=sys.argv[1])',
  'db.finish_run(task["id"],"completed")',
 ].join('\n'),menuName],{cwd:root,env,timeout:15000,windowsHide:true});
 await menu('改名后的会话'); await page.getByRole('menuitem',{name:'删除会话',exact:true}).click();
 await page.getByRole('button',{name:'确认删除',exact:true}).click();
 await page.getByRole('dialog',{name:'删除会话'}).waitFor({state:'hidden'});
 assert.equal(existsSync(menuPath),false); assert.ok(existsSync(target));
 await expect(page.locator('.toast')).toContainText('已单独保留');
 assert.match(readFileSync(namesake,'utf8'),/独立极简历史/);
 await page.getByRole('button',{name:'关闭提示',exact:true}).click();
 await page.evaluate(name=>window.astra.sessionAction('delete',{name,mode:'minimal'}),menuName);
 passed('deleting one of two namesakes explains the retained legacy task and preserves the other history');
 assert.equal(await page.getByRole('button',{name:'会话操作：改名后的会话',exact:true}).count(),0);
 passed('session menu renames, pins, exports, cancels deletion and deletes only the confirmed history');
 // Empty special modes are real namespaces; New must return to a generic blank page.
 await page.getByRole('button',{name:'按需审批',exact:true}).click();
 await page.getByRole('dialog',{name:'权限与对话模式'}).getByRole('button',{name:'Fixture',exact:false}).click();
 await page.waitForFunction(()=>document.querySelector('.mode-badge')?.textContent==='Fixture');
 await page.getByRole('button',{name:'按需审批',exact:true}).click();
 assert.equal(await page.getByRole('dialog',{name:'权限与对话模式'}).getByRole('button',{name:'极简',exact:false}).isDisabled(),true);
 await page.getByText('先返回通用模式，再选择其他模式。',{exact:true}).waitFor();
 await page.getByRole('button',{name:'关闭',exact:true}).click();
 await page.getByRole('button',{name:'新对话',exact:false}).click();
 assert.equal(await page.locator('.mode-badge').innerText(),'');
 assert.equal(await page.locator('.topbar .title').innerText(),'新对话');
 passed('native mode controls respect existing isolation; New leaves empty local session for generic draft');
 const beforeClose=await page.evaluate(()=>window.astra.bootstrap());
 const closed=beforeClose.sessions.find(s=>s.id===first);
 assert.ok(closed);
 await page.evaluate(id=>window.astra.close(id),first);
 await page.waitForFunction(async id=>!(await window.astra.bootstrap()).sessions.some(s=>s.id===id),first);
 const closedHistory=await page.evaluate(async entry=>({
   sessions:await window.astra.query('sessions'),
   history:await window.astra.query('history',{name:entry.session,mode:entry.mode}),
 }),closed);
 assert.ok(closedHistory.sessions.some(entry=>entry.name===closed.session&&entry.mode===closed.mode));
 assert.ok(closedHistory.history.messages.some(message=>String(message.content).includes('你好')));
 assert.deepEqual(closedHistory.history.delegates.map(item=>item.process_id).sort(),delegateIds);
 assert.deepEqual(closedHistory.history.delegates.map(item=>item.status).sort(),['completed','completed','failed']);
 passed('explicit close releases the runtime while preserving its saved history');
 await page.getByRole('button',{name:'新对话',exact:false}).click();
 await submit('请写文档：评测报告');
 for(let i=0;i<2;i++){ await page.getByRole('button',{name:'允许一次',exact:true}).waitFor({timeout:15000}); await page.getByRole('button',{name:'允许一次',exact:true}).click(); }
 await idle();
 assert.match(readFileSync(report,'utf8'), /\| 侧对 \| 0\.71 \|/);
 await page.getByRole('tab',{name:'文件',exact:true,selected:true}).waitFor({timeout:15000});
 await page.locator('.doc-preview table').waitFor({timeout:15000});
 assert.equal(await page.locator('.doc-preview h1').innerText(),'评测报告');
 assert.match(await page.locator('.doc-preview').innerText(),/Pending: 对比的模型/);
 assert.equal(await page.locator('.doc-preview').innerText().then(t=>t.includes('astra:section')),false);
 await page.screenshot({path:join(output,'document-preview.png')});
 await page.getByRole('button',{name:'源码',exact:false}).click(); await page.locator('pre.file-preview').filter({hasText:'astra:section'}).waitFor();
 await page.getByRole('button',{name:'关闭详情',exact:true}).click();
 passed('document tools write section by section and the Files panel follows the document');
 // All three calls shared a placement. The thought leading into the reply opens with them.
 const docRun = page.getByRole('button',{name:'工具调用 3 次',exact:true});
 const docSteps = page.locator('.message-window .activity .step-row');
 const docReasoning = page.locator('details.reasoning').filter({hasText:savedReasoning});
 const beforeInspect = requests.length;
 await expect(docRun).toHaveAttribute('aria-expanded','false');
 await expect(docSteps).toHaveCount(0);
 await expect(docReasoning).toHaveCount(0);
 await docRun.click();
 await expect(docSteps).toHaveCount(3);
 await expect(docReasoning).toHaveCount(1);
 await docReasoning.locator('summary').click();
 await expect(docReasoning).toHaveAttribute('open','');
 await docRun.click();
 await expect(docSteps).toHaveCount(0);
 await docRun.click();
 await expect(docReasoning).toHaveAttribute('open','');
 assert.equal(requests.length,beforeInspect);
 passed('multiple batches share a summary and preserve expanded reasoning without another model request');
 // Full host shutdown/relaunch restores the last session and the final keystroke,
 // without invoking the model. This is separate from a renderer-only reload.
 await page.getByRole('button',{name:'新对话',exact:false}).click();
 await submit('重启恢复测试'); await page.getByText('你好，Astra 桌面连接成功。',{exact:true}).waitFor(); await idle();
 const beforeRelaunch=requests.length;
 const last=await page.evaluate(async()=>{const b=await window.astra.bootstrap();return b.sessions.find(s=>s.id===b.active).session;});
 await page.getByRole('textbox',{name:'消息'}).fill('退出前的草稿');
 await app.close(); app=undefined;
 app=await launchElectron({args:[join(root,'ui-gui')],env,timeout:30000});
 const restored=await app.firstWindow(); restored.on('pageerror',e=>errors.push(e.message));
 // firstWindow can resolve before its initial navigation has committed.
 // Locator waits survive that navigation; an immediate evaluate does not.
 await restored.getByRole('textbox',{name:'消息'}).waitFor({timeout:30000});
 const restoredState=()=>restored.evaluate(async()=>{const boot=await window.astra.bootstrap();return boot.sessions.find(s=>s.id===boot.active);});
 const restoredIdle=async()=>{await expect.poll(async()=>{const current=await restoredState();return current?.status==='ready'&&!current.busy&&!current.approvals.length&&!current.questions.length;},{timeout:30000}).toBe(true);};
 const restoredSubmit=async text=>{await restored.getByRole('textbox',{name:'消息'}).fill(text);await restored.getByRole('button',{name:'发送',exact:true}).click();};
 const expandSavedReasoning=async()=>{
   const details=restored.locator('details.reasoning').filter({hasText:savedReasoning});
   await expect(details).toHaveCount(1);
   if(!(await details.evaluate(el=>el.open))) await details.locator('summary').click();
   await expect(details.getByText(savedReasoning,{exact:true})).toBeVisible();
 };
 // A reply that only made a call has no row of its own, in saved history read or continued.
 const noWordlessReplies=async()=>assert.equal(await restored.locator('.message.assistant').evaluateAll(rows=>rows.filter(row=>!row.querySelector('.message-body')?.textContent.trim()).length),0);
 // The file read in that turn is drawn where it happened, after the request and before the reply,
 // with what it read; nothing is left to a summary of tool results.
 const restoredActivity=async()=>{
   const step=restored.locator('.activity .step-row').filter({has:restored.locator('.step-target',{hasText:/receipt\.txt$/})});
   await step.waitFor();
   const top=row=>row.evaluate(el=>el.getBoundingClientRect().top);
   const ask=await top(restored.locator('.message.user').filter({hasText:'重启恢复测试'})), read=await top(step);
   const reply=await top(restored.locator('.message.assistant').filter({hasText:'你好，Astra 桌面连接成功。'}));
   assert.ok(ask<read&&read<reply,`the read sits between the request and the reply (${ask}, ${read}, ${reply})`);
   assert.equal(await restored.locator('.execution-summary').count(),0);
   await noWordlessReplies();
 };
 await expect.poll(async()=>{const current=await restoredState();return current?.session===last&&current.status==='ready';},{timeout:30000}).toBe(true);
 assert.equal(await restored.getByRole('textbox',{name:'消息'}).inputValue(),'退出前的草稿');
 await restored.getByText('你好，Astra 桌面连接成功。',{exact:true}).waitFor();
 await expandSavedReasoning();
 await restoredActivity();
 await restored.screenshot({path:join(output,'reasoning-restored-relaunch.png')});
 assert.equal(requests.length,beforeRelaunch); passed('full desktop relaunch restores history, saved reasoning, tool calls in place and draft without requesting a model');
 await restored.getByRole('button',{name:delegateSession.title,exact:true}).first().click();
 await restored.getByText('只读浏览历史，不会启动模型。',{exact:true}).waitFor();
 await restored.locator('.delegate-history > summary').click();
 const recoveredCards=restored.locator('section[aria-label="子代理"] article[data-delegate-id]');
 await restored.waitForFunction(()=>document.querySelectorAll('section[aria-label="子代理"] article[data-delegate-id]').length===3);
 assert.deepEqual((await recoveredCards.evaluateAll(cards=>cards.map(card=>card.dataset.delegateId))).sort(),delegateIds);
 assert.deepEqual((await recoveredCards.evaluateAll(cards=>cards.map(card=>card.dataset.status))).sort(),['completed','completed','failed']);
 const savedCheckout = recoveredCards.filter({has:restored.locator('.delegate-goal',{hasText:delegateGoals[0]})});
 for (const text of [checkoutPath, checkoutHead, savedRef]) await expect(savedCheckout).toContainText(text);
 passed('the retained worktree and its recoverable commit survive a full desktop relaunch');
 for(let i=0;i<2;i++) {
   const card=recoveredCards.filter({has:restored.locator('.delegate-goal',{hasText:delegateGoals[i]})});
   await card.locator('summary').filter({hasText:'查看结果'}).click(); await card.getByText(delegateReports[i],{exact:true}).waitFor();
 }
 assert.doesNotMatch(await recoveredCards.filter({has:restored.locator('.delegate-goal',{hasText:delegateGoals[2]})}).innerText(),/等待结果|等待执行名额|正在处理任务/);
 await restored.screenshot({path:join(output,'delegates-restored.png')});
 assert.equal(requests.length,beforeRelaunch);
 await restored.getByTitle(last,{exact:true}).click();
 await restored.waitForFunction(async name=>{const b=await window.astra.bootstrap();return b.sessions.find(s=>s.id===b.active)?.session===name;},last);
 assert.equal(await restored.getByRole('textbox',{name:'消息'}).inputValue(),'退出前的草稿');
 passed('closed delegate history survives full desktop relaunch with stable IDs, final reports and no model request');
 // This session's own backend, not the personal thread's, which is ready all along.
 await restored.evaluate(async()=>{const b=await window.astra.bootstrap();window.__restarted=false;window.astra.onEvents(events=>{if(events.some(e=>e.runtime===b.active&&e.event?.type==='backend_hello'))window.__restarted=true;});});
 await restored.getByRole('textbox',{name:'消息'}).fill('/restart');
 await restored.getByRole('button',{name:'发送',exact:true}).click();
 await expect.poll(async()=>restored.evaluate(async()=>window.__restarted&&(await window.astra.bootstrap()).sessions.some(s=>!s.personal&&s.status==='ready')),{timeout:30000}).toBe(true);
 await restored.getByText('你好，Astra 桌面连接成功。',{exact:true}).waitFor();
 assert.equal(await restored.getByText('你好，Astra 桌面连接成功。',{exact:true}).count(),1);
 await expandSavedReasoning();
 await restoredActivity();
 await restored.screenshot({path:join(output,'reasoning-restored-backend-restart.png')});
 assert.equal(requests.length,beforeRelaunch); passed('controlled backend restart preserves history and saved reasoning without resending the model request');
 const closedReasoningRuntime=(await restoredState()).id;
 const restoredRow=restored.locator('.session-row').filter({has:restored.getByTitle(last,{exact:true})});
 await restoredRow.getByRole('button',{name:/^会话操作：/}).click();
 await restored.getByRole('menuitem',{name:'关闭会话后端',exact:true}).click();
 await expect.poll(async()=>(await restored.evaluate(()=>window.astra.bootstrap())).sessions.some(s=>s.id===closedReasoningRuntime)).toBe(false);
 // The row is drawn from renderer state, which hears of the removal in a later batched event.
 await expect(restoredRow.locator('.session-status')).toHaveCount(0);
 await restored.getByTitle(last,{exact:true}).click();
 await restored.getByText('只读浏览历史，不会启动模型。',{exact:true}).waitFor();
 await expandSavedReasoning();
 await noWordlessReplies();
 assert.equal(requests.length,beforeRelaunch);
 await restored.getByRole('button',{name:'继续此会话',exact:true}).click();
 await restoredIdle(); await expandSavedReasoning();
 await restoredActivity();
 assert.notEqual((await restoredState()).id,closedReasoningRuntime);
 assert.equal((await restoredState()).session,last);
 assert.equal((await restoredState()).messages.filter(message=>message.role==='reasoning').length,0,'saved reasoning is derived for display, not added as a canonical state row');
 assert.equal(requests.length,beforeRelaunch);
 await restored.screenshot({path:join(output,'reasoning-reopened-history.png')});
 passed('closing the backend and reopening read-only or continued history keeps saved reasoning expandable without model calls');

 // The main process forgets a closed runtime before the renderer receives that batched removal
 // event. Closing through the bridge and clicking the row in the same task as the reply puts the
 // click inside that window, while the row is still drawn as open.
 const forgottenRuntime=(await restoredState()).id;
 await restored.evaluate(async({id,name})=>{
   await window.astra.close(id);
   [...document.querySelectorAll('.session-row > button')].find(button=>button.title===name).click();
 },{id:forgottenRuntime,name:last});
 await restored.getByText('只读浏览历史，不会启动模型。',{exact:true}).waitFor();
 assert.equal(await restored.locator('.toast').count(),0,'a row whose backend just closed opens its saved history, not an error');
 await expandSavedReasoning();
 await restored.getByRole('button',{name:'继续此会话',exact:true}).click();
 await restoredIdle();
 assert.notEqual((await restoredState()).id,forgottenRuntime);
 assert.equal((await restoredState()).session,last);
 assert.equal(requests.length,beforeRelaunch);
 passed('a session row clicked before the renderer learns its backend closed opens read-only history instead of an error');

 // Display settings must not turn persisted provider reasoning into a new
 // conversation turn or change the canonical prefix on the next request.
 await restoredSubmit('REASONING_VISIBLE_PROBE');
 await restored.getByText('VISIBLE_REASONING_PROBE_DONE',{exact:true}).waitFor(); await restoredIdle();
 const visiblePayload=requests.at(-1);
 assert.equal(requests.length,beforeRelaunch+1);
 await restoredSubmit('/think off');
 await expect.poll(async()=>(await restoredState()).info.model_info?.show_reasoning).toBe(false);
 await expect(restored.locator('details.reasoning')).toHaveCount(0);
 assert.equal(requests.length,beforeRelaunch+1,'hiding reasoning is a local display command');
 await restored.screenshot({path:join(output,'reasoning-display-hidden.png')});
 await restoredSubmit('REASONING_HIDDEN_PROBE');
 await restored.getByText('HIDDEN_REASONING_PROBE_DONE',{exact:true}).waitFor(); await restoredIdle();
 const hiddenPayload=requests.at(-1);
 assert.equal(requests.length,beforeRelaunch+2);
 for(const [payload,expected] of [[visiblePayload,['重启恢复测试','REASONING_VISIBLE_PROBE']],[hiddenPayload,['重启恢复测试','REASONING_VISIBLE_PROBE','REASONING_HIDDEN_PROBE']]]) {
   const users=payload.messages.filter(m=>m.role==='user');
   assert.equal(users.length,expected.length);
   for(const [index,text] of expected.entries()) assert.ok(String(users[index].content).includes(text));
 }
 assert.ok([...visiblePayload.messages,...hiddenPayload.messages].every(m=>m.role!=='reasoning'));
 const canonicalPrefix=visiblePayload.messages.filter(m=>m.role!=='system'&&m.role!=='developer').slice(0,-1);
 assert.deepEqual(hiddenPayload.messages.filter(m=>m.role!=='system'&&m.role!=='developer').slice(0,canonicalPrefix.length),canonicalPrefix);
 // The saved answer, after the reply that only made the turn's file read.
 const savedReply=canonicalPrefix.find(m=>m.role==='assistant'&&String(m.content||'').startsWith('你好，Astra 桌面连接成功。'));
 assert.ok(savedReply,'the previously saved answer is replayed exactly once');
 assert.equal(savedReply.reasoning_content,savedReasoning,'provider reasoning already in the canonical assistant remains unchanged');
 assert.equal(hiddenPayload.messages.filter(m=>m.role==='assistant'&&m.content===savedReply.content).length,1);
 await restoredSubmit('/think on');
 await expect.poll(async()=>(await restoredState()).info.model_info?.show_reasoning).toBe(true);
 await expect.poll(()=>restored.locator('details.reasoning').count()).toBeGreaterThan(0);
 assert.equal(requests.length,beforeRelaunch+2,'showing stored reasoning does not request a model');
 passed('reasoning visibility changes preserve provider conversation prefixes, roles and user cardinality on following model requests');
 const channelFixtures = [
   {name:'channel_weixin_private_fixture', channel:'微信'},
   {name:'channel_qq_private_fixture_chat_v1', channel:'QQ'},
 ];
 for (const {name, channel} of channelFixtures) {
   writeFileSync(join(folder,'sessions',name+'.json'),JSON.stringify({
     messages:[{role:'user',content:`${channel}隔离会话历史`}],
   }));
 }
 await restored.getByRole('button',{name:'刷新会话',exact:true}).click();
 const channelChecks=[];
 for (const {name, channel} of channelFixtures) {
   await restored.getByTitle(name,{exact:true}).click();
   await restored.getByText(`${channel}隔离会话历史`,{exact:true}).waitFor();
   channelChecks.push({
     channel,
     notice:(await restored.locator('.history-banner').innerText()).includes(`这是${channel}对话，回复请在${channel}里发`),
     canContinue:!!(await restored.getByRole('button',{name:/继续此会话|在当前项目继续/}).count()),
   });
 }
 await app.close(); app=undefined;
 const preferencePath=join(folder,'gui','preferences.json');
 const preferences=JSON.parse(readFileSync(preferencePath,'utf8'));
 const weixin=channelFixtures[0].name;
 preferences.lastSession={session:weixin,mode:'work',workspace};
 writeFileSync(preferencePath,JSON.stringify(preferences));
 app=await launchElectron({args:[join(root,'ui-gui')],env,timeout:30000});
 const reopenedChannel=await app.firstWindow();
 await reopenedChannel.getByText('微信隔离会话历史',{exact:true}).waitFor();
 const channelRuntime=(await reopenedChannel.evaluate(()=>window.astra.bootstrap())).sessions.some(s=>s.session.startsWith('channel_'));
 assert.deepEqual({channelChecks,channelRuntime},{
   channelChecks:channelFixtures.map(({channel})=>({channel,notice:true,canContinue:false})),
   channelRuntime:false,
 });
 assert.equal(requests.length,beforeRelaunch+2);
 passed('channel history stays read-only in the sidebar and on restore without a backend');
 reopenedChannel.on('pageerror',e=>errors.push(e.message));
 await verifyProjectMove(reopenedChannel);
 assert.deepEqual(errors, []); passed('no renderer exceptions');
 writeFileSync(join(output,'result.json'),JSON.stringify({checks,isolatedData:folder,historyMs:measurements,platform:process.platform},null,2));
 console.log('Artifacts:',output);
} catch (error) {
 console.error('SMOKE FAILED',error);
 writeFileSync(join(output,'fixture-request-diagnostics.json'),JSON.stringify(requests.map(request=>({
   users:request.messages.filter(message=>message.role==='user').map(message=>String(message.content).slice(0,800)),
   tools:request.messages.filter(message=>message.role==='tool').map(message=>({name:message.name,tool_call_id:message.tool_call_id,content:String(message.content).slice(0,300)})),
 })),null,2));
 if (app) { try {const p=await app.firstWindow();await p.screenshot({path:join(output,'failure.png')});console.error((await p.locator('body').innerText()).slice(-6000));console.error('State',await p.evaluate(async()=>{const b=await window.astra.bootstrap();return b.sessions.map(s=>({status:s.status,info:Object.keys(s.info),notices:s.notices}));}));} catch {} }
 console.error('Isolated diagnostic data:',folder); process.exitCode=1;
} finally {
 finishBackgroundMove();
 for(const gate of delegateGates.values()) gate.release();
 if(app) {
   if(process.exitCode)await bounded(app.evaluate(({dialog})=>{
     const original=dialog.showMessageBox.bind(dialog);
     dialog.showMessageBox=(...args)=>{
       const options=args.at(-1),stop=options?.buttons?.indexOf('停止并退出')??-1;
       return options?.message==='仍有任务或会话提醒在运行'&&stop>=0?Promise.resolve({response:stop,checkboxChecked:false}):original(...args);
     };
   }),'Fixture quit confirmation',2000).catch(error=>console.error(error));
   try{await bounded(app.close(),'Electron close',30000);}
   catch(error){process.exitCode=1;console.error(error);try{terminateFixture(app);}catch(cleanup){console.error(cleanup);}}
 }
 server.closeAllConnections();await bounded(new Promise(r=>server.close(r)),'Fixture HTTP close',3000).catch(error=>{process.exitCode=1;console.error(error);});
}
