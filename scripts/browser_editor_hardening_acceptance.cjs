// Serve pinned local editors over loopback; exercise the production controller with
// a temporary MV3 extension and a real headless Chromium process.
'use strict';
const assert=require('node:assert/strict');
const fs=require('node:fs/promises');
const path=require('node:path');
const {pathToFileURL}=require('node:url');
const {parseArgs}=require('node:util');
const {serve,cases,editorFixture,pointerFixture}=require('./browser_code_editor_acceptance.cjs');
const {values:args}=parseArgs({options:{
  'vendor-dir':{type:'string'},'extension-dir':{type:'string'},playwright:{type:'string'},
  'executable-path':{type:'string'},suite:{type:'string',default:'all'},closing:{type:'string'},
}});
const root=path.resolve(__dirname,'..');
const extension=path.resolve(args['extension-dir']||path.join(root,'browser-control-extension'));
const monacoFixture='browser-monaco-adapter-acceptance.html';
const versions=['0.52.2','0.58.0'], modes=['reject','allow','hang','delay'];
const inputs={solution12:cases.solution12,long60:cases.long60,crlf:cases.solution12.replace(/\n/g,'\r\n'),
  unicode:'// 中文・日本語・한국어\nconst 路線 = "🚄🙂 e\u0301";'};
const observeStages=['MAIN:monacoAdapterObserve','ISOLATED:editor_observe_finish'];
const threeStages=['files','ISOLATED:fill','MAIN:monacoAdapterWrite','ISOLATED:editor_adapter_finish'];
const writeAndObserve=[...threeStages,...observeStages];
const pasteStages=['files','ISOLATED:fill'];
const normalize=s=>s.replace(/\r\n?/g,'\n');
const output=row=>console.log(JSON.stringify(row));

async function loadAdapter() {
  const file=path.join(extension,'monaco-adapter.mjs'), source=await fs.readFile(file,'utf8');
  const exports=await import(pathToFileURL(file));
  const commentsOnly=/^(?:\s|\/\/[^\n]*|\/\*[\s\S]*?\*\/)*$/;
  const positions=['monacoAdapterWrite','monacoAdapterObserve'].map(name=>{
    const signature='export function '+name+'(';
    assert.equal(source.split(signature).length,2,'Expected exactly one exported '+name);
    const index=source.indexOf(signature),body=exports[name].toString();
    assert.ok(source.slice(index+'export '.length).startsWith(body),'Expected the serialized fixed function at the export');
    return {index,end:index+'export '.length+body.length};
  }).sort((a,b)=>a.index-b.index);
  let end=0;
  for(const part of positions) {assert.match(source.slice(end,part.index),commentsOnly);end=part.end;}
  assert.match(source.slice(end),commentsOnly);
}


function installClipboard(mode) {
  if(!window.isSecureContext || !navigator.clipboard) throw Error('Secure clipboard fixture required');
  const waiting=[];
  if(mode==='manual') document.addEventListener('fixture-release-clipboard',()=>{
    for(const release of waiting.splice(0)) release();
  });
  for(const name of ['read','readText']) {
    Object.defineProperty(navigator.clipboard,name,{configurable:true,value(){
      const key=name==='read'?'clipboardRead':'clipboardReadText';
      const data=document.documentElement.dataset;
      data[key]=String(Number(data[key]||0)+1);
      if(mode==='reject') return Promise.reject(new DOMException('Fixture rejected read','NotAllowedError'));
      const resolved=()=>{data.clipboardResolved=String(Number(data.clipboardResolved||0)+1);return [];};
      if(mode==='allow') return Promise.resolve().then(resolved);
      if(mode==='hang') return new Promise(()=>{});
      if(mode==='manual') {
        const ticket=Number(data.clipboardRead||0)+Number(data.clipboardReadText||0);
        return new Promise(release=>waiting.push(release)).then(()=>{
          data.clipboardReturnOrder=[data.clipboardReturnOrder,ticket].filter(Boolean).join(',');
          return resolved();
        });
      }
      return new Promise(resolve=>setTimeout(resolve,2000)).then(resolved);
    }});
  }
  document.addEventListener('DOMContentLoaded',()=>{document.documentElement.dataset.clipboardMode=mode;},{once:true});
}

