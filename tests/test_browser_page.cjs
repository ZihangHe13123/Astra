// Run: NODE_PATH=<jsdom installation>/node_modules node --test tests/test_browser_page.cjs
const {test} = require('node:test');
const assert = require('node:assert/strict');
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const path = require('node:path');
function fixture(html, {insecure = false} = {}) {
  const dom = new JSDOM(html, {url:'https://example.org/', runScripts:'outside-only', pretendToBeVisual:true});
  // jsdom has no layout engine; supply nonzero geometry, retaining CSS visibility checks.
  dom.window.Element.prototype.getClientRects = function(){ return [new dom.window.DOMRect(0,0,100,20)]; };
  if (insecure) Object.defineProperty(dom.window.crypto, 'randomUUID', {value:undefined});
  const source = path.join(__dirname,'../browser-control-extension/page.js');
  if(fs.existsSync(source)) dom.window.eval(fs.readFileSync(source,'utf8'));
  assert.equal(typeof dom.window.__astraBrowserPage,'function','shared page helper must exist');
  return dom.window;
}
test('bounded snapshot omits hidden and secret values, finds open shadow buttons', async()=>{
  const w=fixture('<title>Page</title><body><p>'+ 'x'.repeat(14000) +'</p><input type=password value=secret><input type=hidden value=hidden><button style="display:none">Invisible</button><div id=host></div><iframe></iframe></body>');
  w.document.querySelector('#host').attachShadow({mode:'open'}).innerHTML='<button>Shadow</button>';
  const s=await w.__astraBrowserPage('snapshot',{});
  assert.ok(s.text.length<=12000); assert.ok(!JSON.stringify(s).includes('secret'));
  assert.ok(!s.elements.some(e=>e.name==='Invisible')); assert.ok(s.elements.some(e=>e.name==='Shadow'));
  assert.ok(s.frames.length >= 2);
  w.close();
});

test('open shadow slots expose only assigned nodes in display order and restore fallback content',async t=>{
  const w=fixture('<div id="host">Intro<button>Default</button><input slot="name" value="Alice">'+
    '<button slot="extra">Excluded</button><button slot="first">First</button></div>');
  t.after(()=>w.close());
  const host=w.document.getElementById('host');
  w.HTMLSlotElement.prototype.getClientRects=()=>[];
  host.attachShadow({mode:'open'}).innerHTML='<slot name="first"><button>Inactive</button></slot>'+
    '<slot><button>Empty</button></slot><slot name="name"></slot><slot name="last"><button>Last</button></slot>';
  const snapshot=await w.__astraBrowserPage('snapshot');
  assert.equal(snapshot.text,'First\nIntro\nDefault\nLast');
  assert.deepEqual(Array.from(snapshot.elements,e=>e.name || e.value),['Alice','First','Default','Last']);
  const result=await w.__astraBrowserPage('fill',{ref:snapshot.elements[0].ref,text:'Bob'});
  assert.equal(result.status,'verified');
  assert.equal(host.querySelector('input').value,'Bob');
  host.replaceChildren();
  const fallback=await w.__astraBrowserPage('snapshot');
  assert.equal(fallback.text,'Inactive\nEmpty\nLast');
  assert.deepEqual(Array.from(fallback.elements,e=>e.name),['Inactive','Empty','Last']);
});

test('slotted controls respect visibility and disabled state of their shadow ancestors',async t=>{
  const w=fixture('<div id="host"><button slot="action">Wait</button><button>Hidden</button>Invisible</div>');
  t.after(()=>w.close());
  w.document.getElementById('host').attachShadow({mode:'open'}).innerHTML=
    '<div inert><slot name="action"></slot></div><div style="opacity:0"><slot></slot></div>';
  const s=await w.__astraBrowserPage('snapshot');
  assert.equal(s.text,'Wait');
  assert.deepEqual(Array.from(s.elements,e=>[e.name,e.disabled]),[['Wait',true]]);
});

test('file controls under hidden containers remain discoverable without hiding a named form',async()=>{
  const w=fixture('<form><label>Visible<input id=visible type=file></label><div hidden><input id=hidden type=file multiple></div><input type=password value=secret></form>');
  const s=await w.__astraBrowserPage('snapshot',{scope:'form',role_filter:'file'});
  assert.equal(s.elements.length,2);assert.equal(s.elements[0].visible,true);assert.equal(s.elements[1].visible,false);
  assert.equal(s.elements[1].multiple,true);assert.ok(!JSON.stringify(s).includes('secret'));
  const r=await w.__astraBrowserPage('read',{ref:s.elements[1].ref});
  assert.deepEqual(Array.from(r.files),[]);assert.equal(r.value,undefined);
  assert.equal((await w.__astraBrowserPage('fill',{ref:s.elements[1].ref,text:'/a/file'})).status,'error');
  w.close();
});

function frameForm(w, id, html) {
  const frame=w.document.createElement('iframe');frame.id=id;w.document.body.append(frame);
  const doc=frame.contentDocument;doc.body.innerHTML=html;
  doc.defaultView.Element.prototype.getClientRects=function(){return [new doc.defaultView.DOMRect(0,0,100,20)]};
  return doc;
}

test('check batch selects ten independent radios with one compact observation and no repeated clicks',async()=>{
  const w=fixture(Array.from({length:10},(_,i)=>`<fieldset><legend>Question ${i}</legend><label><input type=radio name=q${i} id=r${i}>True</label></fieldset>`).join(''));
  let clicks=0;w.document.addEventListener('click',()=>clicks++);
  const initial=await w.__astraBrowserPage('snapshot',{role_filter:'radio'});
  const checks=initial.elements.map(e=>({selector:'ref:'+e.ref,checked:true}));
  const result=await w.__astraBrowserPage('check',{checks});
  assert.equal(result.status,'verified');assert.equal(result.completed,10);assert.equal(clicks,10);
  assert.equal(result.after.textIncluded,false);assert.ok(result.after.elements.every(e=>e.checked));
  const again=await w.__astraBrowserPage('check',{checks:result.after.elements.map(e=>({selector:'ref:'+e.ref,checked:true}))});
  assert.equal(again.status,'verified');assert.equal(again.clickCount,0);assert.equal(clicks,10);w.close();
});
test('check rejects invalid, disabled and conflicting targets before any dispatch',async()=>{
  const w=fixture('<input id=a type=radio name=q><input id=b type=radio name=q><input id=d type=checkbox disabled><button id=submit>Submit</button>');
  let clicks=0;w.document.addEventListener('click',()=>clicks++);
  for(const checks of [[{selector:'#a',checked:true},{selector:'#b',checked:true}],
    [{selector:'#a',checked:true},{selector:'#d',checked:true}],
    [{selector:'#submit',checked:true}],[{selector:'#a',checked:'true'}]]) {
    const r=await w.__astraBrowserPage('check',{checks});assert.notEqual(r.status,'verified');assert.equal(r.dispatch_state,'not_dispatched');
  }
  assert.equal(clicks,0);w.close();
});
test('check waits for delayed state, but never clicks a refusing target twice',async()=>{
  const w=fixture('<div role=checkbox aria-checked=false id=late>Late</div><div role=checkbox aria-checked=false id=no>No</div>');
  w.document.querySelector('#late').onclick=()=>w.setTimeout(()=>w.document.querySelector('#late').setAttribute('aria-checked','true'),30);
  assert.equal((await w.__astraBrowserPage('check',{selector:'#late',checked:true})).status,'verified');
  let count=0;w.document.querySelector('#no').onclick=()=>count++;
  const result=await w.__astraBrowserPage('check',{selector:'#no',checked:true});
  assert.equal(result.status,'verification_failed');assert.equal(result.completed,0);assert.equal(count,1);w.close();
});
test('check stops at removed or revoked target without replaying a successful prefix',async()=>{
  for(const revoke of [false,true]) {
    const w=fixture('<input id=a type=checkbox><input id=b type=checkbox>');
    let clicks=0;w.document.addEventListener('click',()=>clicks++);
    w.document.querySelector('#a').onclick=()=>{if(revoke) w.__astraBrowserPage('invalidate');else w.document.querySelector('#b').remove();};
    const result=await w.__astraBrowserPage('check',{checks:[{selector:'#a',checked:true},{selector:'#b',checked:true}]});
    assert.notEqual(result.status,'verified');assert.equal(clicks,1);assert.equal(result.completed,revoke?0:1);w.close();
  }
});
test('four same-label frame inputs are discovered, filled and read independently without focus',async()=>{
  const w=fixture('<p>Form</p>');
  const docs=Array.from({length:4},(_,i)=>frameForm(w,'q'+i,'<textarea aria-label="Answer"></textarea>'));
  w.focus=()=>{throw Error('must not focus window')};
  for(let i=0;i<4;i++) {
    const s=await w.__astraBrowserPage('snapshot',{scope:'editable'});
    assert.equal(s.elements.length,4);
    const frame=s.frames.find(f=>f.id==='q'+i);
    const el=s.elements.find(e=>e.frameRef===frame.frameRef);
    assert.equal(el.value,'');
    const filled=await w.__astraBrowserPage('fill',{ref:el.ref,text:'Answer '+i});
    assert.equal(filled.status,'verified');assert.equal(filled.value,'Answer '+i);
    assert.deepEqual(docs.map(d=>d.querySelector('textarea').value),Array.from({length:4},(_,j)=>j<=i?'Answer '+j:''));
    const fresh=filled.after.elements.find(e=>e.frameRef===filled.after.frames.find(f=>f.id==='q'+i).frameRef);
    const read=await w.__astraBrowserPage('read',{ref:fresh.ref});
    assert.equal(read.value,'Answer '+i);
  }
  assert.equal((await w.__astraBrowserPage('fill',{selector:'textarea',text:'bad'})).status,'ambiguous_target');
  w.close();
});
test('editable scope survives toolbar truncation and exposes values',async()=>{
  const w=fixture('<button>Tool</button>'.repeat(180)+'<input aria-label="Name" value="before">');
  const s=await w.__astraBrowserPage('snapshot',{scope:'editable'});
  assert.equal(s.elements.length,1);assert.equal(s.elements[0].value,'before');
  const result=await w.__astraBrowserPage('fill',{ref:s.elements[0].ref,text:'after'});
  assert.equal(result.verified,true);assert.equal(result.beforeValue,'before');
  w.close();
});
test('replacement and editor rejection never report verified',async()=>{
  const w=fixture('<input value="keep">');const el=w.document.querySelector('input');
  el.addEventListener('input',()=>{el.value='keep'});
  const r=await w.__astraBrowserPage('fill',{selector:'input',text:'wanted'});
  assert.equal(r.status,'verification_failed');assert.equal(r.value,'keep');
  let s=await w.__astraBrowserPage('snapshot');
  el.outerHTML='<input value="replacement">';
  assert.equal((await w.__astraBrowserPage('fill',{ref:s.elements[0].ref,text:'bad'})).status,'stale_snapshot');
  w.close();
});
test('detached iframe references never fall through to another frame',async()=>{
  const w=fixture('');frameForm(w,'q1','<input value="first">');frameForm(w,'q2','<input value="second">');
  const s=await w.__astraBrowserPage('snapshot',{scope:'editable'});w.document.querySelector('#q1').remove();
  const r=await w.__astraBrowserPage('fill',{ref:s.elements[0].ref,text:'bad'});
  assert.equal(r.status,'stale_snapshot');
  assert.equal(w.document.querySelector('#q2').contentDocument.querySelector('input').value,'second');w.close();
});
test('refs invalidate on resnapshot, replacement, URL changes, explicit invalidate',async()=>{
  const w=fixture('<button id=b>Go</button>'); const call=w.__astraBrowserPage;
  let s=await call('snapshot',{}); await call('snapshot',{});
  assert.equal((await call('click',{ref:s.elements[0].ref})).status,'stale_snapshot');
  s=await call('snapshot',{}); w.document.querySelector('button').outerHTML='<button id=b>Go</button>';
  assert.equal((await call('click',{ref:s.elements[0].ref})).status,'stale_snapshot');
  s=await call('snapshot',{}); w.history.pushState({},'','/changed');
  assert.equal((await call('click',{ref:s.elements[0].ref})).status,'stale_snapshot');
  s=await call('snapshot',{}); await call('invalidate',{});
  assert.equal((await call('click',{ref:s.elements[0].ref})).status,'stale_snapshot'); w.close();
});
test('unique visible enabled editable validation happens before any write',async()=>{
  const w=fixture('<button>A</button><button>B</button><button id=d disabled>D</button><input id=r readonly value=keep><input id=p type=password value=secret><input id=f type=file><div id=n>No</div><button id=h style="display:none">Hide</button>');
  for(const [op,args] of [['click',{selector:'button'}],['click',{selector:'#d'}],['click',{selector:'#h'}],['type',{selector:'#r',text:'x'}],['type',{selector:'#p',text:'x'}],['type',{selector:'#f',text:'x'}],['type',{selector:'#n',text:'x'}],['click',{selector:'#n',expectedOrigin:'https://other.org'}]])
    assert.equal((await w.__astraBrowserPage(op,args)).status,args.selector==='button'?'ambiguous_target':'error');
  assert.equal(w.document.querySelector('#r').value,'keep'); w.close();
});
test('click dispatched once and no-op distinguished from observed change',async()=>{
  const w=fixture('<button>Go</button><p>Before</p>'); let count=0;
  const b=w.document.querySelector('button'); b.addEventListener('click',()=>{count++});
  assert.equal((await w.__astraBrowserPage('click',{selector:'button'})).status,'no_observed_change'); assert.equal(count,1);
  b.addEventListener('click',()=>{w.document.querySelector('p').textContent='After'});
  const result=await w.__astraBrowserPage('click',{selector:'button'});
  assert.equal(result.status,'observed'); assert.ok(result.after.text.includes('After')); assert.equal(count,2); w.close();
});
test('type uses native value setter and events; select rejects absent/disabled options before mutation',async()=>{
  const w=fixture('<input id=i><select><option value=a>A</option><option value=b>B</option><option value=c disabled>C</option></select>');
  let events=[]; const i=w.document.querySelector('input');
  for(const e of ['input','change']) i.addEventListener(e,()=>events.push(e));
  assert.equal((await w.__astraBrowserPage('type',{selector:'#i',text:'Hello'})).status,'observed'); assert.equal(i.value,'Hello'); assert.deepEqual(events,['input','change']);
  assert.equal((await w.__astraBrowserPage('select',{selector:'select',value:'missing'})).status,'error'); assert.equal(w.document.querySelector('select').value,'a');
  assert.equal((await w.__astraBrowserPage('select',{selector:'select',value:'c'})).status,'error');
  assert.equal((await w.__astraBrowserPage('select',{selector:'select',value:'b'})).status,'observed'); w.close();
});
test('snapshot serialization bounded to 64 KiB even with Unicode labels',async()=>{
  const w=fixture('<p>'+ '🙂'.repeat(9000)+'</p>'+('<button>'+ '界'.repeat(300) +'</button>').repeat(151));
  const s=await w.__astraBrowserPage('snapshot',{});
  assert.ok(Buffer.byteLength(JSON.stringify(s))<=65536); assert.ok(s.elements.length<=150); w.close();
});
test('detach and reinsert invalidates old element identity',async()=>{
  const w=fixture('<button>Go</button>');const s=await w.__astraBrowserPage('snapshot',{});
  const el=w.document.querySelector('button');el.remove();w.document.body.append(el);
  assert.equal((await w.__astraBrowserPage('click',{ref:s.elements[0].ref})).status,'stale_snapshot');w.close();
});
test('post-dispatch exception is unknown and never retried',async()=>{
  const w=fixture('<button>Go</button>');let n=0;
  const button=w.document.querySelector('button');
  button.click=button.dispatchEvent=()=>{n++;throw new Error('Lost context')};
  assert.equal((await w.__astraBrowserPage('click',{selector:'button'})).status,'unknown_outcome');assert.equal(n,1);w.close();
});
test('probe combines conditions and preserves snapshot refs',async()=>{
  const w=fixture('<button>Go</button><p>Ready</p>'); const s=await w.__astraBrowserPage('snapshot',{});
  const args={ref:s.elements[0].ref,text:'Ready',urlContains:'example.org'};
  assert.equal((await w.__astraBrowserPage('probe',args)).matched,true);
  assert.equal((await w.__astraBrowserPage('probe',{...args,text:'Missing'})).matched,false);
  assert.equal((await w.__astraBrowserPage('probe',{selector:'.missing'})).matched,false);
  assert.equal((await w.__astraBrowserPage('click',{ref:s.elements[0].ref})).status,'no_observed_change');w.close();
});
test('probe rejects stale refs and ambiguous selectors without dispatch',async()=>{
  const w=fixture('<button>Go</button><button>Other</button>'); const s=await w.__astraBrowserPage('snapshot',{});
  assert.equal((await w.__astraBrowserPage('probe',{selector:'button'})).status,'ambiguous_target');
  await w.__astraBrowserPage('invalidate',{});
  assert.equal((await w.__astraBrowserPage('probe',{ref:s.elements[0].ref})).status,'stale_snapshot');
  assert.equal((await w.__astraBrowserPage('probe',{})).status,'error');w.close();
});

