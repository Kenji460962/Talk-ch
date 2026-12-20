const test = require('node:test');
const assert = require('node:assert/strict');
const createReplySync = require('../static/reply_sync.js');

function harness(fetchPage) {
    const applied = [], timers = [];
    const sync = createReplySync({
        initialCursor: 10, fetchPage, apply: r => applied.push(r.id),
        schedule: (fn, delay) => { const t = {fn, delay}; timers.push(t); return t; },
        cancel: t => { t.cancelled = true; }, random: () => 0
    });
    return { sync, applied, timers };
}

test('pages advance using HTTP IDs even when live messages arrive ahead', async () => {
    const calls = [];
    const h = harness(async cursor => {
        calls.push(cursor);
        if (cursor === 10) return {success: true, replies: [{id: 11}, {id: 20}], next_after_id: 20};
        return {success: true, replies: [{id: 30}], next_after_id: null};
    });
    await h.sync.request();
    assert.deepEqual(calls, [10, 20]);
    assert.deepEqual(h.applied, [11, 20, 30]);
    await h.sync.request();
    assert.deepEqual(calls, [10, 20, 30]);
    h.sync.stop();
});

test('failed page retries from the last applied ID', async () => {
    const calls = [];
    let fail = true;
    const h = harness(async cursor => {
        calls.push(cursor);
        if (cursor === 10) return {success: true, replies: [{id: 12}], next_after_id: 12};
        if (fail) { fail = false; throw Error('offline'); }
        return {success: true, replies: [{id: 15}], next_after_id: null};
    });
    await h.sync.request();
    await h.timers.at(-1).fn();
    assert.deepEqual(calls, [10, 12, 12]);
    assert.deepEqual(h.applied, [12, 15]);
    h.sync.stop();
});

test('reconnect while a request is in flight schedules another pass', async () => {
    let resolve;
    const first = new Promise(r => { resolve = r; });
    let count = 0;
    const h = harness(async () => ++count === 1 ? first : {success: true, replies: []});
    const pending = h.sync.request();
    await h.sync.request();
    resolve({success: true, replies: [{id: 11}]});
    await pending;
    assert.equal(h.timers.at(-1).delay, 0);
    await h.timers.at(-1).fn();
    assert.equal(count, 2);
    h.sync.stop();
});

test('stop ignores an in-flight response', async () => {
    let resolve;
    const h = harness(() => new Promise(r => { resolve = r; }));
    const pending = h.sync.request();
    h.sync.stop();
    resolve({success: true, replies: [{id: 11}]});
    await pending;
    assert.deepEqual(h.applied, []);
    assert.equal(h.timers.length, 0);
});
