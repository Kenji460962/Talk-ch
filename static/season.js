/* talk-ch 季節演出(クリスマス → 新年)
   - 期間内だけ自動で有効。ユーザーは左下のボタンで切り替え可(localStorageに保存)
   - 新年: しめ縄・梅の花・年明けの花吹雪・おみくじ(1日1回)。&done=1 で年明け後の表示を確認できる
   - 確認用: URLに ?season=xmas (クリスマス) / ?season=newyear (新年) を付けると期間外でも表示 */
(function () {
    'use strict';

    // ★ 表示する期間(月日を MMDD の数字で)
    var XMAS_START = 1125, XMAS_END = 1225;   // クリスマス演出
    var NY_START = 1226, NY_END = 107;        // 新年演出(12/26〜1/7(松の内)。年をまたぐ)
    var PAGE_START = 1201, PAGE_END = 1226;   // 特設ページ(/season)の期間。app.py の SEASON_OPEN_MD / SEASON_CLOSE_MD と合わせる
    var KEY = 'talk_ch_season';
    var OLD_KEY = 'talk_ch_xmas';   // 旧名(ファイル名変更前に押したON/OFFを引き継ぐ)

    var root = document.documentElement;
    var ICON_TREE = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 2.5Q15.5 7 16.5 9.5H15Q19 13 20 15.5H18.5Q22 18.5 22.5 21H1.5Q2 18.5 5.5 15.5H4Q5 13 9 9.5H7.5Q8.5 7 12 2.5Z"/><rect x="10.7" y="21" width="2.6" height="2.5" rx="0.6"/></svg>';
    var ICON_KAGAMI = '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="6" r="3.2"/><path d="M12 3Q14 .5 17 1.5Q15 4 12 3Z"/><ellipse cx="12" cy="11.8" rx="6" ry="3"/><ellipse cx="12" cy="16.6" rx="8.5" ry="3.3"/><path d="M5 20.5H19L17.5 23.5H6.5Z"/></svg>';

    var now0 = new Date();
    var v0 = (now0.getMonth() + 1) * 100 + now0.getDate();
    var season = null;
    if (v0 >= XMAS_START && v0 <= XMAS_END) season = 'xmas';
    else if (v0 >= NY_START || v0 <= NY_END) season = 'newyear';
    var fm = /[?&]season=(xmas|newyear)(&|$)/.exec(location.search);
    if (fm) season = fm[1];
    if (!season) return;
    var ny = season === 'newyear';

    var on = true;
    try { if ((localStorage.getItem(KEY) || localStorage.getItem(OLD_KEY)) === 'off') on = false; } catch (e) {}
    // 画面がちらつかないよう、色の切り替えは<head>の段階で先に行う
    if (on) { root.classList.add('season'); if (ny) root.classList.add('ny'); }

    var preview = !!fm;
    var forceDone = preview && /[?&]done=1(&|$)/.test(location.search);
    // 迎える年(12月なら翌年)と、その干支
    var nyYear = now0.getFullYear() + (now0.getMonth() >= 6 ? 1 : 0);
    var eto = '子丑寅卯辰巳午未申酉戌亥'.charAt((nyYear - 4) % 12);
    var stem = '甲乙丙丁戊己庚辛壬癸'.charAt((nyYear - 4) % 10);

    var reduce = !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
    var garland, cv, ctx, btn;
    var flakes = [], W = 0, H = 0, raf = 0, last = 0, resizeTimer = 0;

    function newFlake(initial) {
        return {
            x: Math.random() * W,
            y: initial ? Math.random() * H : -10,
            r: 1 + Math.random() * 2.2,
            vy: 18 + Math.random() * 30,      // 落ちる速さ(px/秒)
            ph: Math.random() * 6.28,
            sw: 10 + Math.random() * 20       // 横ゆれの幅
        };
    }

    function resize() {
        W = window.innerWidth; H = window.innerHeight;
        cv.width = W; cv.height = H;
        var n = Math.max(16, Math.min(40, Math.round(W * H / 32000)));
        while (flakes.length < n) flakes.push(newFlake(true));
        if (flakes.length > n) flakes.length = n;
    }

    // 梅: 5枚の花びら。4つに1つは紅梅、残りは小さな金箔
    function ume(f, t, i) {
        ctx.beginPath();
        if (i % 3) {
            ctx.fillStyle = 'rgba(201,162,39,0.6)';
            ctx.fillRect(f.x, f.y, f.r, f.r);
            return;
        }
        var a0 = t / 2500 + f.ph, s = 1.4 + f.r * 0.7;
        for (var k = 0; k < 5; k++) {
            var a = a0 + k * 1.2566, px = f.x + Math.cos(a) * s, py = f.y + Math.sin(a) * s;
            ctx.moveTo(px + s * 0.75, py);
            ctx.arc(px, py, s * 0.75, 0, 6.2832);
        }
        ctx.fillStyle = i % 4 ? 'rgba(232,120,140,0.7)' : 'rgba(190,45,70,0.65)';
        ctx.fill();
        ctx.beginPath();
        ctx.arc(f.x, f.y, s * 0.4, 0, 6.2832);
        ctx.fillStyle = '#E8C25A';
        ctx.fill();
    }

    function frame(t) {
        raf = requestAnimationFrame(frame);
        if (t - last < 33) return;            // 約30fpsに抑えてCPUを節約
        var dt = Math.min((t - last) / 1000, 0.1);
        last = t;
        ctx.clearRect(0, 0, W, H);
        ctx.beginPath();
        for (var i = 0; i < flakes.length; i++) {
            var f = flakes[i];
            f.y += f.vy * dt;
            f.x += Math.sin(t / 1000 * 0.8 + f.ph) * f.sw * dt;
            if (f.y > H + 10) {
                if (f.once) { flakes.splice(i--, 1); continue; }
                flakes[i] = f = newFlake(false);
            }
            if (f.x < -10) f.x = W + 10; else if (f.x > W + 10) f.x = -10;
            if (ny) { ume(f, t, i); continue; }
            ctx.moveTo(f.x + f.r, f.y);
            ctx.arc(f.x, f.y, f.r, 0, 6.2832);
        }
        if (ny) return;
        // 明るい背景でも見えるよう薄い縁取り付き
        ctx.fillStyle = 'rgba(255,255,255,0.92)';
        ctx.strokeStyle = 'rgba(100,130,170,0.5)';
        ctx.lineWidth = 0.8;
        ctx.fill();
        ctx.stroke();
    }

    function startSnow() {
        if (raf || reduce || document.hidden) return;
        last = 0;
        raf = requestAnimationFrame(frame);
    }
    function stopSnow() {
        if (raf) cancelAnimationFrame(raf);
        raf = 0;
        if (ctx) ctx.clearRect(0, 0, W, H);
    }

    // 新年: 細いしめ縄と紙垂(160px幅のSVGを横に並べる)
    function buildShimenawa() {
        var n = Math.ceil(window.innerWidth / 160) + 1, html = '';
        var shide = 'M0 0H5V6H9V13H13V22H7V16H3V9H0Z';
        for (var i = 0; i < n; i++) {
            var twist = '';
            for (var x = 4; x < 160; x += 8) {
                var t = x / 160, y = 3 + 16 * t * (1 - t);
                twist += 'M' + (x - 3) + ' ' + (y + 2).toFixed(1) + 'l6 -4';
            }
            html += '<svg width="160" height="34" viewBox="0 0 160 34" aria-hidden="true">' +
                '<path d="M0 3Q80 11 160 3" fill="none" stroke="#C8A862" stroke-width="4.5"/>' +
                '<path d="' + twist + '" stroke="#8C7038" stroke-width="1"/>' +
                '<g transform="translate(74 8)"><path class="xl ' + (i % 2 ? 'a' : 'b') + '" d="' + shide + '" fill="#fff" stroke="#7D776C" stroke-width="1"/></g>' +
                '</svg>';
        }
        garland.innerHTML = html;
    }

    // 年が明けた瞬間の花吹雪(落ちきった分は増やさず消える)
    function fubuki() {
        if (!on || reduce) return;
        for (var i = 0; i < 60; i++) {
            var f = newFlake(false);
            f.y = -Math.random() * H * 0.6; f.vy *= 2.5; f.once = true;
            flakes.push(f);
        }
    }

    // おみくじ(1日1回。結果はこの端末に保存し、同じ日は同じ結果)
    function initOmikuji(box) {
        var KUJI = [['大吉', '新しいことを始めるのに良い一年。'], ['中吉', 'こつこつ続けたことが実ります。'],
            ['小吉', '身近なところに良い出会いがあります。'], ['吉', '焦らず進めば道が開けます。'],
            ['末吉', '後半にかけて運気が上がります。']];
        var d = new Date(), day = d.getFullYear() + '-' + (d.getMonth() + 1) + '-' + d.getDate();
        var year = document.createElement('div');
        year.className = 'xc-year';
        year.textContent = '令和' + (nyYear - 2018) + '年　' + stem + eto;
        box.appendChild(year);
        var wrap = document.createElement('div');
        wrap.className = 'xc-omikuji';
        var b = document.createElement('button');
        b.type = 'button';
        b.textContent = 'おみくじを引く';
        var out = document.createElement('p');
        out.setAttribute('aria-live', 'polite');
        function show(i) {
            b.hidden = true;
            out.textContent = KUJI[i][0] + '　' + KUJI[i][1];
        }
        b.addEventListener('click', function () {
            var i = Math.floor(Math.random() * KUJI.length);
            try { localStorage.setItem('talk_ch_omikuji', day + ':' + i); } catch (e) {}
            show(i);
        });
        wrap.appendChild(b); wrap.appendChild(out); box.appendChild(wrap);
        try {
            var saved = (localStorage.getItem('talk_ch_omikuji') || '').split(':');
            if (saved[0] === day && KUJI[saved[1]]) show(+saved[1]);
        } catch (e) {}
    }

    // ヘッダーの一言(標準のクリスマス文言のときだけ差し替え、OFFで元に戻す)
    var subOrig = null;
    function setGreeting() {
        var el = document.querySelector('.brand-sub');
        if (!el || !ny) return;
        if (subOrig === null) subOrig = el.textContent;
        if (subOrig.indexOf('Christmas') < 0) return;
        var opened = forceDone || new Date().getMonth() === 0;
        el.textContent = !on ? subOrig : opened ? 'あけましておめでとうございます' : 'よいお年をお迎えください';
    }

    // クリスマス: 垂れ下がる電飾(100px幅のSVGを横に並べる)
    function buildGarland() {
        if (ny) { buildShimenawa(); return; }
        var SEG = 100, n = Math.ceil(window.innerWidth / SEG) + 1;
        var colors = ['#ff4d4d', '#ffd54a', '#4cd964', '#4da6ff'];
        var ts = [0.13, 0.38, 0.63, 0.88];
        var html = '';
        for (var i = 0; i < n; i++) {
            html += '<svg width="100" height="28" viewBox="0 0 100 28" aria-hidden="true">' +
                '<path d="M0 2Q50 18 100 2" fill="none" stroke="#2f5d3a" stroke-width="1.6"/>';
            for (var k = 0; k < ts.length; k++) {
                var t = ts[k];
                var x = SEG * t;
                var y = (1 - t) * (1 - t) * 2 + 2 * (1 - t) * t * 18 + t * t * 2;
                var c = colors[(i + k) % 4];
                html += '<g class="xb ' + ((i + k) % 2 ? 'a' : 'b') + '" transform="translate(' + x.toFixed(1) + ' ' + y.toFixed(1) + ')">' +
                    '<circle cy="9" r="8" fill="' + c + '" opacity="0.28"/>' +
                    '<rect x="-1.8" y="0" width="3.6" height="4" rx="1" fill="#2f5d3a"/>' +
                    '<ellipse cy="9" rx="3.3" ry="4.6" fill="' + c + '"/>' +
                    '<ellipse cx="-1" cy="7.6" rx="0.9" ry="1.5" fill="#fff" opacity="0.55"/></g>';
            }
            html += '</svg>';
        }
        garland.innerHTML = html;
    }

    // ロビーのカウントダウン(クリスマス: 12/25 0:00まで / 新年: 1/1 0:00まで。過ぎたらメッセージに切り替え)
    function initCountdown() {
        var box = document.getElementById('season-countdown');
        if (!box) return;
        var label = box.querySelector('.xc-label');
        var time = box.querySelector('.xc-time');
        var days = box.querySelector('.xc-days');
        var hms = box.querySelector('.xc-hms');
        var wasDone = null;
        function pad(n) { return n < 10 ? '0' + n : '' + n; }
        function tick() {
            if (!on || document.hidden) return;
            var now = new Date();
            var target = ny
                ? new Date(now.getMonth() >= 6 ? now.getFullYear() + 1 : now.getFullYear(), 0, 1, 0, 0, 0)
                : new Date(now.getFullYear(), 11, 25, 0, 0, 0);
            var diff = forceDone ? 0 : target - now;
            box.classList.toggle('is-done', diff <= 0);
            if (diff <= 0) {
                label.textContent = ny ? '謹賀新年' : 'Merry Christmas!';
                time.hidden = true;
                if (ny && wasDone !== true) {
                    // 開いたまま年越ししたら必ず打ち上げ。開いた時点で年明け後ならタブごとに1回
                    var seen = false;
                    try { seen = !!sessionStorage.getItem('talk_ch_fubuki'); sessionStorage.setItem('talk_ch_fubuki', '1'); } catch (e) {}
                    if (wasDone === false || !seen || forceDone) fubuki();
                    if (!box.querySelector('.xc-omikuji')) initOmikuji(box);
                    setGreeting();
                }
                wasDone = true;
                return;
            }
            wasDone = false;
            var s = Math.floor(diff / 1000);
            label.textContent = ny ? 'お正月まで' : 'クリスマスまで';
            time.hidden = false;
            days.textContent = Math.floor(s / 86400);
            hms.textContent = pad(Math.floor(s % 86400 / 3600)) + ':' + pad(Math.floor(s % 3600 / 60)) + ':' + pad(s % 60);
        }
        tick();
        setInterval(tick, 1000);
        document.addEventListener('visibilitychange', tick);
    }

    function placeButton() {
        // スレッド画面では下部の入力欄(.footer-area)と重ならない位置にする
        var footer = document.querySelector('.footer-area');
        btn.style.bottom = ((footer ? footer.offsetHeight : 0) + 10) + 'px';
    }

    function apply() {
        root.classList.toggle('season', on);
        root.classList.toggle('ny', on && ny);
        garland.hidden = !on;
        cv.hidden = !on;
        btn.classList.toggle('off', !on);
        btn.setAttribute('aria-pressed', on ? 'true' : 'false');
        if (on) startSnow(); else stopSnow();
        setGreeting();
    }

    function init() {
        garland = document.createElement('div');
        garland.id = 'season-garland';
        garland.setAttribute('aria-hidden', 'true');

        cv = document.createElement('canvas');
        cv.id = 'season-snow';
        cv.setAttribute('aria-hidden', 'true');
        ctx = cv.getContext('2d');

        btn = document.createElement('button');
        btn.type = 'button';
        btn.id = 'season-toggle';
        btn.innerHTML = ny ? ICON_KAGAMI : ICON_TREE;   // 絵文字ではなく、曲線で描いた単色のアイコン
        btn.title = (ny ? '新年' : 'クリスマス') + '演出 ON/OFF';
        btn.setAttribute('aria-label', (ny ? '新年' : 'クリスマス') + '演出のON/OFF');

        document.body.appendChild(garland);
        document.body.appendChild(cv);
        document.body.appendChild(btn);
        root.classList.add('has-season-toggle');   // とくちゃんのボタン(_mascot_helper.html)が左下で被らないよう目印を付ける

        // ロビーの特設ページへのリンク(期間中だけ表示。ON/OFFボタンとは無関係)
        var pl = document.getElementById('season-link');
        if (pl && ((fm && season === 'xmas') || (!fm && v0 >= PAGE_START && v0 <= PAGE_END))) pl.hidden = false;

        resize();
        buildGarland();
        placeButton();
        apply();
        initCountdown();

        btn.addEventListener('click', function () {
            on = !on;
            try { localStorage.setItem(KEY, on ? 'on' : 'off'); } catch (e) {}
            apply();
        });
        window.addEventListener('resize', function () {
            clearTimeout(resizeTimer);
            resizeTimer = setTimeout(function () { resize(); buildGarland(); placeButton(); }, 150);
        });
        // 別タブを見ている間は止める
        document.addEventListener('visibilitychange', function () {
            if (document.hidden) stopSnow(); else if (on) startSnow();
        });
    }

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
    else init();
})();
