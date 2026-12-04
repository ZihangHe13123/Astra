// Run with --vendor-dir DIR. DIR contains the pinned npm packages in node_modules/
// and esm.sh's codemirror@6.0.1/es2022/codemirror.bundle.mjs as codemirror-6.0.1.bundle.mjs.
// For old-version evidence pass --baseline --page-js PATH to the exported v11 helper.
'use strict';
const assert=require('node:assert/strict');
const fs=require('node:fs/promises');
const http=require('node:http');
const path=require('node:path');
const {parseArgs}=require('node:util');

const args=require.main===module?parseArgs({options:{
  'vendor-dir':{type:'string'}, 'page-js':{type:'string'}, 'playwright':{type:'string'},
  'executable-path':{type:'string'}, baseline:{type:'boolean',default:false},
}}).values:{};
const root=path.join(__dirname,'..');
const editorFixture='browser-code-editor-acceptance.html', pointerFixture='browser-pointer-click-acceptance.html';
const solution=[
  'class Solution {','public:',
  '    vector<int> twoSum(vector<int>& nums, int target) {',
  '        unordered_map<int, int> seen;',
  '        for (int i = 0; i < (int)nums.size(); ++i) {',
  '            auto it = seen.find(target - nums[i]);',
  '            if (it != seen.end()) return {it->second, i};',
  '            seen[nums[i]] = i;','        }','        return {};','    }','};',
].join('\n');
const cases={
  solution12:solution,
  long60:Array.from({length:60},(_,i)=>'int line'+(i+1)+' = '+i+';').join('\n'),
  wrapped:'int x = 1;\nint y = '+'1 + '.repeat(80)+'1;\nint z = 2;',
  windows:solution,
};
const selectors={
  monaco:['.monaco-editor','textarea.inputarea','.view-lines .view-line','.margin-view-overlays .line-numbers','.monaco-scrollable-element.editor-scrollable'],
  cm5:['.CodeMirror','textarea','.CodeMirror-code pre.CodeMirror-line','.CodeMirror-code .CodeMirror-linenumber','.CodeMirror-scroll'],
  cm6:['.cm-editor','.cm-content','.cm-content .cm-line','.cm-lineNumbers .cm-gutterElement','.cm-scroller'],
  ace:['.ace_editor','textarea.ace_text-input','.ace_text-layer .ace_line','.ace_gutter-cell','.ace_scroller'],
};

async function serve(vendor,helper,fixtures=[editorFixture,pointerFixture]) {
  const routes=new Map([['/page.js',helper],...fixtures.map(name=>
    ['/'+name,path.join(root,'tests','fixtures',name)])]);
  const types={'.html':'text/html; charset=utf-8','.js':'text/javascript','.mjs':'text/javascript',
    '.css':'text/css','.ttf':'font/ttf','.woff2':'font/woff2'};
  const server=http.createServer(async(req,res)=>{
    try {
      const url=decodeURIComponent(new URL(req.url,'http://localhost').pathname);
      if(req.method!=='GET') {res.writeHead(405).end();return;}
      let file=routes.get(url);
      if(url.startsWith('/vendor/')) {
        const candidate=await fs.realpath(path.resolve(vendor,url.slice('/vendor/'.length)));
        if(candidate.startsWith(vendor+path.sep)) file=candidate;
      }
      if(!file) {res.writeHead(404).end();return;}
      const bytes=await fs.readFile(file);
      res.writeHead(200,{'Content-Type':types[path.extname(file)]||'application/octet-stream','Cache-Control':'no-store'});
      res.end(bytes);
    } catch {res.writeHead(404).end();}
  });
  await new Promise((resolve,reject)=>server.once('error',reject).listen(0,'127.0.0.1',resolve));
  return {origin:'http://127.0.0.1:'+server.address().port,server};
}

