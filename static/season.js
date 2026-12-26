/* talk-ch 季節演出(クリスマス → 新年)
   - 期間内だけ自動で有効。ユーザーは左下のボタンで切り替え可(localStorageに保存)
   - 新年: 背景の富士山から昇る初日(カウントダウン・掲示板向け初みくじ)(1日1回)。&done=1 で年明け後の表示を確認できる
   - 確認用: URLに ?season=xmas (クリスマス) / ?season=newyear (新年) を付けると期間外でも表示 */
(function () {
    'use strict';

    // ★ 表示する期間(月日を MMDD の数字で)
    var XMAS_START = 1125, XMAS_END = 1225;   // クリスマス演出
    var NY_START = 1226, NY_END = 107;        // 新年演出(12/26〜1/7(松の内)。年をまたぐ)
    var PAGE_START = 1201, PAGE_END = 1225;   // 特設ページ(/season)の期間。app.py の SEASON_OPEN_MD / SEASON_CLOSE_MD と合わせる
    var KEY = 'talk_ch_season';
    var OLD_KEY = 'talk_ch_xmas';   // 旧名(ファイル名変更前に押したON/OFFを引き継ぐ)

    var root = document.documentElement;
    var ICON_TREE = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 2.5Q15.5 7 16.5 9.5H15Q19 13 20 15.5H18.5Q22 18.5 22.5 21H1.5Q2 18.5 5.5 15.5H4Q5 13 9 9.5H7.5Q8.5 7 12 2.5Z"/><rect x="10.7" y="21" width="2.6" height="2.5" rx="0.6"/></svg>';

    var now0 = new Date();
    var v0 = (now0.getMonth() + 1) * 100 + now0.getDate();
    var season = null;
    if (v0 >= XMAS_START && v0 <= XMAS_END) season = 'xmas';
    else if (v0 >= NY_START || v0 <= NY_END) season = 'newyear';
    var fm = /[?&]season=(xmas|newyear)(&|$)/.exec(location.search);
    if (fm) season = fm[1];
    var onPage = location.pathname === '/newyear';   // 新年特設ページでは常に新年の演出
    if (onPage) season = 'newyear';
    if (!season) return;
    var ny = season === 'newyear';

    var on = true;
    try { if ((localStorage.getItem(KEY) || localStorage.getItem(OLD_KEY)) === 'off') on = false; } catch (e) {}
    if (onPage) on = true;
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
                flakes[i] = f = newFlake(false);
            }
            if (f.x < -10) f.x = W + 10; else if (f.x > W + 10) f.x = -10;
            ctx.moveTo(f.x + f.r, f.y);
            ctx.arc(f.x, f.y, f.r, 0, 6.2832);
        }
        // 明るい背景でも見えるよう薄い縁取り付き
        ctx.fillStyle = 'rgba(255,255,255,0.92)';
        ctx.strokeStyle = 'rgba(100,130,170,0.5)';
        ctx.lineWidth = 0.8;
        ctx.fill();
        ctx.stroke();
    }

    function startSnow() {
        if (ny || raf || reduce || document.hidden) return;   // 新年は降る演出なし
        last = 0;
        raf = requestAnimationFrame(frame);
    }
    function stopSnow() {
        if (raf) cancelAnimationFrame(raf);
        raf = 0;
        if (ctx) ctx.clearRect(0, 0, W, H);
    }

    // 新年: 背景の富士山(fuji.js のSVG)の空と山の間に初日を入れる。山が手前に描かれるのでズレない
    var banner = null, sunLayer = null;
    function initSunrise() {
        sunLayer = document.getElementById('fuji-bg');
        if (!sunLayer) return;
        // 日の出: 山頂の一点から、長さも太さも不ぞろいな鋭い光条を出す(均一なぼかしにしない)
        var X = 1600, Y = 690, NS = 'http://www.w3.org/2000/svg';
        var slots = sunLayer.querySelectorAll('.fuji-sun');
        var THEMES = [   // 0=ライト 1=ダーク: 朝焼け(上→下), 光の色, 稜線の高さ(x=1440から16pxおき)
            { sky: [[.1, '#8FAFE0', 0], [.32, '#B7AEDD', .45], [.47, '#FFAE96', .85], [.58, '#FF8A45', .95], [1, '#F2A66B', .9]], ray: '#FFAE1F',
              edge: [775,763,751,741,731,720,710,700,699,698,696,696,693,694,699,705,716,726,737,747,761,774] },
            { sky: [[.1, '#0B1240', 0], [.3, '#2A2560', .6], [.44, '#7C2C54', .85], [.56, '#E05A28', .95], [1, '#4A1A2E', .85]], ray: '#FFD36E',
              edge: [776,764,751,740,729,720,713,705,703,703,702,702,700,699,705,713,722,731,745,756,767,778] }
        ];
        // 空の光芒(山の後ろ): [角度, 幅(度), 長さ, 濃さ]
        var BEAMS = [[197,2,850,.22],[229,2.5,950,.18],[268,3,650,.15],[307,2,900,.2],[343,3,850,.16]];
        // 山頂の光条(山の手前): [角度, 長さ, 根元の半幅]
        var SPIKES = [[-4,400,4],[176,400,4],[229,260,3],[291,230,3],[339,260,3]];
        function pt(deg, len) {
            var a = deg * Math.PI / 180;
            return (X + Math.cos(a) * len).toFixed(1) + ' ' + (Y + Math.sin(a) * len).toFixed(1);
        }
        function stops(list) {
            return list.map(function (s) { return '<stop offset="' + s[0] + '" stop-color="' + s[1] + '" stop-opacity="' + s[2] + '"/>'; }).join('');
        }
        function radial(id, r, list) {
            return '<radialGradient id="' + id + '" gradientUnits="userSpaceOnUse" cx="' + X + '" cy="' + Y + '" r="' + r + '">' + stops(list) + '</radialGradient>';
        }
        for (var i = 0; i < slots.length; i++) {
            var t = THEMES[i], c = t.ray;
            slots[i].innerHTML = '<defs><linearGradient id="ns-sky' + i + '" gradientUnits="userSpaceOnUse" x1="0" y1="0" x2="0" y2="1278">' + stops(t.sky) + '</linearGradient>' +
                radial('ns-beam' + i, 1400, [[0, '#FFFBE0', 1], [.25, c, .65], [1, c, 0]]) +
                radial('ns-spike' + i, 900, [[0, '#FFFFFF', 1], [.1, '#FFF4BE', 1], [.35, c, .7], [1, c, 0]]) +
                radial('ns-core' + i, 130, [[0, '#FFFFFF', 1], [.2, '#FFF6C0', .95], [.45, c, .45], [1, c, 0]]) +
                radial('ns-rimg' + i, 200, [[0, '#FFFFFF', 1], [.5, '#FFD878', .9], [1, c, 0]]) +
                '<radialGradient id="ns-hz' + i + '">' + stops([[0, '#FFF8D8', 1], [.3, c, .65], [1, c, 0]]) + '</radialGradient><radialGradient id="ns-disk' + i + '">' + stops([[0, '#FFFFF4', 1], [.55, '#FFF0A8', 1], [1, '#FF9A2E', 1]]) + '</radialGradient></defs>' +
                '<rect class="ns-sky" width="2360" height="1278" fill="url(#ns-sky' + i + ')"/>' +
                '<g class="ns-rays">' + BEAMS.map(function (b) {
                    return '<path d="M' + X + ' ' + Y + 'L' + pt(b[0] - b[1], b[2]) + 'L' + pt(b[0] + b[1], b[2]) + 'Z" fill="url(#ns-beam' + i + ')" opacity="' + b[3] + '"/>';
                }).join('') + '</g>' +
                '<g class="ns-sun"><ellipse cx="' + X + '" cy="' + Y + '" rx="520" ry="130" fill="url(#ns-hz' + i + ')"/><circle cx="' + X + '" cy="' + (Y - 35) + '" r="125" fill="url(#ns-disk' + i + ')"/></g>';
            var front = document.createElementNS(NS, 'g');
            front.setAttribute('class', 'fuji-sun');
            front.innerHTML = '<polyline class="ns-rim" fill="none" stroke="url(#ns-rimg' + i + ')" stroke-width="3" stroke-linejoin="round" points="' +
                t.edge.map(function (y, n) { return (1440 + n * 16) + ',' + y; }).join(' ') + '"/>' +
                '<g class="ns-burst"><path opacity=".45" fill="url(#ns-spike' + i + ')" d="' + SPIKES.map(function (s) {
                    return 'M' + pt(s[0] + 90, s[2]) + 'L' + pt(s[0], s[1]) + 'L' + pt(s[0] - 90, s[2]) + 'Z';
                }).join('') + '"/><circle cx="' + X + '" cy="' + Y + '" r="130" opacity=".5" fill="url(#ns-core' + i + ')"/></g>';
            slots[i].parentNode.appendChild(front);
        }
        sunLayer.classList.toggle('sun-off', !on);
    }

    function initBanner() {
        var hero = document.querySelector('.lobby-hero');
        if (!hero) return;
        var font = document.createElement('link');
        font.rel = 'stylesheet';
        font.href = 'https://fonts.googleapis.com/css2?family=Yuji+Syuku&display=swap';
        document.head.appendChild(font);
        banner = document.createElement('section');
        banner.id = 'season-banner';
        banner.hidden = !on;
        banner.setAttribute('aria-label', nyYear + '年 新年');
        banner.innerHTML = '<div class="nb-greet"><div class="nb-title">謹賀新年</div><div>令和' + ('元二三四五六七八九十'.charAt(nyYear - 2019) || nyYear - 2018) + '年　' + stem + eto + '</div></div>' +
            '<a class="season-page-link nb-link" href="/newyear" hidden>新年特設ページで初みくじ →</a>';
        // Welcomeの見出し・説明・検索欄を崩さないよう、カウントダウンとバナーは一番下に置く
        var cd = document.getElementById('season-countdown');
        if (cd) hero.appendChild(cd);
        hero.appendChild(banner);
        initSunrise();
        // カウントダウンは枠なしの筆文字で出す
        var box = document.getElementById('season-countdown'), nums = [];
        if (box) {
            box.classList.add('nc');
            box.innerHTML = '<div class="nc-label">' + nyYear + '年まで、あと</div><div class="nc-time"><span class="nc-day"><b></b>日</span><span><b></b>時間</span><span><b></b>分</span><span><b></b>秒</span></div>';
            nums = box.querySelectorAll('b');
        }
        var target = new Date(nyYear, 0, 1), timer;
        function pad(n) { return n < 10 ? '0' + n : '' + n; }
        // 特設ページへのリンクは年明け後の1月1日〜7日(日本時間)だけ。&done=1 の確認時は期間外でも出す
        function showPageLink() {
            var d = new Date(Date.now() + 9 * 36e5);
            if (forceDone || (d.getUTCMonth() === 0 && d.getUTCDate() <= 7)) banner.querySelector('.nb-link').hidden = false;
        }
        function tick() {
            var s = forceDone ? 0 : Math.ceil((target - new Date()) / 1000);
            if (s <= 0) { clearInterval(timer); banner.classList.add('open'); if (box) box.hidden = true; if (sunLayer) sunLayer.classList.add('open'); showPageLink(); setGreeting(); return; }
            var v = [Math.floor(s / 86400), pad(Math.floor(s % 86400 / 3600)), pad(Math.floor(s % 3600 / 60)), pad(s % 60)];
            for (var i = 0; i < nums.length; i++) nums[i].textContent = v[i];
        }
        // 少し待ってから切り替えると、年明け後に開いた人にも日の出の動きが見える
        setTimeout(function () { timer = setInterval(tick, 1000); tick(); }, 300);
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
        if (ny) return;   // 新年は上端の飾りなし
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
        if (!box || ny) return;   // 新年はバナー側で表示
        var label = box.querySelector('.xc-label');
        var time = box.querySelector('.xc-time');
        var days = box.querySelector('.xc-days');
        var hms = box.querySelector('.xc-hms');
        function pad(n) { return n < 10 ? '0' + n : '' + n; }
        function tick() {
            if (!on || document.hidden) return;
            var now = new Date();
            var target = new Date(now.getFullYear(), 11, 25, 0, 0, 0);
            var diff = target - now;
            box.classList.toggle('is-done', diff <= 0);
            if (diff <= 0) {
                label.textContent = 'Merry Christmas!';
                time.hidden = true;
                return;
            }
            var s = Math.floor(diff / 1000);
            label.textContent = 'クリスマスまで';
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
        garland.hidden = !on || ny;
        cv.hidden = !on || ny;
        if (banner) banner.hidden = !on;
        if (sunLayer) sunLayer.classList.toggle('sun-off', !on);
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
        btn.innerHTML = ny ? '正' : ICON_TREE;   // 絵文字ではなく、曲線で描いた単色のアイコン
        btn.title = (ny ? '新年' : 'クリスマス') + '演出 ON/OFF';
        btn.setAttribute('aria-label', (ny ? '新年' : 'クリスマス') + '演出のON/OFF');

        document.body.appendChild(garland);
        document.body.appendChild(cv);
        document.body.appendChild(btn);
        root.classList.add('has-season-toggle');   // とくちゃんのボタン(_mascot_helper.html)が左下で被らないよう目印を付ける

        // ロビーの特設ページへのリンク(期間中だけ表示。ON/OFFボタンとは無関係)
        var pl = document.getElementById('season-link');
        if (pl && season === 'xmas' && (fm || (v0 >= PAGE_START && v0 <= PAGE_END))) pl.hidden = false;

        resize();
        buildGarland();
        placeButton();
        apply();
        initCountdown();
        if (ny) initBanner();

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