// Runs only in the temporary fixture extension's service worker. All script requests
// and responses go through Chromium unchanged; logs are inspected outside the dispatch path.
function installFixtureWorker(createControl, adapters) {
  const calls=[];
  let control,tabId,allowedOrigin;
  globalThis.fixture={
    async grant(url) {
      const match=(await chrome.tabs.query({})).find(t=>t.url===url);
      if(!match || new URL(url).hostname!=='127.0.0.1') throw Error('Missing granted loopback fixture tab');
      tabId=match.id;allowedOrigin=new URL(url).origin;
      const [proof]=await chrome.scripting.executeScript({target:{tabId},world:'ISOLATED',func:()=>location.origin});
      if(proof.result!==allowedOrigin) throw Error('Missing real activeTab grant for the fixture');
      control=createControl({
        tabs:chrome.tabs,
        // The previous acceptance fixture supplied the app's optional-origin approval.
        // Chrome independently enforces its actual activeTab grant on every dispatch.
        permissions:{contains:async ({origins})=>origins.length===1 && origins[0]===allowedOrigin+'/*'},
        scripting:{async executeScript(spec) {
          const name=spec.files?'files':spec.world==='MAIN'?spec.func.name:spec.args[0];
          const call={name,world:spec.world,target:spec.target,files:spec.files??null,
            mainArgs:spec.world==='MAIN'?spec.args:null,
            fixed:spec.world==='MAIN'?spec.func===adapters[name]:null};
          calls.push(call);
          const results=await chrome.scripting.executeScript(spec);
          call.documentId=results[0]?.documentId;
          if(name==='monacoAdapterWrite') {
            call.phase=results[0]?.result?.phase;
            call.reason=results[0]?.result?.reason??null;
          }
          if(results[0]?.result?.status==='adapter_required') call.expected=results[0].result.expected??null;
          return results;
        }},
      });
      control.enable();await control.grant(tabId);
    },
    async action({id,op,input}) {
      calls.length=0;
      const response=await control.handle({id,tabId,operation:op,args:{...input,expectedOrigin:allowedOrigin}});
      return {response,calls};
    },
    async recordFinishTime() {
      // Test fixture only. Record when the real isolated operation settles, using
      // the renderer's clock and the original promise; no delay or replacement result.
      await chrome.scripting.executeScript({target:{tabId},world:'ISOLATED',func:()=>{
        const original=globalThis.__astraBrowserPage;
        globalThis.__astraBrowserPage=(op,args)=>{
          const result=original(op,args);
          if(op==='editor_adapter_finish') {
            globalThis.__astraBrowserPage=original;
            result.then(()=>{
              const oracle=document.getElementById('oracle');
              const events=JSON.parse(oracle.dataset.chronology||'[]');
              events.push({event:'isolated-finish-settled',ms:performance.now()});
              oracle.dataset.chronology=JSON.stringify(events);
            });
          }
          return result;
        };
      }});
    },
    async invalidate() {
      await chrome.scripting.executeScript({target:{tabId},world:'ISOLATED',func:()=>globalThis.__astraBrowserPage('invalidate',{})});
    },
  };
}

function validateDispatch(calls,input) {
  let doc,expected;
  for(const c of calls) {
    assert.equal(typeof c.documentId,'string');assert.ok(c.documentId);
    if(c.name==='files') {
      assert.equal(c.world,'ISOLATED');assert.deepEqual(c.files,['file-upload.js','page.js']);
    } else if(c.world==='MAIN') {
      assert.ok(c.fixed);assert.deepEqual(c.target,{tabId:calls[0].target.tabId,documentIds:[doc]});
      if(c.name==='monacoAdapterWrite') {
        assert.equal(c.mainArgs.length,4);assert.match(c.mainArgs[0],/^[a-f0-9]{32}$/);
        assert.equal(c.mainArgs[1],normalize(input.text));
        assert.deepEqual(c.mainArgs.slice(2),[expected?.modelId??null,expected?.versionId??null]);
      } else {
        assert.equal(c.name,'monacoAdapterObserve');assert.equal(c.mainArgs.length,1);
        const tokens=c.mainArgs[0];
        assert.ok(tokens.length>=1 && tokens.length<=20);assert.equal(new Set(tokens).size,tokens.length);
        for(const token of tokens) assert.match(token,/^[a-f0-9]{32}$/);
      }
      assert.equal(c.documentId,doc);
    } else {
      assert.equal(c.world,'ISOLATED');
      if(['editor_adapter_finish','editor_observe_finish'].includes(c.name)) {
        assert.deepEqual(c.target,{tabId:calls[0].target.tabId,documentIds:[doc]});
        assert.equal(c.documentId,doc);
      }
      expected=c.expected;doc=c.documentId;
    }
  }
}