test('page helper keeps unpredictable, isolated refs without secure-context randomUUID', async()=>{
  const first=fixture('<button>Go</button>', {insecure:true});
  const second=fixture('<button>Go</button>', {insecure:true});
  try {
    const a=await first.__astraBrowserPage('snapshot',{});
    const b=await second.__astraBrowserPage('snapshot',{});
    assert.notEqual(a.elements[0].ref,b.elements[0].ref);
    assert.equal((await second.__astraBrowserPage('click',{ref:a.elements[0].ref})).status,'stale_snapshot');
    assert.equal((await first.__astraBrowserPage('click',{ref:a.elements[0].ref})).status,'no_observed_change');
  } finally {first.close();second.close();}
});

test('nested frame, scoped pagination, readonly and iframe document replacement',async()=>{
  const w=fixture('<label for="top">Top</label><input id="top">');
  const doc=frameForm(w,'outer','<h2>Outer</h2>');
  const nested=doc.createElement('iframe');nested.id='inner';doc.body.append(nested);
  nested.contentDocument.body.innerHTML='<input value="nested"><input readonly value="keep">';
  nested.contentWindow.Element.prototype.getClientRects=function(){return [{}]};
  const s=await w.__astraBrowserPage('snapshot',{scope:'editable'});
  assert.equal(s.elements.length,3);const f=s.frames.find(f=>f.id==='inner');
  let page=await w.__astraBrowserPage('snapshot',{scope:'editable',frame_ref:f.frameRef,limit:1});
  assert.equal(page.elements[0].value,'nested');assert.equal(page.nextOffset,1);
  const old=page.elements[0].ref;
  page=await w.__astraBrowserPage('snapshot',{scope:'editable',frame_ref:f.frameRef,offset:1,limit:1});
  assert.equal(page.elements[0].readonly,true);
  assert.equal((await w.__astraBrowserPage('fill',{ref:page.elements[0].ref,text:'bad'})).status,'error');
  assert.equal((await w.__astraBrowserPage('fill',{ref:old,text:'bad'})).status,'stale_snapshot');
  const current=await w.__astraBrowserPage('snapshot',{scope:'editable',frame_ref:f.frameRef});
  nested.contentDocument.open();nested.contentDocument.write('<body><input value="replacement"></body>');nested.contentDocument.close();
  assert.equal((await w.__astraBrowserPage('fill',{ref:current.elements[0].ref,text:'bad'})).status,'stale_snapshot');
  assert.equal(nested.contentDocument.querySelector('input').value,'replacement');w.close();
});

test('four independent rich editors stay isolated over twenty rounds',async()=>{
  const w=fixture('');const docs=Array.from({length:4},(_,i)=>frameForm(w,'editor'+i,'<div contenteditable="true" tabindex="0" aria-label="Answer"></div>'));
  // jsdom has no native editing commands. Model the command boundary, including
  // cancellation, separately from the real Chromium/TinyMCE acceptance fixture.
  for(const doc of docs) doc.execCommand=(command,_ui,text)=>{
    const el=doc.activeElement;assert.equal(el,doc.querySelector('[contenteditable]'));
    assert.ok(el.contains(doc.getSelection().anchorNode));if(command==='delete')el.textContent='';else {const parsed=doc.createElement('div');parsed.innerHTML=text;el.textContent=parsed.innerHTML.replace(/<br>/g,'\n').replace(/&lt;/g,'<').replace(/&gt;/g,'>').replace(/&amp;/g,'&');}
    el.dispatchEvent(new doc.defaultView.InputEvent('input',{bubbles:true,inputType:'insertText',data:text}));return true;
  };
  const expected=Array(4).fill('');
  for(let round=0;round<20;round++) for(let i=0;i<4;i++) {
    const s=await w.__astraBrowserPage('snapshot',{scope:'editable'});
    const target=s.elements.find(e=>e.frameRef===s.frames.find(f=>f.id==='editor'+i).frameRef);
    expected[i]=round===19?'':'第 '+round+' 轮 / '+i+'\nDifferent answer';
    const result=await w.__astraBrowserPage('fill',{ref:target.ref,text:expected[i]});
    assert.equal(result.verified,true,JSON.stringify(result));
    assert.deepEqual(docs.map(d=>d.querySelector('[contenteditable]').textContent),expected);
  }
  w.close();
});

test('lexical contenteditable fills through paste while plain contenteditable keeps insertHTML',async()=>{
  const w=fixture('<div contenteditable="true" data-lexical-editor="true" role="textbox" aria-label="Lexical"></div>'+
    '<div contenteditable="true" role="textbox" aria-label="Plain"></div>');
  const lexical=w.document.querySelector('[data-lexical-editor]');
  const plain=w.document.querySelector('[aria-label="Plain"]');
  class TestDataTransfer {
    constructor(){this.data=new Map();}
    setData(type,value){this.data.set(type,String(value));}
    getData(type){return this.data.get(type)||'';}
  }
  class TestClipboardEvent extends w.Event {
    constructor(type,init={}){super(type,init);this.clipboardData=init.clipboardData??null;}
  }
  w.DataTransfer=TestDataTransfer;
  w.ClipboardEvent=TestClipboardEvent;
  const commands=[],pastes=[];
  // Lexical ignores beforeinput insertHTML through execCommand; its paste
  // handling reads clipboardData and replaces the selected document contents.
  lexical.addEventListener('paste',(event)=>{
    event.preventDefault();
    const text=event.clipboardData.getData('text/plain');
    pastes.push(text);
    if(text) lexical.textContent=text;
  });
  w.document.execCommand=(command,_ui,value)=>{
    commands.push(command);
    const el=w.document.activeElement;
    if(command==='selectAll') {
      const range=w.document.createRange(); range.selectNodeContents(el);
      const selection=w.document.getSelection(); selection.removeAllRanges(); selection.addRange(range);
      return true;
    }
    if(el.hasAttribute('data-lexical-editor')) {
      // Chromium's insertText command drops embedded newlines on this path.
      if(command==='insertText') el.textContent=value.replace(/\n/g,'');
      return true;
    }
    if(command==='delete') el.textContent='';
    else if(command==='insertHTML') el.textContent=value.replace(/&lt;/g,'<').replace(/&gt;/g,'>').replace(/&amp;/g,'&').replace(/<br>/g,'\n');
    else if(command==='insertText') el.textContent=value;
    return true;
  };
  let s=await w.__astraBrowserPage('snapshot',{scope:'editable'});
  const lexicalRef=s.elements.find(e=>e.name==='Lexical').ref;
  const text='hello 1214 cua\nsecond line';
  let r=await w.__astraBrowserPage('fill',{ref:lexicalRef,text});
  assert.equal(r.verified,true,JSON.stringify(r));
  assert.equal(r.value,text);
  assert.equal(lexical.textContent,text);
  assert.deepEqual(pastes,[text]);
  assert.deepEqual(commands,['selectAll']);
  const plainRef=r.after.elements.find(e=>e.name==='Plain').ref;
  r=await w.__astraBrowserPage('fill',{ref:plainRef,text:'plain text'});
  assert.equal(r.verified,true,JSON.stringify(r));
  assert.equal(plain.textContent,'plain text');
  assert.deepEqual(commands,['selectAll','insertHTML']);
  // Clearing an emptied Lexical root reads back as empty, not as one newline.
  s=await w.__astraBrowserPage('snapshot',{scope:'editable'});
  const lexicalAgain=s.elements.find(e=>e.name==='Lexical').ref;
  r=await w.__astraBrowserPage('fill',{ref:lexicalAgain,text:''});
  assert.equal(r.verified,true,JSON.stringify(r));
  assert.equal(r.value,'');
  assert.equal(lexical.textContent,'');
  assert.deepEqual(commands,['selectAll','insertHTML','selectAll','insertText']);
  assert.deepEqual(pastes,[text]);
  w.close();
});

function lexicalFixture(extra='') {
  const w=fixture('<div contenteditable="true" data-lexical-editor="true" id="lexical" role="textbox" aria-label="Lexical"></div>'+extra);
  class TestDataTransfer {
    constructor(){this.data=new Map();}
    setData(type,value){this.data.set(type,String(value));}
    getData(type){return this.data.get(type)||'';}
  }
  class TestClipboardEvent extends w.Event {
    constructor(type,init={}){super(type,init);this.clipboardData=init.clipboardData??null;}
  }
  w.DataTransfer=TestDataTransfer;
  w.ClipboardEvent=TestClipboardEvent;
  const selectAll=()=>{
    const range=w.document.createRange();range.selectNodeContents(w.document.activeElement);
    const selection=w.document.getSelection();selection.removeAllRanges();selection.addRange(range);
    return true;
  };
  return {w,lexical:w.document.querySelector('#lexical'),selectAll};
}
function waitDuringNextTask(w,hook) {
  let pending=hook;
  w.MessageChannel=class {
    constructor() {
      this.port1={onmessage:null,close(){}};
      this.port2={close(){},postMessage:()=>{
        w.setTimeout(()=>{
          if(pending){const run=pending;pending=null;run();}
          this.port1.onmessage?.();
        },0);
      }};
    }
  };
}

test('lexical selection sync stops when focus leaves the editor before dispatch',async()=>{
  const {w,lexical,selectAll}=lexicalFixture('<input id="other" value="keep">');
  lexical.textContent='old';
  const other=w.document.querySelector('#other');
  waitDuringNextTask(w,()=>{other.focus();});
  w.document.execCommand=(command,_ui,value)=>{
    if(command==='selectAll') return selectAll();
    if(command==='insertText') {
      const el=w.document.activeElement;
      if(el===lexical) lexical.textContent=value;
      else if(el && el.tagName==='INPUT') el.value=value;
      else if(el) el.textContent=value;
      return true;
    }
    return true;
  };
  const s=await w.__astraBrowserPage('snapshot',{scope:'editable'});
  const r=await w.__astraBrowserPage('fill',{ref:s.elements.find(e=>e.name==='Lexical').ref,text:''});
  assert.equal(r.status,'stale_snapshot');
  assert.equal(other.value,'keep');
  assert.equal(lexical.textContent,'old');
  w.close();
});

test('lexical selection sync stops for invalidate even with a css selector',async()=>{
  const {w,lexical,selectAll}=lexicalFixture();
  lexical.textContent='old';
  waitDuringNextTask(w,()=>{w.__astraBrowserPage('invalidate',{});});
  w.document.execCommand=(command,_ui,value)=>{
    if(command==='selectAll') return selectAll();
    if(command==='insertText') {lexical.textContent=value;return true;}
    return true;
  };
  lexical.addEventListener('paste',(event)=>{
    event.preventDefault();lexical.textContent=event.clipboardData.getData('text/plain');
  });
  const r=await w.__astraBrowserPage('fill',{selector:'#lexical',text:'new'});
  assert.equal(r.status,'stale_snapshot');
  assert.equal(lexical.textContent,'old');
  w.close();
});

test('lexical selection sync rechecks writability after waiting',async()=>{
  const {w,lexical,selectAll}=lexicalFixture();
  lexical.textContent='old';
  waitDuringNextTask(w,()=>{lexical.setAttribute('aria-readonly','true');});
  w.document.execCommand=(command,_ui,value)=>{
    if(command==='selectAll') return selectAll();
    if(command==='insertText') {lexical.textContent=value;return true;}
    return true;
  };
  lexical.addEventListener('paste',(event)=>{
    event.preventDefault();lexical.textContent=event.clipboardData.getData('text/plain');
  });
  const r=await w.__astraBrowserPage('fill',{selector:'#lexical',text:'new'});
  assert.equal(r.status,'error');
  assert.match(r.message,/readonly/);
  assert.equal(lexical.textContent,'old');
  w.close();
});

