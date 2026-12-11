/*
 * Transcode Offload 插件 · 网页端按浏览器能力选版本（M-776）
 *
 * 由 File Transformation 注入 jellyfin-web 的 index.html（插件开关关着时不注入）。只做一件事：
 * 详情页的版本下拉框（.selectSource）渲染出多个版本后，用浏览器自己的解码能力生成一份精简 DeviceProfile，
 * 调一次 POST /Items/{id}/PlaybackInfo，由 Jellyfin 判定每个版本能不能直接播放（探测只用 canPlayType，和 Web 播放档案同一套样本）；
 * 只有当前默认版本 SupportsDirectPlay=false、另一个版本为 true、且浏览器这边按和 jellyfin-web 12.4 一样的上限
 * （编码、profile、level、动态范围、位深、隔行 / 非方形像素）核得过时，才把下拉框改成能直放的版本（原片优先于成品）
 * 并派发一次 change（页面据此刷新音轨 / 字幕 / 续播按钮）。缺值、确认不了的候选一律不换。
 * 改选前先问插件开关（/TranscodeOffload/web/status），关了就不改：已经打开的页面在关开关后也会停手。
 * 用户手动改过下拉框（isTrusted 的 change）就不再动；重新进入详情页时按规则再跑一次。
 * 全程 try/catch：找不到元素、接口失败、Jellyfin 升级后结构变了，都只是什么也不做（退回原行为）。
 *
 * 纯函数（probeLimits / fitsLimits / pickDirectPlaySource / isOutputPath / itemIdFromHash / buildDeviceProfile / switchOn）在 Node 里有单测
 * （plugin/web-tests/directplay.test.js），在 Node 里加载时只导出、不启动。
 */