async function withPage(env,route,mode,run) {
  const page=await env.context.newPage();
  try {
    await page.addInitScript(installClipboard,mode);
    await page.goto(env.origin+'/'+route);
    if(!route.startsWith(pointerFixture)) {
      const ready=page.locator('html[data-fixture]');
      await ready.waitFor({state:'attached'});assert.equal(await ready.getAttribute('data-fixture'),'ready');
    }
    assert.equal(await page.evaluate(()=>isSecureContext && location.hostname==='127.0.0.1'),true);
    assert.equal(await page.evaluate(()=>document.documentElement.dataset.clipboardMode),mode);
    const {targetInfos}=await env.cdp.send('Target.getTargets',{filter:[{type:'tab'}]});
    // The case owns the only fixture tab. The browser may also have its initial about:blank tab.
    const tab=targetInfos.find(t=>t.url===page.url());
    if(!tab) throw Error('Cannot identify secure fixture browser tab');
    await env.cdp.send('Extensions.triggerAction',{id:env.extensionId,targetId:tab.targetId});
    await env.worker.evaluate(url=>globalThis.fixture.grant(url),page.url());
    const stages=[],dispatches=[];
    let seq=0;
    async function action(op,params={}) {
      const {response,calls}=await env.worker.evaluate(req=>globalThis.fixture.action(req),{id:String(++seq),op,input:params});
      stages.splice(0,stages.length,...calls.map(c=>c.name==='files'?'files':c.world+':'+c.name));
      dispatches.push({calls,params});
      assert.equal(response.ok,true,response.error);
      assert.equal(response.result?.editorObserve,undefined);assert.equal(response.result?.after?.editorObserve,undefined);
      return response.result;
    }
    async function ref(id) {
      const snapshot=await action('snapshot',{scope:'editable',include_text:false});
      const entry=snapshot.elements.find(e=>e.id===id||e.editor?.kind===id);
      assert.ok(entry,'Missing editable ref '+id);
      return entry.ref;
    }
    const evaluate=s=>page.evaluate(s); // Independent fixture oracle, never a controller dispatch.
    const clickFixture=id=>page.evaluate(id=>document.getElementById(id).click(),id);
    async function state() {
      await clickFixture('inspect');
      return JSON.parse(await page.locator('#oracle').getAttribute('data-state'));
    }
    const reads=()=>evaluate('Number(document.documentElement.dataset.clipboardRead||0)+Number(document.documentElement.dataset.clipboardReadText||0)');
    const painted=()=>evaluate('new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(()=>r())))');
    const invalidate=()=>env.worker.evaluate(()=>globalThis.fixture.invalidate());
    const lastDispatch=()=>dispatches.at(-1)?.calls??[];
    const recordFinishTime=()=>env.worker.evaluate(()=>globalThis.fixture.recordFinishTime());
    await run({page,evaluate,stages,action,ref,state,reads,clickFixture,painted,invalidate,lastDispatch,recordFinishTime});
    for(const {calls,params} of dispatches) validateDispatch(calls,params);
    if(args.suite!=='controls' && route.startsWith(monacoFixture)) {
      for(const {calls} of dispatches) if(calls[1]?.name==='snapshot')
        assert.deepEqual(calls.map(c=>c.name),['files','snapshot','monacoAdapterObserve','editor_observe_finish']);
    }
  } finally {await page.close();}
}

async function monacoCase(world,version,scenario,mode) {
  const {state,ref,action,stages,reads,clickFixture,page,painted,evaluate}=world;
  const index=scenario==='two'?1:0, id='code-'+index;
  const before=await state(), target=await ref(id);
  const proxy=await evaluate('((el)=>el?.matches("textarea.inputarea")?"textarea.inputarea":el?.matches(".native-edit-context")?".native-edit-context":null)('+
    'document.getElementById('+JSON.stringify(id)+').querySelector("textarea.inputarea, .native-edit-context"))');
  assert.equal(proxy,version==='0.52.2'?'textarea.inputarea':'.native-edit-context');
  const stale=['rebuild','setModel','applyEdits'].includes(scenario);
  if(stale) {await clickFixture('change');await painted();}
  const atWrite=await state();
  const text=scenario==='forged'?'fixture claimed value':inputs[scenario]??cases.solution12;
  const expected=normalize(text);
  const start=performance.now(), receipt=await action('fill',{ref:target,text});
  const elapsedMs=Number((performance.now()-start).toFixed(1)), calls=[...stages];
  const after=await state(), model=after.models[index];
  const row={editor:'Monaco '+version,proxy,content:scenario,clipboard:mode,route:receipt.editor?.route??null,
    status:receipt.status,verified:receipt.verified??null,verification:receipt.editor?.verification??null,
    adapterReason:receipt.editor?.adapter?.reason??null,coverage:receipt.editor?.coverage??null,
    renderCheck:receipt.editor?.renderCheck??null,pasteUnconfirmed:receipt.editor?.pasteUnconfirmed??false,
    docSha256:require('node:crypto').createHash('sha256').update(model.text).digest('hex'),
    valueMatches:receipt.value===expected,docMatches:model.text===expected,unchanged:model.text===atWrite.models[index].text,
    changes:model.changes-atWrite.models[index].changes,atEnd:model.atEnd,focusUnchanged:before.focus===after.focus,
    pastes:after.pastes,reads:await reads(),elapsedMs,calls};
  try {
    assert.equal(await evaluate("document.querySelector('[data-astra-editor-target]')===null"),true);
    if(stale) {
      assert.deepEqual(calls,pasteStages);assert.equal(row.status,'stale_snapshot');
      assert.equal(row.unchanged,true);assert.equal(row.changes,0);assert.equal(row.pastes,0);return;
    }
    assert.deepEqual(calls,scenario==='executeEditsThrows'?threeStages:writeAndObserve);
    if(scenario==='executeEditsThrows') {
      assert.equal(row.status,'unknown_outcome');assert.equal(row.unchanged,true);
      assert.equal(row.pastes,0);assert.equal(row.reads,0);return;
    }
    if(scenario==='noGlobal'||scenario==='getEditorsThrows') {
      assert.equal(row.route,'paste');assert.equal(row.adapterReason,scenario==='noGlobal'?'api_unavailable':'exception');
      assert.equal(row.pastes,1);assert.ok(row.reads>0);
      if(mode==='reject'||mode==='allow') {
        assert.equal(row.status,'verified');assert.equal(row.docMatches,true);assert.equal(row.pasteUnconfirmed,false);return;
      }
      assert.equal(row.verification,'pending');assert.equal(row.status,'observed');assert.equal(row.verified,false);
      assert.equal(row.unchanged,true);assert.equal(row.pasteUnconfirmed,true);
      if(mode==='hang') {
        const again=await action('fill',{ref:await ref(id),text:'second'});
        row.secondReceipt={...receiptFields(again,stages),
          renderCheck:again.editor?.renderCheck??null,pasteUnconfirmed:again.editor?.pasteUnconfirmed??false,
          actualDocument:(await state()).models[index].text,docUnchanged:(await state()).models[index].text===atWrite.models[index].text,
          pastes:(await state()).pastes,reads:await reads()};
        row.secondStatus=again.status;assert.equal(again.status,'error');assert.match(again.message,/earlier paste/);
        assert.deepEqual(stages,pasteStages);assert.equal((await state()).pastes,1);assert.equal(await reads(),row.reads);
      } else {
        await new Promise(resolve=>setTimeout(resolve,3000));
        const settled=await state();
        row.lateMatches=settled.models[index].text===expected;row.lateChanges=settled.models[index].changes-atWrite.models[index].changes;
        assert.equal(row.lateMatches,true);assert.equal(row.lateChanges,1);assert.equal(settled.pastes,1);
        const next=await action('fill',{ref:await ref(id),text:'second'});
        row.secondReceipt={...receiptFields(next,stages),
          renderCheck:next.editor?.renderCheck??null,pasteUnconfirmed:next.editor?.pasteUnconfirmed??false,
          actualDocument:(await state()).models[index].text,pastes:(await state()).pastes,reads:await reads()};
        row.secondStatus=next.status;assert.equal(next.editor?.verification,'pending');assert.equal(next.editor?.pasteUnconfirmed,true);
        await new Promise(resolve=>setTimeout(resolve,3000));
        const last=await state();assert.equal(last.models[index].text,'second');assert.equal(last.pastes,2);
        assert.equal(last.models[index].changes-atWrite.models[index].changes,2);
        row.totalPastesAfterSecond=last.pastes;row.totalReadsAfterSecond=await reads();row.finalDocument=last.models[index].text;
      }
      return;
    }
    assert.equal(row.route,'api');assert.equal(row.valueMatches,true);
    assert.equal(row.reads,0);assert.equal(row.focusUnchanged,true);assert.equal(row.pastes,0);
    if(scenario==='forged') {
      row.receiptValue=receipt.value;row.actualDocument=model.text;
      assert.equal(before.models[index].text.split('\n').length,12);
      assert.equal(row.status,'observed');assert.equal(row.verification,'render_mismatch');assert.equal(row.verified,false);
      assert.equal(row.renderCheck,'complete');assert.equal(row.unchanged,true);assert.equal(row.docMatches,false);return;
    }
    assert.equal(row.status,'verified');assert.equal(row.verified,true);assert.equal(row.verification,'model');
    assert.equal(row.pasteUnconfirmed,false);
    assert.equal(row.docMatches,true);assert.equal(row.atEnd,true);
    if(scenario==='two') {
      row.firstUnchanged=before.models[0].text===after.models[0].text;
      assert.ok(row.firstUnchanged);assert.equal(after.models[0].changes,before.models[0].changes);
    } else {
      if(scenario==='crlf') {row.crlf=model.eol==='\r\n';assert.equal(row.crlf,true);}
      await clickFixture('undo');await page.locator('#undo[data-done="yes"]').waitFor({state:'attached'});
      row.undoRestored=(await state()).models[index].text===before.models[index].text;
      assert.equal(row.undoRestored,true);
    }
  } finally {output(row);}
}

