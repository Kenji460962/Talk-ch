// Keep the HTTP-confirmed cursor independent of WebSocket delivery.
(function (root, factory) {
    const create = factory();
    if (typeof module === 'object' && module.exports) module.exports = create;
    else root.createReplySync = create;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
    return function createReplySync(options) {
        let cursor = options.initialCursor;
        let running = false, requested = false, stopped = false, timer = null;
        let failures = 0;
        const cancel = options.cancel || clearTimeout;
        const schedule = options.schedule || setTimeout;
        const random = options.random || Math.random;

        function later(delay) {
            if (timer !== null) cancel(timer);
            if (!stopped) timer = schedule(request, delay);
        }
        async function request() {
            if (stopped) return;
            if (running) { requested = true; return; }
            if (timer !== null) { cancel(timer); timer = null; }
            running = true;
            let delay = 60000 + random() * 30000;
            try {
                for (let page = 0; page < 5; page++) {
                    const data = await options.fetchPage(cursor);
                    if (stopped) return;
                    if (!data || !data.success || !Array.isArray(data.replies)) {
                        throw new Error('Invalid reply page');
                    }
                    let previous = cursor;
                    for (const reply of data.replies) {
                        if (!Number.isSafeInteger(reply.id) || reply.id <= previous) {
                            throw new Error('Invalid reply order');
                        }
                        options.apply(reply);
                        cursor = previous = reply.id;
                    }
                    if (data.next_after_id == null) break;
                    if (data.next_after_id !== cursor || !data.replies.length) {
                        throw new Error('Invalid next cursor');
                    }
                    if (page === 4) delay = 1500 + random() * 1000;
                }
                failures = 0;
            } catch (error) {
                failures++;
                delay = Math.min(30000, 1500 * Math.pow(2, Math.min(failures - 1, 5))) + random() * 1000;
                if (error && error.permanent) delay = null;
            } finally {
                running = false;
                if (requested) { requested = false; later(0); }
                else if (delay !== null) later(delay);
            }
        }
        function stop() {
            stopped = true;
            if (timer !== null) cancel(timer);
            timer = null;
        }
        return { request, stop };
    };
});