test('lexical trailing line break reads back and is replaced completely',async()=>{
  const {w,lexical,selectAll}=lexicalFixture();
  let inner='',content='';
  Object.defineProperty(lexical,'innerText',{configurable:true,get(){return inner;}});
  const render=text=>{
    content=text;
    inner=text===''?'\n':text.endsWith('\n')?text+'\n':text;
    const block=w.document.createElement('p');
    const parts=text.split('\n');
    for(const [index,part] of parts.entries()) {
      if(index>0) block.append(w.document.createElement('br'));
      if(part!=='') {
        const span=w.document.createElement('span');
        span.setAttribute('data-lexical-text','true');span.textContent=part;block.append(span);
      }
    }
    if(text==='' || text.endsWith('\n')) {
      const br=w.document.createElement('br');br.setAttribute('data-lexical-managed-linebreak','true');block.append(br);
    }
    lexical.replaceChildren(block);
  };
  render('');
  const commands=[];
  w.document.execCommand=(command,_ui,value)=>{
    commands.push(command);
    if(command==='selectAll') return selectAll();
    if(command==='insertText') {render(value);return true;}
    if(command==='insertHTML') {render(String(value));return true;}
    return true;
  };
  lexical.addEventListener('paste',(event)=>{
    event.preventDefault();render(event.clipboardData.getData('text/plain'));
  });
  let s=await w.__astraBrowserPage('snapshot',{scope:'editable'});
  let r=await w.__astraBrowserPage('fill',{ref:s.elements[0].ref,text:'a\nb\n'});
  assert.equal(r.verified,true,JSON.stringify(r));
  assert.equal(r.value,'a\nb\n');
  assert.equal(content,'a\nb\n');
  assert.deepEqual(commands,['selectAll']);
  s=await w.__astraBrowserPage('snapshot',{scope:'editable'});
  r=await w.__astraBrowserPage('fill',{ref:s.elements[0].ref,text:'replacement'});
  assert.equal(r.verified,true,JSON.stringify(r));
  assert.equal(r.value,'replacement');
  assert.equal(content,'replacement');
  assert.deepEqual(commands,['selectAll','selectAll']);
  w.close();
});

test('text node trailing newline uses range selection for replace and clear',async()=>{
  const {w,lexical}=lexicalFixture();
  const block=w.document.createElement('p');
  const span=w.document.createElement('span');
  span.setAttribute('data-lexical-text','true');
  const textNode=w.document.createTextNode('a\nb\n');
  span.append(textNode);block.append(span);lexical.replaceChildren(block);
  const commands=[];
  const bounds=()=>{
    const selection=w.document.getSelection();
    const range=selection && selection.rangeCount?selection.getRangeAt(0):null;
    if(range && range.startContainer===textNode) return [range.startOffset,range.endOffset];
    return [0,textNode.data.length];
  };
  w.document.execCommand=(command,_ui,value)=>{
    commands.push(command);
    const el=w.document.activeElement;
    const selection=w.document.getSelection();
    if(command==='selectAll') {
      const range=w.document.createRange();
      if(el===lexical && textNode.data.endsWith('\n')) {
        // Chromium select-all stops before a trailing newline stored in text.
        range.setStart(textNode,0);range.setEnd(textNode,textNode.data.length-1);
      } else range.selectNodeContents(el);
      selection.removeAllRanges();selection.addRange(range);
      return true;
    }
    if(command==='insertText' && el===lexical) {
      const [start,end]=bounds();
      textNode.data=textNode.data.slice(0,start)+value+textNode.data.slice(end);
      return true;
    }
    return true;
  };
  lexical.addEventListener('paste',(event)=>{
    event.preventDefault();
    const text=event.clipboardData.getData('text/plain');
    const [start,end]=bounds();
    textNode.data=textNode.data.slice(0,start)+text+textNode.data.slice(end);
  });
  let s=await w.__astraBrowserPage('snapshot',{scope:'editable'});
  let r=await w.__astraBrowserPage('fill',{ref:s.elements[0].ref,text:'replacement'});
  assert.equal(r.verified,true,JSON.stringify(r));
  assert.equal(r.value,'replacement');
  assert.equal(textNode.data,'replacement');
  assert.deepEqual(commands,[]);
  textNode.data='xyz\n';
  s=await w.__astraBrowserPage('snapshot',{scope:'editable'});
  r=await w.__astraBrowserPage('fill',{ref:s.elements[0].ref,text:''});
  assert.equal(r.verified,true,JSON.stringify(r));
  assert.equal(r.value,'');
  assert.equal(textNode.data,'');
  assert.deepEqual(commands,['insertText']);
  textNode.data='plain';
  s=await w.__astraBrowserPage('snapshot',{scope:'editable'});
  r=await w.__astraBrowserPage('fill',{ref:s.elements[0].ref,text:'next'});
  assert.equal(r.verified,true,JSON.stringify(r));
  assert.equal(r.value,'next');
  assert.equal(textNode.data,'next');
  assert.deepEqual(commands,['insertText','selectAll']);
  w.close();
});

test('lexical selection sync stops if the selection shrinks during the wait',async()=>{
  const {w,lexical,selectAll}=lexicalFixture();
  lexical.textContent='original';
  waitDuringNextTask(w,()=>{
    const range=w.document.createRange();
    range.setStart(lexical.firstChild,0);range.setEnd(lexical.firstChild,3);
    const selection=w.document.getSelection();
    selection.removeAllRanges();selection.addRange(range);
  });
  w.document.execCommand=(command,_ui,value)=>{
    const el=w.document.activeElement;
    if(command==='selectAll') return selectAll();
    if(command==='insertText' && el===lexical) {
      const selection=w.document.getSelection();
      const range=selection.rangeCount?selection.getRangeAt(0):null;
      if(range && range.startContainer.nodeType===3) {
        const node=range.startContainer;
        node.data=node.data.slice(0,range.startOffset)+value+node.data.slice(range.endOffset);
      } else lexical.textContent=value;
      return true;
    }
    return true;
  };
  const s=await w.__astraBrowserPage('snapshot',{scope:'editable'});
  const r=await w.__astraBrowserPage('fill',{ref:s.elements[0].ref,text:''});
  assert.equal(r.status,'stale_snapshot');
  assert.equal(lexical.textContent,'original');
  w.close();
});

test('lexical selection stops when the page cancels selectstart',async()=>{
  for(const action of ['clear','replace']) {
    const {w,lexical}=lexicalFixture();
    lexical.textContent='original';
    w.document.addEventListener('selectstart',event=>{event.preventDefault();},true);
    w.document.execCommand=(command,_ui,value)=>{
      const el=w.document.activeElement;
      const selection=w.document.getSelection();
      if(command==='selectAll') {
        const range=w.document.createRange();
        range.setStart(lexical.firstChild,0);range.setEnd(lexical.firstChild,3);
        selection.removeAllRanges();selection.addRange(range);
        const start=new w.Event('selectstart',{bubbles:true,cancelable:true});
        lexical.dispatchEvent(start);
        // Chromium still reports true even when a page canceled selectstart.
        if(start.defaultPrevented) return true;
        range.selectNodeContents(el);
        selection.removeAllRanges();selection.addRange(range);
        return true;
      }
      if(command==='insertText' && el===lexical) {
        const range=selection.rangeCount?selection.getRangeAt(0):null;
        if(range && range.startContainer.nodeType===3) {
          const node=range.startContainer;
          node.data=node.data.slice(0,range.startOffset)+value+node.data.slice(range.endOffset);
        } else lexical.textContent=value;
        return true;
      }
      return true;
    };
    lexical.addEventListener('paste',event=>{
      event.preventDefault();
      const text=event.clipboardData.getData('text/plain');
      const selection=w.document.getSelection();
      const range=selection.rangeCount?selection.getRangeAt(0):null;
      if(range && range.startContainer.nodeType===3) {
        const node=range.startContainer;
        node.data=node.data.slice(0,range.startOffset)+text+node.data.slice(range.endOffset);
      } else lexical.textContent=text;
    });
    const r=await w.__astraBrowserPage('fill',{selector:'#lexical',text:action==='clear'?'':'NEW'});
    assert.equal(r.status,'stale_snapshot');
    assert.equal(lexical.textContent,'original');
    w.close();
  }
});

test('concurrent helper fills serialize and revoke queued refs',async()=>{
  const w=fixture('<input id=a><input id=b>');
  const s=await w.__astraBrowserPage('snapshot',{scope:'editable'});
  const [a,b]=await Promise.all([
    w.__astraBrowserPage('fill',{ref:s.elements[0].ref,text:'A'}),
    w.__astraBrowserPage('fill',{ref:s.elements[1].ref,text:'B'})
  ]);
  assert.equal(a.verified,true);assert.equal(b.status,'stale_snapshot');
  assert.equal(w.document.querySelector('#b').value,'');w.close();
});

test('cross-origin and opaque sandbox frames are reported and excluded',async()=>{
 const w=fixture('');const good=frameForm(w,'good','<input>');
 const sandbox=frameForm(w,'opaque','<input value="private">');w.document.querySelector('#opaque').setAttribute('sandbox','allow-scripts');
 const foreign=frameForm(w,'foreign','<input value="other-origin">');
 // jsdom lacks SOP; simulate a Document from a different origin and verify our
 // explicit origin check in addition to the renderer's access restriction.
 Object.defineProperty(foreign,'URL',{value:'https://other.example/form'});
 const s=await w.__astraBrowserPage('snapshot',{scope:'editable'});
 assert.equal(s.elements.length,1);assert.ok(s.limitations.some(x=>x.includes('opaque')));assert.ok(s.limitations.some(x=>x.includes('foreign')));
 assert.ok(!JSON.stringify(s).includes('other-origin'));assert.ok(!JSON.stringify(s).includes('private'));
 assert.equal((await w.__astraBrowserPage('fill',{selector:'input',text:'only allowed'})).verified,true);
 assert.equal(good.querySelector('input').value,'only allowed');assert.equal(sandbox.querySelector('input').value,'private');w.close();
});

test('frame URL generation expires frame-scoped snapshots',async()=>{
 const w=fixture('');const doc=frameForm(w,'frame','<input>');
 const s=await w.__astraBrowserPage('snapshot',{scope:'editable'});const frame=s.frames.find(f=>f.id==='frame');
 Object.defineProperty(doc,'URL',{value:'https://example.org/replaced'});
 const r=await w.__astraBrowserPage('snapshot',{frame_ref:frame.frameRef});
 assert.equal(r.status,'stale_snapshot');w.close();
});

test('native checked state is independent of value and follows checkbox and radio changes',async t=>{
  const w=fixture('<input id=c type=checkbox value=1><input id=a type=radio name=group value=1 checked><input id=b type=radio name=group value=1><input id=text value=1>');
  t.after(()=>w.close());
  const call=w.__astraBrowserPage;
  w.document.querySelector('#c').indeterminate=true;
  let s=await call('snapshot',{});
  const find=id=>s.elements.find(e=>e.id===id);
  assert.equal(find('c').checked,false);assert.equal(find('c').indeterminate,true);
  assert.equal(find('a').checked,true);assert.equal(find('b').checked,false);
  assert.ok(!('checked' in find('text')));assert.ok(!('indeterminate' in find('a')));
  let r=await call('read',{ref:find('c').ref});
  assert.equal(r.value,'1');assert.equal(r.target.checked,false);assert.equal(r.target.indeterminate,true);
  r=await call('click',{ref:find('c').ref});s=r.after;
  assert.equal(r.status,'observed');assert.equal(find('c').checked,true);assert.equal(find('c').indeterminate,false);
  r=await call('read',{ref:find('c').ref});assert.equal(r.value,'1');assert.equal(r.target.checked,true);
  s=(await call('click',{ref:find('c').ref})).after;assert.equal(find('c').checked,false);
  s=(await call('click',{ref:find('b').ref})).after;
  assert.equal(find('a').checked,false);assert.equal(find('b').checked,true);
  w.document.querySelector('#b').checked=false;
  assert.equal((await call('read',{ref:find('b').ref})).target.checked,false);
});

test('ARIA checked state preserves mixed and unknown and observes attribute-only changes',async t=>{
  const w=fixture('<div id=c role=checkbox aria-checked=mixed>Choice</div><div id=r role=radio aria-checked=mixed>Radio</div><div id=missing role=checkbox>Missing</div><div id=invalid role=checkbox aria-checked=invalid>Invalid</div><button id=plain aria-checked=true>Plain</button>');
  t.after(()=>w.close());const call=w.__astraBrowserPage;
  let s=await call('snapshot',{});
  const find=id=>s.elements.find(e=>e.id===id);
  assert.equal(find('c').checked,'mixed');assert.equal(find('r').checked,null);
  assert.equal(find('missing').checked,null);assert.equal(find('invalid').checked,null);
  assert.ok(!('checked' in find('plain')));
  w.document.querySelector('#c').addEventListener('click',e=>e.currentTarget.setAttribute('aria-checked','true'));
  const r=await call('click',{ref:find('c').ref});s=r.after;
  assert.equal(r.status,'observed');assert.equal(find('c').checked,true);
  w.document.querySelector('#r').setAttribute('aria-checked','false');
  assert.equal((await call('read',{ref:find('r').ref})).target.checked,false);
});

test('compact snapshot reduces representative form payload and retains values, states and fresh refs',async t=>{
  const w=fixture('<title>Seven question form</title><p>'+('Read the question and choose all applicable answers. '.repeat(135))+'</p>'+Array.from({length:7},(_,i)=>'<label><input id=c'+i+' type=checkbox value=1>Option '+i+'</label>').join(''));
  t.after(()=>w.close());const call=w.__astraBrowserPage;
  frameForm(w,'q1','<textarea aria-label="Answer">First</textarea>');
  frameForm(w,'q2','<textarea aria-label="Answer">Second</textarea>');
  const full=await call('snapshot',{});
  assert.equal(full.textIncluded,true);assert.ok(full.text.length>6000);
  let s=await call('snapshot',{include_text:false});
  assert.equal(s.textIncluded,false);assert.equal(s.text,'');
  const withoutRefs=s=>JSON.parse(JSON.stringify(s.elements.map(({ref,...rest})=>rest)));
  assert.deepEqual(withoutRefs(s),withoutRefs(full));assert.deepEqual(s.frames,full.frames);
  assert.deepEqual(s.limitations,full.limitations);assert.equal(s.totalMatches,full.totalMatches);
  const fullBytes=Buffer.byteLength(JSON.stringify(full)),compactBytes=Buffer.byteLength(JSON.stringify(s));
  assert.ok(compactBytes<=fullBytes*0.6,`${compactBytes} vs ${fullBytes}`);
  t.diagnostic(`representative form: full=${fullBytes} bytes, compact=${compactBytes} bytes, reduction=${(100*(1-compactBytes/fullBytes)).toFixed(1)}%`);
  assert.equal((await call('fill',{ref:full.elements[0].ref,text:'stale'})).status,'stale_snapshot');
  for(const [id,text] of [['q1','First changed'],['q2','Second changed']]) {
    const target=s.elements.find(e=>e.frameRef===s.frames.find(f=>f.id===id).frameRef);
    const r=await call('fill',{ref:target.ref,text});
    assert.equal(r.verified,true);assert.equal(r.value,text);s=r.after;
    assert.equal(s.text,'');assert.equal(s.textIncluded,false);
  }
  const clicked=await call('click',{ref:s.elements.find(e=>e.id==='c4').ref});s=clicked.after;
  assert.equal(clicked.status,'observed');assert.equal(s.textIncluded,false);
  assert.equal(s.elements.find(e=>e.id==='c4').checked,true);
  assert.equal((await call('probe',{text:'Read the question'})).matched,true);
  const r=await call('read',{ref:s.elements.find(e=>e.id==='c4').ref});assert.equal(r.target.checked,true);
  s=await call('snapshot',{include_text:true});assert.equal(s.textIncluded,true);assert.ok(s.text.includes('Read the question'));
  assert.ok(s.elements.some(e=>e.value==='First changed'));assert.ok(s.elements.some(e=>e.value==='Second changed'));
  assert.ok((await call('click',{ref:s.elements.find(e=>e.id==='c4').ref})).after.text.length>6000);
});