async function otherCase(world,kind,mode) {
  const {action,ref,page,evaluate,reads,stages}=world;
  const r=await action('fill',{ref:await ref(kind),text:cases.solution12});
  const calls=[...stages];
  await evaluate("document.dispatchEvent(new Event('fixture-inspect'))");
  const model=JSON.parse(await page.locator('#oracle').getAttribute('data-state'));
  const version={cm5:'5.65.18',cm6:'6.0.1',ace:'1.36.5'}[kind];
  const row={editor:kind,version,content:'solution12',clipboard:mode,route:r.editor?.route,status:r.status,
    verified:r.verified,verification:r.editor?.verification??null,renderCheck:r.editor?.renderCheck??null,
    pasteUnconfirmed:r.editor?.pasteUnconfirmed??false,docMatches:model.doc===cases.solution12,atEnd:model.cursor===cases.solution12.length,
    pastes:model.pastes,reads:await reads(),calls};
  output(row);
  assert.deepEqual(calls,pasteStages);assert.equal(row.route,'paste');assert.equal(row.status,'verified');
  assert.equal(row.pasteUnconfirmed,false);assert.ok(row.verified && row.docMatches && row.atEnd);assert.equal(row.pastes,1);assert.equal(row.reads,0);
}

const unconfirmedMessage='An earlier paste into this editor has not been confirmed and may still apply, for example after a browser permission prompt is answered. Ask the user to answer or dismiss the prompt and check the editor. Writing to this editor stays blocked until it shows that paste, or until the user reloads the page or allows the tab again.';

function visibleEditorText() {
  const root=document.querySelector('#first .monaco-editor');
  if(!root)return '';
  return [...root.querySelectorAll('.view-lines .view-line')].filter(line=>line.getClientRects().length&&
    getComputedStyle(line).visibility!=='hidden').sort((a,b)=>a.getBoundingClientRect().top-b.getBoundingClientRect().top)
    .map(line=>line.textContent.replace(/\u00a0/g,' ').replace(/\u200b/g,'')).join('\n');
}

