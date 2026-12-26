import { test } from 'node:test';
import assert from 'node:assert/strict';
import { messageOffsets, windowRange } from '../src/renderer/message-window.js';
import { sessionTitle, sidebarGroups } from '../src/renderer/sidebar.js';
import { initialSession } from '@astra/ui-core/session-state';

test('large message windows remain bounded and cover scroll targets including both ends', () => {
 const messages=Array.from({length:50000},(_,i)=>({id:String(i),content:'x'.repeat(i%5*100)}));
 const offsets=messageOffsets(messages,new Map([['4',1200]]));
 assert.equal(offsets[5]-offsets[4],1200);
 for (const i of [0,4,15000,49999]) {
  const range=windowRange(offsets,offsets[i],800);
  assert.ok(range.start<=i && range.end>i); assert.ok(range.end-range.start<=100);
 }
 assert.deepEqual(windowRange([0],0,800),{start:0,end:0});
});
test('prepended pages preserve measured sizes by stable id', () => {
 const sizes=new Map([['old',900]]);
 const old=messageOffsets([{id:'old',content:'text'}],sizes);
 const next=messageOffsets([{id:'earlier',content:'other'},{id:'old',content:'text'}],sizes);
 assert.equal(next[2]-next[1],old[1]);
});
test('sidebar deduplicates pinned/live/history while retaining disconnected sessions and search', () => {
 const entries=[{name:'one',mode:'work',modified:2},{name:'two',mode:'work',modified:1}];
 const states=[{...initialSession('id','/tmp'),session:'one',isDraft:false,status:'ready' as const}, {...initialSession('other','/tmp'),session:'other',isDraft:false,status:'disconnected' as const}];
 const groups=sidebarGroups(entries,states,{titles:{'work:one':'First'},pinned:['work:one']},'');
 assert.equal(groups.pinned.length,1); assert.deepEqual(groups.open.map(x=>x.name),['other']);
 assert.deepEqual(groups.recent.flatMap(x=>x.entries.map(e=>e.name)),['two']);
 assert.equal(groups.all.length,3);
 assert.equal(sidebarGroups(entries,states,{titles:{'work:one':'First'},pinned:[]},'first').all.length,1);
});
test('an untitled conversation shows the local time it began, whichever client named it', () => {
 const title=(name:string)=>sessionTitle({name,mode:'work',modified:0},{});
 // The window writes the UTC time of a local moment; the terminal writes the local time itself.
 const began=new Date(2026,8,21,23,10,59);
 assert.equal(title(`session_${began.toISOString().replace(/[^0-9]/g,'').slice(0,14)}_abcd`),'09/21 23:10 的对话');
 assert.equal(title('session_20260921_231059_4242'),'09/21 23:10 的对话');
 assert.equal(title('notes'),'notes');
});
test('the personal thread is never listed among the sessions: it has its own place', () => {
 const entries=[{name:'personal',mode:'work',modified:3},{name:'personal',mode:'writing',modified:2},{name:'one',mode:'work',modified:1}];
 const states=[{...initialSession('host','/tmp'),session:'personal',isDraft:false,status:'ready' as const,personal:true}];
 const groups=sidebarGroups(entries,states,{titles:{},pinned:['work:personal']},'');
 assert.deepEqual(groups.all.map(e=>`${e.mode}:${e.name}`),['writing:personal','work:one']);
 assert.equal(groups.open.length,0); assert.equal(groups.pinned.length,0);
});