test('compact snapshot keeps scoped pagination and frame fallback, and rejects invalid options before invalidating refs',async t=>{
  const w=fixture('<p>Top page</p><input id=top>');t.after(()=>w.close());const call=w.__astraBrowserPage;
  const doc=frameForm(w,'frame','<button id=remove>Remove frame</button><button>Keep</button>');
  let s=await call('snapshot',{});const f=s.frames.find(f=>f.id==='frame');
  s=await call('snapshot',{frame_ref:f.frameRef,role_filter:'button',limit:1,include_text:false});
  assert.equal(s.totalMatches,2);assert.equal(s.nextOffset,1);assert.equal(s.elements.length,1);
  assert.equal(s.elements[0].frameRef,f.frameRef);assert.equal(s.textIncluded,false);
  for(const include_text of [null,'false',0,{}]) assert.equal((await call('snapshot',{include_text})).status,'error');
  doc.querySelector('#remove').onclick=()=>w.document.querySelector('iframe').remove();
  const r=await call('click',{ref:s.elements[0].ref});
  assert.equal(r.status,'observed');assert.equal(r.after.textIncluded,false);assert.equal(r.after.text,'');
  assert.equal(r.after.scope,'all');assert.ok(r.after.elements.some(e=>e.id==='top'));
  assert.ok(!r.after.frames.some(frame=>frame.frameRef===f.frameRef));
});

test('compact observation settings do not leak to another page or survive invalidation',async t=>{
  const a=fixture('<button>First page</button>'),b=fixture('<button>Second page</button>');
  t.after(()=>{a.close();b.close()});
  await a.__astraBrowserPage('snapshot',{include_text:false});
  assert.equal((await b.__astraBrowserPage('snapshot',{})).textIncluded,true);
  await a.__astraBrowserPage('invalidate',{});
  const r=await a.__astraBrowserPage('click',{selector:'button'});
  assert.equal(r.after.textIncluded,true);assert.ok(r.after.text.includes('First page'));
});

test('verification yields without background-throttled page timers',async()=>{
 const w=fixture('<input>');
 w.MessageChannel=require('node:worker_threads').MessageChannel;
 w.setTimeout=()=>{throw Error('page timers must not gate verification')};
 const el=w.document.querySelector('input');
 el.addEventListener('input',()=>{w.queueMicrotask(()=>{el.value='app rejected'})});
 const r=await w.__astraBrowserPage('fill',{selector:'input',text:'wanted'});
 assert.equal(r.status,'verification_failed');assert.equal(r.value,'app rejected');w.close();
});

test('snapshot says whether visible page text went past the 12000-character limit',async t=>{
  const long=fixture('<p>'+'a'.repeat(11990)+'</p><p>tail that does not fit</p>');t.after(()=>long.close());
  let s=await long.__astraBrowserPage('snapshot',{});
  assert.equal(s.textTruncated,true);assert.equal(s.text.length,12000);assert.ok(!s.text.includes('does not fit'));
  // Without page text there is nothing to cut, so the flag is left out.
  s=await long.__astraBrowserPage('snapshot',{include_text:false});
  assert.equal(s.text,'');assert.ok(!('textTruncated' in s));
  // The wait probe searches the same window.
  assert.equal((await long.__astraBrowserPage('probe',{text:'does not fit'})).matched,false);
  const short=fixture('<p>'+'a'.repeat(11990)+'</p><p hidden>hidden text is not page text</p>');t.after(()=>short.close());
  s=await short.__astraBrowserPage('snapshot',{});
  assert.equal(s.textTruncated,false);assert.equal(s.text.length,11990);
});

test('read continues a long value from an offset without touching refs',async t=>{
  const body='0123456789'.repeat(3000);
  const w=fixture('<button>Go</button><div id=c>'+body+'</div>');t.after(()=>w.close());const call=w.__astraBrowserPage;
  const s=await call('snapshot',{});
  let r=await call('read',{selector:'#c'});
  assert.equal(r.value,body.slice(0,12000));assert.equal(r.valueTruncated,true);
  assert.equal(r.valueOffset,0);assert.equal(r.valueLength,30000);
  r=await call('read',{selector:'#c',offset:12000});
  assert.equal(r.value,body.slice(12000,24000));assert.equal(r.valueTruncated,true);assert.equal(r.valueOffset,12000);
  r=await call('read',{selector:'#c',offset:24000});
  assert.equal(r.value,body.slice(24000));assert.equal(r.valueTruncated,false);
  r=await call('read',{selector:'#c',offset:30000});
  assert.equal(r.value,'');assert.equal(r.valueTruncated,false);
  for(const offset of [-1,1.5,'12000']) assert.equal((await call('read',{selector:'#c',offset})).status,'error');
  assert.equal((await call('click',{ref:s.elements[0].ref})).status,'no_observed_change');
});

test('select lists its options, accepts one exact visible label, and changes nothing on a miss',async t=>{
  const w=fixture('<select id=s><option value="">Choose</option><option value=sg>Singapore</option><option value=my>  Malaysia\n</option>'+
    '<option value=x1>Other</option><option value=x2>Other</option><option value=no disabled>Norway</option><option value=Other>Value wins</option></select>');
  t.after(()=>w.close());const el=w.document.querySelector('select');
  // Results come from the page's realm; compare them as plain data.
  const call=async(...args)=>JSON.parse(JSON.stringify(await w.__astraBrowserPage(...args)));
  let events=0;el.addEventListener('change',()=>events++);
  // Snapshots carry only the current value, so a form with many selects keeps its element budget.
  assert.equal((await call('snapshot',{})).elements.find(e=>e.id==='s').options,undefined);
  const listed=await call('read',{selector:'#s'});
  assert.deepEqual(listed.options.slice(0,3),[{value:'',label:'Choose',selected:true},{value:'sg',label:'Singapore'},{value:'my',label:'Malaysia'}]);
  assert.deepEqual(listed.options[5],{value:'no',label:'Norway',disabled:true});
  // No value and no label: the failure carries the choices and the page is untouched.
  let r=await call('select',{selector:'#s',value:'Japan'});
  assert.equal(r.status,'error');assert.deepEqual(r.options,listed.options);assert.equal(el.value,'');assert.equal(events,0);
  // A disabled option stays unselectable by value or by label.
  for(const value of ['no','Norway']) {r=await call('select',{selector:'#s',value});assert.equal(r.status,'error');assert.ok(r.options.length);}
  assert.equal(el.value,'');assert.equal(events,0);
  // One option with this visible label.
  r=await call('select',{selector:'#s',value:'Malaysia'});
  assert.equal(r.status,'observed');assert.equal(el.value,'my');assert.deepEqual(r.option,{value:'my',label:'Malaysia',matchedBy:'label'});
  assert.equal((await call('read',{selector:'#s'})).options[2].selected,true);
  // A value match is preferred to a label shared by two other options.
  r=await call('select',{selector:'#s',value:'Other'});
  assert.equal(r.status,'observed');assert.equal(el.value,'Other');assert.equal(r.option.matchedBy,'value');
  assert.equal(events,2);
  w.document.querySelector('option[value=Other]').remove();
  r=await call('select',{selector:'#s',value:'Other'});
  assert.equal(r.status,'error');assert.match(r.message,/several options share this label/);assert.equal(events,2);
  // Refs work as selectors too.
  const fresh=(await call('snapshot',{})).elements.find(e=>e.id==='s');
  assert.equal((await call('select',{selector:'ref:'+fresh.ref,value:'sg'})).status,'observed');assert.equal(el.value,'sg');
});

test('select keeps the matched option when another option shares its value',async t=>{
  const w=fixture('<select id=s><option value="">Choose</option><option value=dup>First</option><option value=dup>Second</option></select>');
  t.after(()=>w.close());
  const r=await w.__astraBrowserPage('select',{selector:'#s',value:'Second'});
  assert.equal(r.status,'observed');assert.equal(w.document.querySelector('select').selectedIndex,2);
});

test('option lists are bounded in reads and failures',async t=>{
  const w=fixture('<select id=s>'+Array.from({length:130},(_,i)=>`<option value="v${i}">${'Label '+i+' '+'x'.repeat(200)}</option>`).join('')+'</select>');
  t.after(()=>w.close());const call=w.__astraBrowserPage;
  for(const r of [await call('read',{selector:'#s'}),await call('select',{selector:'#s',value:'missing'})]) {
    assert.equal(r.options.length,100);assert.equal(r.optionsTruncated,true);assert.equal(r.optionCount,130);
    assert.ok(r.options.every(o=>o.label.length<=120));
  }
});

const editorDOM = {
  monaco: ['monaco-editor', '<textarea class="inputarea"></textarea>', 'view-lines', 'div', 'view-line', 'margin-view-overlays', 'line-numbers', 'monaco-scrollable-element editor-scrollable'],
  cm5: ['CodeMirror', '<textarea></textarea>', 'CodeMirror-code', 'pre', 'CodeMirror-line', 'CodeMirror-code', 'CodeMirror-linenumber', 'CodeMirror-scroll'],
  cm6: ['cm-editor', '<div class="cm-content" contenteditable="true"></div>', 'cm-content', 'div', 'cm-line', 'cm-lineNumbers', 'cm-gutterElement', 'cm-scroller'],
  ace: ['ace_editor', '<textarea class="ace_text-input" style="opacity:0"></textarea>', 'ace_text-layer', 'div', 'ace_line', 'gutter', 'ace_gutter-cell', 'ace_scroller'],
};

function codeFixture(t, kind='monaco', options={}) {
  const [rootClass, proxyHTML, linesClass, lineTag, lineClass, gutterClass, numberClass, viewportClass] = editorDOM[kind];
  const w=fixture('<div id="editor" aria-label="Code" class="'+rootClass+'"'+(kind==='monaco'?' role="code"':'')+'></div>');
  t.after(()=>w.close());
  const doc=w.document, root=doc.querySelector('#editor');
  function child(parent, tag, cls) {
    const el=doc.createElement(tag);el.className=cls;parent.append(el);return el;
  }
  const viewport=child(root,'div',viewportClass);
  viewport.innerHTML=proxyHTML;
  const proxy=viewport.firstElementChild;
  proxy.id='proxy';
  proxy.setAttribute('aria-label',kind==='ace'?'Cursor at row 1':'Source');
  const lines=kind==='cm6'?proxy:child(viewport,'div',linesClass);
  const gutter=child(viewport,'div',gutterClass);
  const button=child(root,'button','find');
  button.textContent='Find';
  const state={doc:'old code',keys:[],pastes:0,setters:0,commands:0};
  const rect=(top,height)=>({top,bottom:top+height,height,width:200,left:0,right:200});
  viewport.getBoundingClientRect=()=>rect(options.viewportTop??0,options.height??120);
  function render() {
    lines.replaceChildren();gutter.replaceChildren();
    const values=state.doc.replace(/\t/g,'    ').split('\n');
    values.forEach((line,i)=>{
      const el=child(lines,lineTag,lineClass);el.textContent=line;
      el.getBoundingClientRect=()=>rect(i*20,20);
      if (options.missingNumber && i===values.length-1 || options.noNumbers) return;
      const number=child(gutter,'div',numberClass);
      number.textContent=String(i+(options.first??1));
      number.getBoundingClientRect=()=>rect(i*20+(options.gutterOffset??0),20);
    });
  }
  render();
  const descriptor=Object.getOwnPropertyDescriptor(w.HTMLTextAreaElement.prototype,'value');
  Object.defineProperty(w.HTMLTextAreaElement.prototype,'value',{...descriptor,set(text){state.setters++;descriptor.set.call(this,text);}});
  doc.execCommand=()=>{state.commands++;return true;};
  w.DataTransfer??=class {
    constructor(){this.data=new Map();}
    setData(mime,data){this.data.set(mime,data);}
    getData(mime){return this.data.get(mime)||'';}
  };
  w.ClipboardEvent??=class extends w.Event {
    constructor(type,init){super(type,init);this.clipboardData=init.clipboardData;}
  };
  Object.defineProperty(w.navigator,'platform',{value:options.platform??'MacIntel',configurable:true});
  if(options.hidden) Object.defineProperty(doc,'visibilityState',{value:'hidden'});
  let selected=false;
  for(const type of ['keydown','keyup']) proxy.addEventListener(type,event=>{
    state.keys.push([type,event.key,event.code,event.keyCode,event.which,event.metaKey,event.ctrlKey,
      event.bubbles,event.cancelable,event.composed]);
    if(type==='keydown') {
      const mac=(options.expectedKey??'meta')==='meta';
      selected=proxy.getRootNode().activeElement===proxy && event.key==='a' && event.metaKey===mac && event.ctrlKey!==mac;
      event.preventDefault();
    }
  });
  proxy.addEventListener('paste',event=>{
    state.pastes++;event.preventDefault();
    if(proxy.getRootNode().activeElement!==proxy) return;
    const pasted=event.clipboardData.getData('text/plain');
    state.doc=selected?pasted:state.doc+pasted;
    if(!options.hidden) render();
  });
  async function ref() {
    const snap=await w.__astraBrowserPage('snapshot',{scope:'editable'});
    return snap.elements.find(e=>e.id==='editor'||e.id==='proxy')?.ref;
  }
  return {w,root,proxy,state,render,ref,call:w.__astraBrowserPage};
}


test('trimmed choice receipts observe only editor roots still addressed by a ref',async t=>{
  const f=codeFixture(t), doc=f.w.document, mark='data-astra-editor-observe';
  const removed=f.root.cloneNode(true);
  removed.id='trimmed';f.root.after(removed);
  // This editor is also an accessible group for its Find button. Both refs address the same root.
  f.root.setAttribute('role','group');f.root.setAttribute('aria-label','Code tools');
  const filler=doc.createElement('textarea');f.root.before(filler);
  const checks=[];
  for(let i=0;i<12;i++) {
    const checkbox=doc.createElement('input');checkbox.type='checkbox';checkbox.id='choice-'+i;
    filler.before(checkbox);checks.push({selector:'#'+checkbox.id,checked:true});
  }
  const options={scope:'form',include_text:false,monacoObserve:true};
  const preview=await f.call('snapshot',options);
  // Both editor entries fit within the standalone budget. The batch outcomes will push them out.
  filler.value='x'.repeat(9600-JSON.stringify(preview).length);
  const snapshot=await f.call('snapshot',options);
  assert.deepEqual(Array.from(snapshot.elements.filter(e=>e.editor),e=>e.id),['editor','trimmed']);
  assert.equal(snapshot.groups.length,1);
  assert.equal(snapshot.editorObserve?.length,2);
  const result=await f.call('check',{checks,monacoObserve:true});
  assert.equal(result.status,'verified');assert.equal(result.completed,checks.length);
  assert.ok(result.after.limitations.includes('Choice receipt reduced the observation; use nextOffset.'));
  assert.equal(result.after.elements.some(e=>e.editor),false);
  const group=result.after.groups[0];
  assert.equal((await f.call('read',{ref:group.ref})).target.id,'editor');
  const retainedToken=f.root.getAttribute(mark);
  assert.match(retainedToken,/^[0-9a-f]{32}$/);
  assert.deepEqual(Array.from(result.after.editorObserve),[retainedToken]);
  assert.equal(removed.hasAttribute(mark),false);
  // A later finish must not clean a marker belonging to somebody else on the pruned root.
  removed.setAttribute(mark,'external-marker');
  const expected={modelId:'retained-model',versionId:7};
  await f.call('editor_observe_finish',{observations:[{token:retainedToken,...expected}]});
  assert.equal(removed.getAttribute(mark),'external-marker');
  assert.equal(f.root.hasAttribute(mark),false);
  const prepared=await f.call('fill',{ref:group.ref,monacoAdapter:true,text:'replacement'});
  assert.equal(prepared.status,'adapter_required');assert.deepEqual({...prepared.expected},expected);
});