const longReplacement=Array.from({length:300},(_,i)=>'// replacement line '+(i+1)).join('\n');
async function hardeningCase(world,version,scenario,mode) {
  const {state,action,ref,stages,reads,clickFixture,painted}=world;
  const editorId='code-0',steps=[];
  const row={editor:'Monaco '+version,content:scenario,clipboard:mode,steps};
  const current=async()=>(await state()).models[0].text;
  async function fill(tag,target,text) {
    const receipt=await action('fill',{ref:target,text});
    const actual=await current(),oracle=await state();
    steps.push({tag,adapterReason:receipt.editor?.adapter?.reason??null,status:receipt.status,route:receipt.editor?.route??null,
      verified:receipt.verified??null,verification:receipt.editor?.verification??null,
      renderCheck:receipt.editor?.renderCheck??null,pasteUnconfirmed:receipt.editor?.pasteUnconfirmed??false,
      docMatches:actual===text,docLines:actual.split('\n').length,
      docSha256:require('node:crypto').createHash('sha256').update(actual).digest('hex'),
      pastes:oracle.pastes,reads:await reads(),calls:[...stages]});
    return receipt;
  }
  const change=async()=>{await clickFixture('change');await painted();};
  // The delayed fixture returns [] after two seconds and Monaco resumes the original paste.
  async function waitForPaste(count) {
    await world.page.waitForFunction(n=>{
      document.getElementById('inspect').click();
      return JSON.parse(document.getElementById('oracle').dataset.state).models[0].changes>=n;
    },count,{timeout:6000});
    await painted();
  }
  try {
    if(scenario.startsWith('long300')) {
      const snapshot=await action('snapshot',{scope:'editable',include_text:false});
      const entry=snapshot.elements.find(e=>e.id===editorId);
      assert.equal(entry.editor.coverage,'partial');assert.equal((await current()).split('\n').length,300);
      const swapping=scenario==='long300-swap'||scenario==='long300-swap-view';
      const beforeModel=await current();
      if(swapping||scenario==='long300-edit'||scenario==='long300-refresh') await change();
      const atWrite=await current(), stale=swapping||scenario==='long300-edit';
      const beforeWrite=await state();
      const afterRender=swapping?await world.page.evaluate(visibleEditorText):undefined;
      if(scenario==='long300-edit'||scenario==='long300-refresh') assert.ok(atWrite.split('\n')[249].startsWith('user edit: '));
      const target=scenario==='long300-refresh'?await ref(editorId):entry.ref;
      const receipt=await fill('replace',target,longReplacement);
      if(stale) {
        assert.equal(receipt.status,'stale_snapshot');assert.equal(await current(),atWrite);
        assert.equal((await state()).models[0].changes,beforeWrite.models[0].changes);
        if(swapping) {
          assert.equal(atWrite,beforeModel);
          const main=world.lastDispatch().find(call=>call.name==='monacoAdapterWrite');
          const beforeLines=entry.value.split('\n'),afterLines=afterRender.split('\n');
          const firstDifference=Array.from({length:Math.max(beforeLines.length,afterLines.length)},(_,i)=>i)
            .find(i=>beforeLines[i]!==afterLines[i]);
          row.modelSwap={...beforeWrite.swap,layer:main?'MAIN':'ISOLATED',mainPreReason:main?.reason??null,
            renderedBefore:entry.value,renderedAfter:afterRender,
            firstDifferentRow:firstDifference===undefined?null:firstDifference+1,
            renderEqual:entry.value===afterRender,refusal:receipt.message};
          assert.ok(row.modelSwap.identityChanged&&row.modelSwap.sameModelText);
          if(scenario==='long300-swap-view') assert.ok(row.modelSwap.restoredView);
          if(main) {
            assert.equal(main.phase,'pre');assert.equal(main.reason,'stale_model');assert.deepEqual(stages,threeStages);
          } else {
            assert.deepEqual(stages,pasteStages);
          }
        } else assert.deepEqual(stages,threeStages);
      } else {
        assert.equal(receipt.status,'verified');assert.equal(receipt.verified,true);assert.equal(receipt.editor.route,'api');
        assert.equal(receipt.editor.renderCheck,'partial');assert.equal(receipt.editor.verification,'model');
        assert.equal(await current(),longReplacement);assert.deepEqual(stages,writeAndObserve);
        if(scenario==='long300-after') {
          const second=receipt.after.elements.find(e=>e.id===editorId);
          const again=await fill('use-after-ref',second.ref,'// second write');
          assert.equal(again.status,'verified');assert.equal(again.editor.renderCheck,'complete');
          assert.equal(await current(),'// second write');assert.deepEqual(stages,writeAndObserve);
        }
      }
      assert.equal((await state()).pastes,0);assert.equal(await reads(),0);return;
    }
    const before=await state(), startChanges=before.models[0].changes;
    const text=scenario==='noGlobal-tabs'?'function f() {\n\treturn 1;\n}':'// first requested paste';
    const first=await fill('first',await ref(editorId),text);
    assert.equal(first.editor.route,'paste');assert.equal(first.editor.adapter.reason,'api_unavailable');
    assert.equal(first.editor.pasteUnconfirmed,true);
    if(scenario==='noGlobal-tabs') {
      assert.equal(first.editor.verification,'tabs');assert.equal(await current(),text);
      const again=await fill('normalized-tabs',await ref(editorId),'// second write');
      assert.equal(again.status,'verified');assert.equal(await current(),'// second write');
      assert.equal((await state()).pastes,2);return;
    }
    assert.equal(first.editor.verification,'pending');assert.equal(await current(),before.models[0].text);
    const original=before.models[0].text;
    const readSettled=()=>world.page.evaluate(()=>Number(document.documentElement.dataset.clipboardResolved||0));
    assert.equal(await readSettled(),0);
    await change();
    const edited=await current();
    assert.equal(edited,original+' user edit');
    if(scenario==='noGlobal-delay-edit') {
      await world.page.waitForFunction(()=>Number(document.documentElement.dataset.clipboardResolved||0)>=1);
      const afterResolve=await current();
      await new Promise(resolve=>setTimeout(resolve,3000));
      const afterThreeSeconds=await current();
      row.cancellation={original,edited,afterResolve,afterThreeSeconds,readCalls:await reads(),resolvedReads:await readSettled()};
      assert.ok(row.cancellation.readCalls>=1);assert.equal(row.cancellation.resolvedReads,row.cancellation.readCalls);
      assert.equal(afterResolve,edited);assert.equal(afterThreeSeconds,edited);
      assert.equal((await state()).models[0].changes,startChanges+1);
    }
    const fresh=await ref(editorId);
    const beforeBlock=await state(),beforeReads=await reads();
    const secondText='// second write';
    const again=await fill('blocked-after-edit',fresh,secondText);
    const afterBlock=await state();
    const blockedDelta={pastes:afterBlock.pastes-beforeBlock.pastes,keys:afterBlock.keys-beforeBlock.keys,
      markers:afterBlock.markers-beforeBlock.markers,mainWrites:stages.filter(s=>s==='MAIN:monacoAdapterWrite').length};
    assert.equal(again.status,'error');assert.equal(again.message,unconfirmedMessage);assert.equal(await current(),edited);
    assert.deepEqual(stages,pasteStages);assert.equal(afterBlock.pastes,1);assert.equal(await reads(),beforeReads);
    assert.deepEqual(blockedDelta,{pastes:0,keys:0,markers:0,mainWrites:0});
    if(scenario==='noGlobal-delay-edit') {
      Object.assign(row.cancellation,{blockedMessage:again.message,blockedDelta});
      await world.invalidate();
      const changes=afterBlock.models[0].changes;
      const retry=await fill('after-invalidate',await ref(editorId),secondText);
      assert.equal(retry.editor.route,'paste');assert.equal(retry.editor.pasteUnconfirmed,true);
      await waitForPaste(changes+1);
      const final=await state();
      Object.assign(row.cancellation,{afterInvalidateChanges:final.models[0].changes-changes,
        finalDocument:final.models[0].text,finalResolvedReads:await readSettled()});
      assert.equal(row.cancellation.finalDocument,secondText);assert.equal(row.cancellation.afterInvalidateChanges,1);
      assert.equal(final.pastes-afterBlock.pastes,1);assert.equal(await reads(),await readSettled());
    }
  } finally {output(row);}
}