(function (root, factory) {
    'use strict';
    var api = factory();
    if (typeof module === 'object' && module && module.exports) {
        module.exports = api;
    } else {
        try {
            api.start(root);
        } catch (e) {
            // 什么都不做
        }
    }
})(typeof window !== 'undefined' ? window : this, function () {
    'use strict';

    var LOG_PREFIX = '[TranscodeOffload directplay]';

    // 和插件 TargetPlanner.OutputName 同一条命名规则：「<名> - <分辨率>p HEVC <HDR10|SDR>」
    var OUTPUT_NAME = /^(.+) - (\d{3,4})p HEVC (HDR10|SDR)$/;

    function isOutputPath(path) {
        if (!path || typeof path !== 'string') {
            return false;
        }
        var name = path.split(/[\\/]/).pop() || '';
        var dot = name.lastIndexOf('.');
        if (dot > 0) {
            name = name.substring(0, dot);
        }
        return OUTPUT_NAME.test(name);
    }

    function lower(x) {
        return typeof x === 'string' ? x.toLowerCase() : '';
    }

    /**
     * 浏览器的视频解码上限，逐条照 jellyfin-web 12.4 browserDeviceProfile.js 的通用浏览器分支写：
     * **只用 <video>.canPlayType、同样的样本串**（Web 播放时就是这样判的；MSE isTypeSupported 不参与，
     * 免得 MSE 说能而 Web 播放档案说不能）。宁可少报：拿不准的（H.264 High 10、杜比视界、HLG）一律不报。
     * probe：{ video(mime) -> bool, audio(mime) -> bool, hdr10: bool }。
     */
    function probeLimits(probe) {
        function v(mime) {
            return !!(probe && probe.video && probe.video(mime));
        }
        function a(mime) {
            return !!(probe && probe.audio && probe.audio(mime));
        }
        var hdr10 = !!(probe && probe.hdr10);
        var hdrRanges = ['SDR', 'HDR10', 'HDR10Plus'];
        var video = {};

        // canPlayH264
        if (v('video/mp4; codecs="avc1.42E01E, mp4a.40.2"')) {
            var h264Level = 42;
            if (v('video/mp4; codecs="avc1.640833"')) { h264Level = 51; }
            if (v('video/mp4; codecs="avc1.640834"')) { h264Level = 52; }
            video.h264 = { profiles: ['high', 'main', 'baseline', 'constrained baseline'], maxLevel: h264Level, ranges: ['SDR'], maxBitDepth: 8 };
        }

        if (v('video/mp4; codecs="hvc1.1.L120"') || v('video/mp4; codecs="hev1.1.L120"')
            || v('video/mp4; codecs="hvc1.1.0.L120"') || v('video/mp4; codecs="hev1.1.0.L120"')) {
            var hevcLevel = 120;
            var hevcProfiles = ['main'];
            if (v('video/mp4; codecs="hvc1.1.4.L123"') || v('video/mp4; codecs="hev1.1.4.L123"')) { hevcLevel = 123; }
            if (v('video/mp4; codecs="hvc1.2.4.L123"') || v('video/mp4; codecs="hev1.2.4.L123"')) { hevcLevel = 123; hevcProfiles = ['main', 'main 10']; }
            if (v('video/mp4; codecs="hvc1.2.4.L153"') || v('video/mp4; codecs="hev1.2.4.L153"')) { hevcLevel = 153; hevcProfiles = ['main', 'main 10']; }
            if (v('video/mp4; codecs="hvc1.2.4.L183"') || v('video/mp4; codecs="hev1.2.4.L183"')) { hevcLevel = 183; hevcProfiles = ['main', 'main 10']; }
            if (v('video/mp4; codecs="hvc1.2.4.L186"') || v('video/mp4; codecs="hev1.2.4.L186"')) { hevcLevel = 186; hevcProfiles = ['main', 'main 10']; }
            var main10 = hevcProfiles.indexOf('main 10') >= 0;
            video.hevc = { profiles: hevcProfiles, maxLevel: hevcLevel, ranges: hdr10 && main10 ? hdrRanges : ['SDR'], maxBitDepth: main10 ? 10 : 8 };
        }

        // canPlayAv1：8 bit 和 10 bit 都要通过才算支持 AV1（level 5.3）
        if (v('video/mp4; codecs="av01.0.15M.08"') && v('video/mp4; codecs="av01.0.15M.10"')) {
            var av1Level = 15;
            for (var lv = 16; lv <= 19; lv++) {
                if (v('video/mp4; codecs="av01.0.' + lv + 'M.08"') && v('video/mp4; codecs="av01.0.' + lv + 'M.10"')) { av1Level = lv; }
            }
            video.av1 = { profiles: ['main'], maxLevel: av1Level, ranges: hdr10 ? hdrRanges : ['SDR'], maxBitDepth: 10 };
        }

        // Web 对 VP9 只限动态范围；这里再保守一点只认 8 bit（VP9 Profile 2 的 10 bit 不确认）
        if (v('video/webm; codecs="vp9"')) {
            video.vp9 = { ranges: hdr10 ? hdrRanges : ['SDR'], maxBitDepth: 8 };
        }
        if (v('video/webm; codecs="vp8"')) {
            video.vp8 = { ranges: ['SDR'], maxBitDepth: 8 };
        }

        var audioMp4 = [];
        if (a('audio/mp4; codecs="mp4a.40.2"')) { audioMp4.push('aac'); }
        if (a('audio/mpeg')) { audioMp4.push('mp3'); }
        if (a('audio/mp4; codecs="ac-3"')) { audioMp4.push('ac3'); }
        if (a('audio/mp4; codecs="ec-3"')) { audioMp4.push('eac3'); }
        if (a('audio/mp4; codecs="opus"') || a('audio/ogg; codecs="opus"')) { audioMp4.push('opus'); }
        if (a('audio/flac') || a('audio/mp4; codecs="flac"')) { audioMp4.push('flac'); }
        var audioWebm = [];
        if (a('audio/webm; codecs="opus"') || a('audio/ogg; codecs="opus"')) { audioWebm.push('opus'); }
        if (a('audio/webm; codecs="vorbis"') || a('audio/ogg; codecs="vorbis"')) { audioWebm.push('vorbis'); }

        return {
            video: video,
            // 和 jellyfin-web canPlayMkv 一样只看容器本身
            mkv: v('video/x-matroska') || v('video/mkv'),
            audioMp4: audioMp4,
            audioWebm: audioWebm
        };
    }

    function firstVideoStream(source) {
        var streams = source && source.MediaStreams;
        if (!streams || typeof streams.length !== 'number') {
            return null;
        }
        for (var i = 0; i < streams.length; i++) {
            if (streams[i] && streams[i].Type === 'Video') {
                return streams[i];
            }
        }
        return null;
    }

    /**
     * 浏览器这边再核一遍候选版本的视频流：编码、profile、level、动态范围、位深都要**有值且在上限内**，不是隔行、不是非方形像素。
     * Jellyfin 对缺值的条件按「不要求」放行，这里缺值就当确认不了，不换。
     */
    function fitsLimits(source, limits) {
        if (!limits || !limits.video) {
            return false;
        }
        var vs = firstVideoStream(source);
        if (!vs) {
            return false;
        }
        var c = limits.video[lower(vs.Codec)];
        if (!c) {
            return false;
        }
        if (!vs.VideoRangeType || c.ranges.indexOf(vs.VideoRangeType) < 0) {
            return false;
        }
        if (c.maxLevel) {
            if (typeof vs.Level !== 'number' || !(vs.Level > 0) || vs.Level > c.maxLevel) {
                return false;
            }
        }
        if (c.profiles && c.profiles.indexOf(lower(vs.Profile)) < 0) {
            return false;
        }
        if (typeof vs.BitDepth !== 'number' || !(vs.BitDepth > 0) || vs.BitDepth > c.maxBitDepth) {
            return false;
        }
        if (vs.IsInterlaced === true || vs.IsAnamorphic === true) {
            return false;
        }
        return true;
    }

    /**
     * 当前默认版本被 Jellyfin 判为不能直放、另有版本被判为能直放且浏览器这边也核得过时，返回要换成的版本 Id；否则返回 null。
     * 能直放的里原片优先，其次成品；同类按返回顺序。和服务端 DirectPlayOrder 的规则一致。没有 limits 时一律不换。
     */
    function pickDirectPlaySource(currentId, sources, limits) {
        if (!currentId || !sources || typeof sources.length !== 'number' || !limits) {
            return null;
        }
        var current = null;
        var i;
        for (i = 0; i < sources.length; i++) {
            if (sources[i] && sources[i].Id === currentId) {
                current = sources[i];
                break;
            }
        }
        // 当前版本不在结果里，或者没明确判为「不能直放」：不动
        if (!current || current.SupportsDirectPlay !== false) {
            return null;
        }
        var firstOriginal = null;
        var firstOutput = null;
        for (i = 0; i < sources.length; i++) {
            var s = sources[i];
            if (!s || s.Id === currentId || s.SupportsDirectPlay !== true || !fitsLimits(s, limits)) {
                continue;
            }
            if (isOutputPath(s.Path)) {
                if (!firstOutput) {
                    firstOutput = s;
                }
            } else if (!firstOriginal) {
                firstOriginal = s;
            }
        }
        var pick = firstOriginal || firstOutput;
        return pick ? pick.Id : null;
    }

    /** 详情页的 hash：#/details?id=<itemId>&serverId=...；不是详情页返回 null。 */
    function itemIdFromHash(hash) {
        if (!hash || typeof hash !== 'string') {
            return null;
        }
        var m = /^#!?\/details\?(.*)$/.exec(hash);
        if (!m) {
            return null;
        }
        var parts = m[1].split('&');
        for (var i = 0; i < parts.length; i++) {
            var kv = parts[i].split('=');
            if (kv[0] === 'id' && kv[1]) {
                var id = decodeURIComponent(kv[1]);
                return /^[0-9a-fA-F-]{32,36}$/.test(id) ? id : null;
            }
        }
        return null;
    }

    function videoConditions(c) {
        var conds = [{ Condition: 'EqualsAny', Property: 'VideoRangeType', Value: c.ranges.join('|'), IsRequired: false }];
        if (c.profiles) {
            conds.push({ Condition: 'EqualsAny', Property: 'VideoProfile', Value: c.profiles.join('|'), IsRequired: false });
        }
        if (c.maxLevel) {
            conds.push({ Condition: 'LessThanEqual', Property: 'VideoLevel', Value: String(c.maxLevel), IsRequired: false });
        }
        // 和 Web 桌面浏览器档案一致：只加隔行限制（非方形像素、位深只在浏览器侧复核候选时更严，不让服务端对默认版本判得比 Web 严）
        conds.push({ Condition: 'NotEquals', Property: 'IsInterlaced', Value: 'true', IsRequired: false });
        return conds;
    }

    /** 由 probeLimits 的结果生成精简 DeviceProfile（条件和 jellyfin-web 12.4 同名同值）。 */
    function buildDeviceProfile(limits) {
        var lim = limits || { video: {}, mkv: false, audioMp4: [], audioWebm: [] };
        var vid = lim.video || {};
        var videoMp4 = ['h264', 'hevc', 'av1'].filter(function (k) { return !!vid[k]; });
        var videoWebm = ['vp8', 'vp9', 'av1'].filter(function (k) { return !!vid[k]; });
        var audioMp4 = (lim.audioMp4 || []).join(',');
        var audioWebm = (lim.audioWebm || []).join(',');

        var direct = [];
        if (videoMp4.length) {
            direct.push({ Container: 'mp4,m4v,mov', Type: 'Video', VideoCodec: videoMp4.join(','), AudioCodec: audioMp4 });
            if (lim.mkv) {
                direct.push({ Container: 'mkv', Type: 'Video', VideoCodec: videoMp4.join(','), AudioCodec: audioMp4 });
            }
        }
        if (videoWebm.length) {
            direct.push({ Container: 'webm', Type: 'Video', VideoCodec: videoWebm.join(','), AudioCodec: audioWebm });
        }

        var codecProfiles = [];
        ['h264', 'hevc', 'av1', 'vp9', 'vp8'].forEach(function (k) {
            if (vid[k]) {
                codecProfiles.push({ Type: 'Video', Codec: k, Conditions: videoConditions(vid[k]) });
            }
        });

        return {
            Name: 'Transcode Offload directplay probe',
            MaxStreamingBitrate: 200000000,
            MaxStaticBitrate: 200000000,
            DirectPlayProfiles: direct,
            TranscodingProfiles: [
                { Container: 'ts', Type: 'Video', VideoCodec: 'h264', AudioCodec: 'aac', Protocol: 'hls', Context: 'Streaming' }
            ],
            ContainerProfiles: [],
            CodecProfiles: codecProfiles,
            SubtitleProfiles: [
                { Format: 'vtt', Method: 'External' },
                { Format: 'srt', Method: 'External' },
                { Format: 'subrip', Method: 'External' },
                { Format: 'ass', Method: 'External' },
                { Format: 'ssa', Method: 'External' },
                { Format: 'pgssub', Method: 'External' }
            ]
        };
    }

    /** 插件开关状态接口（/TranscodeOffload/web/status）的返回：只有明确为 true 才算开，其他（含出错）都算关。 */
    function switchOn(status) {
        return !!(status && (status.Enabled === true || status.enabled === true));
    }

    function browserProbe(win) {
        var el = win.document.createElement('video');
        var au = win.document.createElement('audio');
        function can(elm, mime) {
            try {
                return !!(elm.canPlayType && elm.canPlayType(mime).replace(/no/, ''));
            } catch (e) {
                return false;
            }
        }
        var ua = (win.navigator && win.navigator.userAgent) || '';
        var hdr = false;
        try {
            hdr = !!(win.matchMedia && win.matchMedia('(dynamic-range: high)').matches);
        } catch (e) {
            hdr = false;
        }
        // 和 jellyfin-web supportsHdr10 一致：桌面 Chrome / Edge 自己做色调映射
        var desktopChromium = /(Chrome|Edg)\//.test(ua) && !/Mobile|Android/.test(ua);
        return {
            video: function (m) { return can(el, m); },
            audio: function (m) { return can(au, m); },
            hdr10: hdr || desktopChromium
        };
    }

    function findVisibleDetailPage(doc) {
        var pages = doc.querySelectorAll('.itemDetailPage');
        for (var i = pages.length - 1; i >= 0; i--) {
            var p = pages[i];
            if (!p.classList.contains('hide') && (p.offsetParent !== null || (p.getClientRects && p.getClientRects().length))) {
                return p;
            }
        }
        return null;
    }

    function optionIds(select) {
        var ids = [];
        for (var i = 0; i < select.options.length; i++) {
            ids.push(select.options[i].value);
        }
        return ids;
    }

    function start(win) {
        if (!win || !win.document || !win.MutationObserver || win.__transcodeOffloadDirectPlay) {
            return;
        }
        win.__transcodeOffloadDirectPlay = true;
        var doc = win.document;
        var state = { key: null, running: false, done: false, touched: false };
        var timer = null;

        function reset() {
            state = { key: null, running: false, done: false, touched: false };
        }

        function log(msg, err) {
            try {
                if (win.console && win.console.debug) {
                    win.console.debug(LOG_PREFIX + ' ' + msg, err || '');
                }
            } catch (e) {
                // 忽略
            }
        }

        // 每次改选前都向插件问一次开关（不用登录、只回一个布尔值）：关掉开关后，已经打开的页面也立即停手。出错当关。
        function fetchSwitch(apiClient) {
            if (!win.fetch) {
                return Promise.resolve(false);
            }
            return win.fetch(apiClient.getUrl('TranscodeOffload/web/status'), { cache: 'no-store', credentials: 'omit' })
                .then(function (r) { return r && r.ok ? r.json() : null; })
                .then(switchOn, function () { return false; });
        }

        function requestPlaybackInfo(apiClient, itemId, limits) {
            var userId = apiClient.getCurrentUserId();
            var body = {
                UserId: userId,
                DeviceProfile: buildDeviceProfile(limits),
                MaxStreamingBitrate: 200000000,
                AutoOpenLiveStream: false
            };
            return apiClient.ajax({
                type: 'POST',
                url: apiClient.getUrl('Items/' + itemId + '/PlaybackInfo', { UserId: userId }),
                data: JSON.stringify(body),
                contentType: 'application/json',
                dataType: 'json'
            });
        }

        function check() {
            try {
                var itemId = itemIdFromHash(win.location.hash);
                if (!itemId) {
                    return;
                }
                var page = findVisibleDetailPage(doc);
                var select = page && page.querySelector('select.selectSource');
                if (!select || !select.options || select.options.length < 2) {
                    return;
                }
                var key = itemId + '|' + optionIds(select).join(',');
                if (state.key !== key) {
                    reset();
                    state.key = key;
                }
                if (state.done || state.running) {
                    return;
                }
                if (!select.__transcodeOffloadBound) {
                    select.__transcodeOffloadBound = true;
                    select.addEventListener('change', function (e) {
                        if (e && e.isTrusted) {
                            state.touched = true;
                        }
                    });
                }
                if (state.touched) {
                    state.done = true;
                    return;
                }
                var apiClient = win.ApiClient;
                if (!apiClient || !apiClient.getCurrentUserId || !apiClient.ajax || !apiClient.getUrl) {
                    return;
                }
                var mine = state;
                var before = select.value;
                var limits = probeLimits(browserProbe(win));
                mine.running = true;
                var finish = function () {
                    mine.running = false;
                    mine.done = true;
                };
                requestPlaybackInfo(apiClient, itemId, limits).then(function (info) {
                    var target = pickDirectPlaySource(before, info && info.MediaSources, limits);
                    if (!target) {
                        finish();
                        return null;
                    }
                    return fetchSwitch(apiClient).then(function (on) {
                        finish();
                        try {
                            // 开关已关、期间换了页面、用户动过下拉框：不动
                            if (!on || state !== mine || mine.touched || select.value !== before || !select.isConnected
                                || optionIds(select).indexOf(target) < 0) {
                                return;
                            }
                            select.value = target;
                            select.dispatchEvent(new win.Event('change', { bubbles: true }));
                            log('default version ' + before + ' cannot direct play here, switched to ' + target);
                        } catch (e) {
                            log('apply failed', e);
                        }
                    });
                }).then(null, function (err) {
                    finish();
                    log('PlaybackInfo failed', err);
                });
            } catch (e) {
                log('check failed', e);
            }
        }

        function schedule() {
            if (timer) {
                return;
            }
            timer = win.setTimeout(function () {
                timer = null;
                check();
            }, 250);
        }

        win.addEventListener('hashchange', function () {
            reset();
            schedule();
        });
        // 详情页每次显示（含返回）都会发 viewshow（冒泡）
        doc.addEventListener('viewshow', function () {
            reset();
            schedule();
        }, true);
        new win.MutationObserver(schedule).observe(doc.documentElement, { childList: true, subtree: true });
    }

    return {
        isOutputPath: isOutputPath,
        probeLimits: probeLimits,
        fitsLimits: fitsLimits,
        pickDirectPlaySource: pickDirectPlaySource,
        itemIdFromHash: itemIdFromHash,
        buildDeviceProfile: buildDeviceProfile,
        switchOn: switchOn,
        start: start
    };
});