test('Monaco fill verifies the document behind the input proxy',async t=>{
  const f=codeFixture(t);
  const r=await f.call('fill',{ref:await f.ref(),text:'new code'});
  assert.deepEqual({verified:r.verified,readback:r.value,document:f.state.doc},
    {verified:true,readback:'new code',document:'new code'});
});

for(const kind of Object.keys(editorDOM)) {
  test(kind+' snapshot binds the root once and read returns rendered lines',async t=>{
    const f=codeFixture(t,kind);
    f.state.doc='one\u00a0two\n\u200bthree';f.render();
    for(const scope of ['all','form','editable']) {
      const snap=await f.call('snapshot',{scope});
      const editors=snap.elements.filter(e=>e.editor);
      assert.equal(editors.length,1);
      const [entry]=editors;
      assert.equal(entry.editor.kind,kind);assert.equal(entry.editor.coverage,'complete');
      assert.equal(entry.id,'editor');assert.equal(entry.tag,'div');assert.equal(entry.role,'textbox');
      assert.equal(entry.editable,true);assert.equal(entry.name,kind==='ace'?'Code':'Source');
      assert.equal(entry.value,'one two\nthree');assert.equal(entry.valueTruncated,false);
      assert.equal(snap.elements.some(e=>e.id==='proxy'),false);
      assert.equal(snap.elements.some(e=>e.name==='Find'),scope!=='editable');
      const read=await f.call('read',{ref:entry.ref,offset:4});
      assert.equal(read.target.editor.kind,kind);assert.equal(read.editor.coverage,'complete');
      assert.equal(read.value,'two\nthree');assert.equal(read.valueOffset,4);assert.equal(read.valueTruncated,false);
    }
  });
  test(kind+' replaces once per fill or type with the platform keys and one paste',async t=>{
    const f=codeFixture(t,kind,{platform:'Win32',expectedKey:'ctrl'});
    for(const op of ['fill','type']) {
      const before=f.state.doc, result=await f.call(op,{ref:await f.ref(),text:op+'\r\none\rtwo'});
      assert.equal(result.status,op==='fill'?'verified':'observed');assert.equal(result.verified,true);
      assert.equal(result.beforeValue,before);assert.equal(result.value,op+'\none\ntwo');
      assert.equal(result.editor.coverage,'complete');assert.equal(f.state.doc,result.value);
      assert.equal(f.w.document.activeElement,f.proxy);
    }
    const keys=['a','KeyA',65,65,false,true,true,true,true];
    assert.deepEqual(f.state.keys,[['keydown',...keys],['keyup',...keys],['keydown',...keys],['keyup',...keys]]);
    assert.deepEqual([f.state.setters,f.state.commands,f.state.pastes],[0,0,2]);
  });
}

test('editor select-all mismatch reports verification_failed even when paste was cancelled',async t=>{
  const f=codeFixture(t,'monaco',{platform:'MacIntel',expectedKey:'ctrl'});
  const r=await f.call('fill',{ref:await f.ref(),text:'suffix'});
  assert.equal(r.status,'verification_failed');assert.equal(r.verified,false);
  assert.equal(r.editor.coverage,'complete');assert.equal(r.value,'old codesuffix');
  assert.equal(f.state.pastes,1);
});

for(const [reason,options] of Object.entries({
  'no spare row':{height:40},'first number is 2':{first:2},'line count differs':{missingNumber:true},
  'misaligned gutter':{gutterOffset:3},'first row clipped':{viewportTop:1},'no line numbers':{noNumbers:true},
})) {
  test('editor coverage with '+reason,async t=>{
    const f=codeFixture(t,'cm5',options);
    const r=await f.call('fill',{ref:await f.ref(),text:'one\ntwo'});
    const coverage=options.noNumbers?'unavailable':'partial';
    assert.equal(r.status,'observed');assert.equal(r.verified,false);
    assert.equal(r.valueTruncated,true);assert.equal(r.editor.coverage,coverage);
    assert.equal(r.editor.verification,coverage);assert.equal(r.value,f.state.doc);
    const read=await f.call('read',{ref:r.after.elements[0].ref,offset:4});
    assert.equal(read.editor.coverage,coverage);assert.equal(read.value,'two');assert.equal(read.valueTruncated,true);
  });
}
test('hidden editor defers verification of a stale complete render',async t=>{
  const f=codeFixture(t,'monaco',{hidden:true});
  const r=await f.call('fill',{ref:await f.ref(),text:'updated'});
  assert.equal(r.status,'observed');assert.equal(r.verified,false);assert.equal(r.editor.verification,'deferred');
  assert.equal(r.editor.coverage,'complete');assert.equal(r.value,'old code');assert.equal(f.state.doc,'updated');
});
test('editor tabs take precedence over a complete render',async t=>{
  const f=codeFixture(t);
  const r=await f.call('fill',{ref:await f.ref(),text:'\tindent'});
  assert.equal(r.status,'observed');assert.equal(r.verified,false);assert.equal(r.editor.verification,'tabs');
  assert.equal(r.value,'    indent');assert.equal(f.state.doc,'\tindent');
});
for(const condition of ['focus refused','readonly','aria-readonly','contenteditable=false','ClipboardEvent','DataTransfer']) {
  test('editor preflight does not dispatch with '+condition,async t=>{
    const f=codeFixture(t,condition==='contenteditable=false'?'cm6':'monaco');
    const ref=await f.ref();
    if(condition==='focus refused') f.proxy.focus=()=>{};
    else if(condition==='readonly') f.proxy.setAttribute('readonly','');
    else if(condition==='aria-readonly') f.proxy.setAttribute('aria-readonly','true');
    else if(condition==='contenteditable=false') f.proxy.setAttribute('contenteditable','false');
    else f.w[condition]=undefined;
    const r=await f.call('fill',{ref,text:'untouched'});
    assert.equal(r.status,'error');
    assert.match(r.message,condition==='focus refused'?/Editor refused internal focus/:
      condition==='DataTransfer'||condition==='ClipboardEvent'?/clipboard|paste|DataTransfer/i:/readonly/i);
    assert.deepEqual([f.state.doc,f.state.keys.length,f.state.pastes,f.state.setters,f.state.commands],
      ['old code',0,0,0,0]);
    // Readonly checks also belong to the editor root when addressed by unique CSS.
    const byRoot=await f.call('fill',{selector:'#editor',text:'untouched'});
    assert.equal(byRoot.message,r.message);
  });
}
test('editor rejects invisible or disabled roots and over-limit text before input',async t=>{
  const f=codeFixture(t);
  const ref=await f.ref();
  for(const attr of ['hidden','inert']) {
    f.root.setAttribute(attr,'');
    assert.equal((await f.call('fill',{ref,text:'bad'})).status,'error');
    f.root.removeAttribute(attr);
  }
  assert.equal((await f.call('fill',{ref,text:'x'.repeat(12001)})).status,'error');
  assert.deepEqual([f.state.keys.length,f.state.pastes,f.state.setters],[0,0,0]);
});

test('nested editor roots own their proxies and lines, and other textareas still work',async t=>{
  const f=codeFixture(t,'cm5');
  f.root.insertAdjacentHTML('afterbegin','<div class="CodeMirror" id="inner"><textarea aria-label="Inner"></textarea></div>');
  const search=f.w.document.createElement('textarea');search.id='search';f.root.append(search);
  const s=await f.call('snapshot',{scope:'editable',role_filter:'textbox'});
  assert.deepEqual(Array.from(s.elements,e=>e.id),['editor','inner','search']);
  assert.equal(s.elements[0].value,'old code');assert.equal(s.elements[1].name,'Inner');
  const r=await f.call('fill',{selector:'#proxy',text:'outer'});
  assert.equal(r.verified,true);assert.equal(f.state.doc,'outer');
  assert.equal((await f.call('fill',{selector:'#search',text:'query'})).value,'query');
  assert.equal(search.value,'query');
});

const pointerSequence=['pointerover','pointerenter','mouseover','mouseenter','pointermove','mousemove',
  'pointerdown','mousedown','pointerup','mouseup','click'];
const transitions=['pointerout','mouseout','pointerleave','mouseleave',...pointerSequence.slice(0,4)];

function pointerFixture(t, html) {
  const w=fixture(html);t.after(()=>w.close());
  function install(view) {
    view.PointerEvent??=class extends view.MouseEvent {
      constructor(type,init){super(type,init);this.pointerType=init.pointerType;this.pointerId=init.pointerId;this.isPrimary=init.isPrimary;}
    };
    view.Element.prototype.getClientRects=function(){return [new view.DOMRect(10,20,60,10),new view.DOMRect(0,30,300,10)];};
    view.Element.prototype.getBoundingClientRect=function(){return new view.DOMRect(0,20,300,20);};
    view.document.elementFromPoint=()=>null;
  }
  install(w);
  return {w,doc:w.document,call:w.__astraBrowserPage,install,click:selector=>w.__astraBrowserPage('click',{selector})};
}
function recordEvents(target, types, record) {
  for(const type of types) target.addEventListener(type,event=>{
    if(event.target===target) record.push(event);
  });
}
test('pointer click uses the first rect and delivers the full sequence and event flags',async t=>{
  const f=pointerFixture(t,'<button id="parent"><span id="go">Go</span></button>');
  const {doc,w}=f, target=doc.querySelector('#go'), button=doc.querySelector('button');
  Object.defineProperties(w,{screenX:{value:500},screenY:{value:100}});
  doc.elementFromPoint=(x,y)=>{assert.deepEqual([x,y],[40,25]);return target;};
  button.focus=options=>{
    assert.equal(options.preventScroll,true);w.HTMLElement.prototype.focus.call(button,options);
  };
  const events=[];
  for(const el of [doc.documentElement,doc.body,button,target]) recordEvents(el,pointerSequence,events);
  let downsAtParent=0;button.addEventListener('pointerdown',()=>downsAtParent++);
  const r=await f.click('#go');
  assert.deepEqual(events.map(e=>e.type+'@'+(e.target.id||e.target.localName)),[
    'pointerover@go','pointerenter@html','pointerenter@body','pointerenter@parent','pointerenter@go',
    'mouseover@go','mouseenter@html','mouseenter@body','mouseenter@parent','mouseenter@go',
    'pointermove@go','mousemove@go','pointerdown@go','mousedown@go','pointerup@go','mouseup@go','click@go']);
  assert.deepEqual({...r.pointer},{x:40,y:25,inViewport:true,hit:'target',pointerEvents:true});
  for(const e of events) {
    const enter=e.type.endsWith('enter');
    assert.deepEqual([e.view===w,e.clientX,e.clientY,e.screenX,e.screenY],[true,40,25,540,125],e.type);
    assert.deepEqual([e.bubbles,e.cancelable,e.composed],[!enter,!enter,!enter],e.type);
    assert.equal(e.button,['pointerover','pointerenter','pointermove'].includes(e.type)?-1:0,e.type);
    assert.equal(e.buttons,e.type.endsWith('down')?1:0,e.type);
    assert.equal(e.detail,['mousedown','mouseup','click'].includes(e.type)?1:0,e.type);
    if(e.type.startsWith('pointer')||e.type==='click') {
      assert.ok(e instanceof w.PointerEvent);assert.deepEqual([e.pointerType,e.pointerId,e.isPrimary],['mouse',1,true]);
    }
  }
  assert.equal(downsAtParent,1);assert.equal(doc.activeElement,button);
});