function normalizedPaste(text) {
  const lines=text.split('\n').map(line=>line.replace(/[ \t\u00a0]+/g,' ').trimEnd());
  while(lines.length && lines.at(-1)==='') lines.pop();
  return lines.join('\n');
}

function receiptFields(receipt,calls) {
  return {status:receipt.status,verified:receipt.verified??null,route:receipt.editor?.route??null,
    verification:receipt.editor?.verification??null,renderCheck:receipt.editor?.renderCheck??null,
    pasteUnconfirmed:receipt.editor?.pasteUnconfirmed??false,adapterReason:receipt.editor?.adapter?.reason??null,
    mainWrites:calls.filter(s=>s==='MAIN:monacoAdapterWrite').length,calls:[...calls]};
}

async function manualReindent(world,version) {
  const {state,ref,action,reads,stages,page}=world;
  const original='class Original {\n    // before\n};';
  const reindented=original.replace(/^ +/gm,spaces=>spaces+spaces);
  const last='// third write';
  const row={editor:'Monaco '+version,content:'noGlobal-manual-reindent',clipboard:'manual',steps:[]};
  const settled=()=>page.evaluate(()=>Number(document.documentElement.dataset.clipboardResolved||0));
  try {
    assert.notEqual(original,reindented);assert.equal(normalizedPaste(original),normalizedPaste(reindented));
    const atStart=await state();assert.equal(atStart.models[0].text,original);assert.deepEqual(atStart.documents,[]);
    for(const [tag,text] of [['W2',reindented],['W3',last]]) {
      const receipt=await action('fill',{ref:await ref('code-0'),text});
      const actual=await state();
      const step={tag,...receiptFields(receipt,stages),actualDocument:actual.models[0].text,
        pastes:actual.pastes,reads:await reads(),resolved:await settled()};
      row.steps.push(step);
      assert.equal(step.route,'paste');assert.equal(step.adapterReason,'api_unavailable');
      assert.equal(step.pasteUnconfirmed,true);assert.equal(step.verification,'pending');
      assert.equal(step.actualDocument,original);assert.ok(step.reads>=1);assert.equal(step.resolved,0);
    }
    const count=await reads();
    await page.evaluate(()=>document.dispatchEvent(new Event('fixture-release-clipboard')));
    await page.waitForFunction(n=>Number(document.documentElement.dataset.clipboardResolved||0)===n,count);
    await new Promise(resolve=>setTimeout(resolve,3000));
    const actual=await state();
    const order=await page.evaluate(()=>document.documentElement.dataset.clipboardReturnOrder.split(',').map(Number));
    Object.assign(row,{reads:await reads(),resolved:await settled(),returnOrder:order,pastes:actual.pastes,
      documents:actual.documents,changes:actual.models[0].changes,actualDocument:actual.models[0].text,
      docSha256:require('node:crypto').createHash('sha256').update(actual.models[0].text).digest('hex')});
    assert.equal(row.resolved,row.reads);assert.deepEqual(order,Array.from({length:count},(_,i)=>i+1));
    assert.equal(row.actualDocument,last);assert.equal(row.changes,1);
    assert.deepEqual(row.documents,[last]);assert.ok(!row.documents.includes(reindented));
  } finally {
    if(!row.documents) {
      const actual=await state();
      Object.assign(row,{reads:await reads(),resolved:await settled(),documents:actual.documents,
        changes:actual.models[0].changes,actualDocument:actual.models[0].text});
    }
    output(row);
  }
}