// All evaluation, including page.js and its calls, uses the named isolated world.
// The editor fixture publishes model/cursor observations through its own DOM.
async function withFixture(browser,origin,source,route,windows,check) {
  const context=await browser.newContext({viewport:{width:1000,height:700}});
  try {
    const page=await context.newPage(), session=await context.newCDPSession(page);
    if(windows) await session.send('Emulation.setUserAgentOverride',{
      userAgent:'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36',
      platform:'Win32',
    });
    await page.goto(origin+'/'+route);
    if(route.startsWith(editorFixture)) {
      const ready=page.locator('html[data-fixture]');
      await ready.waitFor({state:'attached'});
      assert.equal(await ready.getAttribute('data-fixture'),'ready');
    }
    const tree=await session.send('Page.getFrameTree');
    const {executionContextId}=await session.send('Page.createIsolatedWorld',{
      frameId:tree.frameTree.frame.id, worldName:'astra-browser-control-acceptance',
    });
    async function evaluate(expression) {
      const {result,exceptionDetails}=await session.send('Runtime.evaluate',{
        contextId:executionContextId,expression,awaitPromise:true,returnByValue:true,
      });
      if(exceptionDetails) throw new Error(exceptionDetails.exception?.description||exceptionDetails.text);
      return result.value;
    }
    await evaluate(source);
    const inspect=(fn,arg)=>evaluate('('+fn.toString()+')('+JSON.stringify(arg??null)+')');
    const call=(op,input)=>evaluate('globalThis.__astraBrowserPage('+JSON.stringify(op)+','+JSON.stringify(input)+')');
    await check({inspect,call,page});
  } finally {await context.close();}
}

function editorDOM([rootSelector,proxySelector,lineSelector,numberSelector,viewportSelector]) {
  const root=document.querySelector(rootSelector), proxy=root?.querySelector(proxySelector);
  return {root:root?.className??null,proxyTag:proxy?.localName??null,proxyId:proxy?.id??'',
    lines:root?.querySelectorAll(lineSelector).length,numbers:root?.querySelectorAll(numberSelector).length,
    viewport:!!root?.querySelector(viewportSelector),focusedOutside:document.activeElement.id==='outside',
    editContext:root?.querySelector('.native-edit-context')?.outerHTML.slice(0,400)??null,
    platform:navigator.platform,windowsUA:navigator.userAgent.includes('Windows NT')};
}
function oracle() {
  document.dispatchEvent(new Event('fixture-inspect'));
  return JSON.parse(document.querySelector('#oracle').dataset.state);
}
function assertRender(phase,receipt,model) {
  if(receipt.editor?.coverage==='complete')
    assert.equal(receipt.value,model,'Complete '+phase+' render differs from the editor model');
}
function emit(row) {console.log(JSON.stringify(row));}

async function checkEditor({inspect,call,page},kind,scenario,text) {
  const dom=await inspect(editorDOM,selectors[kind]);
  assert.ok(dom.root && dom.proxyTag && dom.lines && dom.numbers && dom.viewport,
    'Unexpected editor DOM: '+JSON.stringify(dom));
  assert.ok(dom.focusedOutside,'Editor must start unfocused');
  if(scenario==='windows') {assert.equal(dom.platform,'Win32');assert.equal(dom.windowsUA,true);}
  const initial=await inspect(oracle);
  const snapshot=await call('snapshot',{scope:'editable',include_text:false});
  const candidates=snapshot.elements.filter(e=>args.baseline
    ? e.editable && e.tag===dom.proxyTag && (!dom.proxyId || e.id===dom.proxyId)
    : e.editor?.kind===kind);
  const row={editor:kind,scenario,platform:dom.platform};
  if(args.baseline && kind==='ace') {
    assert.equal(candidates.length,0);
    emit({...row,status:'no_editable_ref',fillMs:null});return;
  }
  assert.equal(candidates.length,1,'Expected one editable ref: '+JSON.stringify(snapshot.elements));
  const [entry]=candidates;
  assertRender('initial',entry,initial.doc);
  const start=performance.now();
  const result=await call('fill',{ref:entry.ref,text});
  const fillMs=Number((performance.now()-start).toFixed(1));
  const atReceipt=await inspect(oracle);
  // Some editors consume native input on a later task. Sample the model
  // again after painting, outside the measured fill time.
  await inspect(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(()=>resolve()))));
  const model=await inspect(oracle);
  const evidence={...row,fillMs,status:result.status,verified:result.verified,coverage:result.editor?.coverage??null,
    readbackMatchesInput:result.value===text,renderMatchesModel:result.value===model.doc,
    modelMatchesInput:model.doc===text,modelUnchanged:model.doc===initial.doc,cursor:model.cursor,
    expectedEnd:text.length,cursorAtEnd:model.cursor===text.length,keys:model.keys,pastes:model.pastes};
  try {
    if(args.baseline) {
      if(kind==='monaco'||kind==='cm5') {
        assert.equal(result.verified,true);assert.equal(result.value,text);
        assert.equal(atReceipt.doc,initial.doc);assert.equal(model.doc,initial.doc);
      }
    } else {
      assertRender('fill at receipt',result,atReceipt.doc);
      assertRender('fill',result,model.doc);
      assert.equal(model.doc,text,'Editor model did not receive the replacement');
      assert.equal(model.pastes,1);
      const mac=/Mac|iPhone|iPad|iPod/.test(dom.platform);
      assert.deepEqual(model.keys,[{ctrl:!mac,meta:mac}]);
      const partial=scenario==='long60' || (scenario==='wrapped' && ['monaco','ace'].includes(kind));
      assert.equal(result.editor.coverage,partial?'partial':'complete');
      assert.equal(result.status,partial?'observed':'verified');assert.equal(result.verified,!partial);
      assert.equal(result.valueTruncated,partial);
      if(partial) assert.equal(result.editor.verification,'partial');
      const after=result.after.elements.find(e=>e.editor?.kind===kind);
      assert.ok(after);assertRender('after',after,model.doc);
      const read=await call('read',{ref:after.ref});
      assert.equal(read.status,'observed');assert.equal(read.editor.coverage,result.editor.coverage);
      assertRender('read',read,model.doc);
      if(scenario==='solution12' || scenario==='windows') assert.equal(model.cursor,text.length);
      if(kind==='monaco' && scenario==='solution12') {
        await inspect(()=>document.dispatchEvent(new Event('fixture-undo')));
        await page.locator('html[data-undo="done"]').waitFor({state:'attached'});
        evidence.undoRestored=(await inspect(oracle)).doc===initial.doc;
        assert.equal(evidence.undoRestored,true);
      }
    }
  } finally {emit(evidence);}
}

