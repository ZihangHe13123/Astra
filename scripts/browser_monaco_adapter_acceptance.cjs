// Serve pinned local editors over loopback; exercise the production controller with
// a CDP-backed chrome.scripting test double in a new headless Chromium process.
'use strict';
const assert=require('node:assert/strict');
const fs=require('node:fs/promises');
const path=require('node:path');
const {pathToFileURL}=require('node:url');
const {parseArgs}=require('node:util');
const {serve,cases,editorFixture,pointerFixture}=require('./browser_code_editor_acceptance.cjs');
const {values:args}=parseArgs({options:{
  'vendor-dir':{type:'string'},'page-js':{type:'string'},playwright:{type:'string'},
  'executable-path':{type:'string'},baseline:{type:'boolean',default:false},
}});
const root=path.resolve(__dirname,'..');
const extension=path.join(root,'browser-control-extension');
const monacoFixture='browser-monaco-adapter-acceptance.html';
const versions=['0.52.2','0.58.0'], modes=['reject','allow','hang','delay'];
const inputs={solution12:cases.solution12,long60:cases.long60,crlf:cases.solution12.replace(/\n/g,'\r\n'),
  unicode:'// 中文・日本語・한국어\nconst 路線 = "🚄🙂 e\u0301";'};
const threeStages=['files','ISOLATED:fill','MAIN:monacoAdapterWrite','ISOLATED:editor_adapter_finish'];
const pasteStages=['files','ISOLATED:fill'];
const normalize=s=>s.replace(/\r\n?/g,'\n');
const output=row=>console.log(JSON.stringify(row));

async function loadAdapter() {
  const file=path.join(extension,'monaco-adapter.mjs'), source=await fs.readFile(file,'utf8');
  const signature='export function monacoAdapterWrite(';
  assert.equal(source.split(signature).length,2);
  const start=source.indexOf(signature);
  const {monacoAdapterWrite}=await import(pathToFileURL(file));
  const declaration=source.slice(start+'export '.length), body=monacoAdapterWrite.toString();
  assert.ok(declaration.startsWith(body),'Expected the serialized fixed function at the export');
  const commentsOnly=/^(?:\s|\/\/[^\n]*|\/\*[\s\S]*?\*\/)*$/;
  assert.match(source.slice(0,start),commentsOnly);assert.match(declaration.slice(body.length),commentsOnly);
  return {body,fn:monacoAdapterWrite};
}

function installClipboard(mode) {
  if(!window.isSecureContext || !navigator.clipboard) throw Error('Secure clipboard fixture required');
  for(const name of ['read','readText']) {
    Object.defineProperty(navigator.clipboard,name,{configurable:true,value(){
      const key=name==='read'?'clipboardRead':'clipboardReadText';
      const data=document.documentElement.dataset;
      data[key]=String(Number(data[key]||0)+1);
      if(mode==='reject') return Promise.reject(new DOMException('Fixture rejected read','NotAllowedError'));
      if(mode==='allow') return Promise.resolve([]);
      if(mode==='hang') return new Promise(()=>{});
      return new Promise(resolve=>setTimeout(()=>resolve([]),2000));
    }});
  }
  document.addEventListener('DOMContentLoaded',()=>{document.documentElement.dataset.clipboardMode=mode;},{once:true});
}

