import assert from 'node:assert/strict';
import test from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { Question } from '../src/renderer/controls.js';

test('pending question remains answerable while work continues',()=>{
  const html=renderToStaticMarkup(React.createElement(Question,{event:{type:'user_question_request',request_id:'q',state:'pending',mode:'timed',questions:[{id:'language',question:'中文还是英文？'}]},send:async()=>{}}));
  assert.match(html,/工作继续进行/);
  assert.match(html,/发送答复/);
  assert.match(html,/中文还是英文/);
});

test('a project move is never preselected and shows distinct full paths on the shared desktop and phone card', () => {
  const html = renderToStaticMarkup(React.createElement(Question, { event: {
    type: 'user_question_request', request_id: 'q', mode: 'blocking', move_id: 'move', from_workspace: '/home/current',
    questions: [{id:'place',question:'去哪？',multi_select:false,options:[
      {label:'A',move_to:'/one/same'}, {label:'B',move_to:'/two/same'}, {label:'C'}]}],
  }, send: async () => {} }));
  for (const text of ['/home/current','/one/same','/two/same','移动到','留在当前项目','保留历史','下一次消息']) assert.ok(html.includes(text), text);
  assert.doesNotMatch(html, /checked/);
});
