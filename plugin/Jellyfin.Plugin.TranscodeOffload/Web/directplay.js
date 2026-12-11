/*
 * Transcode Offload 插件 · 网页端按浏览器能力选版本（M-776）
 *
 * 由 File Transformation 注入 jellyfin-web 的 index.html（插件开关关着时不注入）。只做一件事：
 * 详情页的版本下拉框（.selectSource）渲染出多个版本后，用浏览器自己的解码能力生成一份精简 DeviceProfile，
 * 调一次 POST /Items/{id}/PlaybackInfo，由 Jellyfin 判定每个版本能不能直接播放；
 * 只有当前默认版本 SupportsDirectPlay=false、另一个版本为 true 时，才把下拉框改成能直放的版本（原片优先于成品）
 * 并派发一次 change（页面据此刷新音轨 / 字幕 / 续播按钮）。
 * 用户手动改过下拉框（isTrusted 的 change）就不再动；重新进入详情页时按规则再跑一次。
 * 全程 try/catch：找不到元素、接口失败、Jellyfin 升级后结构变了，都只是什么也不做（退回原行为）。
 *
 * 纯函数（pickDirectPlaySource / isOutputPath / itemIdFromHash / buildDeviceProfile）在 Node 里有单测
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

    /**
     * 当前默认版本不能直放、另有能直放的版本时，返回要换成的版本 Id；否则返回 null。
     * 能直放的里原片优先，其次成品；同类按返回顺序。和服务端 DirectPlayOrder 的规则一致。
     */
    function pickDirectPlaySource(currentId, sources) {
        if (!currentId || !sources || typeof sources.length !== 'number') {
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
            if (!s || s.Id === currentId || s.SupportsDirectPlay !== true) {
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

    /**
     * 精简 DeviceProfile。probe：{ video(mime) -> bool, audio(mime) -> bool, mse(mime) -> bool, hdr10: bool }。
     * 只声明浏览器明确说能解的编码；宁可少报（最坏是不换版本），不要多报（多报会换到放不了的版本）。
     */
    function buildDeviceProfile(probe) {
        function v(mime) {
            return !!(probe && ((probe.video && probe.video(mime)) || (probe.mse && probe.mse(mime))));
        }
        function a(mime) {
            return !!(probe && ((probe.audio && probe.audio(mime)) || (probe.mse && probe.mse(mime))));
        }

        var h264 = v('video/mp4; codecs="avc1.640029"') || v('video/mp4; codecs="avc1.42E01E"');
        var hevc = v('video/mp4; codecs="hvc1.1.6.L120.90"') || v('video/mp4; codecs="hev1.1.6.L120.90"')
            || v('video/mp4; codecs="hvc1.1.L120"') || v('video/mp4; codecs="hvc1.1.0.L120"');
        var hevcMain10 = hevc && (v('video/mp4; codecs="hvc1.2.4.L153.B0"') || v('video/mp4; codecs="hvc1.2.4.L123"'));
        var av1 = v('video/mp4; codecs="av01.0.08M.08"') || v('video/webm; codecs="av01.0.08M.08"');
        var vp9 = v('video/webm; codecs="vp9"') || v('video/webm; codecs="vp09.00.10.08"');
        var vp8 = v('video/webm; codecs="vp8"');
        // 和 jellyfin-web canPlayMkv 一样只看容器本身
        var mkv = v('video/x-matroska') || v('video/mkv');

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

        var videoMp4 = [];
        if (h264) { videoMp4.push('h264'); }
        if (hevc) { videoMp4.push('hevc'); }
        if (av1) { videoMp4.push('av1'); }
        var videoWebm = [];
        if (vp8) { videoWebm.push('vp8'); }
        if (vp9) { videoWebm.push('vp9'); }
        if (av1) { videoWebm.push('av1'); }

        var direct = [];
        if (videoMp4.length) {
            direct.push({ Container: 'mp4,m4v,mov', Type: 'Video', VideoCodec: videoMp4.join(','), AudioCodec: audioMp4.join(',') });
            if (mkv) {
                direct.push({ Container: 'mkv', Type: 'Video', VideoCodec: videoMp4.join(','), AudioCodec: audioMp4.join(',') });
            }
        }
        if (videoWebm.length) {
            direct.push({ Container: 'webm', Type: 'Video', VideoCodec: videoWebm.join(','), AudioCodec: audioWebm.join(',') });
        }

        // 动态范围：只报 SDR，HDR10 要浏览器能解 HEVC Main10 且支持 HDR10；不报任何杜比视界 / HLG
        var hevcRanges = 'SDR' + (hevcMain10 && probe && probe.hdr10 ? '|HDR10|HDR10Plus' : '');
        var otherHdr = probe && probe.hdr10 ? '|HDR10|HDR10Plus' : '';
        var codecProfiles = [
            { Type: 'Video', Codec: 'h264', Conditions: [{ Condition: 'EqualsAny', Property: 'VideoRangeType', Value: 'SDR', IsRequired: false }] },
            { Type: 'Video', Codec: 'hevc', Conditions: [{ Condition: 'EqualsAny', Property: 'VideoRangeType', Value: hevcRanges, IsRequired: false }] },
            { Type: 'Video', Codec: 'av1', Conditions: [{ Condition: 'EqualsAny', Property: 'VideoRangeType', Value: 'SDR' + otherHdr, IsRequired: false }] },
            { Type: 'Video', Codec: 'vp9', Conditions: [{ Condition: 'EqualsAny', Property: 'VideoRangeType', Value: 'SDR' + otherHdr, IsRequired: false }] }
        ];
        if (hevc && !hevcMain10) {
            codecProfiles[1].Conditions.push({ Condition: 'LessThanEqual', Property: 'VideoBitDepth', Value: '8', IsRequired: false });
        }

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
            mse: function (m) {
                try {
                    return !!(win.MediaSource && win.MediaSource.isTypeSupported && win.MediaSource.isTypeSupported(m));
                } catch (e) {
                    return false;
                }
            },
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

        function requestPlaybackInfo(apiClient, itemId) {
            var userId = apiClient.getCurrentUserId();
            var body = {
                UserId: userId,
                DeviceProfile: buildDeviceProfile(browserProbe(win)),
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
                mine.running = true;
                requestPlaybackInfo(apiClient, itemId).then(function (info) {
                    mine.running = false;
                    mine.done = true;
                    try {
                        // 期间换了页面、用户动过下拉框：不动
                        if (state !== mine || mine.touched || select.value !== before || !select.isConnected) {
                            return;
                        }
                        var target = pickDirectPlaySource(before, info && info.MediaSources);
                        if (!target || optionIds(select).indexOf(target) < 0) {
                            return;
                        }
                        select.value = target;
                        select.dispatchEvent(new win.Event('change', { bubbles: true }));
                        log('default version ' + before + ' cannot direct play here, switched to ' + target);
                    } catch (e) {
                        log('apply failed', e);
                    }
                }, function (err) {
                    mine.running = false;
                    mine.done = true;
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
        pickDirectPlaySource: pickDirectPlaySource,
        itemIdFromHash: itemIdFromHash,
        buildDeviceProfile: buildDeviceProfile,
        start: start
    };
});