async function closingWrite(world,version,scenario,mode) {
  const {state,action,stages,reads,clickFixture,painted,page,lastDispatch}=world;
  const rebuild=scenario==='rebuild-after-write';
  const targetText=rebuild?'// replacement in the original editor':longReplacement;
  const row={editor:'Monaco '+version,content:scenario,clipboard:mode};
  try {
    const initial=await state(), original=initial.models[0].text;
    const snapshot=await action('snapshot',{scope:'editable',include_text:false});
    const target=snapshot.elements.find(e=>e.id==='code-0');assert.ok(target);
    if(!rebuild) {assert.equal(target.editor.coverage,'partial');assert.equal(original.split('\n').length,300);}
    await clickFixture('change');await painted();
    if(rebuild) await world.recordFinishTime();
    const expected=original.split('\n');
    if(!rebuild) expected[249]='user edit: '+expected[249];
    const preservedText=expected.join('\n');
    assert.equal((await state()).models[0].text,preservedText);
    const receipt=await action('fill',{ref:target.ref,text:targetText});
    const results=lastDispatch(), main=results.find(call=>call.name==='monacoAdapterWrite');
    const after=await state(), actual=after.models[0].text;
    Object.assign(row,receiptFields(receipt,stages),{message:receipt.message??null,
      mainPhase:main?.phase??null,mainReason:main?.reason??null,observedModel:
      typeof main?.mainArgs?.[2]==='string'&&Number.isSafeInteger(main?.mainArgs?.[3]),
      actualDocument:actual,docSha256:require('node:crypto').createHash('sha256').update(actual).digest('hex'),
      docMatches:actual===targetText,preserved:actual===preservedText,pastes:after.pastes,reads:await reads(),
      changes:after.models[0].changes,markerRemaining:await page.locator('[data-astra-editor-target],[data-astra-editor-observe]').count()});
    assert.ok(row.observedModel);assert.equal(row.mainWrites,1);
    if(rebuild) {
      row.chronology=await page.evaluate(()=>JSON.parse(document.getElementById('oracle').dataset.chronology||'[]'));
      assert.deepEqual(row.chronology.map(e=>e.event),
        ['main-write-stack-returned','replacement-created','isolated-finish-settled'],'Rebuild outside the specified interval');
      assert.ok(row.chronology.every((event,i,times)=>i===0||event.ms>=times[i-1].ms));
      assert.equal(main.phase,'post');assert.equal(receipt.status,'unknown_outcome');
      assert.equal(receipt.dispatch_state,'unknown');assert.equal(receipt.repeat_input,false);
    } else {
      const reason=scenario==='long300-edit-noGlobal'?'api_unavailable':'exception';
      assert.equal(main.phase,'pre');assert.equal(main.reason,reason);
      assert.equal(receipt.status,'stale_snapshot');assert.equal(receipt.editor.adapter.reason,reason);
      assert.equal(receipt.message,'Editor could not be checked against its observed model; observe again');
    }
    assert.equal(row.preserved,true);assert.equal(row.pastes,0);assert.equal(row.reads,0);
    assert.equal(row.markerRemaining,0);
  } finally {output(row);}
}