async function withPage(env,route,mode,run) {
  const context=await env.browser.newContext({viewport:{width:1100,height:760}});
  try {
    await context.addInitScript(installClipboard,mode);
    const page=await context.newPage();
    await page.goto(env.origin+'/'+route);
    if(!route.startsWith(pointerFixture)) {
      const ready=page.locator('html[data-fixture]');
      await ready.waitFor({state:'attached'});assert.equal(await ready.getAttribute('data-fixture'),'ready');
    }
    const cdp=await context.newCDPSession(page);
    const {frameTree}=await cdp.send('Page.getFrameTree');
    const {executionContextId}=await cdp.send('Page.createIsolatedWorld',{
      frameId:frameTree.frame.id,worldName:'astra-browser-control-acceptance',
    });
    async function evaluate(expression,isolated=true) {
      const {result,exceptionDetails}=await cdp.send('Runtime.evaluate',{
        expression,...(isolated?{contextId:executionContextId}:{}),awaitPromise:true,returnByValue:true,
      });
      if(exceptionDetails) throw Error(exceptionDetails.exception?.description||exceptionDetails.text);
      return result.value;
    }
    assert.equal(await evaluate("window.isSecureContext && location.hostname==='127.0.0.1'"),true);
    assert.equal(await evaluate('document.documentElement.dataset.clipboardMode'),mode);
    const stages=[];let writeText;
    const tab={id:1,url:page.url(),incognito:false};
    const control=env.createControl({tabs:{get:async()=>tab},permissions:{contains:async()=>true},scripting:{
      executeScript:async spec=>{
        if(spec.files) {
          stages.push('files');assert.equal(spec.world,'ISOLATED');
          assert.deepEqual(spec.files,['file-upload.js','page.js']);
          await evaluate(env.upload);await evaluate(env.helper);return [];
        }
        if(spec.world==='MAIN') {
          stages.push('MAIN:monacoAdapterWrite');
          assert.deepEqual(spec.target,{tabId:1,frameIds:[0]});assert.equal(spec.func,env.adapter.fn);
          assert.equal(spec.args.length,2);assert.match(spec.args[0],/^[a-f0-9]{32}$/);
          assert.equal(spec.args[1],normalize(writeText));
          const result=await evaluate('('+env.adapter.body+')('+spec.args.map(v=>JSON.stringify(v)).join(',')+')',false);
          return [{frameId:0,result}];
        }
        assert.equal(spec.world,'ISOLATED');
        stages.push('ISOLATED:'+spec.args[0]);
        const result=await evaluate('('+spec.func.toString()+')(...'+JSON.stringify(spec.args)+')');
        return [{frameId:0,result}];
      },
    }});
    control.enable();await control.grant(1);
    let seq=0;
    async function action(op,params={}) {
      stages.length=0;writeText=params.text;
      const response=await control.handle({id:String(++seq),tabId:1,operation:op,args:{...params,expectedOrigin:env.origin}});
      assert.equal(response.ok,true,response.error);
      return response.result;
    }
    async function ref(id) {
      const snapshot=await action('snapshot',{scope:'editable',include_text:false});
      const entry=snapshot.elements.find(e=>e.id===id||e.editor?.kind===id);
      assert.ok(entry,'Missing editable ref '+id+': '+JSON.stringify(snapshot.elements));return entry.ref;
    }
    const clickFixture=id=>evaluate('document.getElementById('+JSON.stringify(id)+').click()');
    async function state() {
      await clickFixture('inspect');
      return JSON.parse(await page.locator('#oracle').getAttribute('data-state'));
    }
    const reads=()=>evaluate('Number(document.documentElement.dataset.clipboardRead||0)+Number(document.documentElement.dataset.clipboardReadText||0)');
    const painted=()=>evaluate('new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(()=>r())))');
    await run({page,evaluate,stages,action,ref,state,reads,clickFixture,painted});
  } finally {await context.close();}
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
    valueMatches:receipt.value===expected,docMatches:model.text===expected,unchanged:model.text===atWrite.models[index].text,
    changes:model.changes-atWrite.models[index].changes,atEnd:model.atEnd,focusUnchanged:before.focus===after.focus,
    pastes:after.pastes,reads:await reads(),elapsedMs,calls};
  try {
    assert.equal(await evaluate("document.querySelector('[data-astra-editor-target]')===null"),true);
    if(args.baseline) {
      assert.deepEqual(calls,pasteStages);assert.equal(row.status,'verification_failed');
      assert.ok(row.unchanged && !row.docMatches && row.reads>0);return;
    }
    if(stale) {
      assert.deepEqual(calls,pasteStages);assert.equal(row.status,'stale_snapshot');
      assert.equal(row.unchanged,true);assert.equal(row.changes,0);assert.equal(row.pastes,0);return;
    }
    assert.deepEqual(calls,threeStages);
    if(scenario==='executeEditsThrows') {
      assert.equal(row.status,'unknown_outcome');assert.equal(row.unchanged,true);
      assert.equal(row.pastes,0);assert.equal(row.reads,0);return;
    }
    if(scenario==='noGlobal'||scenario==='getEditorsThrows') {
      assert.equal(row.route,'paste');assert.equal(row.adapterReason,scenario==='noGlobal'?'api_unavailable':'exception');
      assert.equal(row.pastes,1);assert.ok(row.reads>0);
      if(mode==='reject'||mode==='allow') {
        assert.equal(row.status,'verified');assert.equal(row.docMatches,true);return;
      }
      assert.equal(row.verification,'pending');assert.equal(row.status,'observed');assert.equal(row.verified,false);
      assert.equal(row.unchanged,true);
      if(mode==='hang') {
        const again=await action('fill',{ref:await ref(id),text:'second'});
        row.secondStatus=again.status;assert.equal(again.status,'error');assert.match(again.message,/earlier paste/);
        assert.deepEqual(stages,pasteStages);assert.equal((await state()).pastes,1);assert.equal(await reads(),row.reads);
      } else {
        await new Promise(resolve=>setTimeout(resolve,3000));
        const settled=await state();
        row.lateMatches=settled.models[index].text===expected;row.lateChanges=settled.models[index].changes-atWrite.models[index].changes;
        assert.equal(row.lateMatches,true);assert.equal(row.lateChanges,1);assert.equal(settled.pastes,1);
        const next=await action('fill',{ref:await ref(id),text:'second'});
        row.secondStatus=next.status;assert.equal(next.editor?.verification,'pending');
        await new Promise(resolve=>setTimeout(resolve,3000));
        const last=await state();assert.equal(last.models[index].text,'second');assert.equal(last.pastes,2);
        assert.equal(last.models[index].changes-atWrite.models[index].changes,2);
        row.totalPastesAfterSecond=last.pastes;row.totalReadsAfterSecond=await reads();
      }
      return;
    }
    assert.equal(row.route,'api');assert.equal(row.status,'verified');assert.equal(row.verified,true);
    assert.equal(row.verification,'model');assert.equal(row.valueMatches,true);
    assert.equal(row.reads,0);assert.equal(row.focusUnchanged,true);assert.equal(row.pastes,0);
    if(scenario==='forged') {
      row.receiptValue=receipt.value;row.actualDocument=model.text;
      assert.equal(row.unchanged,true);assert.equal(row.docMatches,false);return;
    }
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
  const row={editor:kind,content:'solution12',clipboard:mode,route:r.editor?.route,status:r.status,
    verified:r.verified,docMatches:model.doc===cases.solution12,atEnd:model.cursor===cases.solution12.length,
    pastes:model.pastes,reads:await reads(),calls};
  output(row);
  assert.deepEqual(calls,pasteStages);assert.equal(row.route,'paste');assert.equal(row.status,'verified');
  assert.ok(row.verified && row.docMatches && row.atEnd);assert.equal(row.pastes,1);assert.equal(row.reads,0);
}

