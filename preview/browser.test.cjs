const test = require('node:test');
const assert = require('node:assert/strict');
const {valid} = require('./browser.cjs');
test('the preview accepts only viewport-limited controls', () => {
  const size = {width: 390, height: 844};
  for (const step of [{action:'open',viewport:'mobile'}, {action:'snapshot'}, {action:'open',viewport:'desktop',renderer:'canvas'},
    {action:'manual',hero:'myth-dragon'},
    {action:'click',x:389,y:843}, {action:'wait',ms:100}, {action:'reload'}, {action:'finish'}])
    assert.equal(valid(step, size), true);
  for (const step of [{action:'open',viewport:'mobile',url:'https://example.invalid'},
    {action:'click',x:390,y:0}, {action:'click',x:-1,y:0}, {action:'click',x:0,y:844},
    {action:'manual',hero:'../../admin'}, {action:'manual',hero:'myth-dragon',url:'https://example.invalid'},
    {action:'open',viewport:'desktop',renderer:'unsafe'}, {action:'wait',ms:60000}, {action:'eval'}, {action:'finish',path:'/tmp/file'}])
    assert.equal(valid(step, size), false);
});
test('the preview rejects incomplete manual controls', () => {
  for (const step of [{action:'manual'}, {action:'manual',hero:'x/y'}, {action:'manual',hero:'x'.repeat(101)}])
    assert.equal(valid(step, {width:390,height:844}), false);
});
