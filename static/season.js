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
    // 空・雲・光は最初に一度だけ canvas で描き、動かすのは CSS の transform / opacity だけ
    var banner = null, sunLayer = null;
    function initSunrise() {
        sunLayer = document.getElementById('fuji-bg');
        if (!sunLayer) return;
        var X = 1600, Y = 690, NS = 'http://www.w3.org/2000/svg';
        var slots = sunLayer.querySelectorAll('.fuji-sun');
        var THEMES = [   // 0=ライト 1=ダーク。sky: [高さ, R, G, B, 濃さ]、稜線は x=1440 から16pxおき
            { sky: [[0,150,188,234,0],[.2,150,188,234,.3],[.34,184,208,238,.6],[.42,252,232,204,.8],[.49,255,196,128,.9],[.55,255,146,82,.95],[.66,240,140,110,.85],[1,240,178,140,.85]],
              cloud: [160,136,170], edge: [775,763,751,741,731,720,710,700,699,698,696,696,693,694,699,705,716,726,737,747,761,774] },
            { sky: [[0,10,18,48,0],[.18,16,30,72,.55],[.32,44,66,116,.8],[.41,128,124,138,.9],[.47,226,158,104,.95],[.53,240,112,48,.97],[.58,186,60,36,.97],[.75,74,30,40,.9],[1,30,16,34,.85]],
              cloud: [52,36,70], edge: [776,764,751,740,729,720,713,705,703,703,702,702,700,699,705,713,722,731,745,756,767,778] }
        ];
        function rnd(x, y) { var n = Math.sin(x * 127.1 + y * 311.7) * 43758.5453; return n - Math.floor(n); }
        function noise(x, y) {
            var i = Math.floor(x), j = Math.floor(y), u = x - i, v = y - j;
            u = u * u * (3 - 2 * u); v = v * v * (3 - 2 * v);
            var a = rnd(i, j), b = rnd(i + 1, j), c = rnd(i, j + 1), d = rnd(i + 1, j + 1);
            return a + (b - a) * u + (c - a) * v + (a - b - c + d) * u * v;
        }
        function fbm(x, y) { var s = 0, a = .5; for (var k = 0; k < 5; k++) { s += a * noise(x, y); x *= 2.03; y *= 2.11; a *= .5; } return s; }
        function clamp(v) { return v < 0 ? 0 : v > 1 ? 1 : v; }
        function smooth(a, b, v) { v = clamp((v - a) / (b - a)); return v * v * (3 - 2 * v); }
        function mix(p, q, k) { return [p[0] + (q[0] - p[0]) * k, p[1] + (q[1] - p[1]) * k, p[2] + (q[2] - p[2]) * k]; }
        function image(cv, x, y, w, h) { return '<image href="' + cv.toDataURL() + '" x="' + x + '" y="' + y + '" width="' + w + '" height="' + h + '" preserveAspectRatio="none"/>'; }
        function canvas(w, h) { var cv = document.createElement('canvas'); cv.width = w; cv.height = h; return cv; }
        // fn(SVG座標) が返す [R,G,B,濃さ0〜1] で1画素ずつ塗る
        function paint(x0, y0, w, h, scale, fn) {
            var cv = canvas(Math.round(w * scale), Math.round(h * scale)), g = cv.getContext('2d');
            var im = g.createImageData(cv.width, cv.height), d = im.data, p = 0;
            for (var j = 0; j < cv.height; j++) for (var i = 0; i < cv.width; i++, p += 4) {
                var c = fn(x0 + i / scale, y0 + j / scale), n = (rnd(i, j) - .5) * 3;   // 色の縞を防ぐ粒子
                d[p] = c[0] + n; d[p + 1] = c[1] + n; d[p + 2] = c[2] + n; d[p + 3] = c[3] * 255;
            }
            g.putImageData(im, 0, 0);
            return image(cv, x0, y0, w, h);
        }
        function skyAt(s, y) {
            var f = clamp(y / 1278), k = 1;
            while (k < s.length - 1 && s[k][0] < f) k++;
            var a = s[k - 1], b = s[k], m = clamp((f - a[0]) / (b[0] - a[0]));
            return [a[1] + (b[1] - a[1]) * m, a[2] + (b[2] - a[2]) * m, a[3] + (b[3] - a[3]) * m, a[4] + (b[4] - a[4]) * m];
        }
        // 雲の隙間から伸びる光の筋(角度ごとのノイズで不ぞろいに)
        var rays = paint(X - 1000, Y - 1000, 2000, 2000, .2, function (x, y) {
            var dx = x - X, dy = y - Y, d = Math.sqrt(dx * dx + dy * dy);
            var s = smooth(.48, .8, fbm(Math.atan2(dx, -dy) * 7 + 30, 3.5));
            return [255, 214, 140, s * smooth(40, 200, d) * Math.exp(-d / 390) * .8];
        });
        // まぶしさ: 中心は白く、外へ行くほど橙になって急に弱まる
        var bloom = paint(X - 700, Y - 708, 1400, 1400, .25, function (x, y) {
            var dx = x - X, dy = y - Y + 8, d = Math.sqrt(dx * dx + dy * dy);
            var v = clamp((1 / (1 + Math.pow(d / 60, 2.1)) + .12 * Math.exp(-d / 260)) * (1 - smooth(450, 700, d)));
            var c = mix([255, 146, 50], [255, 250, 228], clamp(v * 1.5));
            return [c[0], c[1], c[2], v];
        });
        // 絞り羽根の光条(長い18本+細かい筋)
        var star = canvas(600, 600), g = star.getContext('2d');
        g.translate(300, 300); g.globalCompositeOperation = 'lighter';
        for (var k = 0; k < 90; k++) {
            var main = k < 18, len = main ? 150 + rnd(k, 2) * 145 : 40 + rnd(k, 3) * 90, half = main ? 2.2 : .7;
            var gr = g.createLinearGradient(0, 0, len, 0);
            gr.addColorStop(0, 'rgba(255,255,240,' + (main ? .95 : .35) + ')');
            gr.addColorStop(.35, 'rgba(255,206,110,' + (main ? .4 : .12) + ')');
            gr.addColorStop(1, 'rgba(255,140,40,0)');
            g.save(); g.rotate(main ? k * Math.PI / 9 + .13 : rnd(k, 1) * 6.283);
            g.fillStyle = gr; g.beginPath(); g.moveTo(0, -half); g.lineTo(len, 0); g.lineTo(0, half); g.fill(); g.restore();
        }
        var burst = bloom + image(star, X - 500, Y - 508, 1000, 1000);
        // 逆光に光る山頂の雪煙
        var snow = paint(X, Y - 50, 300, 80, .8, function (x, y) {
            var u = (x - X) / 300, v = (y - (Y + 8 - u * 30)) / (4 + u * 24);
            var n = smooth(.4, .75, fbm(x / 26 - y / 60, y / 9));
            return [255, 222, 164, Math.exp(-v * v) * n * (1 - u) * smooth(0, .08, u) * .9];
        });
        // レンズの反射
        var flare = [[.6, 14, '#8FE3C8'], [1.5, 30, '#FFB35A'], [1.9, 11, '#9FC2FF'], [2.6, 46, '#FFC98A']].map(function (f) {
            return '<circle cx="' + (X - 420 * f[0]) + '" cy="' + (Y - 8 - 51 * f[0]) + '" r="' + f[1] + '" fill="' + f[2] + '" opacity=".1"/>';
        }).join('');
        THEMES.slice(0, slots.length).forEach(function (t, i) {
            var sky = paint(0, 0, 2360, 1278, .25, function (x, y) {
                var b = skyAt(t.sky, y), dx = x - X, dy = y - Y, d = Math.sqrt(dx * dx + dy * dy);
                var warm = Math.exp(-dx * dx / 500000 - dy * dy / 26000);
                var c = mix(mix(b, [255, 170, 60], warm * .75), [255, 236, 180], .85 / (1 + d * d / 24000));
                var a = clamp(b[3] + warm * .2);
                var band = smooth(250, 430, y) * (1 - smooth(640, 760, y));
                if (band > 0) {   // 横にたなびく雲。下の縁ほど朝日に焼ける
                    var wx = x / 300 + fbm(x / 500, y / 160) * 1.6;
                    var den = smooth(.5, .74, fbm(wx, y / 46)) * band;
                    if (den > 0) {
                        var under = clamp((den - smooth(.5, .74, fbm(wx, (y + 18) / 46)) * band) * 2.5);
                        var near = Math.exp(-d / 620);
                        var cc = mix(mix(t.cloud, [255, 112, 72], clamp(near * 1.4)), [255, 218, 136], clamp(under * (.4 + near * 1.6)));
                        c = mix(c, cc, den * .92);
                        a += (1 - a) * den * .3;
                    }
                }
                return [c[0], c[1], c[2], a];
            });
            slots[i].innerHTML = '<defs><radialGradient id="ns-disk' + i + '"><stop offset="0" stop-color="#FFFFFF"/><stop offset=".75" stop-color="#FFFDEB"/><stop offset=".94" stop-color="#FFE58A"/><stop offset="1" stop-color="#FFB03A"/></radialGradient></defs>' +
                '<g class="ns-sky">' + sky + '</g><g class="ns-rays">' + rays + '</g>' +
                '<g class="ns-sun"><circle cx="' + X + '" cy="' + (Y - 14) + '" r="42" fill="url(#ns-disk' + i + ')"/></g>';
            var pts = t.edge.map(function (y, n) { return (1440 + n * 16) + ',' + y; }).join(' ');
            function rim(width, opacity) {
                return '<polyline fill="none" stroke="url(#ns-rimg' + i + ')" stroke-linejoin="round" stroke-width="' + width + '" opacity="' + opacity + '" points="' + pts + '"/>';
            }
            var front = document.createElementNS(NS, 'g');
            front.setAttribute('class', 'fuji-sun');
            front.innerHTML = '<defs><radialGradient id="ns-rimg' + i + '" gradientUnits="userSpaceOnUse" cx="' + X + '" cy="' + Y + '" r="200"><stop offset="0" stop-color="#FFFFFF"/><stop offset=".45" stop-color="#FFD070" stop-opacity=".9"/><stop offset="1" stop-color="#FF7A28" stop-opacity="0"/></radialGradient></defs>' +
                '<g class="ns-rim">' + rim(11, .3) + rim(2.4, 1) + snow + '</g><g class="ns-burst">' + burst + '</g><g class="ns-flare">' + flare + '</g>';
            slots[i].parentNode.appendChild(front);
        });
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
        el.textContent = !on ? subOrig : opened ? 'Happy new year!!' : 'New year comming soon...';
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