async function checkPointer({inspect,call}) {
  const ids=['press','down','hover','button','link','box'];
  for(const [i,id] of ids.entries()) {
    const snapshot=await call('snapshot',{include_text:false});
    const target=snapshot.elements.find(e=>e.id===id);
    assert.ok(target,id);
    const receipt=await call('click',{ref:target.ref});
    const state=await inspect(async id=>{
      // Allow the anchor's native hashchange task to complete.
      if(id==='link') await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
      const el=document.getElementById(id);
      const menu=document.getElementById(id+'-menu');
      const active=menu?!menu.hidden:id==='button'?document.getElementById('count').value==='1':
        id==='link'?location.hash==='#response':el.checked;
      return {clicks:Number(el.dataset.clicks),changes:Number(el.dataset.changes),active};
    },id);
    const expected=args.baseline && i<3?0:1;
    emit({control:id,status:receipt.status,...state});
    assert.equal(state.clicks,1,id);assert.equal(state.changes,expected,id);assert.equal(state.active,expected===1,id);
    if(!args.baseline) assert.ok(receipt.pointer?.pointerEvents,id);
  }
}

async function main() {
  if(!args['vendor-dir']) throw new Error('Provide --vendor-dir with the four pinned editor packages.');
  if(args.baseline && !args['page-js']) throw new Error('--baseline requires --page-js to select the old helper.');
  const vendor=await fs.realpath(args['vendor-dir']);
  const helper=path.resolve(args['page-js']||path.join(root,'browser-control-extension/page.js'));
  const {chromium}=require(args.playwright?path.resolve(args.playwright):path.join(root,'ui-gui/node_modules/playwright'));
  const {origin,server}=await serve(vendor,helper);
  try {
    const response=await fetch(origin+'/page.js');assert.equal(response.status,200);
    const source=await response.text();
    const browser=await chromium.launch({headless:true,executablePath:args['executable-path']});
    try {
      emit({browser:browser.version(),baseline:args.baseline});
      for(const kind of Object.keys(selectors)) for(const [scenario,text] of Object.entries(cases)) {
        const route=editorFixture+'?editor='+kind+'&wrap='+(scenario==='wrapped'?'on':'off');
        await withFixture(browser,origin,source,route,scenario==='windows',world=>checkEditor(world,kind,scenario,text));
      }
      await withFixture(browser,origin,source,pointerFixture,false,checkPointer);
    } finally {await browser.close();}
  } finally {await new Promise(resolve=>server.close(resolve));}
}
module.exports={serve,cases,editorFixture,pointerFixture};
if(require.main===module) main().catch(error=>{console.error(error);process.exitCode=1;});
