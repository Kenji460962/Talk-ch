const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const template = fs.readFileSync(path.join(__dirname, '..', 'templates', 'thread.html'), 'utf8');

test('delegated anchor click routes to scrollToPost', () => {
    const code = template.slice(template.indexOf('    // 引用リンクは初期表示'),
        template.indexOf('    // ジャンプしたレスを目立たせる'));
    let handler, selected, prevented = false;
    vm.runInNewContext(code, {
        document: { addEventListener: (_, fn) => handler = fn },
        scrollToPost: n => selected = n
    });
    handler({ target: { closest: () => ({ getAttribute: () => '#post-42' }) },
        button: 0, preventDefault: () => prevented = true });
    assert.equal(selected, 42);
    assert.equal(prevented, true);
});

test('reply lookup distinguishes missing, HTTP and network errors', async () => {
    const code = template.slice(template.indexOf('    function schedule()'),
        template.indexOf('    var sheet = null;'));
    const window = {};
    let response = { ok: true, json: async () => ({ success: true, replies: [{ post_num: 42 }] }) };
    vm.runInNewContext(code, {
        window, threadId: 1, cache: new Map(), pending: new Map(), timer: null,
        setTimeout, fetch: async () => { if (response instanceof Error) throw response; return response; }
    });
    assert.equal((await window.fetchReplyByNum(42)).post_num, 42);
    assert.equal(await window.fetchReplyByNum(43), null);
    for (const status of [403, 429, 500]) {
        response = { ok: false, status };
        await assert.rejects(window.fetchReplyByNum(44), e => e.status === status);
    }
    response = new Error('offline');
    await assert.rejects(window.fetchReplyByNum(45), /offline/);
});
