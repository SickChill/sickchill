import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import {JSDOM} from 'jsdom';
import test from 'ava';

const pageHomeSource = fs.readFileSync(path.join('sickchill', 'gui', 'slick', 'js', 'page-home.js'), 'utf8');

function installRestartDom(document) {
    document.body.innerHTML = `
        <div id="shut_down_message">
            <span id="shut_down_loading"></span>
            <span id="shut_down_success" style="display: none;"></span>
        </div>
        <div id="restart_message" style="display: none;">
            <span id="restart_loading"></span>
            <span id="restart_success" style="display: none;"></span>
            <span id="restart_failure" style="display: none;"></span>
        </div>
        <div id="refresh_message" style="display: none;"></div>
        <div id="restart_fail_message" style="display: none;"></div>
    `;
}

function isVisible(document, id) {
    return document.querySelector(`#${id}`).style.display !== 'none';
}

function installJqueryMock(document, posts) {
    const jquery = selector => {
        const element = document.querySelector(selector);
        return {
            show() {
                element.style.display = '';
                return this;
            },
            hide() {
                element.style.display = 'none';
                return this;
            },
        };
    };

    jquery.post = (url, success) => {
        const request = {
            fail(handler) {
                request.onFail = handler;
                return request;
            },
        };
        posts.push({
            url,
            succeed(data) {
                success(data);
            },
            fail() {
                request.onFail();
            },
        });
        return request;
    };

    return jquery;
}

function installFakeClock(sandbox) {
    let now = 0;
    let nextId = 1;
    const timers = new Map();

    sandbox.setTimeout = (callback, delay = 0) => {
        const id = nextId;
        nextId += 1;
        timers.set(id, {
            callback,
            delay,
            due: now + delay,
            interval: false,
        });
        return id;
    };

    sandbox.setInterval = (callback, delay = 0) => {
        const id = nextId;
        nextId += 1;
        timers.set(id, {
            callback,
            delay,
            due: now + delay,
            interval: true,
        });
        return id;
    };

    const clear = id => {
        timers.delete(id);
    };

    sandbox.clearTimeout = clear;
    sandbox.clearInterval = clear;

    return {
        tick(ms) {
            const end = now + ms;
            while (true) {
                let next;
                for (const [id, timer] of timers) {
                    if (timer.due <= end && (next === undefined || timer.due < next.timer.due)) {
                        next = {id, timer};
                    }
                }

                if (next === undefined) {
                    break;
                }

                now = next.timer.due;
                if (next.timer.interval) {
                    next.timer.due = now + next.timer.delay;
                } else {
                    timers.delete(next.id);
                }

                next.timer.callback();
            }

            now = end;
        },
    };
}

function createHarness() {
    const posts = [];
    const redirects = [];
    const dom = new JSDOM('<!doctype html><html><body></body></html>', {
        url: 'http://localhost:8081/home/restart/?pid=11',
    });
    const {window} = dom;
    installRestartDom(window.document);
    const jquery = installJqueryMock(window.document, posts);
    const pageWindow = {
        SICKCHILL: {},
        location: {
            href: window.location.href,
            replace(url) {
                redirects.push(url);
                this.href = url;
            },
        },
    };
    const sandbox = {
        window: pageWindow,
        document: window.document,
        $: jquery,
        jQuery: jquery,
        console,
    };
    vm.createContext(sandbox);
    const clock = installFakeClock(sandbox);
    vm.runInContext(`
        const scPID = '11';
        const scRoot = '';
        const scDefaultPage = 'schedule';
        ${pageHomeSource}
    `, sandbox);

    return {
        posts,
        redirects,
        clock,
        document: window.document,
        home: pageWindow.SICKCHILL.home,
    };
}

test('restart succeeds after the server goes down and returns with the same pid', t => {
    const {posts, clock, home, document, redirects} = createHarness();
    home.restart();
    t.is(posts.length, 0);

    clock.tick(5000);
    t.is(posts.length, 1);
    posts[0].succeed({msg: '11'});
    t.false(isVisible(document, 'restart_success'));

    clock.tick(1000);
    posts.at(-1).fail();
    t.true(isVisible(document, 'shut_down_success'));
    t.true(isVisible(document, 'restart_message'));

    clock.tick(1000);
    posts.at(-1).succeed({msg: '11'});
    t.true(isVisible(document, 'restart_success'));
    t.true(isVisible(document, 'refresh_message'));
    t.false(isVisible(document, 'restart_fail_message'));

    const pollsAfterSuccess = posts.length;
    clock.tick(1000);
    t.true(posts.length > pollsAfterSuccess);
    posts.at(-1).succeed({msg: '11'});
    t.true(isVisible(document, 'refresh_message'));
    t.deepEqual(redirects, []);

    const pollsAfterRefresh = posts.length;
    clock.tick(1000);
    t.is(posts.length, pollsAfterRefresh);

    clock.tick(3000);
    t.deepEqual(redirects, ['/home/']);
    t.false(redirects[0].includes('/home/restart'));
    t.false(redirects[0].includes('/schedule/'));
});

test('restart succeeds when a different pid answers', t => {
    const {posts, clock, home, document} = createHarness();
    home.restart();
    clock.tick(5000);
    posts[0].succeed({msg: '22'});
    t.true(isVisible(document, 'restart_success'));
    t.true(isVisible(document, 'refresh_message'));
});

test('restart treats nope as downtime and keeps polling until a pid returns', t => {
    const {posts, clock, home, document} = createHarness();
    home.restart();
    clock.tick(5000);
    posts[0].succeed({msg: 'nope'});
    t.true(isVisible(document, 'shut_down_success'));
    t.false(isVisible(document, 'restart_success'));

    clock.tick(1000);
    posts.at(-1).succeed({msg: '11'});
    t.true(isVisible(document, 'restart_success'));
});

test('restart shows the timeout message and stops polling after three minutes', t => {
    const {posts, clock, home, document} = createHarness();
    home.restart();
    clock.tick(5000);
    posts[0].fail();
    t.true(isVisible(document, 'shut_down_success'));

    clock.tick(180_000);
    t.true(isVisible(document, 'restart_fail_message'));
    t.true(isVisible(document, 'restart_failure'));

    const pollsAfterTimeout = posts.length;
    clock.tick(5000);
    t.is(posts.length, pollsAfterTimeout);
});