async function main() {
  assert.ok(args['vendor-dir'],'--vendor-dir is required');
  if(args.baseline) assert.ok(args['page-js'],'--baseline requires the exported base page.js');
  const helperPath=path.resolve(args['page-js']||path.join(extension,'page.js'));
  const controllerDir=path.dirname(helperPath);
  const {createControl}=await import(pathToFileURL(path.join(controllerDir,'control.mjs')));
  const {chromium}=require(args.playwright?path.resolve(args.playwright):path.join(root,'ui-gui/node_modules/playwright'));
  const adapter=await loadAdapter();
  const vendor=await fs.realpath(args['vendor-dir']);
  const {origin,server}=await serve(vendor,helperPath,[monacoFixture,editorFixture,pointerFixture]);
  try {
    const browser=await chromium.launch({headless:true,executablePath:args['executable-path']});
    try {
      const helper=await (await fetch(origin+'/page.js')).text();
      const upload=await fs.readFile(path.join(controllerDir,'file-upload.js'),'utf8');
      const env={browser,origin,createControl,helper,upload,adapter};
      output({browser:browser.version(),baseline:args.baseline});
      const run=(v,s,c)=>withPage(env,monacoFixture+'?version='+v+'&scenario='+s,c,w=>monacoCase(w,v,s,c));
      if(args.baseline) {await run(versions[0],'solution12','hang');return;}
      for(const v of versions) {
        for(const s of Object.keys(inputs)) for(const c of modes) await run(v,s,c);
        for(const s of ['two','rebuild','setModel','applyEdits','getEditorsThrows','executeEditsThrows','forged']) await run(v,s,'hang');
        for(const c of modes) await run(v,'noGlobal',c);
      }
      for(const kind of ['cm5','cm6','ace']) for(const c of modes)
        await withPage(env,editorFixture+'?editor='+kind,c,w=>otherCase(w,kind,c));
      await withPage(env,pointerFixture,'hang',async({action,evaluate,reads})=>{
        const snapshot=await action('snapshot',{include_text:false});
        const button=snapshot.elements.find(e=>e.id==='shadow-button');assert.ok(button);
        const r=await action('click',{ref:button.ref});
        const clicked=await evaluate("document.querySelector('#shadow-host').shadowRoot.querySelector('button').dataset.clicked");
        output({control:'shadow-button',hit:r.pointer.hit,clicked,reads:await reads()});
        assert.equal(r.pointer.hit,'target');assert.equal(clicked,'true');
      });
    } finally {await browser.close();}
  } finally {await new Promise(resolve=>server.close(resolve));}
}
main().catch(error=>{console.error(error);process.exitCode=1;});
