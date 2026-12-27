import test from 'node:test';
import assert from 'node:assert/strict';
import { refusalText } from '../src/refusal.js';

test('a refused call shows what the main process said, without the words Electron adds', () => {
  assert.equal(refusalText('astra:send', new Error("Error invoking remote method 'astra:send': Error: 还没有连接模型，连接后再发送。")), '还没有连接模型，连接后再发送。');
  assert.equal(refusalText('astra:send', new Error("Error invoking remote method 'astra:send': TypeError: bad value")), 'TypeError: bad value');
  assert.equal(refusalText('astra:send', new Error('Error: kept as it came')), 'Error: kept as it came');
  assert.equal(refusalText('astra:send', 'plain'), 'plain');
});