async function main() {
  assert.ok(args['vendor-dir'],'--vendor-dir is required');
  assert.ok(['all','hardening','controls'].includes(args.suite));
  const {chromium}=require(args.playwright?path.resolve(args.playwright):path.join(root,'ui-gui/node_modules/playwright'));
  const vendor=await fs.realpath(args['vendor-dir']);
  const {origin,server}=await serve(vendor,path.join(extension,'page.js'),[monacoFixture,editorFixture,pointerFixture]);
  const tmp=await fs.mkdtemp(path.join(require('node:os').tmpdir(),'astra-editor-acceptance-'));
  const ext=path.join(tmp,'extension');await fs.mkdir(ext);
  const failures=[];
  async function check(label,fn) {
    try {await fn();}catch(error){
      failures.push(label);output({failed:label,message:error.message,location:error.stack?.split('\n').find(l=>l.includes(' at '))});
      if((args.suite==='all' && !args.closing) || error.message.includes('Rebuild outside the specified interval')) throw error;
    }
  }
  try {
    for(const file of ['manifest.json','page.js','file-upload.js','monaco-adapter.mjs','control.mjs'])
      await fs.copyFile(path.join(extension,file),path.join(ext,file));
    await fs.writeFile(path.join(ext,'worker.mjs'),"import {createControl} from './control.mjs';\nimport * as adapters from './monaco-adapter.mjs';\n("+installFixtureWorker.toString()+")(createControl,adapters);");
    await fs.writeFile(path.join(ext,'popup.html'),'<!doctype html><title>Fixture action</title>');
    const context=await chromium.launchPersistentContext(path.join(tmp,'profile'),{
      channel:'chromium',headless:true,executablePath:args['executable-path'],viewport:{width:1100,height:760},
      args:['--disable-extensions-except='+ext,'--load-extension='+ext,'--enable-unsafe-extension-debugging',
        '--disable-background-networking'],
    });
    try {
      await context.route(/^https?:\/\//,route=>new URL(route.request().url()).origin===origin?route.continue():route.abort());
      const worker=context.serviceWorkers()[0]||await context.waitForEvent('serviceworker');
      const cdp=await context.browser().newBrowserCDPSession();
      const env={context,cdp,worker,extensionId:new URL(worker.url()).hostname,origin};
      output({browser:(await cdp.send('Browser.getVersion')).product,suite:args.suite});
      if(args.suite==='all' && (!args.closing || args.closing==='D')) {
        for(const version of versions) await withPage(env,monacoFixture+'?version='+version+'&scenario=noGlobal-manual-reindent',
          'manual',world=>manualReindent(world,version));
      }
      if(args.suite==='all' && (!args.closing || args.closing==='ABC')) {
        const checks=[['long300-edit-noGlobal','allow'],['long300-edit-throws','allow'],['rebuild-after-write','hang']];
        for(const version of versions) for(const [scenario,mode] of checks)
          await check([version,scenario,mode],()=>withPage(env,monacoFixture+'?version='+version+'&scenario='+scenario,
            mode,world=>closingWrite(world,version,scenario,mode)));
      }
      if(args.closing) {
        assert.ok(['D','ABC'].includes(args.closing));
        output({failed:failures.length});assert.equal(failures.length,0,'Closing fixture acceptance failures');return;
      }
      const run=(v,s,c)=>withPage(env,monacoFixture+'?version='+v+'&scenario='+s,c,w=>monacoCase(w,v,s,c));
      if(args.suite==='all') for(const v of versions) {
        for(const s of Object.keys(inputs)) for(const c of modes) await check([v,s,c],()=>run(v,s,c));
        for(const s of ['two','rebuild','setModel','applyEdits','getEditorsThrows','executeEditsThrows'])
          await check([v,s,'hang'],()=>run(v,s,'hang'));
        for(const c of modes) await check([v,'noGlobal',c],()=>run(v,'noGlobal',c));
      }
      if(args.suite!=='controls')
      for(const version of versions) {
        const checks=[
          ['long300','hang'],['long300-edit','hang'],['long300-swap','hang'],['long300-swap-view','hang'],['long300-refresh','hang'],
          ['long300-after','hang'],['noGlobal-edit','hang'],['noGlobal-delay-edit','delay'],['noGlobal-tabs','allow'],
        ];
        await check([version,'forged','hang'],()=>run(version,'forged','hang'));
        for(const [scenario,mode] of checks)
          await check([version,scenario,mode],()=>withPage(env,monacoFixture+'?version='+version+'&scenario='+scenario,mode,
            w=>hardeningCase(w,version,scenario,mode)));
      }
      if(args.suite==='controls') {
        // The archived DOM ref can expire on setModel even in 0.4.3. Keep these
        // outcome controls independent of the new snapshot-observation contract.
        for(const version of versions) for(const scenario of ['long300-swap','long300-swap-view'])
          await check([version,scenario,'hang'],()=>withPage(env,monacoFixture+'?version='+version+'&scenario='+scenario,
            'hang',w=>hardeningCase(w,version,scenario,'hang')));
      }
      if(args.suite!=='hardening') {
      for(const kind of ['cm5','cm6','ace']) for(const c of modes)
        await check([kind,c],()=>withPage(env,editorFixture+'?editor='+kind,c,w=>otherCase(w,kind,c)));
      await check(['pointer'],()=>withPage(env,pointerFixture,'hang',async({action,evaluate,reads})=>{
        const snapshot=await action('snapshot',{include_text:false});
        const button=snapshot.elements.find(e=>e.id==='shadow-button');assert.ok(button);
        const r=await action('click',{ref:button.ref});
        const clicked=await evaluate("document.querySelector('#shadow-host').shadowRoot.querySelector('button').dataset.clicked");
        output({control:'shadow-button',hit:r.pointer.hit,clicked,reads:await reads()});
        assert.equal(r.pointer.hit,'target');assert.equal(clicked,'true');
      }));
      }
      if(args.suite!=='controls') await check(['fixed-export-structure'],loadAdapter);
    } finally {await context.close();}
  } finally {await new Promise(resolve=>server.close(resolve));await fs.rm(tmp,{recursive:true,force:true});}
  output({failed:failures.length});
  assert.equal(failures.length,0,'Secure fixture acceptance failures');
}
main().catch(error=>{console.error(error);process.exitCode=1;});