for(const cancelled of ['pointerdown','mousedown']) {
  test('pointer click respects cancelled '+cancelled+' and still clicks once',async t=>{
    const f=pointerFixture(t,'<input id="old"><button id="go">Go</button>');
    const old=f.doc.querySelector('input'), go=f.doc.querySelector('button');old.focus();
    const events=[];recordEvents(go,pointerSequence,events);
    go.addEventListener(cancelled,e=>e.preventDefault());
    await f.click('#go');
    assert.deepEqual(events.map(e=>e.type),pointerSequence.filter(type=>
      cancelled!=='pointerdown'||!['mousedown','mouseup'].includes(type)));
    assert.equal(f.doc.activeElement,old);
  });
}
test('pointer click blurs the current field when the target has no focusable ancestor',async t=>{
  const f=pointerFixture(t,'<input><div id="plain">text</div>');
  f.doc.querySelector('input').focus();await f.click('#plain');assert.equal(f.doc.activeElement,f.doc.body);
});
test('pointer transitions use the common ancestor, same target, disconnection and invalidation',async t=>{
  const f=pointerFixture(t,'<div id="left"><button id="a">A</button></div><div id="right"><button id="b">B</button></div>');
  const events=[];
  for(const el of f.doc.querySelectorAll('html,body,div,button')) recordEvents(el,transitions,events);
  async function move(id) {
    events.length=0;await f.click('#'+id);
    return events.map(e=>e.type+'@'+(e.target.id||e.target.localName));
  }
  await move('a');
  assert.deepEqual(await move('b'),['pointerout@a','mouseout@a','pointerleave@a','mouseleave@a',
    'pointerleave@left','mouseleave@left','pointerover@b','pointerenter@right','pointerenter@b',
    'mouseover@b','mouseenter@right','mouseenter@b']);
  assert.deepEqual(events.filter(e=>e.type.endsWith('leave')).map(e=>[e.bubbles,e.cancelable,e.composed,e.button]),
    [-1,0,-1,0].map(button=>[false,false,false,button]));
  assert.deepEqual(await move('right'),['pointerout@b','mouseout@b','pointerleave@b','mouseleave@b','pointerover@right','mouseover@right']);
  assert.deepEqual(await move('right'),[]);
  assert.deepEqual(await move('b'),['pointerout@right','mouseout@right','pointerover@b','pointerenter@b','mouseover@b','mouseenter@b']);
  f.doc.querySelector('#b').remove();
  const fresh=['pointerover@a','pointerenter@html','pointerenter@body','pointerenter@left','pointerenter@a',
    'mouseover@a','mouseenter@html','mouseenter@body','mouseenter@left','mouseenter@a'];
  assert.deepEqual(await move('a'),fresh);
  await f.call('invalidate');assert.deepEqual(await move('a'),fresh);
});
test('pointer crosses same-origin frame documents using each receiving realm',async t=>{
  const f=pointerFixture(t,'<button id="top">Top</button>');
  const frame=frameForm(f.w,'child','<button id="sub">Sub</button>');f.install(frame.defaultView);
  const events=[];
  for(const doc of [f.doc,frame]) for(const el of [doc.documentElement,doc.body,doc.querySelector('button')])
    recordEvents(el,[...transitions,'click'],events);
  await f.click('#top');events.length=0;await f.click('#sub');
  assert.deepEqual(events.map(e=>e.type),['pointerout','mouseout','pointerleave','mouseleave','pointerleave','mouseleave',
    'pointerleave','mouseleave','pointerover','pointerenter','pointerenter','pointerenter','mouseover','mouseenter','mouseenter','mouseenter','click']);
  for(const e of events) {
    const view=e.target.ownerDocument.defaultView;
    assert.equal(e.view,view);assert.ok(e instanceof view.MouseEvent);
  }
});
test('pointer receipt describes the hit while dispatch stays on the requested element',async t=>{
  const f=pointerFixture(t,'<button id="go"><span id="child"></span></button><div id="cover"></div>');
  const go=f.doc.querySelector('#go');let clicks=0;go.onclick=()=>clicks++;
  for(const [hit,id] of [['inside','child'],['other','cover'],['none','missing']]) {
    f.doc.elementFromPoint=()=>f.doc.getElementById(id);
    assert.equal((await f.click('#go')).pointer?.hit,hit);
  }
  // The owning viewport can change after layout. Test the bounding-rect fallback
  // by returning a rect for visibility and an empty list when picking the point.
  const bounds=new f.w.DOMRect(-40,-20,10,10);
  const snapshot=await f.call('snapshot');
  const {ref}=snapshot.elements.find(e=>e.id==='go');
  let calls=0;go.getClientRects=()=>{calls++;return calls===1?[bounds]:[];};
  go.getBoundingClientRect=()=>bounds;
  const r=await f.call('click',{ref});
  assert.deepEqual({...r.pointer},{x:-35,y:-15,inViewport:false,hit:'offscreen',pointerEvents:true});
  assert.equal(clicks,4);
});
test('pointer click without PointerEvent emits the mouse sequence with a MouseEvent click',async t=>{
  const f=pointerFixture(t,'<button id="go">Go</button>');f.w.PointerEvent=undefined;
  const events=[];recordEvents(f.doc.querySelector('button'),pointerSequence,events);
  const r=await f.click('#go');
  assert.deepEqual(events.map(e=>e.type),['mouseover','mouseenter','mousemove','mousedown','mouseup','click']);
  assert.ok(events.at(-1) instanceof f.w.MouseEvent);assert.equal(r.pointer.pointerEvents,false);
});
for(const removedAt of ['pointerdown','mouseup']) {
  test('pointer target removal on '+removedAt+' reports the exact dispatched prefix',async t=>{
    const f=pointerFixture(t,'<button id="go">Go</button>'), go=f.doc.querySelector('button');
    const events=[];recordEvents(go,pointerSequence,events);
    go.addEventListener(removedAt,()=>go.remove());
    const r=await f.click('#go');
    assert.equal(r.status,'unknown_outcome');assert.equal(r.pointer?.stoppedAfter,removedAt);
    assert.deepEqual(events.map(e=>e.type),pointerSequence.slice(0,pointerSequence.indexOf(removedAt)+1));
  });
}
test('removing the iframe inside click delivers once and leaves a readable top-level after ref',async t=>{
  const f=pointerFixture(t,'<input id="top" value="still here">');
  const doc=frameForm(f.w,'child','<button id="remove">Remove</button>');f.install(doc.defaultView);
  let clicks=0;
  doc.querySelector('button').onclick=()=>{clicks++;f.doc.querySelector('iframe').remove();};
  const frames=(await f.call('snapshot')).frames;
  const scoped=await f.call('snapshot',{frame_ref:frames.find(frame=>frame.id==='child').frameRef});
  const r=await f.call('click',{ref:scoped.elements[0].ref});
  assert.equal(clicks,1);assert.equal(r.status,'observed');assert.equal(r.pointer?.stoppedAfter,undefined);
  assert.equal(r.after.scope,'all');
  const top=r.after.elements.find(e=>e.id==='top');
  assert.equal((await f.call('read',{ref:top.ref})).value,'still here');
});
test('native checkbox click toggles exactly once',async t=>{
  const f=pointerFixture(t,'<input id="box" type="checkbox">'), box=f.doc.querySelector('input');
  let clicks=0,changes=0;box.onclick=()=>clicks++;box.onchange=()=>changes++;
  await f.click('#box');assert.deepEqual([clicks,changes,box.checked],[1,1,true]);
});
for(const operation of ['check','click']) {
  test('checked goals via '+operation+' dispatch only one click and no pointer series',async t=>{
    const f=pointerFixture(t,'<input id="box" type="checkbox">'), box=f.doc.querySelector('input');
    const events=[];recordEvents(box,pointerSequence,events);
    const goal={selector:'#box',checked:true};
    const r=await f.call(operation,operation==='check'?goal:{choiceGoals:[goal]});
    assert.equal(r.verified,true);assert.deepEqual(events.map(e=>e.type),['click']);assert.equal(box.checked,true);
  });
}

test('snapshot advertises code editor and pointer click support',async t=>{
  const w=fixture('');t.after(()=>w.close());
  const {capabilities}=await w.__astraBrowserPage('snapshot');
  assert.deepEqual([capabilities.codeEditor,capabilities.pointerClick],[true,true]);
  assert.ok(capabilities.pageVersion>=19);
});

test('page helper replaces a version 19 script in the same document',async()=>{
  const w=fixture('<input id="a">');
  w.__astraBrowserPageVersion=19;
  let invalidated=false;
  const previous=w.__astraBrowserPage;
  w.__astraBrowserPage=(operation,args)=>{
    if(operation==='invalidate') invalidated=true;
    return previous(operation,args);
  };
  const source=path.join(__dirname,'../browser-control-extension/page.js');
  w.eval(fs.readFileSync(source,'utf8'));
  assert.equal(invalidated,true);
  const s=await w.__astraBrowserPage('snapshot',{scope:'editable'});
  assert.ok(s.capabilities.pageVersion>=20);
  w.close();
});

test('pointer hit uses the target shadow root and follows hosts for inside hits',async t=>{
  const f=pointerFixture(t,'<div id="host"></div>');
  const host=f.doc.querySelector('#host'), shadow=host.attachShadow({mode:'open'});
  shadow.innerHTML='<button id="deep">Go</button>';
  const button=shadow.querySelector('button');
  shadow.elementFromPoint=()=>button;
  f.doc.elementFromPoint=()=>host;
  assert.equal((await f.click('#deep')).pointer.hit,'target');
  f.doc.elementFromPoint=()=>button;
  assert.equal((await f.click('#host')).pointer.hit,'inside');
});

for(const kind of Object.keys(editorDOM)) {
  test(kind+' rejects writes through refs whose rendered text changed',async t=>{
    const f=codeFixture(t,kind);
    for(const monacoAdapter of [false,true]) {
      const ref=await f.ref();
      f.state.doc+=' changed';f.render();
      const r=await f.call('fill',{ref,text:'replacement',monacoAdapter});
      assert.equal(r.status,'stale_snapshot');
      assert.equal(r.message,'Editor content or view changed since it was observed; observe again');
      assert.equal(f.root.hasAttribute('data-astra-editor-target'),false);
      assert.deepEqual([f.state.pastes,f.state.keys.length],[0,0]);
    }
  });
}
test('after refs remember the full rendered text beyond the returned value limit',async t=>{
  const f=codeFixture(t);
  const result=await f.call('fill',{ref:await f.ref(),text:'first'});
  const ref=result.after.elements.find(e=>e.editor).ref;
  f.state.doc='x'.repeat(12000)+'A';f.render();
  assert.equal((await f.call('type',{ref,text:'second'})).status,'stale_snapshot');
  const longRef=await f.ref();
  f.state.doc='x'.repeat(12000)+'B';f.render();
  assert.equal((await f.call('fill',{ref:longRef,text:'third'})).status,'stale_snapshot');
  assert.equal(f.state.pastes,1);
});

for(const kind of Object.keys(editorDOM)) {
  test(kind+' pending paste blocks both routes until the render changes',async t=>{
    const f=codeFixture(t,kind);
    let dispatched=0;
    const hang=e=>{dispatched++;e.stopImmediatePropagation();e.preventDefault();};
    f.proxy.addEventListener('paste',hang,true);
    const r=await f.call('fill',{ref:await f.ref(),text:'later'});
    assert.equal(r.status,'observed');assert.equal(r.verified,false);
    assert.equal(r.editor.verification,'pending');assert.equal(r.editor.route,'paste');
    for(const monacoAdapter of [false,true]) {
      const blocked=await f.call('type',{ref:await f.ref(),text:'again',monacoAdapter});
      assert.equal(blocked.status,'error');
      assert.equal(blocked.message,unconfirmedMessage);
    }
    assert.equal(f.root.hasAttribute('data-astra-editor-target'),false);
    assert.equal(dispatched,1);assert.equal(f.state.keys.length,2);
    f.proxy.removeEventListener('paste',hang,true);
    f.state.doc='later';f.render();
    assert.equal((await f.call('type',{ref:await f.ref(),text:'next'})).verified,true);
    assert.equal(f.state.doc,'next');
  });
}
test('invalidation clears a pending paste guard',async t=>{
  const f=codeFixture(t);
  f.proxy.addEventListener('paste',e=>e.stopImmediatePropagation(),{capture:true,once:true});
  assert.equal((await f.call('fill',{ref:await f.ref(),text:'one'})).editor.verification,'pending');
  await f.call('invalidate');
  assert.equal((await f.call('fill',{ref:await f.ref(),text:'two'})).verified,true);
});


const unconfirmedMessage='An earlier paste into this editor has not been confirmed and may still apply, for example after a browser permission prompt is answered. Ask the user to answer or dismiss the prompt and check the editor. Writing to this editor stays blocked until it shows that paste, or until the user reloads the page or allows the tab again.';

for(const [reason,options,text] of [
  ['tabs',{},'a\tb'],['deferred',{hidden:true},'replacement'],['pending',{},'replacement'],
  ['partial',{first:2},'replacement'],['unavailable',{noNumbers:true},'replacement'],
  ['verification_failed',{expectedKey:'ctrl'},'replacement'],
]) {
  test('unconfirmed paste receipt and guard: '+reason,async t=>{
    const f=codeFixture(t,'monaco',options);
    if(reason==='pending') f.proxy.addEventListener('paste',e=>e.stopImmediatePropagation(),{capture:true,once:true});
    const receipt=await f.call('fill',{ref:await f.ref(),text});
    assert.equal(receipt.status,reason==='verification_failed'?'verification_failed':'observed');
    assert.equal(receipt.editor.verification,reason==='verification_failed'?undefined:reason);
    assert.equal(receipt.editor.pasteUnconfirmed,true);
    f.state.doc='a manual edit';f.render();
    for(const [operation,monacoAdapter] of [['fill',true],['type',false]]) {
      const ref=await f.ref();
      await f.call('read',{ref});
      const keys=f.state.keys.length, pastes=f.state.pastes;
      const blocked=await f.call(operation,{ref,text:'newer',monacoAdapter});
      assert.deepEqual({...blocked},{status:'error',message:unconfirmedMessage});
      assert.equal(f.root.hasAttribute('data-astra-editor-target'),false);
      assert.deepEqual([f.state.keys.length,f.state.pastes],[keys,pastes]);
    }
  });
}

test('unconfirmed paste with matching visible text still requires complete coverage',async t=>{
  const options={first:2};
  const f=codeFixture(t,'monaco',options);
  const first=await f.call('fill',{ref:await f.ref(),text:'replacement'});
  assert.equal(first.value,'replacement');assert.equal(first.editor.coverage,'partial');
  const blocked=await f.call('fill',{ref:await f.ref(),text:'newer',monacoAdapter:true});
  assert.deepEqual({...blocked},{status:'error',message:unconfirmedMessage});
  options.first=1;f.render();
  assert.equal((await f.call('fill',{ref:await f.ref(),text:'newer',monacoAdapter:true})).status,'adapter_required');
  assert.equal(f.state.pastes,1);
});

test('unconfirmed paste rechecks line boundaries, spaces and trailing blank lines',async t=>{
  const f=codeFixture(t);
  const expected='  first\u00a0  line  \r\nsecond\tword  \r\n\r\n';
  await f.call('fill',{ref:await f.ref(),text:expected});
  for(const wrong of ['first line\nsecond word',' first line second word',' first line\n\nsecond word']) {
    f.state.doc=wrong;f.render();
    assert.deepEqual({...await f.call('type',{ref:await f.ref(),text:'other'})},{status:'error',message:unconfirmedMessage});
  }
  f.state.doc='\tfirst\tline\nsecond\u00a0word\t';f.render();
  const next=await f.call('type',{ref:await f.ref(),text:'next'});
  assert.equal(next.verified,true);assert.equal(f.state.pastes,2);
});

test('unconfirmed paste releases on normalized equality even if the old render is unchanged',async t=>{
  const f=codeFixture(t);
  f.proxy.addEventListener('paste',e=>e.stopImmediatePropagation(),{capture:true,once:true});
  await f.call('fill',{ref:await f.ref(),text:'old  code\n'});
  const r=await f.call('fill',{ref:await f.ref(),text:'next'});
  assert.equal(r.verified,true);assert.equal(f.state.doc,'next');
});

test('paste guard control: verified writes need no confirmation',async t=>{
  const f=codeFixture(t);
  const r=await f.call('fill',{ref:await f.ref(),text:'applied'});
  assert.equal(r.verified,true);assert.equal('pasteUnconfirmed' in r.editor,false);
  f.state.doc='manual';f.render();
  assert.equal((await f.call('type',{ref:await f.ref(),text:'next'})).verified,true);
});

test('paste guard control: another editor can prepare a write while the first waits',async t=>{
  const f=codeFixture(t);
  const other=f.root.cloneNode(true);other.id='other';f.root.after(other);
  f.proxy.addEventListener('paste',e=>e.stopImmediatePropagation(),{capture:true,once:true});
  await f.call('fill',{selector:'#editor',text:'waiting'});
  const r=await f.call('fill',{selector:'#other',text:'independent',monacoAdapter:true});
  assert.equal(r.status,'adapter_required');
  assert.equal(other.hasAttribute('data-astra-editor-target'),true);
  assert.equal(f.root.hasAttribute('data-astra-editor-target'),false);
});

test('paste guard control: a landed paste still requires an up-to-date ref',async t=>{
  const f=codeFixture(t);
  f.proxy.addEventListener('paste',e=>e.stopImmediatePropagation(),{capture:true,once:true});
  const receipt=await f.call('fill',{ref:await f.ref(),text:'landed'});
  const oldRef=receipt.after.elements.find(e=>e.editor).ref;
  f.state.doc='landed';f.render();
  assert.equal((await f.call('type',{ref:oldRef,text:'next'})).status,'stale_snapshot');
  assert.equal((await f.call('type',{ref:await f.ref(),text:'next'})).verified,true);
});


test('unconfirmed paste survives a post-dispatch read failure',async t=>{
  const f=codeFixture(t);
  f.proxy.addEventListener('paste',event=>{
    event.stopImmediatePropagation();
    const line=f.root.querySelector('.view-line');
    const measure=line.getBoundingClientRect;
    line.getBoundingClientRect=()=>{line.getBoundingClientRect=measure;throw Error('render unavailable');};
  },{capture:true,once:true});
  const r=await f.call('fill',{ref:await f.ref(),text:'waiting'});
  assert.equal(r.status,'unknown_outcome');assert.equal(r.editor?.pasteUnconfirmed,true);
  assert.deepEqual({...await f.call('fill',{ref:await f.ref(),text:'another'})},{status:'error',message:unconfirmedMessage});
});


test('unconfirmed intervening paste returns a bare rejection from adapter fallback',async t=>{
  const f=codeFixture(t);
  const prep=await f.call('type',{selector:'#editor',monacoAdapter:true,text:'replacement'});
  assert.equal(prep.status,'adapter_required');
  f.proxy.addEventListener('paste',event=>event.stopImmediatePropagation(),{capture:true,once:true});
  await f.call('fill',{selector:'#editor',text:'waiting'});
  const before=[f.state.keys.length,f.state.pastes];
  const result=await f.call('editor_adapter_finish',{token:prep.token,result:{phase:'pre',reason:'api_unavailable'}});
  assert.deepEqual({...result},{status:'error',message:unconfirmedMessage});
  assert.deepEqual([f.state.keys.length,f.state.pastes],before);
  assert.equal(f.root.hasAttribute('data-astra-editor-target'),false);
});

const marker='data-astra-editor-target';
const adapterToken='0123456789abcdef0123456789abcdef';
async function modelFixture(t) {
  const w=fixture('<main><div id="root"></div></main><input id="focus">');
  t.after(()=>w.close());
  const root=w.document.querySelector('#root');
  const state={value:'old',stops:0,edits:0};
  const model={id:'fixture-model',getVersionId:()=>7,getFullModelRange:()=>({endLineNumber:1,endColumn:state.value.length+1}),
    getValue:eol=>{assert.equal(eol,1);return state.value;}};
  const editor={getDomNode:()=>root,getModel:()=>model,getOption:id=>{assert.equal(id,0);return false;},
    pushUndoStop:()=>{state.stops++;},executeEdits:(source,[edit])=>{
      assert.equal(source,'astra-browser-control');assert.equal(edit.forceMoveMarkers,true);
      assert.equal(edit.range.endColumn,state.value.length+1);
      state.value=edit.text;state.edits++;return true;
    },setSelection:s=>{state.selection={...s};},revealPosition:p=>{state.position={...p};}};
  const api={getEditors:()=>[editor],EditorOption:{readOnly:0}};
  w.monaco={editor:api};
  const {monacoAdapterWrite}=await import('../browser-control-extension/monaco-adapter.mjs');
  const write=w.eval('('+monacoAdapterWrite.toString()+')');
  root.setAttribute(marker,adapterToken);
  w.document.querySelector('input').focus();
  return {w,root,state,model,editor,api,write:(token=adapterToken,text='new',id=model.id,version=7)=>JSON.parse(JSON.stringify(write(token,text,id,version)))};
}
test('fixed adapter writes the single exact DOM match and returns only model evidence',async t=>{
  const f=await modelFixture(t);
  f.api.getEditors=()=>[{...f.editor,getDomNode:()=>f.root.parentNode},f.editor];
  assert.deepEqual(f.write(),{phase:'post',applied:true,matches:true,sameModel:true,value:'new',valueTruncated:false,cursor:{line:1,column:4}});
  assert.equal(f.root.hasAttribute(marker),false);assert.equal(f.w.document.activeElement.id,'focus');
  assert.deepEqual([f.state.stops,f.state.edits],[2,1]);
  assert.deepEqual(f.state.selection,{startLineNumber:1,startColumn:4,endLineNumber:1,endColumn:4});
  assert.deepEqual(f.state.position,{lineNumber:1,column:4});
});
for(const [reason,configure] of [
  ['ambiguous',f=>{f.api.getEditors=()=>[f.editor,f.editor];}],
  ['editor_not_found',f=>{f.api.getEditors=()=>[{...f.editor,getDomNode:()=>f.root.parentNode}];}],
  ['target_not_found',f=>f.root.removeAttribute(marker)],
  ['api_unavailable',f=>{delete f.api.getEditors;}],
  ['api_unavailable',f=>{delete f.api.EditorOption.readOnly;}],
  ['no_model',f=>{f.editor.getModel=()=>null;}],
  ['readonly',f=>{f.editor.getOption=()=>true;}],
]) {
  test('fixed adapter preflight '+reason,async t=>{
    const f=await modelFixture(t);configure(f);
    assert.deepEqual(f.write(),{phase:'pre',reason});
    assert.equal(f.root.hasAttribute(marker),false);assert.equal(f.state.edits,0);
  });
}
test('fixed adapter rejects invalid arguments before touching the DOM',async t=>{
  const f=await modelFixture(t);
  for(const [token,text] of [['bad','x'],[adapterToken.toUpperCase(),'x'],[adapterToken,4],[adapterToken,'x'.repeat(12001)],[adapterToken,'a\rb']])
    assert.deepEqual(f.write(token,text),{phase:'pre',reason:'invalid_arguments'});
  assert.equal(f.root.getAttribute(marker),adapterToken);assert.equal(f.state.edits,0);
});
for(const [method,phase] of [['pushUndoStop','pre'],['executeEdits','post']]) {
  test('fixed adapter '+method+' exception reports '+phase,async t=>{
    const f=await modelFixture(t);f.editor[method]=()=>{throw Error('x'.repeat(300));};
    assert.deepEqual(f.write(),{phase,reason:'exception',message:'x'.repeat(200)});
    assert.equal(f.root.hasAttribute(marker),false);
  });
}
test('fixed adapter readback reflects the model supplied by the page',async t=>{
  const f=await modelFixture(t);
  f.editor.executeEdits=()=>true;f.model.getValue=()=>'new';
  assert.equal(f.write().matches,true);assert.equal(f.state.value,'old');
  assert.equal(f.root.hasAttribute(marker),false);
});

async function prepareAdapter(f,operation='fill',text='new') {
  const ref=await f.ref(), focus=f.w.document.activeElement;
  const r=await f.call(operation,{ref,text,monacoAdapter:true});
  assert.equal(r.status,'adapter_required');assert.equal(r.adapter,'monaco');
  assert.match(r.token,/^[a-f0-9]{32}$/);assert.equal(r.dispatch_state,'not_dispatched');
  assert.equal(f.root.getAttribute(marker),r.token);assert.equal(f.w.document.activeElement,focus);
  assert.deepEqual([f.state.pastes,f.state.keys.length],[0,0]);
  return {ref,token:r.token};
}
const modelReceipt={phase:'post',applied:true,matches:true,sameModel:true,value:'new',valueTruncated:false,cursor:{line:1,column:4}};
for(const operation of ['fill','type']) {
  test('isolated '+operation+' reports a complete render mismatch without a paste',async t=>{
    const f=codeFixture(t);
    const {token}=await prepareAdapter(f,operation);
    const r=await f.call('editor_adapter_finish',{token,result:modelReceipt});
    assert.equal(r.status,'observed');assert.equal(r.verified,false);
    assert.equal(r.value,'new');assert.equal(r.beforeValue,'old code');assert.equal(r.valueTruncated,false);
    assert.deepEqual({...r.editor},{kind:'monaco',route:'api',verification:'render_mismatch',coverage:'complete',renderCheck:'complete'});
    assert.equal(r.after.elements.find(e=>e.editor).value,'old code');
    assert.equal(f.state.pastes,0);assert.equal(f.root.hasAttribute(marker),false);
  });
}
for(const reason of ['api_unavailable','editor_not_found','target_not_found','no_model','ambiguous','exception','readonly','invalid_arguments']) {
  test('isolated adapter finish handles pre '+reason,async t=>{
    const f=codeFixture(t);const {token}=await prepareAdapter(f);
    const result={phase:'pre',reason,...(reason==='exception'?{message:'failed'}:{})};
    const r=await f.call('editor_adapter_finish',{token,result});
    assert.equal(f.root.hasAttribute(marker),false);
    if(['readonly','invalid_arguments'].includes(reason)) {
      assert.equal(r.status,'error');assert.equal(f.state.pastes,0);
      if(reason==='readonly') assert.equal(r.message,'Target is readonly');
    } else {
      assert.equal(r.verified,true);assert.equal(r.editor.route,'paste');
      assert.deepEqual({...r.editor.adapter},{reason});assert.equal(f.state.pastes,1);
    }
  });
}
for(const field of ['applied','matches','sameModel']) {
  test('isolated adapter post '+field+' false never retries',async t=>{
    const f=codeFixture(t);const {token}=await prepareAdapter(f);
    const r=await f.call('editor_adapter_finish',{token,result:{...modelReceipt,[field]:false,value:'readback'}});
    assert.equal(r.status,'verification_failed');assert.equal(r.verified,false);
    assert.equal(r.editor.route,'api');assert.equal(r.editor.verification,'model_mismatch');assert.equal(r.value,'readback');
    assert.equal(f.root.hasAttribute(marker),false);assert.equal(f.state.pastes,0);
  });
}
test('isolated adapter loses no marker and never pastes after missing or malformed results',async t=>{
  for(const result of [null,{}, {phase:'post',reason:'exception',message:'lost'}, {phase:'post',applied:true},
    {phase:'pre'}, {phase:'pre',reason:'unexpected'}, {...modelReceipt,matches:'true'}]) {
    const f=codeFixture(t);const {token}=await prepareAdapter(f);
    const r=await f.call('editor_adapter_finish',{token,result});
    assert.equal(r.status,'unknown_outcome');assert.equal(f.state.pastes,0);assert.equal(f.root.hasAttribute(marker),false);
  }
});
for(const change of ['token','invalidate']) {
  test('isolated adapter '+change+' preserves pre versus uncertain post',async t=>{
    for(const pre of [true,false]) {
      const f=codeFixture(t);let {token}=await prepareAdapter(f);
      if(change==='token') token='0'.repeat(32);
      else {await f.call('invalidate');assert.equal(f.root.hasAttribute(marker),false);}
      const r=await f.call('editor_adapter_finish',{token,result:pre?{phase:'pre',reason:'api_unavailable'}:modelReceipt});
      assert.equal(r.status,pre?'error':'unknown_outcome');assert.equal(f.root.hasAttribute(marker),false);assert.equal(f.state.pastes,0);
    }
  });
}
test('isolated adapter fallback rechecks the original target before any input',async t=>{
  for(const change of ['ref','hidden','disabled','readonly','render','clipboard','replacement']) {
    const f=codeFixture(t);const {token}=await prepareAdapter(f);
    if(change==='ref') await f.ref();
    if(change==='hidden') f.root.hidden=true;
    if(change==='disabled') f.root.setAttribute('inert','');
    if(change==='readonly') f.proxy.readOnly=true;
    if(change==='render') {f.state.doc='edited';f.render();}
    if(change==='clipboard') f.w.DataTransfer=undefined;
    if(change==='replacement') f.root.replaceWith(f.root.cloneNode(true));
    const r=await f.call('editor_adapter_finish',{token,result:{phase:'pre',reason:'api_unavailable'}});
    assert.equal(r.status,['ref','render','replacement'].includes(change)?'stale_snapshot':'error',change);
    assert.equal(f.root.hasAttribute(marker),false);assert.equal(f.state.pastes,0);
  }
});
test('isolated adapter recognizes EditContext and keeps iframe writes on paste',async t=>{
  const f=codeFixture(t);f.proxy.outerHTML='<div class="native-edit-context" role="textbox" aria-label="EditContext"></div>';
  const entry=(await f.call('snapshot',{scope:'editable'})).elements[0];
  assert.equal(entry.editor?.kind,'monaco');assert.equal(entry.name,'EditContext');
  const r=await f.call('fill',{ref:entry.ref,text:'new',monacoAdapter:true});
  assert.equal(r.status,'adapter_required');await f.call('invalidate');
  const other=codeFixture(t);
  const doc=frameForm(other.w,'child','');
  Object.defineProperty(doc.defaultView.navigator,'platform',{value:'MacIntel'});
  doc.defaultView.DataTransfer=other.w.DataTransfer;doc.defaultView.ClipboardEvent=other.w.ClipboardEvent;
  doc.body.append(doc.adoptNode(other.root));
  const pasted=await other.call('fill',{ref:await other.ref(),text:'iframe',monacoAdapter:true});
  assert.equal(pasted.verified,true);assert.equal(pasted.editor.route,'paste');assert.equal(other.state.pastes,1);
});

test('queued adapter finish retains its pre or post boundary across invalidation',async t=>{
  for(const result of [{phase:'pre',reason:'api_unavailable'},modelReceipt]) {
    const f=codeFixture(t);const {token}=await prepareAdapter(f);
    const finish=f.call('editor_adapter_finish',{token,result});
    await f.call('invalidate');
    assert.equal((await finish).status,result.phase==='pre'?'error':'unknown_outcome');
    assert.equal(f.root.hasAttribute(marker),false);assert.equal(f.state.pastes,0);
  }
});
test('adapter fallback from a CSS target also respects an intervening pending paste',async t=>{
  const f=codeFixture(t);
  const prepared=await f.call('fill',{selector:'#proxy',monacoAdapter:true,text:'prepared'});
  assert.equal(prepared.status,'adapter_required');
  const second=await f.call('fill',{selector:'#editor',monacoAdapter:true,text:'another'});
  assert.equal(second.status,'error');assert.equal(f.root.getAttribute(marker),prepared.token);
  f.proxy.addEventListener('paste',e=>e.stopImmediatePropagation(),{capture:true,once:true});
  const intervening=await f.call('fill',{selector:'#editor',text:'possible late write'});
  assert.equal(intervening.editor.verification,'pending');
  const r=await f.call('editor_adapter_finish',{token:prepared.token,result:{phase:'pre',reason:'api_unavailable'}});
  assert.equal(r.status,'error');assert.match(r.message,/earlier paste/);
  assert.equal(f.state.keys.length,2);assert.equal(f.root.hasAttribute(marker),false);
});

test('snapshot advertises the fixed Monaco adapter capability',async t=>{
  const w=fixture('');t.after(()=>w.close());
  assert.equal((await w.__astraBrowserPage('snapshot')).capabilities.monacoAdapter,true);
});

test('fixed adapter leaves no global or event listener in the page',async t=>{
  const f=await modelFixture(t);
  const proto=f.w.EventTarget.prototype, listen=proto.addEventListener;
  const installed=[];
  proto.addEventListener=function(name,...args){installed.push(name);return listen.call(this,name,...args);};
  const globals=Reflect.ownKeys(f.w);
  try {
    const r=f.write();assert.equal(r.phase,'post');
    assert.deepEqual(Reflect.ownKeys(f.w),globals);assert.deepEqual(installed,[]);
    assert.equal(f.root.hasAttribute(marker),false);
  } finally {proto.addEventListener=listen;}
});

const observeAttr='data-astra-editor-observe';
async function observationFixture(t) {
  const f=await modelFixture(t);
  const {monacoAdapterObserve}=await import('../browser-control-extension/monaco-adapter.mjs');
  assert.equal(typeof monacoAdapterObserve,'function');
  const observe=f.w.eval('('+monacoAdapterObserve.toString()+')');
  return {...f,observe:tokens=>JSON.parse(JSON.stringify(observe(tokens)))};
}

test('observed long model ID permits the same version and refuses a changed version',async t=>{
  const f=await observationFixture(t);
  f.model.id='long-model'.repeat(25);
  assert.equal(f.model.id.length,250);
  f.root.setAttribute(observeAttr,adapterToken);
  const {observations:[observed]}=f.observe([adapterToken]);
  assert.deepEqual(observed,{token:adapterToken,modelId:f.model.id.slice(0,200),versionId:7});
  const receipt=f.write(adapterToken,'replacement',observed.modelId,observed.versionId);
  assert.equal(receipt.phase,'post');assert.equal(receipt.applied,true);assert.equal(receipt.matches,true);
  assert.deepEqual([f.state.value,f.state.edits,f.state.stops],['replacement',1,2]);
  f.root.setAttribute(marker,adapterToken);
  f.model.getVersionId=()=>8;
  assert.deepEqual(f.write(adapterToken,'unwanted',observed.modelId,observed.versionId),{phase:'pre',reason:'stale_model'});
  assert.deepEqual([f.state.value,f.state.edits,f.state.stops],['replacement',1,2]);
});

test('model observation is ordered and returns only identity and version',async t=>{
  const f=await observationFixture(t), other='a'.repeat(32);
  f.root.setAttribute(observeAttr,adapterToken);
  f.model.id='x'.repeat(201);
  f.model.getValue=()=>assert.fail('model contents must not be read');
  const focus=f.w.document.activeElement;
  assert.deepEqual(f.observe([other,adapterToken]),{observations:[
    {token:other,reason:'target_not_found'},{token:adapterToken,modelId:'x'.repeat(200),versionId:7},
  ]});
  assert.equal(f.root.hasAttribute(observeAttr),false);assert.equal(f.w.document.activeElement,focus);
  assert.deepEqual([f.state.stops,f.state.edits],[0,0]);
});
test('model observation rejects invalid batches before touching markers',async t=>{
  const f=await observationFixture(t);
  f.root.setAttribute(observeAttr,adapterToken);
  for(const tokens of [undefined,[],[adapterToken,adapterToken],['A'.repeat(32)],['1'.repeat(33)],Array.from({length:21},(_,i)=>i.toString(16).padStart(32,'0'))]) {
    assert.deepEqual(f.observe(tokens),{reason:'invalid_arguments'});
    assert.equal(f.root.getAttribute(observeAttr),adapterToken);
  }
});
for(const [reason,setup] of [
  ['api_unavailable',f=>{delete f.w.monaco;}],
  ['editor_not_found',f=>{f.editor.getDomNode=()=>f.root.parentNode;}],
  ['ambiguous',f=>{f.api.getEditors=()=>[f.editor,f.editor];}],
  ['no_model',f=>{f.editor.getModel=()=>null;}],
  ['invalid_model',f=>{f.model.getVersionId=()=>Number.MAX_SAFE_INTEGER+1;}],
  ['exception',f=>{f.api.getEditors=()=>{throw Error('x'.repeat(300));};}],
]) test('model observation removes marker before reporting '+reason,async t=>{
  const f=await observationFixture(t);
  f.root.setAttribute(observeAttr,adapterToken);setup(f);
  const expected=reason==='exception'?{reason,message:'x'.repeat(200)}:{observations:[{token:adapterToken,reason}]};
  assert.deepEqual(f.observe([adapterToken]),expected);
  assert.equal(f.root.hasAttribute(observeAttr),false);
});
for(const [title,id,version,reason] of [
  ['missing observation',null,null,'no_observation'],['changed identity','another-model',7,'stale_model'],
  ['changed version','fixture-model',8,'stale_model'],
  ['half-null id',null,7,'invalid_arguments'],['half-null version','fixture-model',null,'invalid_arguments'],
  ['empty id','',7,'invalid_arguments'],['oversized id','x'.repeat(201),7,'invalid_arguments'],
  ['zero version','fixture-model',0,'invalid_arguments'],['fractional version','fixture-model',1.5,'invalid_arguments'],
]) test('model version write refuses '+title+' before undo or edit',async t=>{
  const f=await modelFixture(t);
  assert.deepEqual(f.write(adapterToken,'new',id,version),{phase:'pre',reason});
  assert.deepEqual([f.state.stops,f.state.edits],[0,0]);
});
test('model version control still reports unavailable API before a missing observation',async t=>{
  const f=await modelFixture(t); delete f.api.getEditors;
  assert.deepEqual(f.write(adapterToken,'new',null,null),{phase:'pre',reason:'api_unavailable'});
});

test('model observation snapshot marks only the first twenty top document Monaco roots',async t=>{
  const f=codeFixture(t);
  const copy=()=>f.root.cloneNode(true), doc=f.w.document;
  const cm=doc.createElement('div');cm.className='CodeMirror';cm.innerHTML='<textarea></textarea>';doc.body.append(cm);
  const inner=frameForm(f.w,'inside','');const framed=inner.adoptNode(copy());inner.body.append(framed);
  for(let i=0;i<21;i++)doc.body.append(copy());
  const plain=await f.call('snapshot',{scope:'editable'});
  assert.equal(plain.editorObserve,undefined);
  assert.equal(doc.querySelectorAll('['+observeAttr+']').length,0);
  const s=await f.call('snapshot',{scope:'editable',monacoObserve:true});
  assert.equal(s.editorObserve.length,20);assert.equal(new Set(s.editorObserve).size,20);
  const marked=[...doc.querySelectorAll('['+observeAttr+']')];
  assert.equal(marked.length,20);
  for(const el of marked){assert.ok(el.matches('.monaco-editor'));assert.ok(s.editorObserve.includes(el.getAttribute(observeAttr)));}
  assert.equal(framed.hasAttribute(observeAttr),false);assert.equal(cm.hasAttribute(observeAttr),false);
  for(const token of s.editorObserve)assert.match(token,/^[0-9a-f]{32}$/);
  await f.call('snapshot');assert.equal(doc.querySelectorAll('['+observeAttr+']').length,0);
});
test('model observation finish binds validated data to the current ref and removes marks',async t=>{
  const f=codeFixture(t), s=await f.call('snapshot',{monacoObserve:true});
  const token=s.editorObserve[0], ref=s.elements.find(e=>e.editor).ref;
  assert.equal(f.root.getAttribute(observeAttr),token);
  assert.equal((await f.call('editor_observe_finish',{observations:[{token,modelId:'m',versionId:2}]})).status,'observed');
  assert.equal(f.root.hasAttribute(observeAttr),false);
  const prep=await f.call('fill',{ref,text:'new',monacoAdapter:true});
  assert.deepEqual({...prep.expected},{modelId:'m',versionId:2});
});
test('model observation finish ignores malformed and retired observations without binding them',async t=>{
  const f=codeFixture(t);
  for(const data of [{modelId:'',versionId:2},{modelId:'m',versionId:0},{modelId:'m',versionId:1,more:true},
    {modelId:'m',versionId:3,reason:'no_model'},{modelId:'m'.repeat(201),versionId:3}]) {
    const s=await f.call('snapshot',{monacoObserve:true}), token=s.editorObserve[0];
    await f.call('editor_observe_finish',{observations:[{token,...data}]});
    const ref=s.elements.find(e=>e.editor).ref;
    const prep=await f.call('fill',{ref,text:'new',monacoAdapter:true});
    assert.equal(prep.expected,null);assert.equal(f.root.hasAttribute(observeAttr),false);
    await f.call('invalidate');
  }
  const old=await f.call('snapshot',{monacoObserve:true});
  await f.call('invalidate');assert.equal(f.root.hasAttribute(observeAttr),false);
  const s=await f.call('snapshot',{monacoObserve:true});
  await f.call('editor_observe_finish',{observations:[{token:old.editorObserve[0],modelId:'old',versionId:9}]});
  const prep=await f.call('fill',{ref:s.elements.find(e=>e.editor).ref,text:'new',monacoAdapter:true});
  assert.equal(prep.expected,null);assert.equal(f.root.hasAttribute(observeAttr),false);
});
test('model observation after snapshot follows this operation flag',async t=>{
  const f=codeFixture(t);
  const a=await f.call('fill',{ref:await f.ref(),text:'one',monacoObserve:true});
  assert.equal(a.after.editorObserve.length,1);assert.equal(f.root.getAttribute(observeAttr),a.after.editorObserve[0]);
  const b=await f.call('fill',{ref:a.after.elements.find(e=>e.editor).ref,text:'two'});
  assert.equal(b.after.editorObserve,undefined);assert.equal(f.root.hasAttribute(observeAttr),false);
});
for(const [operation,reasons] of [
  ['fill',['target_not_found','api_unavailable','editor_not_found','ambiguous','no_model','exception']],
  ['type',['api_unavailable']],
]) for(const reason of reasons) {
  test('observed model '+operation+' refuses paste fallback for '+reason,async t=>{
    const f=codeFixture(t);
    const snapshot=await f.call('snapshot',{scope:'editable',monacoObserve:true});
    const binding={modelId:'original-model',versionId:4};
    await f.call('editor_observe_finish',{observations:[{token:snapshot.editorObserve[0],...binding}]});
    const ref=snapshot.elements.find(item=>item.editor).ref;
    const prep=await f.call(operation,{ref,text:'replacement',monacoAdapter:true});
    assert.equal(prep.status,'adapter_required');assert.deepEqual({...prep.expected},binding);
    const result={phase:'pre',reason};
    if(reason==='exception') result.message='private page exception';
    const receipt=await f.call('editor_adapter_finish',{token:prep.token,result});
    assert.deepEqual(JSON.parse(JSON.stringify(receipt)),{
      status:'stale_snapshot',message:'Editor could not be checked against its observed model; observe again',
      editor:{kind:'monaco',adapter:{reason}},
    });
    assert.deepEqual([f.state.doc,f.state.pastes,f.state.keys.length],['old code',0,0]);
    assert.equal(f.root.hasAttribute(marker),false);
  });
}

for(const reason of ['stale_model','no_observation']) test('model version finish refuses '+reason+' without input',async t=>{
  const f=codeFixture(t),{token}=await prepareAdapter(f);
  const r=await f.call('editor_adapter_finish',{token,result:{phase:'pre',reason}});
  assert.equal(r.status,'stale_snapshot');assert.equal(r.message,'Editor model changed since it was observed; observe again');
  assert.deepEqual([f.state.pastes,f.state.keys.length],[0,0]);assert.equal(f.root.hasAttribute(marker),false);
});

for (const [label,operation,text,options,renderCheck] of [
  ['complete fill','fill','new',{},'complete'],
  ['complete type','type','new',{},'complete'],
  ['hidden takes precedence over tabs','fill','\tnew',{hidden:true},'deferred'],
  ['tabs','fill','\tnew',{},'tabs'],
  ['partial','fill','new',{first:2},'partial'],
  ['unavailable','fill','new',{noNumbers:true},'unavailable'],
]) {
  test('adapter rendered check '+label,async t=>{
    const f=codeFixture(t,'monaco',options);
    const {token}=await prepareAdapter(f,operation,text);
    const model={id:'fixture-model',getVersionId:()=>1,getValue:()=>f.state.doc,
      getFullModelRange:()=>({endLineNumber:1,endColumn:f.state.doc.length+1})};
    const editor={getDomNode:()=>f.root,getModel:()=>model,getOption:()=>false,
      pushUndoStop(){}, setSelection(){}, revealPosition(){},
      executeEdits(_source,[edit]){
        f.state.doc=edit.text;
        if(!options.hidden) f.w.requestAnimationFrame(()=>f.render());
        return true;
      }};
    f.w.monaco={editor:{getEditors:()=>[editor],EditorOption:{readOnly:0}}};
    const {monacoAdapterWrite}=await import('../browser-control-extension/monaco-adapter.mjs');
    const result=f.w.eval('('+monacoAdapterWrite.toString()+')')(token,text,model.id,1);
    const receipt=await f.call('editor_adapter_finish',{token,result});
    assert.equal(receipt.status,operation==='fill'?'verified':'observed');
    assert.equal(receipt.verified,true);
    assert.equal(receipt.editor.route,'api');
    assert.equal(receipt.editor.verification,'model');
    assert.equal(receipt.editor.renderCheck,renderCheck);
    assert.equal(receipt.value,text);
    assert.equal(f.state.pastes,0);
  });
}

test('snapshot advertises model observation capability',async t=>{
  const w=fixture('');t.after(()=>w.close());
  assert.equal((await w.__astraBrowserPage('snapshot')).capabilities.monacoObserve,true);
});

for (const applied of [true,false]) {
  test('adapter post loses a removed editor after applied='+applied,async t=>{
    const f=codeFixture(t);
    const {token}=await prepareAdapter(f);
    f.root.remove();
    const receipt=await f.call('editor_adapter_finish',{token,result:{...modelReceipt,applied}});
    assert.deepEqual({...receipt},{status:'unknown_outcome',dispatch_state:'unknown',repeat_input:false});
    assert.equal(f.state.pastes,0);
  });
}

test('adapter post loses an expired ref even if its original editor remains connected',async t=>{
  const f=codeFixture(t);
  const {ref,token}=await prepareAdapter(f);
  const freshRef=await f.ref();
  assert.notEqual(freshRef,ref);
  assert.equal(f.root.isConnected,true);
  const receipt=await f.call('editor_adapter_finish',{token,result:modelReceipt});
  assert.deepEqual({...receipt},{status:'unknown_outcome',dispatch_state:'unknown',repeat_input:false});
  assert.equal(f.state.pastes,0);
});
